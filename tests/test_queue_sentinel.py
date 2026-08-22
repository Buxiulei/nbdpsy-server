"""队列哨兵(整改 D)+ 素脸哨兵(整改 E):判据、去重、恢复、不误报。

用真库(db_factory 临时 sqlite)造行,只把**告警发送**换成假件 —— 哨兵的价值全在
"什么算故障"这个判据上,拿假 DB 造判据等于在测自己的想象。
"""

import json
from datetime import datetime, timedelta

import pytest

from app.models.browser_job import BrowserJob
from app.models.publish_job import PublishJob
from app.models.xhs_account import XhsAccount
from app.services.queue_sentinel import QueueSentinel


class FakeNotifier:
    """记下每一次告警;接口与 ops_notify 同形(raise_alert / append_event)。"""

    def __init__(self):
        self.alerts = []
        self.events = []

    def raise_alert(self, event_type, dedupe_key, fields, **kwargs):
        self.alerts.append({"event_type": event_type, "dedupe_key": dedupe_key,
                            "fields": fields, **kwargs})
        return {"ok": True, "delivered": 1, "dedupe_hit": False, "error": None}

    def append_event(self, subject, **kwargs):
        self.events.append({"subject": subject, **kwargs})
        return True


@pytest.fixture
def notifier():
    return FakeNotifier()


def _sentinel(db_factory, notifier, **kw):
    return QueueSentinel(db_factory, notifier=notifier, **kw)


async def _add(db_factory, *objs):
    async with db_factory() as session:
        for o in objs:
            session.add(o)
        await session.commit()


def _account(account_id=1, name="NBDpsy聊心理"):
    return XhsAccount(id=account_id, name=name)


def _queued(job_id="j1", account_id=1, minutes_ago=30, kind="note_components", payload="{}",
            operator_id=1):
    return BrowserJob(
        id=job_id, kind=kind, account_id=account_id, operator_id=operator_id, payload=payload,
        status="queued",
        created_at=datetime.utcnow() - timedelta(minutes=minutes_ago),
        updated_at=datetime.utcnow() - timedelta(minutes=minutes_ago),
    )


# ---------------- D:队列僵死 ----------------


async def test_stalled_queue_triggers_one_alert(db_factory, notifier):
    """queued 等超阈值 + 该号无在跑任务 → 出一次声,key 带事故首检时刻。"""
    await _add(db_factory, _account(), _queued(minutes_ago=30))
    s = _sentinel(db_factory, notifier, stall_after=600)

    res = await s.check_queue_stall()

    assert res["stalled"] == 1 and res["alerted"] is True
    assert len(notifier.alerts) == 1
    a = notifier.alerts[0]
    assert a["event_type"] == "xhs.queue_stall"
    assert a["dedupe_key"].startswith("xhs.queue_stall:")
    # ⛔ 告警里写账号名称不写编号
    assert "NBDpsy聊心理" in a["fields"]["keyword3"]
    # 判据纪律:原因未知就写未知,不替人押一个可能性
    assert "未知" in a["fields"]["remark"]


async def test_persistent_stall_does_not_realert(db_factory, notifier):
    """事故持续期间冻结同 key:第二轮、第三轮都不再推(2 分钟喊一次没人受得了)。"""
    await _add(db_factory, _account(), _queued(minutes_ago=30))
    s = _sentinel(db_factory, notifier, stall_after=600)

    await s.check_queue_stall()
    first_key = notifier.alerts[0]["dedupe_key"]
    r2 = await s.check_queue_stall()
    r3 = await s.check_queue_stall()

    assert len(notifier.alerts) == 1
    assert r2["alerted"] is False and r3["alerted"] is False
    assert r2["incident_ts"] == int(first_key.split(":")[-1])


async def test_recovery_pushes_recovered_with_same_incident_ts(db_factory, notifier):
    """队列重新流动 → 推 ``{同 ts}:recovered``,并清内存态(下次真出事能再报)。"""
    await _add(db_factory, _account(), _queued(job_id="j1", minutes_ago=30))
    s = _sentinel(db_factory, notifier, stall_after=600)
    await s.check_queue_stall()
    incident_key = notifier.alerts[0]["dedupe_key"]

    # 那条被认领了(转 running)
    async with db_factory() as session:
        job = await session.get(BrowserJob, "j1")
        job.status = "running"
        await session.commit()
    res = await s.check_queue_stall()

    assert res["stalled"] == 0 and res["alerted"] is True
    assert notifier.alerts[-1]["dedupe_key"] == f"{incident_key}:recovered"
    assert s._stall_since is None


async def test_queue_with_running_job_on_same_account_is_not_stall(db_factory, notifier):
    """该号有任务在跑 = 正常排队(同号严格串行),不许报僵死。"""
    running = _queued(job_id="run1", minutes_ago=5)
    running.status = "running"
    await _add(db_factory, _account(), running, _queued(job_id="wait1", minutes_ago=40))
    s = _sentinel(db_factory, notifier, stall_after=600)

    res = await s.check_queue_stall()

    assert res["stalled"] == 0 and not notifier.alerts


async def test_publishing_job_on_same_account_is_not_stall(db_factory, notifier):
    """发布在飞同样算"该号正忙" —— 发布链不在 browser_jobs 留痕,漏了它必误报。"""
    await _add(
        db_factory, _account(), _queued(job_id="wait1", minutes_ago=40),
        PublishJob(id=1, account_id=1, title="t", content="c", images_json="[]",
                   topics_json="[]", status="publishing", started_at=datetime.utcnow()),
    )
    s = _sentinel(db_factory, notifier, stall_after=600)

    assert (await s.check_queue_stall())["stalled"] == 0
    assert not notifier.alerts


async def test_session_cap_backlog_is_not_stall(db_factory, notifier, monkeypatch):
    """同号会话总闸满帽导致的排队**不是僵死** —— 这条最像僵死,也最容易喊狼来了。

    满帽时 running=0、队列一动不动、单条能排 40 分钟以上,签名与真僵死一模一样
    (2026-08-07 生产真出过:9 个号全满帽、11 条排队、running=0)。判据交给
    queue_status —— 它给得出 blocked_by 就是正常等待,不是僵死。
    """
    from app.core import config as config_module

    monkeypatch.setattr(config_module.settings, "ACCOUNT_HOURLY_SESSION_CAP", 2)
    objs = [_account()]
    # 该号一小时内已有 2 次终态会话 = 系统层满帽
    for i in range(2):
        done = _queued(job_id=f"done{i}", minutes_ago=10)
        done.status = "done"
        done.updated_at = datetime.utcnow() - timedelta(minutes=10)
        objs.append(done)
    # 等着的这条是**系统自发**(operator_id=0),守严帽那一层
    objs.append(_queued(job_id="waiting", minutes_ago=40, operator_id=0))
    await _add(db_factory, *objs)
    s = _sentinel(db_factory, notifier, stall_after=600)

    res = await s.check_queue_stall()

    assert res["stalled"] == 0, "满帽排队被误报成僵死"
    assert not notifier.alerts


async def test_operator_triggered_job_over_system_cap_still_stalls(db_factory, notifier, monkeypatch):
    """同样满了系统帽,**运营触发**的那条守的是宽帽 —— 它还在等就是真等不到人。

    与上一条配对:两层帽的存在意味着"满帽"不是一个全局状态,判据必须按行的触发方问,
    不能按账号一刀切(一刀切会把运营任务的真僵死一并吞掉)。
    """
    from app.core import config as config_module

    monkeypatch.setattr(config_module.settings, "ACCOUNT_HOURLY_SESSION_CAP", 2)
    monkeypatch.setattr(config_module.settings, "ACCOUNT_HOURLY_OPERATOR_SESSION_CAP", 12)
    objs = [_account()]
    for i in range(2):
        done = _queued(job_id=f"done{i}", minutes_ago=10)
        done.status = "done"
        done.updated_at = datetime.utcnow() - timedelta(minutes=10)
        objs.append(done)
    objs.append(_queued(job_id="waiting", minutes_ago=40, operator_id=7))
    await _add(db_factory, *objs)
    s = _sentinel(db_factory, notifier, stall_after=600)

    assert (await s.check_queue_stall())["stalled"] == 1


async def test_scheduled_job_not_yet_due_is_not_stall(db_factory, notifier):
    """排期未到的任务不算积压 —— 派发层这一轮压根看不见它。

    这是 ``_warn_publish_backlog`` 的同款教训:把定时稿当僵尸任务,会推出"pending 超
    30 分钟置 failed"这种把定时发布整个杀死的处置。
    """
    future = (datetime.utcnow() + timedelta(hours=2)).isoformat()
    await _add(
        db_factory, _account(),
        _queued(job_id="later", minutes_ago=120, payload=json.dumps({"not_before": future})),
    )
    s = _sentinel(db_factory, notifier, stall_after=600)

    assert (await s.check_queue_stall())["stalled"] == 0
    assert not notifier.alerts


async def test_wait_counts_from_schedule_time_not_creation(db_factory, notifier):
    """到点才起算等待:三天前建、一分钟前才到点的任务,不该一到点就被判僵死。"""
    just_due = (datetime.utcnow() - timedelta(minutes=1)).isoformat()
    await _add(
        db_factory, _account(),
        _queued(job_id="due", minutes_ago=4320, payload=json.dumps({"not_before": just_due})),
    )
    s = _sentinel(db_factory, notifier, stall_after=600)

    assert (await s.check_queue_stall())["stalled"] == 0


async def test_db_failure_does_not_report_stall(db_factory, notifier):
    """读库失败 → checked=False 不判定。**读不到 ≠ 零在跑**(A 族:缺席当证据)。"""

    class _Boom:
        def __call__(self):
            raise RuntimeError("database is locked")

    s = QueueSentinel(_Boom(), notifier=notifier, stall_after=600)
    res = await s.check_queue_stall()

    assert res["checked"] is False and not notifier.alerts


async def test_op_images_queued_alerts_only_when_none_running(db_factory, notifier):
    """无账号的 op_images:有同类在跑就不算僵死,一条都没在跑才报。"""
    await _add(db_factory, _queued(job_id="img1", account_id=None, kind="op_images", minutes_ago=30))
    s = _sentinel(db_factory, notifier, stall_after=600)
    assert (await s.check_queue_stall())["stalled"] == 1

    s2 = _sentinel(db_factory, FakeNotifier(), stall_after=600)
    running = _queued(job_id="img2", account_id=None, kind="op_images", minutes_ago=2)
    running.status = "running"
    await _add(db_factory, running)
    assert (await s2.check_queue_stall())["stalled"] == 0


# ---------------- E:素脸 ----------------


def _video_job(job_id=1, account_id=1, note_id="note-abc", minutes_ago=60, cover_receipt=None,
               title="EMDR 是什么"):
    """已发布 + 带封面的视频任务;``cover_receipt`` 是发布回执里的 components.cover。"""
    applied = {"components": {"cover": cover_receipt}} if cover_receipt else None
    done_at = datetime.utcnow() - timedelta(minutes=minutes_ago)
    return PublishJob(
        id=job_id, account_id=account_id, title=title, content="c", images_json="[]",
        topics_json="[]", video_path="/tmp/v.mp4", cover_path="/tmp/c.png",
        status="published", note_id=note_id, started_at=done_at, published_at=done_at,
        result_json=json.dumps(applied, ensure_ascii=False) if applied else None,
    )


def _cover_fix(job_id="fix1", note_id="note-abc", applied=True, status="done"):
    """一条改封面的补救单(note_components + payload 带 cover)。"""
    return BrowserJob(
        id=job_id, kind="note_components", account_id=1, operator_id=1,
        payload=json.dumps({"note_id": note_id, "cover": "/tmp/c.png"}),
        status=status,
        result=json.dumps({"applied": {"cover": applied},
                           "components": {"cover": {"status": "done" if applied else "error"}}}),
        created_at=datetime.utcnow(), updated_at=datetime.utcnow(),
    )


async def test_bare_cover_alerts_when_no_evidence(db_factory, notifier):
    """发布回执说封面失败 + 没有补救单 → 判素脸,key 按 note_id 一篇一次。"""
    await _add(db_factory, _account(),
               _video_job(cover_receipt={"status": "error", "reason": "cover_not_applied"}))
    s = _sentinel(db_factory, notifier, bare_cover_after=1800)

    res = await s.check_bare_cover()

    assert res["bare"] == 1 and res["new_alerts"] == 1
    a = notifier.alerts[0]
    assert a["event_type"] == "xhs.bare_cover"
    assert a["dedupe_key"] == "xhs.bare_cover:note-abc"
    assert "NBDpsy聊心理" in a["fields"]["keyword1"]
    assert a["fields"]["keyword4"] == "回执失败"


async def test_missing_receipt_is_reported_as_unknown_not_as_failure(db_factory, notifier):
    """回执整个缺失 → 照样出声,但文案是"回执缺失"不是"回执失败"。

    缺席不是证据:没观测到封面 ≠ 观测到没封面。两种都得有人去看一眼,但不能写成同一句话
    (写死成"失败"会让人以为已经确诊,跳过核对直接重做)。
    """
    await _add(db_factory, _account(), _video_job(cover_receipt=None))
    s = _sentinel(db_factory, notifier, bare_cover_after=1800)

    await s.check_bare_cover()

    assert notifier.alerts[0]["fields"]["keyword4"] == "回执缺失"


async def test_publish_receipt_cover_done_is_not_bare(db_factory, notifier):
    """发布回执 components.cover=done → 有封面,不报。"""
    await _add(db_factory, _account(), _video_job(cover_receipt={"status": "done"}))
    s = _sentinel(db_factory, notifier, bare_cover_after=1800)

    assert (await s.check_bare_cover())["bare"] == 0
    assert not notifier.alerts


async def test_remediation_job_done_clears_bare(db_factory, notifier):
    """补救单回读确认封面挂上了 → 不报(发布回执失败也不算素脸,已经救回来了)。"""
    await _add(db_factory, _account(),
               _video_job(cover_receipt={"status": "error"}), _cover_fix(applied=True))
    s = _sentinel(db_factory, notifier, bare_cover_after=1800)

    assert (await s.check_bare_cover())["bare"] == 0
    assert not notifier.alerts


async def test_remediation_done_but_cover_not_applied_still_bare(db_factory, notifier):
    """补救单 status=done 但 applied.cover 不为 True → **仍是素脸**。

    动作完成 ≠ 效果达成:那次任务可能其余组件成功、封面那步失败,一样落 done。
    只认回读为真的凭据。
    """
    await _add(db_factory, _account(),
               _video_job(cover_receipt={"status": "error"}), _cover_fix(applied=None))
    s = _sentinel(db_factory, notifier, bare_cover_after=1800)

    assert (await s.check_bare_cover())["bare"] == 1


async def test_bare_cover_not_reported_before_threshold(db_factory, notifier):
    """刚发布不到阈值不报 —— 补救单还在排队/在跑,这时候喊必是误报。"""
    await _add(db_factory, _account(), _video_job(minutes_ago=5, cover_receipt={"status": "error"}))
    s = _sentinel(db_factory, notifier, bare_cover_after=1800)

    assert (await s.check_bare_cover())["bare"] == 0


async def test_bare_cover_alerts_once_then_recovers(db_factory, notifier):
    """报过就不重复报;封面后来补上了 → 推 ``:recovered`` 并核销内存态。"""
    await _add(db_factory, _account(), _video_job(cover_receipt={"status": "error"}))
    s = _sentinel(db_factory, notifier, bare_cover_after=1800)
    await s.check_bare_cover()
    assert len(notifier.alerts) == 1
    assert (await s.check_bare_cover())["new_alerts"] == 0  # 第二轮不重复
    assert len(notifier.alerts) == 1

    await _add(db_factory, _cover_fix(applied=True))
    res = await s.check_bare_cover()

    assert res["recovered"] == 1
    assert notifier.alerts[-1]["dedupe_key"] == "xhs.bare_cover:note-abc:recovered"
    assert s._bare_alerted == set()


async def test_empty_note_id_falls_back_to_job_id(db_factory, notifier):
    """note_id 为空(DEBT #56)→ key 退回 job id,文案里说明它没有 note_id。"""
    await _add(db_factory, _account(), _video_job(job_id=77, note_id="", cover_receipt=None))
    s = _sentinel(db_factory, notifier, bare_cover_after=1800)

    await s.check_bare_cover()

    assert notifier.alerts[0]["dedupe_key"] == "xhs.bare_cover:job77"
    assert any("note_id" in e for e in notifier.alerts[0]["evidence"])


async def test_out_of_lookback_window_is_dropped_silently(db_factory, notifier):
    """滚出回看窗口的老素脸:静默移出内存态,**不推 recovered**(不知道修没修)。"""
    await _add(db_factory, _account(), _video_job(minutes_ago=60, cover_receipt={"status": "error"}))
    s = _sentinel(db_factory, notifier, bare_cover_after=1800, lookback=7200)
    await s.check_bare_cover()
    assert len(notifier.alerts) == 1

    s._lookback = 1800  # 窗口缩到把那篇甩在外面
    res = await s.check_bare_cover()

    assert res["recovered"] == 0 and len(notifier.alerts) == 1
    assert s._bare_alerted == set()


async def test_storm_is_merged_into_one_push_but_events_keep_every_note(db_factory, notifier):
    """单轮超上限 → 推送合并成一条,**事故台账仍逐篇留全量**(合并的是噪音不是证据)。"""
    objs = [_account()]
    for i in range(1, 6):
        objs.append(_video_job(job_id=i, note_id=f"note-{i}", cover_receipt={"status": "error"}))
    await _add(db_factory, *objs)
    s = _sentinel(db_factory, notifier, bare_cover_after=1800, max_alerts_per_cycle=3)

    res = await s.check_bare_cover()

    assert res["new_alerts"] == 5
    assert len(notifier.alerts) == 1
    assert ":batch:" in notifier.alerts[0]["dedupe_key"]
    assert len(notifier.events) == 5  # 逐篇进台账
    # 合并后仍视作全部报过:下一轮不许再喊一遍
    assert (await s.check_bare_cover())["new_alerts"] == 0


async def test_bare_cover_db_failure_does_not_alert(db_factory, notifier):
    """素脸检查读库失败 → 不判定、不告警(与队列检查同一条纪律)。"""

    class _Boom:
        def __call__(self):
            raise RuntimeError("database is locked")

    s = QueueSentinel(_Boom(), notifier=notifier)
    assert (await s.check_bare_cover())["checked"] is False
    assert not notifier.alerts


async def test_image_note_with_cover_is_ignored(db_factory, notifier):
    """图文任务不在射程内(它没有独立封面这个概念,首图就是封面)。"""
    job = _video_job(cover_receipt=None)
    job.video_path = None
    await _add(db_factory, _account(), job)
    s = _sentinel(db_factory, notifier, bare_cover_after=1800)

    assert (await s.check_bare_cover())["bare"] == 0


async def test_check_once_isolates_failures(db_factory, notifier):
    """一项检查炸了不许拖累另一项(两个故障面互不相干,合并失败等于双盲)。"""
    s = _sentinel(db_factory, notifier, stall_after=600)

    async def boom():
        raise RuntimeError("boom")

    s.check_queue_stall = boom
    res = await s.check_once()

    assert res["queue_stall"]["checked"] is False
    assert res["bare_cover"]["checked"] is True


async def test_alert_failure_does_not_break_check(db_factory, notifier):
    """告警发送抛异常也吞掉:哨兵绝不能因为"告警发不出去"而中断巡检。"""

    class _BoomNotifier(FakeNotifier):
        def raise_alert(self, *a, **k):
            raise RuntimeError("端点 500")

    await _add(db_factory, _account(), _queued(minutes_ago=30))
    s = _sentinel(db_factory, _BoomNotifier(), stall_after=600)

    res = await s.check_queue_stall()  # 不应抛

    assert res["stalled"] == 1


# ---------------- lifespan 接线 ----------------


async def test_lifespan_starts_and_stops_sentinel(tmp_path, monkeypatch):
    """哨兵挂在 api 的 lifespan 上:起服务即起、停服务即停(别留后台任务泄漏)。"""
    from app.core import config as config_module
    from tests.rest_helpers import rest_client

    started, stopped = [], []

    class _Spy:
        def __init__(self, session_factory, **_kw):
            self.session_factory = session_factory

        def start(self):
            started.append(self.session_factory)

        async def stop(self):
            stopped.append(True)

    monkeypatch.setattr("app.server.QueueSentinel", _Spy)
    monkeypatch.setattr(config_module.settings, "QUEUE_SENTINEL_INTERVAL", 120)

    async with rest_client(tmp_path, monkeypatch) as client:
        assert len(started) == 1
        # 会话工厂在 lifespan 里现取 db_module.async_session:测试打的隔离库才生效,
        # 不会拿 import 期绑定的生产库
        assert started[0] is not None
        assert (await client.get("/healthz")).status_code == 200
    assert stopped == [True]


async def test_lifespan_skips_sentinel_when_interval_zero(tmp_path, monkeypatch):
    """QUEUE_SENTINEL_INTERVAL=0 = 关闭(运维逃生口,与其余调度器同门)。"""
    from app.core import config as config_module
    from tests.rest_helpers import rest_client

    started = []

    class _Spy:
        def __init__(self, *_a, **_kw):
            pass

        def start(self):
            started.append(True)

        async def stop(self):
            pass

    monkeypatch.setattr("app.server.QueueSentinel", _Spy)
    monkeypatch.setattr(config_module.settings, "QUEUE_SENTINEL_INTERVAL", 0)

    async with rest_client(tmp_path, monkeypatch) as client:
        assert (await client.get("/healthz")).status_code == 200
    assert started == []


async def test_long_field_degrades_to_count_not_truncated_name(db_factory, notifier):
    """20 字格装不下就报个数,不报半个名字。

    "NBDpsy-亲密关…" 既认不出是谁,又让人以为只有它一个 —— 截断在这里会把信息变成误导。
    """
    await _add(
        db_factory,
        _account(1, "NBDpsy-亲密关系"), _account(2, "NBDpsy-我们都有病"),
        _queued(job_id="a", account_id=1, minutes_ago=30, operator_id=0),
        _queued(job_id="b", account_id=2, minutes_ago=30, kind="note_purpose_backfill",
                operator_id=0),
    )
    s = _sentinel(db_factory, notifier, stall_after=600)

    await s.check_queue_stall()

    fields = notifier.alerts[0]["fields"]
    assert fields["keyword3"] == "涉及:2 个号"
    assert fields["keyword4"] == "类型:2 类"      # 两个 kind 名字拼起来远超 20 字
    assert len(fields["keyword3"]) <= 20 and len(fields["keyword4"]) <= 20
