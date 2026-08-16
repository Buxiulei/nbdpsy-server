"""视频笔记发布的串接:sync_client 分支路由 + 两条执行路径(scheduler / account_worker)。

本仓有**两条**发布执行路径(生产是账号子进程 account_worker,all 模式是 publish/scheduler),
两边都得按 video_path 路由,漏一边就是"接口收了 video、发出去的却是图文任务"。
"""

import json
from pathlib import Path

import pytest


# ---------------- 关键链路假件:spy 形态(不许 TypeError 被吞着过测试) ----------------
#
# 为什么假件必须收 **kw、且必须记账:
# sync_client 调 apply_original_declaration 时**无条件**带 handle_consent_modal kwarg,
# 而那个调用点包在 try/except Exception 里(辅助步绝不阻断发布)。假件若把签名锁成
# (page, human),多出来的 kwarg 会 TypeError → 被 except 吞成 status=error → **测试照绿,
# 但原创声明那一步在该用例里从来没被真正执行过**。这与图文生产那个"关掉弹窗当成功"是
# 同型的静默失效,只是长在测试层。故:签名放宽 + 显式记账 + 断言调用真的发生并带了预期
# kwarg —— 三样缺一不可,只放宽签名而不断言,下次照样悄悄退化。


def _declaration_spy(result=None):
    """返回 (假件, 记录字典)。记录 called/kwargs,供断言"调用真发生且带对参数"。"""
    seen = {"called": False, "kwargs": None}

    def _fake(page, human, **kw):
        seen["called"] = True
        seen["kwargs"] = kw
        return dict(result or {"status": "done"})

    return _fake, seen


# ---------------- sync_client.publish_note 分支路由 ----------------


class _FakeAtomicBase:
    """记录被调到的步骤名(验分支走向);默认每步都成功。"""

    def __init__(self, page, job_tag=None):
        self.page = page
        self.job_tag = job_tag
        self.calls = []

    def step1_open_publish_page(self):
        self.calls.append("step1")
        return {"success": True, "url": "https://creator.xiaohongshu.com/publish"}

    def step2_upload_images(self, image_paths):
        self.calls.append("step2")
        return {"success": True, "uploaded_count": len(image_paths)}

    def step3_wait_for_upload_processing(self, max_wait=30):
        self.calls.append("step3")
        return {"success": True, "edit_page_loaded": True}

    def step2v_upload_video(self, video_path):
        self.calls.append(f"step2v:{video_path}")
        return {"success": True, "video_path": video_path}

    def step3v_wait_for_video_processing(self, max_wait=None, video_path=None):
        self.calls.append("step3v")
        return {"success": True, "state": "ready", "edit_page_loaded": True}

    def ensure_editor_interactable(self, tries=5):
        self.calls.append("interactable")
        return True

    def wait_for_submit_enabled(self, timeout=120):
        self.calls.append("submit_gate")
        return {"ready": True, "observed": {"submit_disabled": "false"}}

    def step5_fill_content(self, title, content):
        self.calls.append("step5")
        return {"success": True}

    def step6_set_publish_options(self, tags=None):
        self.calls.append("step6")
        return {"success": True, "topics_applied": list(tags or []), "topics_failed": []}

    def step7_click_publish_and_wait(self, max_wait=30):
        self.calls.append("step7")
        return {"success": True, "note_url": "https://xhs/n/1", "note_id": "1"}


@pytest.fixture()
def patched_sync_client(monkeypatch):
    """把 atomic 类与原创声明换成替身,返回 (模块, 记录用的 holder)。"""
    from app.browser import sync_client as sc

    holder = {}

    class _Fake(_FakeAtomicBase):
        def __init__(self, page, job_tag=None):
            super().__init__(page, job_tag)
            holder["atomic"] = self

    monkeypatch.setattr(sc, "XHSPublishAtomicTasks", _Fake)
    monkeypatch.setattr(
        sc, "apply_original_declaration",
        lambda page, human, **kw: {"status": "done", "observed": "checked_on",
                                   "consent_modal": kw.get("handle_consent_modal")},
    )
    monkeypatch.setattr(sc, "SyncHumanActions", lambda page, **k: object())
    return sc, holder


def test_publish_note_video_branch_skips_image_steps(patched_sync_client):
    """给了 video_path:走 step2v/step3v,**一次都不碰** step2/step3(图文那套)。"""
    sc, holder = patched_sync_client
    client = sc.SyncClient(account_id=1, cookies=[])
    r = client.publish_note("标题", "正文", [], ["#心理"], video_path="/data/a.mp4")
    assert r["success"] is True
    calls = holder["atomic"].calls
    assert "step2v:/data/a.mp4" in calls and "step3v" in calls
    assert "step2" not in calls and "step3" not in calls
    # 视频分支独有的两道防御:编辑区可交互校验 + 发布按钮就绪门
    assert calls.index("interactable") < calls.index("step5")
    assert calls.index("submit_gate") < calls.index("step7")


def test_publish_note_image_branch_untouched(patched_sync_client):
    """没给 video_path:老路径逐字节不变,不碰任何 v 分支、也不加就绪门。"""
    sc, holder = patched_sync_client
    client = sc.SyncClient(account_id=1, cookies=[])
    r = client.publish_note("标题", "正文", ["/tmp/a.png"], ["#心理"])
    assert r["success"] is True
    calls = holder["atomic"].calls
    assert "step2" in calls and "step3" in calls
    assert not any(c.startswith("step2v") for c in calls)
    assert "step3v" not in calls
    assert "interactable" not in calls and "submit_gate" not in calls


def test_publish_note_video_upload_failure_stops_before_fill(patched_sync_client):
    """视频没传上去就不该继续填内容(否则会往空编辑器打字后点发布)。"""
    sc, holder = patched_sync_client

    class _Fail(_FakeAtomicBase):
        def __init__(self, page, job_tag=None):
            super().__init__(page, job_tag)
            holder["atomic"] = self

        def step3v_wait_for_video_processing(self, max_wait=None, video_path=None):
            self.calls.append("step3v")
            return {"success": False, "error": "视频上传/转码超时(600s),最后判定 uploading",
                    "state": "uploading"}

    import app.browser.sync_client as sc_mod
    sc_mod.XHSPublishAtomicTasks = _Fail
    client = sc.SyncClient(account_id=1, cookies=[])
    r = client.publish_note("标题", "正文", [], video_path="/data/a.mp4")
    assert r["success"] is False and "转码" in r["error"]
    assert "step5" not in holder["atomic"].calls
    assert "step7" not in holder["atomic"].calls


def test_publish_note_submit_gate_blocks_publish(patched_sync_client):
    """发布按钮一直禁用 → 不点发布(点禁用按钮永远发不出去,只会换来一句超时)。"""
    sc, holder = patched_sync_client

    class _Stuck(_FakeAtomicBase):
        def __init__(self, page, job_tag=None):
            super().__init__(page, job_tag)
            holder["atomic"] = self

        def wait_for_submit_enabled(self, timeout=120):
            self.calls.append("submit_gate")
            return {"ready": False, "observed": {"found": True, "submit_disabled": "true"}}

    import app.browser.sync_client as sc_mod
    sc_mod.XHSPublishAtomicTasks = _Stuck
    client = sc.SyncClient(account_id=1, cookies=[])
    r = client.publish_note("标题", "正文", [], video_path="/data/a.mp4")
    assert r["success"] is False
    assert "submit-disabled" in r["error"]
    assert "step7" not in holder["atomic"].calls


def test_publish_once_forwards_video_path(monkeypatch):
    """publish_once 把 video_path 透传给 publish_note(别在这一层丢参数)。"""
    from app.browser import sync_client as sc

    seen = {}
    monkeypatch.setattr(sc.SyncClient, "start", lambda self: {"success": True})
    monkeypatch.setattr(sc.SyncClient, "stop", lambda self: None)

    def _fake_publish_note(self, title, content, image_paths, topics=None,
                           components=None, job_tag=None, video_path=None,
                           cover_path=None, audio_path=None, podcast_collection=None,
                           mentions=None):
        seen["video_path"] = video_path
        seen["image_paths"] = image_paths
        return {"success": True, "note_url": "u", "note_id": "i"}

    monkeypatch.setattr(sc.SyncClient, "publish_note", _fake_publish_note)
    r = sc.publish_once(1, [], "T", "C", [], None, None, video_path="/data/a.mp4")
    assert r.success is True
    assert seen["video_path"] == "/data/a.mp4"
    assert seen["image_paths"] == []


# ---------------- 两条执行路径都按 video_path 路由 ----------------


def test_account_worker_video_job_skips_image_pipeline(monkeypatch, tmp_path):
    """account_worker:视频任务不跑图片物料化/去水印,直接把路径交给发布层。"""
    import app.account_worker as aw

    monkeypatch.setattr(aw, "_load_account_cookies", lambda db, aid: [])

    def _boom(*a, **k):
        raise AssertionError("视频任务不该走图片物料化")

    monkeypatch.setattr(aw, "materialize_images", _boom)

    seen = {}

    def _fake_publish_once(account_id, cookies, title, content, image_paths,
                           topics=None, components=None, job_tag=None, video_path=None,
                           cover_path=None, audio_path=None, podcast_collection=None,
                           mentions=None):
        seen.update(image_paths=image_paths, video_path=video_path)
        return aw.sync_client.PublishResult(success=True, note_url="u")

    monkeypatch.setattr(aw.sync_client, "publish_once", _fake_publish_once)

    job = {
        "id": 7, "title": "T", "content": "C",
        "images_json": "[]", "topics_json": '["#心理"]',
        "video_path": "/data/a.mp4",
    }
    result = aw._execute_publish("db.sqlite", 1, job)
    assert result.success is True
    assert seen["video_path"] == "/data/a.mp4"
    assert seen["image_paths"] == []


def test_account_worker_image_job_still_materializes(monkeypatch, tmp_path):
    """account_worker:图文任务照旧走物料化 + 去水印(video_path 缺列也不炸)。"""
    import app.account_worker as aw

    monkeypatch.setattr(aw, "_load_account_cookies", lambda db, aid: [])
    monkeypatch.setattr(aw, "materialize_images", lambda raw, wd: [Path("/tmp/a.png")])

    async def _fake_dewatermark(paths):
        return paths

    monkeypatch.setattr(aw, "dewatermark_all", _fake_dewatermark)

    seen = {}

    def _fake_publish_once(account_id, cookies, title, content, image_paths,
                           topics=None, components=None, job_tag=None, video_path=None,
                           cover_path=None, audio_path=None, podcast_collection=None,
                           mentions=None):
        seen.update(image_paths=image_paths, video_path=video_path)
        return aw.sync_client.PublishResult(success=True, note_url="u")

    monkeypatch.setattr(aw.sync_client, "publish_once", _fake_publish_once)

    # 故意不给 video_path 键:老库没跑迁移时 SELECT * 出来就是没有这一列
    job = {"id": 8, "title": "T", "content": "C",
           "images_json": '["https://cdn/1.png"]', "topics_json": "[]"}
    result = aw._execute_publish("db.sqlite", 1, job)
    assert result.success is True
    assert seen["video_path"] is None
    assert seen["image_paths"] == ["/tmp/a.png"]


async def test_scheduler_runner_routes_video(monkeypatch, tmp_path):
    """publish/scheduler 的 runner:视频任务同样跳过图片管线并透传 video_path。"""
    import app.core.db as db_module
    from app.models import PublishJob
    from app.publish.scheduler import PublishScheduler, make_publish_runner
    from app.publish.queue import AccountLocks
    from app.browser import sync_client as sc
    from tests.rest_helpers import rest_client, seed_account

    async with rest_client(tmp_path, monkeypatch):
        acc = await seed_account("号SV", "uSV", [{"name": "a", "value": "b",
                                                  "domain": ".xiaohongshu.com"}])
        async with db_module.async_session() as s:
            job = PublishJob(account_id=acc, title="T", content="C",
                             images_json="[]", topics_json="[]", status="pending",
                             video_path="/data/a.mp4")
            s.add(job)
            await s.commit()
            job_id = job.id

        def _boom(*a, **k):
            raise AssertionError("视频任务不该走图片物料化")

        monkeypatch.setattr("app.publish.scheduler.materialize_images", _boom)

        seen = {}

        def _fake_publish_once(account_id, cookies, title, content, image_paths,
                               topics=None, components=None, job_tag=None,
                               video_path=None, cover_path=None, audio_path=None,
                               podcast_collection=None, mentions=None):
            seen.update(image_paths=image_paths, video_path=video_path)
            return sc.PublishResult(success=True, note_url="u", note_id="i")

        monkeypatch.setattr(sc, "publish_once", _fake_publish_once)

        scheduler = PublishScheduler(db_module.async_session)
        runner = make_publish_runner(db_module.async_session, scheduler, AccountLocks())
        await runner(job_id)

        assert seen["video_path"] == "/data/a.mp4"
        assert seen["image_paths"] == []
        async with db_module.async_session() as s:
            done = await s.get(PublishJob, job_id)
            assert done.status == "published"
            assert json.loads(done.images_json) == []


# ---------------- 视频分支同样跑到三组件 / 话题 / 原创声明 ----------------


def test_video_branch_runs_topics_components_and_original(monkeypatch):
    """视频发布走到 step6 之后照样设三组件 + 原创声明,顺序与图文一致(都在 step7 之前)。

    这条锁的是"三组件那一段没有被我的媒体分支圈进去" —— 它必须留在分支外、两条路共用。
    """
    from app.browser import sync_client as sc

    holder = {}
    seen = {}

    class _Fake(_FakeAtomicBase):
        def __init__(self, page, job_tag=None):
            super().__init__(page, job_tag)
            holder["atomic"] = self

    monkeypatch.setattr(sc, "XHSPublishAtomicTasks", _Fake)
    monkeypatch.setattr(sc, "SyncHumanActions", lambda page, **k: object())
    monkeypatch.setattr(
        sc, "apply_original_declaration",
        lambda page, human, **kw: {"status": "done", "observed": "checked_on",
                                   "consent_modal": kw.get("handle_consent_modal")},
    )

    class _FakeResponses:
        def attach(self, page):
            seen["attached"] = True

        def detach(self):
            seen["detached"] = True

    monkeypatch.setattr(sc, "ComponentResponses", _FakeResponses)

    def _fake_apply_components(page, human, responses, **kw):
        seen["components"] = kw
        holder["atomic"].calls.append("components")
        return {k.replace("_id", ""): {"status": "done"} for k in kw if kw[k]}

    monkeypatch.setattr(sc, "apply_components", _fake_apply_components)

    client = sc.SyncClient(account_id=1, cookies=[])
    r = client.publish_note(
        "标题", "正文", [], ["#心理"],
        {"collection_id": "c1", "quoted_note_id": "n1", "activity_id": "a1"},
        video_path="/data/a.mp4",
    )

    assert r["success"] is True
    calls = holder["atomic"].calls
    # 话题 → 三组件 → 原创声明 → 发布门 → step7,顺序不许乱
    assert calls.index("step6") < calls.index("components") < calls.index("step7")
    assert calls.index("components") < calls.index("submit_gate")
    assert seen["attached"] is True and seen["detached"] is True
    assert seen["components"] == {
        "collection_id": "c1", "quoted_note_id": "n1", "activity_id": "a1"}
    assert r["components"]["original_declaration"]["status"] == "done"
    # 视频路径必须走协议弹窗链(勾同意 → 等解禁 → 点声明原创)
    assert r["components"]["original_declaration"]["consent_modal"] is True
    assert r["topics_applied"] == ["#心理"]


def test_video_branch_component_failure_does_not_block_publish(monkeypatch):
    """三组件里有失败项(如视频页可能没有活动区)→ 照发不误,失败只回显不阻断。"""
    from app.browser import sync_client as sc

    holder = {}

    class _Fake(_FakeAtomicBase):
        def __init__(self, page, job_tag=None):
            super().__init__(page, job_tag)
            holder["atomic"] = self

    monkeypatch.setattr(sc, "XHSPublishAtomicTasks", _Fake)
    monkeypatch.setattr(sc, "SyncHumanActions", lambda page, **k: object())
    declaration, declared = _declaration_spy()
    monkeypatch.setattr(sc, "apply_original_declaration", declaration)
    monkeypatch.setattr(sc, "ComponentResponses", lambda: type(
        "R", (), {"attach": lambda self, p: None, "detach": lambda self: None})())
    monkeypatch.setattr(sc, "apply_components", lambda *a, **k: {
        "activity": {"status": "error",
                     "reason": "activity_section_absent: 页面上一张活动卡都没有…"},
    })

    client = sc.SyncClient(account_id=1, cookies=[])
    r = client.publish_note(
        "标题", "正文", [], None, {"activity_id": "a1"}, video_path="/data/a.mp4")

    assert r["success"] is True, "组件失败绝不能阻断发布"
    assert "step7" in holder["atomic"].calls
    assert r["components"]["activity"]["status"] == "error"
    assert "activity_section_absent" in r["components"]["activity"]["reason"]
    # 原创声明那一步必须**真的被执行到**(此前这里的假件签名锁死,TypeError 被 try/except
    # 吞成 status=error,断言照过而这一步其实从没跑过)
    assert declared["called"] is True, "原创声明步没被执行到"
    assert declared["kwargs"] == {"handle_consent_modal": True}


def test_account_worker_video_job_passes_components(monkeypatch):
    """account_worker 视频分支把三组件一并交给发布层(不是只传路径)。"""
    import app.account_worker as aw

    monkeypatch.setattr(aw, "_load_account_cookies", lambda db, aid: [])
    seen = {}

    def _fake_publish_once(account_id, cookies, title, content, image_paths,
                           topics=None, components=None, job_tag=None, video_path=None,
                           cover_path=None, audio_path=None, podcast_collection=None,
                           mentions=None):
        seen.update(topics=topics, components=components, video_path=video_path)
        return aw.sync_client.PublishResult(success=True, note_url="u")

    monkeypatch.setattr(aw.sync_client, "publish_once", _fake_publish_once)

    job = {
        "id": 11, "title": "T", "content": "C",
        "images_json": "[]", "topics_json": '["#心理"]',
        "video_path": "/data/a.mp4",
        "collection_id": "c1", "quoted_note_id": "n1", "activity_id": "a1",
    }
    assert aw._execute_publish("db.sqlite", 1, job).success is True
    assert seen["topics"] == ["#心理"]
    assert seen["components"] == {
        "collection_id": "c1", "quoted_note_id": "n1", "activity_id": "a1"}


# ---------------- 封面:路由与失败路径(骨架期,成功路径的选择器尚无 fixtures) ----------------


def test_cover_step_runs_after_upload_and_before_components(monkeypatch):
    """给了 cover:封面步骤跑在 step3v(转码完成)之后、三组件之前。

    时序不是随意的:封面 UI 在上传未完成时压根不可交互(与原创声明开关同源),
    而三组件之后紧接着就是发布门,封面必须赶在那之前设完。
    """
    from app.browser import sync_client as sc

    holder = {}
    seen = {}

    class _Fake(_FakeAtomicBase):
        def __init__(self, page, job_tag=None):
            super().__init__(page, job_tag)
            holder["atomic"] = self

    monkeypatch.setattr(sc, "XHSPublishAtomicTasks", _Fake)
    monkeypatch.setattr(sc, "SyncHumanActions", lambda page, **k: object())
    monkeypatch.setattr(sc, "apply_original_declaration",
                        lambda page, human, **kw: {"status": "done"})
    monkeypatch.setattr(sc, "ComponentResponses", lambda: type(
        "R", (), {"attach": lambda self, p: None, "detach": lambda self: None})())
    monkeypatch.setattr(sc, "apply_components", lambda *a, **k: (
        holder["atomic"].calls.append("components"), {})[1])

    def _fake_set_cover(page, human, cover_path):
        seen["cover_path"] = cover_path
        holder["atomic"].calls.append("cover")
        return {"status": "done", "cover_path": cover_path}

    monkeypatch.setattr(sc, "apply_video_cover", _fake_set_cover)

    client = sc.SyncClient(account_id=1, cookies=[])
    r = client.publish_note(
        "标题", "正文", [], None, {"collection_id": "c1"},
        video_path="/data/a.mp4", cover_path="/data/cover.jpg",
    )

    assert r["success"] is True
    calls = holder["atomic"].calls
    assert calls.index("step3v") < calls.index("cover") < calls.index("components")
    assert seen["cover_path"] == "/data/cover.jpg"
    assert r["components"]["cover"]["status"] == "done"


def test_no_cover_means_cover_step_never_runs(monkeypatch):
    """不传 cover:封面步骤一次都不碰(平台自动封面,行为与本功能上线前一致)。"""
    from app.browser import sync_client as sc

    holder = {}

    class _Fake(_FakeAtomicBase):
        def __init__(self, page, job_tag=None):
            super().__init__(page, job_tag)
            holder["atomic"] = self

    monkeypatch.setattr(sc, "XHSPublishAtomicTasks", _Fake)
    monkeypatch.setattr(sc, "SyncHumanActions", lambda page, **k: object())
    monkeypatch.setattr(sc, "apply_original_declaration",
                        lambda page, human, **kw: {"status": "done"})

    def _boom(*a, **k):
        raise AssertionError("没传 cover 就不该碰封面步骤")

    monkeypatch.setattr(sc, "apply_video_cover", _boom)

    client = sc.SyncClient(account_id=1, cookies=[])
    r = client.publish_note("标题", "正文", [], None, None, video_path="/data/a.mp4")
    assert r["success"] is True
    assert "cover" not in r.get("components", {})


def test_cover_failure_does_not_block_publish(monkeypatch):
    """封面设置失败 → 照发不误,失败只回显(与三组件同语义,退回平台自动封面)。"""
    from app.browser import sync_client as sc

    holder = {}

    class _Fake(_FakeAtomicBase):
        def __init__(self, page, job_tag=None):
            super().__init__(page, job_tag)
            holder["atomic"] = self

    monkeypatch.setattr(sc, "XHSPublishAtomicTasks", _Fake)
    monkeypatch.setattr(sc, "SyncHumanActions", lambda page, **k: object())
    monkeypatch.setattr(sc, "apply_original_declaration",
                        lambda page, human, **kw: {"status": "done"})
    # 签名放宽同上:调用点包在 try/except 里,锁死签名的假件会把 TypeError 吞成
    # status=error,用例照绿而封面步其实没跑。今天签名是对的,放宽是为了它以后长参数时
    # 仍然会**红**而不是悄悄退化。
    monkeypatch.setattr(sc, "apply_video_cover", lambda p, h, c, **k: {
        "status": "error",
        "reason": "cover_entry_not_found: 页面上没有「设置封面」入口",
        "observed": {"cover_section_text": ""},
    })

    client = sc.SyncClient(account_id=1, cookies=[])
    r = client.publish_note("标题", "正文", [], None, None,
                            video_path="/data/a.mp4", cover_path="/data/cover.jpg")

    assert r["success"] is True, "封面失败绝不能阻断发布"
    assert "step7" in holder["atomic"].calls
    assert r["components"]["cover"]["status"] == "error"
    assert "cover_entry_not_found" in r["components"]["cover"]["reason"]


def test_cover_exception_is_contained(monkeypatch):
    """封面步骤抛异常同样不阻断发布(辅助步的异常绝不掀翻整篇笔记)。"""
    from app.browser import sync_client as sc

    holder = {}

    class _Fake(_FakeAtomicBase):
        def __init__(self, page, job_tag=None):
            super().__init__(page, job_tag)
            holder["atomic"] = self

    monkeypatch.setattr(sc, "XHSPublishAtomicTasks", _Fake)
    monkeypatch.setattr(sc, "SyncHumanActions", lambda page, **k: object())
    monkeypatch.setattr(sc, "apply_original_declaration",
                        lambda page, human, **kw: {"status": "done"})

    def _raise(*a, **k):
        raise RuntimeError("封面弹窗炸了")

    monkeypatch.setattr(sc, "apply_video_cover", _raise)

    client = sc.SyncClient(account_id=1, cookies=[])
    r = client.publish_note("标题", "正文", [], None, None,
                            video_path="/data/a.mp4", cover_path="/data/cover.jpg")

    assert r["success"] is True
    assert r["components"]["cover"]["status"] == "error"
    assert "封面弹窗炸了" in r["components"]["cover"]["reason"]


def test_cover_path_threaded_from_both_execution_paths(monkeypatch):
    """两条执行路径都把 cover_path 透传下去(漏一边就是"接口收了封面却没设")。"""
    import app.account_worker as aw

    monkeypatch.setattr(aw, "_load_account_cookies", lambda db, aid: [])
    seen = {}

    def _fake_publish_once(account_id, cookies, title, content, image_paths,
                           topics=None, components=None, job_tag=None,
                           video_path=None, cover_path=None, audio_path=None,
                           podcast_collection=None, mentions=None):
        seen["cover_path"] = cover_path
        return aw.sync_client.PublishResult(success=True, note_url="u")

    monkeypatch.setattr(aw.sync_client, "publish_once", _fake_publish_once)
    job = {"id": 21, "title": "T", "content": "C", "images_json": "[]",
           "topics_json": "[]", "video_path": "/data/a.mp4",
           "cover_path": "/data/cover.jpg"}
    assert aw._execute_publish("db.sqlite", 1, job).success is True
    assert seen["cover_path"] == "/data/cover.jpg"
