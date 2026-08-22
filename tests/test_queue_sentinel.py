"""队列哨兵(整改 D)+ 素脸哨兵(整改 E):判据、去重、恢复、不误报。

用真库(db_factory 临时 sqlite)造行,只把**告警发送**换成假件 —— 哨兵的价值全在
"什么算故障"这个判据上,拿假 DB 造判据等于在测自己的想象。
"""

import json
from datetime import datetime, timedelta

import pytest

from sqlalchemy import select

from app.models.browser_job import BrowserJob
from app.models.publish_job import PublishJob
from app.models.xhs_account import XhsAccount
from app.services.note_visibility import start_change as _REAL_START_CHANGE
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


class _StarterSpy:
    """假的 note_visibility.start_change(真件是同步 sqlite 写,单测绝不真调)。"""

    def __init__(self, boom=False):
        self.calls = []
        self.boom = boom

    def __call__(self, account_id, note_id, title, target_privacy, operator_id):
        if self.boom:
            raise RuntimeError("enqueue 挂了")
        self.calls.append({"account_id": account_id, "note_id": note_id, "title": title,
                           "target_privacy": target_privacy, "operator_id": operator_id})
        return f"vis-{len(self.calls)}"


class _LiveFire(BaseException):
    """实弹告警。**故意继承 BaseException**:被测代码里到处是 ``except Exception``
    的 fail-safe(那是生产该有的姿态),普通异常会被它们温柔地吞掉 —— 于是"忘了注假件"
    仍然是静默的,只是从"放火"变成"绿着但什么都没测"。继承 BaseException 才能穿过去,
    让**忘记本身变红**。pytest 自己的 Failed 出于同样理由也是 BaseException。
    """


class _LiveFireGuard:
    """任何"真件"被测试调到就当场炸,并说清该怎么改。

    2026-08-23 事故:全量门禁跑在生产树(带 .env + 生产库 + 真 cookie),素脸用例走到
    ``_auto_private`` 时调了**真** ``note_visibility.start_change`` → 写进生产
    browser_jobs → inline 链真开 Camoufox 用真号 cookie 登录、滚创作中心。冻结窗口内
    烧掉约 4 次真会话(风控红线是 4 次/小时)。

    根子不是"那几个用例忘了注 spy",而是**忘了会静默生效**:少注一个假件,测试照样绿,
    代价却由生产账号承担。所以这一层不做兜底做**闸**——真件一旦被调到就红,
    "忘了"从此是可见的。
    """

    def __init__(self, what: str):
        self.what = what

    def __call__(self, *args, **kwargs):
        raise _LiveFire(
            f"测试触碰了真件 {self.what}!哨兵测试**绝不允许**打到真库/真浏览器/真端点。"
            f"改法:给 QueueSentinel 注入 visibility_starter=_StarterSpy(),"
            f"或用 _sentinel() 这个帮手(它默认就注了)。"
        )


@pytest.fixture(autouse=True)
def _no_live_fire(db_factory, tmp_path, monkeypatch):
    """**测试环境自立**:哨兵测试不许从 ambient ``.env`` 继承任何东西。

    "只在没有生产数据的环境里才绿"是假绿的镜像 —— 同一份测试,在干净 worktree 里绿、
    在生产树里放火。故这里把每一条通往真实世界的路都掐死并**钉死判据相关的配置**:

    1. 真 ``start_change`` / 真 ``httpx.post`` → 调到即红(见 _LiveFireGuard);
    2. ``db_module.engine``/``async_session`` → 指到本测试的临时库。即便有人绕过第 1 层,
       写也只会落在 tmp 里(``current_db_path()`` 读的就是这个模块属性);
    3. 事故台账路径 → tmp,绝不追加进 NBDpsy 那份共享 events.jsonl;
    4. 推送三键 → 空(=推送关闭),生产树里它们非空;
    5. 会话闸/并发上限 → 钉死默认值:queue_status 的 ``blocked_by`` 判据吃它们,
       生产 .env 调过帽值会让"满帽不算僵死"那几条用例莫名其妙地红或绿。
    """
    import app.core.db as db_module
    from app.core.config import settings
    from app.services import note_visibility
    from app.services import ops_notify

    monkeypatch.setattr(note_visibility, "start_change",
                        _LiveFireGuard("note_visibility.start_change(会真开浏览器)"))
    monkeypatch.setattr(ops_notify.httpx, "post",
                        _LiveFireGuard("httpx.post(会真发微信告警)"))
    monkeypatch.setattr(db_module, "engine", db_factory.kw["bind"])
    monkeypatch.setattr(db_module, "async_session", db_factory)
    monkeypatch.setattr(settings, "OPS_EVENTS_PATH", str(tmp_path / "events.jsonl"))
    for key in ("NBDPSY_WECHAT_NOTIFY_URL", "NBDPSY_WECHAT_NOTIFY_SOURCE",
                "NBDPSY_WECHAT_NOTIFY_SECRET"):
        monkeypatch.setattr(settings, key, "")
    monkeypatch.setattr(settings, "AUTO_PRIVATE_ON_BARE_COVER", True)
    monkeypatch.setattr(settings, "ACCOUNT_HOURLY_SESSION_CAP", 4)
    monkeypatch.setattr(settings, "ACCOUNT_HOURLY_OPERATOR_SESSION_CAP", 12)
    monkeypatch.setattr(settings, "BROWSER_CONCURRENCY", 6)


def _sentinel(db_factory, notifier, **kw):
    """建哨兵。**默认就注 spy**:让"安全"成为不用记的默认,而不是每个用例的自觉。

    真要断言入队行为的用例自己传 ``visibility_starter=``(覆盖这里的默认)。
    """
    kw.setdefault("visibility_starter", _StarterSpy())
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
    """queued 等超阈值 + 该号无在跑任务 + **连续两轮**都没解释 → 出一次声。"""
    await _add(db_factory, _account(), _queued(minutes_ago=30))
    s = _sentinel(db_factory, notifier, stall_after=600)

    await s.check_queue_stall()          # 第一轮只记不报(可能是瞬时空窗)
    res = await s.check_queue_stall()

    assert res["stalled"] == 1 and res["alerted"] is True
    assert len(notifier.alerts) == 1
    a = notifier.alerts[0]
    assert a["event_type"] == "xhs.queue_stall"
    assert a["dedupe_key"].startswith("xhs.queue_stall:")
    # ⛔ 账号名要出现在**可见格**里(keyword2)——只进 keyword4 等于老板看不到
    assert "NBDpsy聊心理" in a["fields"]["keyword2"]
    assert "队列僵死" in a["fields"]["keyword1"] and "5" not in a["fields"]["keyword1"]
    # 判据纪律:原因未知就写未知,不替人押一个可能性
    assert "未知" in a["fields"]["remark"]
    assert a["fields"]["keyword3"] == ""      # time6 交给端点填


async def test_persistent_stall_does_not_realert(db_factory, notifier):
    """事故持续期间冻结同 key:第二轮、第三轮都不再推(2 分钟喊一次没人受得了)。"""
    await _add(db_factory, _account(), _queued(minutes_ago=30))
    s = _sentinel(db_factory, notifier, stall_after=600)

    await s.check_queue_stall()
    await s.check_queue_stall()          # 第二轮出声
    first_key = notifier.alerts[0]["dedupe_key"]
    r3 = await s.check_queue_stall()
    r4 = await s.check_queue_stall()

    assert len(notifier.alerts) == 1
    assert r3["alerted"] is False and r4["alerted"] is False
    assert r3["incident_ts"] == int(first_key.split(":")[-1])


async def test_recovery_pushes_recovered_with_same_incident_ts(db_factory, notifier):
    """队列重新流动 → 推 ``{同 ts}:recovered``,并清内存态(下次真出事能再报)。"""
    await _add(db_factory, _account(), _queued(job_id="j1", minutes_ago=30))
    s = _sentinel(db_factory, notifier, stall_after=600)
    await s.check_queue_stall()
    await s.check_queue_stall()          # 连续两轮才出声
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

    await s.check_queue_stall()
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
    await s.check_queue_stall()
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
    assert a["dedupe_key"] == "xhs.bare_cover:job1"   # 恒定用 job id,note_id 会漂
    assert "NBDpsy聊心理" in a["fields"]["keyword2"]
    assert a["fields"]["keyword4"] == "回执失败"
    # 按**生产默认**(AUTO_PRIVATE 开)走:确认素脸的同时已排队转私密,文案随之。
    # ⚠️ 这条断言此前写的是"视频笔记没封面",而且是**绿的** —— 因为那时没注 spy,
    # 真 start_change 在干净 worktree 里打到不存在的库、静默失败,于是没进转私密分支。
    # 也就是说旧的绿是实弹哑火喂出来的:同一份测试在生产树里会真开浏览器(2026-08-23 事故)。
    assert a["fields"]["keyword1"] == "素脸已排队转私密"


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
    assert notifier.alerts[-1]["dedupe_key"] == "xhs.bare_cover:job1:recovered"
    assert s._bare_alerted == set()


async def test_empty_note_id_falls_back_to_job_id(db_factory, notifier):
    """note_id 为空(DEBT #56)→ key 退回 job id,文案里说明它没有 note_id。"""
    await _add(db_factory, _account(), _video_job(job_id=77, note_id="", cover_receipt=None))
    s = _sentinel(db_factory, notifier, bare_cover_after=1800)

    await s.check_bare_cover()

    assert notifier.alerts[0]["dedupe_key"] == "xhs.bare_cover:job77"
    assert notifier.alerts[0]["fields"]["keyword4"] == "台账缺note_id"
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
    await s.check_queue_stall()

    fields = notifier.alerts[0]["fields"]
    assert "2 个号" in fields["keyword2"]        # 装不下就报个数,绝不给半个名字
    assert len(fields["keyword2"]) <= 20


# ---------------- P0:僵尸在跑行(worker 死了,而"解释"还活着)----------------


def _running(job_id="z1", account_id=1, kind="matrix_interact", heartbeat_minutes_ago=None,
             updated_minutes_ago=5):
    """一条 running 行;heartbeat_minutes_ago=None 表示心跳列为空(退回 updated_at 判)。"""
    now = datetime.utcnow()
    job = BrowserJob(
        id=job_id, kind=kind, account_id=account_id, operator_id=0, payload="{}",
        status="running", claimed_by="supervisor-1",
        created_at=now - timedelta(minutes=updated_minutes_ago),
        updated_at=now - timedelta(minutes=updated_minutes_ago),
    )
    if heartbeat_minutes_ago is not None:
        job.heartbeat_at = now - timedelta(minutes=heartbeat_minutes_ago)
    return job


async def test_worker_death_at_full_load_no_longer_silent(db_factory, notifier):
    """**P0 的牙**:worker 满载死亡 → 旧逻辑整体零告警,新逻辑必响。

    形态:worker 连子进程一起死,留下一地 running 行(心跳永不再动),queued 全被
    account_busy「解释」。旧实现只有队列僵死一项,而它信任 blocked_by —— 尸体永远
    给得出解释,于是整改 D 要抓的那场事故**一声不吭**。本用例把这个沉默钉成断言:
    queue_stall 确实静默(判据本身的盲区,如实承认)，但 zombie 那项必须响。
    """
    objs = [_account()]
    for i in range(3):   # 三条僵尸在跑行(心跳 30 分钟没动,门槛 900s)
        objs.append(_running(job_id=f"z{i}", heartbeat_minutes_ago=30))
    objs.append(_queued(job_id="waiting", minutes_ago=40, operator_id=0))
    await _add(db_factory, *objs)
    s = _sentinel(db_factory, notifier, stall_after=600)

    res = await s.check_once()
    await s.check_once()   # 再跑一轮:证明连"两轮确认"也救不了队列那一项

    assert res["queue_stall"]["stalled"] == 0, "queued 被僵尸行解释掉——这正是盲区"
    assert res["zombie_running"]["zombies"] == 3
    assert res["zombie_running"]["alerted"] is True
    zombie_alerts = [a for a in notifier.alerts if a["event_type"] == "xhs.zombie_running"]
    assert len(zombie_alerts) == 1
    assert "worker" in zombie_alerts[0]["fields"]["first"]
    # 文案必须点破"队列那项此刻的沉默不算好消息"，否则读的人会被它误导
    assert "解释" in zombie_alerts[0]["subject"]


async def test_fresh_heartbeat_is_not_zombie(db_factory, notifier):
    """心跳还在跳的 running 行不是僵尸(正常长任务不许被判死)。"""
    await _add(db_factory, _account(), _running(heartbeat_minutes_ago=2))
    s = _sentinel(db_factory, notifier)

    assert (await s.check_zombie_running())["zombies"] == 0
    assert not notifier.alerts


async def test_null_heartbeat_just_claimed_is_not_zombie(db_factory, notifier):
    """心跳列为空但**刚认领**(updated_at 很新)不算僵尸。

    recover_stale 把"心跳为 NULL"直接当僵死,那边是**处置**(幂等类重置很便宜);
    这边是**告警**,误报烧的是人的注意力。成本不对称，故取 updated_at 兜底不抢跑。
    """
    await _add(db_factory, _account(), _running(heartbeat_minutes_ago=None, updated_minutes_ago=1))
    s = _sentinel(db_factory, notifier)

    assert (await s.check_zombie_running())["zombies"] == 0


async def test_null_heartbeat_and_stale_updated_is_zombie(db_factory, notifier):
    """心跳为空 **且** updated_at 也老掉了 → 仍是僵尸(别让空心跳成为免死金牌)。"""
    await _add(db_factory, _account(), _running(heartbeat_minutes_ago=None, updated_minutes_ago=40))
    s = _sentinel(db_factory, notifier)

    assert (await s.check_zombie_running())["zombies"] == 1


async def test_long_video_publishing_is_not_zombie(db_factory, notifier):
    """**发给 lead 的反证据**:publishing 超 PUBLISH_JOB_TIMEOUT(600s)不能判僵尸。

    子进程硬超时会按视频体积抬到 ACCOUNT_PROC_TIMEOUT + media_timeout_s(封顶
    1800+3600=5400s),用户传 GB 级视频时一条传 30 分钟很正常;拿 600s 当判据 =
    每条大视频发布都报一次「worker 死了」。故门槛取子进程合法寿命上界 + 余量。
    """
    await _add(
        db_factory, _account(),
        PublishJob(id=1, account_id=1, title="t", content="c", images_json="[]",
                   topics_json="[]", status="publishing",
                   started_at=datetime.utcnow() - timedelta(minutes=25)),   # 1500s > 600s
    )
    s = _sentinel(db_factory, notifier)

    assert (await s.check_zombie_running())["zombies"] == 0, "大视频发布被误判为僵尸"
    assert not notifier.alerts


async def test_publishing_past_child_lifetime_bound_is_zombie(db_factory, notifier):
    """超过子进程合法寿命上界仍在 publishing → supervisor 没在杀也没在复位 = 僵尸。"""
    await _add(
        db_factory, _account(),
        PublishJob(id=1, account_id=1, title="t", content="c", images_json="[]",
                   topics_json="[]", status="publishing",
                   started_at=datetime.utcnow() - timedelta(hours=3)),
    )
    s = _sentinel(db_factory, notifier)

    assert (await s.check_zombie_running())["zombies"] == 1


async def test_zombie_alerts_once_then_recovers(db_factory, notifier):
    """僵尸事故:持续期间冻结同 key,清空后推 :recovered。"""
    await _add(db_factory, _account(), _running(job_id="z1", heartbeat_minutes_ago=30))
    s = _sentinel(db_factory, notifier)
    await s.check_zombie_running()
    key = notifier.alerts[0]["dedupe_key"]
    assert (await s.check_zombie_running())["alerted"] is False   # 冻结

    async with db_factory() as session:      # worker 活过来,回收掉了
        job = await session.get(BrowserJob, "z1")
        job.status = "queued"
        await session.commit()
    res = await s.check_zombie_running()

    assert res["alerted"] is True
    assert notifier.alerts[-1]["dedupe_key"] == f"{key}:recovered"
    assert s._zombie_since is None


async def test_zombie_db_failure_does_not_alert(db_factory, notifier):
    """僵尸检查读库失败 → 不判定、不告警(与其余两项同一条纪律)。"""

    class _Boom:
        def __call__(self):
            raise RuntimeError("database is locked")

    s = QueueSentinel(_Boom(), notifier=notifier)
    assert (await s.check_zombie_running())["checked"] is False
    assert not notifier.alerts


# ---------------- ③ 连续两轮才出声 ----------------


async def test_single_round_gap_does_not_alert(db_factory, notifier):
    """**③ 的牙**:只命中一轮不出声(spawn→claim 的秒级空窗撑不过第二轮)。"""
    await _add(db_factory, _account(), _queued(job_id="j1", minutes_ago=30))
    s = _sentinel(db_factory, notifier, stall_after=600)

    res = await s.check_queue_stall()

    assert res["stalled"] == 1 and res["confirmed"] == 0 and res["alerted"] is False
    assert not notifier.alerts

    # 空窗关上(任务被认领)→ 第二轮什么都不该发生
    async with db_factory() as session:
        job = await session.get(BrowserJob, "j1")
        job.status = "running"
        job.heartbeat_at = datetime.utcnow()
        await session.commit()
    assert (await s.check_queue_stall())["alerted"] is False
    assert not notifier.alerts


async def test_two_rounds_must_be_the_same_job(db_factory, notifier):
    """两轮命中的必须是**同一条** job:上轮 A 卡、这轮 B 卡是两个瞬时窗,不是一场事故。"""
    await _add(db_factory, _account(), _queued(job_id="A", minutes_ago=30))
    s = _sentinel(db_factory, notifier, stall_after=600)
    await s.check_queue_stall()                       # 看到 A

    async with db_factory() as session:               # A 被领走,B 冒出来
        a = await session.get(BrowserJob, "A")
        a.status = "running"
        a.heartbeat_at = datetime.utcnow()
        session.add(_queued(job_id="B", account_id=2, minutes_ago=30))
        session.add(_account(2, "NBDpsy-咪问"))
        await session.commit()
    res = await s.check_queue_stall()

    assert res["stalled"] == 1 and res["confirmed"] == 0 and res["alerted"] is False
    assert not notifier.alerts


async def test_new_job_stuck_during_incident_does_not_false_recover(db_factory, notifier):
    """在办事故期间「老的被领走、新的又卡住」,不许被读成"恢复了"。

    恢复的判据必须是「一条没有解释的都不剩」(stalled 为空),**不能**是「本轮没有连续
    两轮确认的」(confirmed 为空)——后者在这个交接形态下会给还没结束的事故销号,
    而销号意味着这场事故此后再也不会报。

    构造:第三轮 A 被领走、B 同轮新卡住 → confirmed 空但 stalled 非空,正好落在
    两个判据分岔的那一格上(第一版用例让 A 一直卡着,confirmed 非空,压根没走到这里,
    变异测试当场抓出这颗牙是空转的)。
    """
    await _add(db_factory, _account(), _account(2, "NBDpsy-咪问"),
               _queued(job_id="A", minutes_ago=30, operator_id=0))
    s = _sentinel(db_factory, notifier, stall_after=600)
    await s.check_queue_stall()
    await s.check_queue_stall()                       # 事故成立,报了一次
    assert len(notifier.alerts) == 1
    incident_ts = s._stall_since

    async with db_factory() as session:               # A 被领走,同轮 B 新卡住
        a = await session.get(BrowserJob, "A")
        a.status = "running"
        a.heartbeat_at = datetime.utcnow()
        session.add(_queued(job_id="B", account_id=2, minutes_ago=30, operator_id=0))
        await session.commit()
    res = await s.check_queue_stall()

    assert res["stalled"] == 1 and res["confirmed"] == 0
    assert res["alerted"] is False, "队列里还有没解释的等待,不该宣布恢复"
    assert s._stall_since == incident_ts, "在办事故被误销号"
    assert not any("recovered" in a["dedupe_key"] for a in notifier.alerts)

    # B 也被领走 → 一条不剩,这时才是真恢复
    async with db_factory() as session:
        b = await session.get(BrowserJob, "B")
        b.status = "running"
        b.heartbeat_at = datetime.utcnow()
        await session.commit()
    res = await s.check_queue_stall()

    assert res["alerted"] is True
    assert notifier.alerts[-1]["dedupe_key"].endswith(":recovered")


# ---------------- ② note_id 缺失语义 + key 不漂 ----------------


async def test_missing_note_id_says_uncheckable_not_bare(db_factory, notifier):
    """**② 的牙之一**:note_id 缺失 → 文案是「无法核对」,**绝不**是「没封面/去补封面」。

    补救单按 note_id 连回来,连不上就等于查不到凭据 —— 封面很可能早补好了。写成
    「没封面」会指人去做一件可能已经做过的事,还把真正该修的台账联动盖过去。
    """
    await _add(db_factory, _account(), _video_job(job_id=57, note_id="", cover_receipt=None))
    s = _sentinel(db_factory, notifier, bare_cover_after=1800)

    await s.check_bare_cover()

    a = notifier.alerts[0]
    assert a["fields"]["first"] == "笔记封面无法核对"
    assert a["fields"]["keyword4"] == "台账缺note_id"
    assert "补封面" not in a["fields"]["remark"]
    assert "补封面" not in a["next_"]
    assert "DEBT #56" in a["next_"]
    assert "不等于没封面" in a["subject"]


async def test_note_id_backfill_does_not_double_alert(db_factory, notifier):
    """**② 的牙之二**:note_id 空→回填→补救 的时间线,只该一次告警 + 一次恢复。

    旧实现 key 用 note_id(空时退回 job id):回填那一刻 key 从 job57 漂成 note-xyz,
    同一篇按新 key 再报一次,而 recovered 又对不上已经报过的旧 key —— 双响 + 失联。
    """
    await _add(db_factory, _account(), _video_job(job_id=57, note_id="", cover_receipt=None))
    s = _sentinel(db_factory, notifier, bare_cover_after=1800)
    await s.check_bare_cover()
    assert len(notifier.alerts) == 1
    first_key = notifier.alerts[0]["dedupe_key"]

    async with db_factory() as session:        # 台账联动补上了 note_id
        job = await session.get(PublishJob, 57)
        job.note_id = "note-xyz"
        await session.commit()
    res = await s.check_bare_cover()

    assert res["new_alerts"] == 0, "回填 note_id 后又报了一次(key 漂了)"
    assert len(notifier.alerts) == 1

    await _add(db_factory, _cover_fix(note_id="note-xyz", applied=True))
    res = await s.check_bare_cover()

    assert res["recovered"] == 1
    assert notifier.alerts[-1]["dedupe_key"] == f"{first_key}:recovered"
    assert len(notifier.alerts) == 2


# ---------------- ④⑥ 隔离与字段 ----------------


async def test_merged_path_writes_events_off_the_event_loop(db_factory, notifier):
    """**④ 的牙**:合并路径逐篇写 events 必须在**线程里**跑,不占 api 的事件循环。

    洪峰时刻正是条数最多的时候,把同步文件 IO 串在事件循环上等于挑最坏的时刻卡住它 ——
    这与本模块自己的隔离契约相悖。断言记录到的线程不是主线程。
    """
    import threading

    main_thread = threading.get_ident()
    threads: list[int] = []

    class _ThreadRecordingNotifier(FakeNotifier):
        def append_event(self, subject, **kwargs):
            threads.append(threading.get_ident())
            return super().append_event(subject, **kwargs)

    objs = [_account()]
    for i in range(1, 6):
        objs.append(_video_job(job_id=i, note_id=f"note-{i}", cover_receipt={"status": "error"}))
    await _add(db_factory, *objs)
    rec = _ThreadRecordingNotifier()
    s = _sentinel(db_factory, rec, bare_cover_after=1800, max_alerts_per_cycle=3)

    await s.check_bare_cover()

    assert len(threads) == 5
    assert all(t != main_thread for t in threads), "append_event 跑在事件循环上"


async def test_single_bare_alert_account_name_not_truncated(db_factory, notifier):
    """**⑥ 的牙**:单篇告警的账号名也过 _fit_line,长名不许截成半个。"""
    long_name = "NBDpsy-非常长的账号名称占满整格还要多"
    await _add(db_factory, _account(1, long_name),
               _video_job(cover_receipt={"status": "error"}))
    s = _sentinel(db_factory, notifier, bare_cover_after=1800)

    await s.check_bare_cover()

    kw2 = notifier.alerts[0]["fields"]["keyword2"]
    assert "…" not in kw2 and not kw2.startswith("NBDpsy-非常长的账号名称占满整格还")
    assert kw2 == "1 个号"      # 名字本身也超格 → 只能降级成计数,但绝不给半个名字


# ---------------- 修一:告警槽契约(结构牙,拦未来新增路径)----------------


async def _drive_every_alert_path(db_factory) -> list[dict]:
    """把**所有**告警路径各跑一遍,收集真实发出去的 fields。

    结构牙的价值全在"遍历"这两个字:逐条硬编码会漏掉将来新加的路径,而漏掉的那条
    恰恰是没人验过的那条。这里按事件族断言覆盖数,新增族不接进来就会被下面那条
    覆盖断言逼着接。
    """
    from app.services import queue_sentinel as qs

    notifier = FakeNotifier()
    s = _sentinel(db_factory, notifier, stall_after=600, bare_cover_after=1800,
                  max_alerts_per_cycle=3, auto_private=False)

    # ① 队列僵死 + ② 恢复
    # 账号名刻意取"长到单独一段不超格、但拼上前半截就超"的长度(17 字):
    # 各段各自"没超"、合起来超,正是 0.24.18 结构牙抓到的那个坑,短名字构造不出来。
    await _add(db_factory, _account(1, "NBDpsy-亲密关系与自我探索"),
               _queued(job_id="j1", minutes_ago=30, operator_id=0))
    await s.check_queue_stall()
    await s.check_queue_stall()
    async with db_factory() as session:
        job = await session.get(BrowserJob, "j1")
        job.status = "running"
        job.heartbeat_at = datetime.utcnow()
        await session.commit()
    await s.check_queue_stall()

    # ③ 僵尸行 + ④ 恢复
    await _add(db_factory, _running(job_id="z1", heartbeat_minutes_ago=30))
    await s.check_zombie_running()
    async with db_factory() as session:
        job = await session.get(BrowserJob, "z1")
        job.status = "queued"
        await session.commit()
    await s.check_zombie_running()

    # ⑤ 素脸单篇 + ⑥ 恢复
    await _add(db_factory, _video_job(job_id=1, note_id="note-1",
                                      cover_receipt={"status": "error"}))
    await s.check_bare_cover()
    await _add(db_factory, _cover_fix(job_id="fix1", note_id="note-1", applied=True))
    await s.check_bare_cover()

    # ⑦ 素脸合并 + ⑧ 合并恢复(一轮五篇超上限 3)
    objs = []
    for i in range(2, 8):
        objs.append(_video_job(job_id=i, note_id=f"note-{i}", cover_receipt={"status": "error"}))
    await _add(db_factory, *objs)
    await s.check_bare_cover()
    fixes = [_cover_fix(job_id=f"fix{i}", note_id=f"note-{i}", applied=True) for i in range(2, 8)]
    await _add(db_factory, *fixes)
    await s.check_bare_cover()

    # ⑨ 转私密失败
    await _add(db_factory,
               _video_job(job_id=99, note_id="note-99", cover_receipt={"status": "error"}),
               _visibility_job(job_id="vis99", note_id="note-99", status="error"))
    await s.check_bare_cover()

    families = {a["event_type"] for a in notifier.alerts}
    assert families == {qs.EVENT_QUEUE_STALL, qs.EVENT_ZOMBIE_RUNNING,
                        qs.EVENT_BARE_COVER, qs.EVENT_AUTO_PRIVATE_FAILED}, (
        f"有告警族没被这条结构牙覆盖到:{families}"
    )
    return [a["fields"] for a in notifier.alerts]


async def test_every_alert_path_fills_all_six_slots(db_factory):
    """**结构牙①**:每条告警路径都必须给满六个槽。

    端点严格反序列化,缺一个直接 400 `missing field keywordN`,而 clamp_fields 只截长
    不补缺 —— 少给一个槽这种错在本地一点征兆都没有,只会在真发那一刻炸。
    """
    from app.services.ops_notify import FIELD_KEYS

    for fields in await _drive_every_alert_path(db_factory):
        # 判「键在不在」而不是「值空不空」:keyword3 现在就该是空串(端点自填时间),
        # 空值是否允许按槽而异,可见格那两个由结构牙③单独管。
        assert set(fields) == set(FIELD_KEYS), f"槽名不对: {sorted(fields)}"
        for key in FIELD_KEYS:
            assert isinstance(fields[key], str), f"槽 {key} 不是字符串: {fields}"


async def test_every_alert_path_leaves_keyword3_empty(db_factory):
    """**结构牙②**:keyword3 恒空(端点映 time6,见空自填北京时间)。"""
    for fields in await _drive_every_alert_path(db_factory):
        assert fields["keyword3"] == "", f"keyword3 该留给端点填: {fields}"


async def test_every_alert_path_says_it_all_in_two_visible_slots(db_factory):
    """**结构牙③**:keyword1/keyword2 非空且 ≤20 字。

    这两格是模板腿上**唯一渲染**的可见面(first/keyword4/remark 只进兜底客服消息,
    而那条腿受 48h 互动窗限制常态失效 = 等于不存在)。可见格空着 = 把人叫来了却什么
    都没说;超 20 字会被微信静默截断。新增告警路径若把关键信息堆进 remark,红的是这条。
    """
    from app.services.ops_notify import FIELD_MAX, VISIBLE_KEYS

    for fields in await _drive_every_alert_path(db_factory):
        for key in VISIBLE_KEYS:
            assert fields[key].strip(), f"可见格 {key} 空着: {fields}"
            assert len(fields[key]) <= FIELD_MAX, f"可见格 {key} 超 20 字: {fields}"


# ---------------- 修二:整改 F 自动转私密 ----------------


def _visibility_job(job_id="vis1", note_id="note-abc", status="queued", target=1,
                    minutes_ago=1):
    """一条转私密任务台账行(幂等真源就是这张表)。"""
    now = datetime.utcnow()
    return BrowserJob(
        id=job_id, kind="note_visibility", account_id=1, operator_id=0,
        payload=json.dumps({"note_id": note_id, "target_privacy": target, "title": "t"}),
        status=status, created_at=now - timedelta(minutes=minutes_ago),
        updated_at=now - timedelta(minutes=minutes_ago),
    )


async def test_confirmed_bare_cover_queues_auto_private(db_factory, notifier):
    """**F 的牙**:确认真素脸 → 转私密任务入队 + 告警文案说「已排队转仅自己可见」。"""
    starter = _StarterSpy()
    await _add(db_factory, _account(), _video_job(cover_receipt={"status": "error"}))
    s = _sentinel(db_factory, notifier, bare_cover_after=1800,
                  auto_private=True, visibility_starter=starter)

    res = await s.check_bare_cover()

    assert res["auto_privated"] == 1
    assert len(starter.calls) == 1
    call = starter.calls[0]
    assert call["note_id"] == "note-abc" and call["target_privacy"] == 1
    assert call["account_id"] == 1 and call["operator_id"] == 0
    # 文案:说排队不说已转(这一刻任务还在队列里,说"已转"是把行动当效果宣布);
    # 且这件事必须出现在**可见格**里,不能只写在 remark(老板看不到那一格)
    a = notifier.alerts[0]
    assert a["fields"]["keyword1"] == "素脸已排队转私密"
    assert "人工转回公开" in a["fields"]["remark"]
    assert "已自动排队转为仅自己可见" in a["subject"]


async def test_auto_private_skipped_when_disabled(db_factory, notifier):
    """开关关掉就只告警不动线上可见性(它会改内容可见性,要能不发版停手)。"""
    starter = _StarterSpy()
    await _add(db_factory, _account(), _video_job(cover_receipt={"status": "error"}))
    s = _sentinel(db_factory, notifier, bare_cover_after=1800,
                  auto_private=False, visibility_starter=starter)

    res = await s.check_bare_cover()

    assert res["auto_privated"] == 0 and starter.calls == []
    assert len(notifier.alerts) == 1                      # 告警照旧
    assert notifier.alerts[0]["fields"]["remark"] == "去后台给这篇补封面"


async def test_uncheckable_note_is_never_auto_privated(db_factory, notifier):
    """note_id 缺失(无法核对)**绝不转私密**:转私密要 note_id,且查不到≠没封面。"""
    starter = _StarterSpy()
    await _add(db_factory, _account(), _video_job(job_id=57, note_id="", cover_receipt=None))
    s = _sentinel(db_factory, notifier, bare_cover_after=1800,
                  auto_private=True, visibility_starter=starter)

    res = await s.check_bare_cover()

    assert res["auto_privated"] == 0 and starter.calls == []
    assert notifier.alerts[0]["fields"]["first"] == "笔记封面无法核对"


async def test_auto_private_is_idempotent_across_restarts(db_factory, notifier):
    """**幂等靠台账不靠内存**:已有转私密行的笔记不再入队——新建的哨兵(=重启)也不会。"""
    starter = _StarterSpy()
    await _add(db_factory, _account(), _video_job(cover_receipt={"status": "error"}),
               _visibility_job(note_id="note-abc", status="queued"))
    s = _sentinel(db_factory, notifier, bare_cover_after=1800,
                  auto_private=True, visibility_starter=starter)

    assert (await s.check_bare_cover())["auto_privated"] == 0

    fresh = _sentinel(db_factory, FakeNotifier(), bare_cover_after=1800,
                      auto_private=True, visibility_starter=starter)   # 模拟 api 重启
    assert (await fresh.check_bare_cover())["auto_privated"] == 0
    assert starter.calls == []


async def test_already_private_note_is_not_requeued(db_factory, notifier):
    """台账已标 permission_code=1 的笔记不重排:省一次 camoufox(风控红线 4 次/小时)。"""
    from app.models.published_note import PublishedNote

    starter = _StarterSpy()
    await _add(db_factory, _account(), _video_job(cover_receipt={"status": "error"}),
               PublishedNote(account_id=1, note_id="note-abc", title="t",
                             published_at=datetime.utcnow(), permission_code=1))
    s = _sentinel(db_factory, notifier, bare_cover_after=1800,
                  auto_private=True, visibility_starter=starter)

    assert (await s.check_bare_cover())["auto_privated"] == 0
    assert starter.calls == []


async def test_auto_private_respects_per_cycle_cap(db_factory, notifier):
    """单轮转私密条数封顶:系统性误判时不许一口气把全矩阵转灭。"""
    starter = _StarterSpy()
    objs = [_account()]
    for i in range(1, 7):
        objs.append(_video_job(job_id=i, note_id=f"note-{i}", cover_receipt={"status": "error"}))
    await _add(db_factory, *objs)
    s = _sentinel(db_factory, notifier, bare_cover_after=1800, max_alerts_per_cycle=2,
                  auto_private=True, visibility_starter=starter)

    res = await s.check_bare_cover()

    assert res["auto_privated"] == 2 and len(starter.calls) == 2


async def test_auto_private_failure_fires_its_own_alert(db_factory, notifier):
    """**fail-loud 闭环**:转私密任务落 error → 再出一声;同一次失败只喊一遍。"""
    await _add(db_factory, _account(), _video_job(cover_receipt={"status": "error"}),
               _visibility_job(job_id="vis-x", note_id="note-abc", status="error"))
    s = _sentinel(db_factory, notifier, bare_cover_after=1800,
                  auto_private=True, visibility_starter=_StarterSpy())

    res = await s.check_bare_cover()

    assert res["auto_private_failed_alerts"] == 1
    fail = [a for a in notifier.alerts if a["event_type"] == "xhs.auto_private_failed"]
    assert len(fail) == 1
    assert fail[0]["dedupe_key"] == "xhs.auto_private_failed:vis-x"
    assert "仍公开" in fail[0]["fields"]["keyword4"]
    assert "人工" in fail[0]["next_"]

    assert (await s.check_bare_cover())["auto_private_failed_alerts"] == 0   # 不重复喊


async def test_errored_visibility_job_is_not_auto_retried(db_factory, notifier):
    """转私密失败后**不自动重排**:非幂等任务,重排可能把人工刚改回公开的笔记再藏一次。"""
    starter = _StarterSpy()
    await _add(db_factory, _account(), _video_job(cover_receipt={"status": "error"}),
               _visibility_job(job_id="vis-x", note_id="note-abc", status="error"))
    s = _sentinel(db_factory, notifier, bare_cover_after=1800,
                  auto_private=True, visibility_starter=starter)

    await s.check_bare_cover()

    assert starter.calls == []


async def test_enqueue_exception_does_not_break_the_round(db_factory, notifier):
    """入队抛异常只记 warning,不打断巡检;下一轮台账里仍没这篇的行,自然重来。"""
    await _add(db_factory, _account(), _video_job(cover_receipt={"status": "error"}))
    s = _sentinel(db_factory, notifier, bare_cover_after=1800,
                  auto_private=True, visibility_starter=_StarterSpy(boom=True))

    res = await s.check_bare_cover()          # 不应抛

    assert res["auto_privated"] == 0 and res["bare"] == 1
    assert len(notifier.alerts) == 1          # 素脸告警照常


async def test_recovered_copy_says_note_is_still_private(db_factory, notifier):
    """**语义边界的牙**:转过私密的笔记恢复时,必须说清「还是仅自己可见,要人工转回」。

    转私密是止血不是修好。只说"封面已补上"会让人以为一切复原,而笔记还躺在只有自己
    看得见的地方——这正是"故障让指标变漂亮"的同族陷阱。
    """
    await _add(db_factory, _account(), _video_job(cover_receipt={"status": "error"}),
               _visibility_job(job_id="vis-ok", note_id="note-abc", status="done"))
    s = _sentinel(db_factory, notifier, bare_cover_after=1800, auto_private=False)
    await s.check_bare_cover()                       # 报一次素脸

    await _add(db_factory, _cover_fix(note_id="note-abc", applied=True))
    res = await s.check_bare_cover()                 # 封面补上 → 恢复

    assert res["recovered"] == 1
    rec = notifier.alerts[-1]["fields"]
    assert rec["keyword2"] == "仍私密 待人工转公开"    # 可见格自己说清"还没完"
    assert "人工转回公开" in rec["remark"]
    assert rec["keyword4"] == "待人工转公开"


async def test_recovered_copy_normal_when_never_privated(db_factory, notifier):
    """没转过私密的笔记恢复时仍是普通文案(别把提醒糊到所有恢复上)。"""
    await _add(db_factory, _account(), _video_job(cover_receipt={"status": "error"}))
    s = _sentinel(db_factory, notifier, bare_cover_after=1800, auto_private=False)
    await s.check_bare_cover()

    await _add(db_factory, _cover_fix(note_id="note-abc", applied=True))
    await s.check_bare_cover()

    rec = notifier.alerts[-1]["fields"]
    assert rec["keyword2"] == "已确认挂上 自动核销" and rec["keyword4"] == "自动核销"


# ---------------- 加固:测试环境自立(2026-08-23 生产树门禁事故)----------------


async def test_never_touches_production_even_with_prod_config_present(db_factory, notifier,
                                                                     monkeypatch, tmp_path):
    """**事故的牙**:即便配置看起来"就是生产"(三键非空 + DATABASE_URL 指真文件),
    素脸链路仍然只走假件——零真 HTTP、零真 start_change、零真库写入。

    2026-08-23:全量门禁被跑在生产树(带 .env + 生产库 + 真 cookie),素脸用例调到真
    ``start_change`` → 写进生产 browser_jobs → inline 链**真开 Camoufox 用真号 cookie
    登录、滚创作中心**,冻结窗口内烧掉约 4 次真会话(风控红线是 4 次/小时)。

    根子不是"那几个用例忘了注假件",是**忘了会静默生效**:少注一个假件测试照样绿,
    代价由生产账号承担。所以判据不能是"我记得注了",得是"真件被调到就红"。
    """
    from app.core.config import settings
    from app.services import note_visibility

    # 把环境伪装成生产:三键非空、库指向一个真实存在的文件路径
    fake_db = tmp_path / "looks_like_prod.db"
    fake_db.write_bytes(b"")
    monkeypatch.setattr(settings, "NBDPSY_WECHAT_NOTIFY_URL", "https://database.invalid/send")
    monkeypatch.setattr(settings, "NBDPSY_WECHAT_NOTIFY_SOURCE", "xhs-server")
    monkeypatch.setattr(settings, "NBDPSY_WECHAT_NOTIFY_SECRET", "looks-real")
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite+aiosqlite:///{fake_db}")

    starter = _StarterSpy()
    await _add(db_factory, _account(), _video_job(cover_receipt={"status": "error"}))
    s = _sentinel(db_factory, notifier, bare_cover_after=1800, visibility_starter=starter)

    res = await s.check_bare_cover()          # 真件是会炸的闸,能跑完就说明没碰它

    assert res["auto_privated"] == 1 and len(starter.calls) == 1
    assert isinstance(note_visibility.start_change, _LiveFireGuard)   # 闸仍在位
    assert fake_db.read_bytes() == b""        # 那个"像生产"的库一个字节都没被写


async def test_forgetting_the_spy_is_red_not_silent(db_factory, notifier):
    """**闸本身的牙**:不注假件就当场红,不许静默走真件。

    钉的是"忘了"这个动作的后果形状:必须是**红**,不能是"绿着但在放火",也不能是
    "绿着但什么都没测"。第一版这条用例断言的是 ``auto_privated == 0`` —— 它确实过,
    但过的原因是闸的异常被 ``_auto_private`` 的 ``except Exception`` 吞了,
    等于把"忘了"又变回静默。改成 BaseException 才真的穿得过去。
    """
    s = QueueSentinel(db_factory, notifier=notifier, bare_cover_after=1800)   # 刻意不注
    await _add(db_factory, _account(), _video_job(cover_receipt={"status": "error"}))

    with pytest.raises(_LiveFire, match="start_change"):
        await s.check_bare_cover()


async def test_real_enqueue_lands_in_the_test_db_not_the_ambient_one(db_factory, notifier,
                                                                    monkeypatch):
    """**唯一放行真 start_change 的用例**——用来证明"写落在测试库里"这层防线真的在。

    2026-08-23 事故的技术根子是:``start_change`` 走 ``enqueue_sync(current_db_path())``,
    而 ``current_db_path()`` 读的是 ``db_module.engine`` —— 测试的隔离库是 db_factory
    另建的,**两者不是同一个**。于是在生产树里,这一行写进的是生产 browser_jobs。

    这里放行真件(但掐掉 ``spawn_inline``,那是真开浏览器那一步),断言:
    ①任务真的落库了(payload 形状对);②落的是**测试库**。第①条顺带兑现了裁决要的
    「模拟封面校验失败→断言转私密任务已入队」那条集成用例。
    """
    import json as _json

    from app.services import browser_jobs_repo

    # ⛔ 掐掉进程内执行:那一步会真起 camoufox。只验"入队",不验"执行"。
    monkeypatch.setattr(browser_jobs_repo, "spawn_inline", lambda *a, **k: None)
    await _add(db_factory, _account(), _video_job(cover_receipt={"status": "error"}))
    s = _sentinel(db_factory, notifier, bare_cover_after=1800,
                  visibility_starter=_REAL_START_CHANGE)

    res = await s.check_bare_cover()

    assert res["auto_privated"] == 1
    async with db_factory() as session:
        rows = (await session.execute(
            select(BrowserJob).where(BrowserJob.kind == "note_visibility")
        )).scalars().all()
    assert len(rows) == 1, "转私密任务没落进**测试库**(多半写到 ambient 库去了)"
    payload = _json.loads(rows[0].payload)
    assert payload["note_id"] == "note-abc"
    assert payload["target_privacy"] == 1
    assert payload["operator_id"] == 0
    assert rows[0].status == "queued"
