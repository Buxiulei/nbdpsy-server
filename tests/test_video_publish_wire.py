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


def test_publish_once_propagates_uncertain_submission(patched_sync_client, monkeypatch):
    """从实际的 publish_note 走到 publish_once，途中不能丢掉已提交信号。"""
    sc, _ = patched_sync_client
    monkeypatch.setattr(sc.SyncClient, "start", lambda self: {"success": True})
    monkeypatch.setattr(sc.SyncClient, "stop", lambda self: None)
    error = "已点击发布但未确认结果，请人工核对"
    monkeypatch.setattr(
        sc.XHSPublishAtomicTasks, "step7_click_publish_and_wait",
        lambda self, max_wait: {"success": False, "submission_uncertain": True, "error": error},
    )

    result = sc.publish_once(1, [], "标题", "正文", [], video_path="/data/a.mp4")

    assert not result.success and result.error == error
    assert result.submission_uncertain is True
    assert not result.account_restricted and not result.need_manual_login


@pytest.mark.parametrize("submitted", [False, True])
def test_publish_once_propagates_step7_login_required(patched_sync_client, monkeypatch, submitted):
    """提交前后发现登录失效时，登录与提交状态应分别传回。"""
    sc, _ = patched_sync_client
    monkeypatch.setattr(sc.SyncClient, "start", lambda self: {"success": True})
    monkeypatch.setattr(sc.SyncClient, "stop", lambda self: None)
    failure = {"success": False, "need_manual_login": True, "error": "需要重新登录"}
    if submitted:
        failure["submission_uncertain"] = True
    monkeypatch.setattr(
        sc.XHSPublishAtomicTasks, "step7_click_publish_and_wait", lambda self, max_wait: failure,
    )

    result = sc.publish_once(1, [], "标题", "正文", ["/tmp/a.png"])

    assert not result.success and result.need_manual_login
    assert result.submission_uncertain is submitted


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


# ---------------- 封面:原子化 + fail-loud(0.24.16)----------------
#
# 上线时的语义是"封面失败只告警、笔记照发退回平台首帧",配上一条从未成功过的内联链
# (30 天 43/43 全 error),产出的是 43 篇白封面。老板 08-21 裁定「宁可不发,不发素脸」,
# 故本节钉的是**相反**的性质:封面在场即原子 —— 设不上就一次发布都不点。
#
# 三条断言缺一不可:①弃发路径**真的**没到 step7(不是"少了一个回执字段"这种代理判据);
# ②回执带得出内层码与现场取证(发布失败时 publish_once 不带 applied,这条 error 串是
# 调用方唯一的现场);③**不传 cover 的发布一步都不多走**——整改不许溢出到它。


def _cover_spy(result=None, *, raises=None):
    """返回 (假件, 记录字典)。记 called/kwargs,供断言"调用真发生且带了 context"。

    签名放宽收 ``**kw`` 与 ``_declaration_spy`` 同源:调用点带 ``context="publish"``,
    锁死签名的假件会让 TypeError 被外层 except 吞成 status=error —— 那时用例照绿(它本来
    就断言弃发),而封面步其实压根没跑,断言的性质与实现完全脱钩。
    """
    seen = {"called": False, "kwargs": None, "cover_path": None}

    def _fake(page, human, cover_path, **kw):
        seen["called"] = True
        seen["cover_path"] = cover_path
        seen["kwargs"] = kw
        if raises is not None:
            raise raises
        return dict(result or {"status": "done", "cover_path": cover_path})

    return _fake, seen


def test_cover_step_runs_after_upload_and_before_components(monkeypatch):
    """给了 cover:封面步跑在 step3v(转码完成)之后、三组件之前,且**按发布语境**调用。

    时序不是随意的:封面 UI 在上传未完成时压根不可交互(与原创声明开关同源),
    而三组件之后紧接着就是发布门,封面必须赶在那之前设完。
    ``context="publish"`` 是必须带的 —— 少了它,幂等判据会按更新页语义把"读出已是自定义
    封面"判成 skipped 放行,那正是白封面的来路。
    """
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
    monkeypatch.setattr(sc, "ComponentResponses", lambda: type(
        "R", (), {"attach": lambda self, p: None, "detach": lambda self: None})())
    monkeypatch.setattr(sc, "apply_components", lambda *a, **k: (
        holder["atomic"].calls.append("components"), {})[1])

    fake, seen = _cover_spy()

    def _tracked(page, human, cover_path, **kw):
        holder["atomic"].calls.append("cover")
        return fake(page, human, cover_path, **kw)

    monkeypatch.setattr(sc, "apply_cover_change", _tracked)

    client = sc.SyncClient(account_id=1, cookies=[])
    r = client.publish_note(
        "标题", "正文", [], None, {"collection_id": "c1"},
        video_path="/data/a.mp4", cover_path="/data/cover.jpg",
    )

    assert r["success"] is True
    calls = holder["atomic"].calls
    assert calls.index("step3v") < calls.index("cover") < calls.index("components")
    assert seen["cover_path"] == "/data/cover.jpg"
    assert seen["kwargs"] == {"context": "publish"}, seen["kwargs"]
    assert r["components"]["cover"]["status"] == "done"


def test_no_cover_publish_is_unchanged_call_for_call(patched_sync_client, monkeypatch):
    """不传 cover:封面步一次都不碰,**调用序与回执键集逐项钉死**(整改不许溢出到它)。

    这条是本次整改的边界闸:白封面事故只发生在"传了 cover"的任务上,没传 cover 的发布
    从来都是对的,一个字节都不该动。
    """
    sc, holder = patched_sync_client

    def _boom(*a, **k):
        raise AssertionError("没传 cover 就不该碰封面步")

    monkeypatch.setattr(sc, "apply_cover_change", _boom)

    client = sc.SyncClient(account_id=1, cookies=[])
    r = client.publish_note("标题", "正文", [], ["#心理"], None, video_path="/data/a.mp4")

    assert r["success"] is True
    assert holder["atomic"].calls == [
        "step1", "step2v:/data/a.mp4", "step3v", "interactable",
        "step5", "step6", "submit_gate", "step7",
    ]
    assert set(r) == {
        "success", "note_url", "note_id", "components",
        "topics_applied", "topics_failed", "mentions_applied", "mentions_failed",
    }
    assert "cover" not in r["components"]


def test_cover_failure_aborts_the_whole_publish_without_clicking(patched_sync_client,
                                                                 monkeypatch):
    """封面步 error → **整单弃发**:step7 一次都没到,发布门也没走。

    断言直接钉"没点发布"这件事本身(``"step7" not in calls``),不拿"回执里没有 note_url"
    这种代理判据代替 —— 代理判据在实现换个写法时会静默失真。
    """
    sc, holder = patched_sync_client
    fake, seen = _cover_spy({
        "status": "error",
        "reason": "cover_entry_not_found: 悬停缩略图后仍没找到「修改封面」",
        "observed": {"cover_section_present": True, "imgs_in_cover": 3},
    })
    monkeypatch.setattr(sc, "apply_cover_change", fake)

    client = sc.SyncClient(account_id=1, cookies=[])
    r = client.publish_note("标题", "正文", [], None, None,
                            video_path="/data/a.mp4", cover_path="/data/cover.jpg")

    assert seen["called"] is True, "封面步压根没跑,这条用例证明不了任何东西"
    assert r["success"] is False
    assert r["error"].startswith("cover_failed_publish_aborted: ")
    calls = holder["atomic"].calls
    assert "step7" not in calls, f"弃发路径居然点了发布: {calls}"
    assert "submit_gate" not in calls, f"弃发路径还去走了发布门: {calls}"


def test_cover_abort_error_carries_inner_code_and_forensics(patched_sync_client,
                                                            monkeypatch):
    """弃发回执必须带**内层码 + 当场取证**:它是调用方唯一拿得到的现场。

    发布失败时 ``publish_once`` 不带 applied(``applied=None if not success``),封面步的
    observed 没有第二条出路。外层码只回答"笔记没发出去",**该怎么办由内层码决定**。
    封面区 HTML 带上但按 ``_COVER_ABORT_HTML_CHARS`` 硬截断(它要长期躺在 job.error 里)。
    """
    sc, _holder = patched_sync_client
    fake, _seen = _cover_spy({
        "status": "error",
        "reason": "cover_state_unreadable: 发布页的封面区在,但读不出当前是不是平台首帧",
        "observed": {
            "cover_section_present": True, "cover_section_text": "设置封面 PK封面",
            "imgs_in_cover": 3, "file_inputs_in_cover": 0,
            "file_inputs_in_page": 1, "image_inputs_in_page": 0,
            "cover_section_html": "<div class='publish-page-content-cover'>" + "x" * 9000,
        },
    })
    monkeypatch.setattr(sc, "apply_cover_change", fake)

    client = sc.SyncClient(account_id=1, cookies=[])
    r = client.publish_note("标题", "正文", [], None, None,
                            video_path="/data/a.mp4", cover_path="/data/cover.jpg")

    err = r["error"]
    assert "cover_state_unreadable" in err, "内层码丢了,调用方只知道失败不知道该干什么"
    assert "笔记没有发出去" in err
    assert "'imgs_in_cover': 3" in err and "'file_inputs_in_cover': 0" in err
    html = err.split("封面区 HTML(截断 ")[1]
    assert html.startswith(f"{sc._COVER_ABORT_HTML_CHARS} 字):"
                           "<div class='publish-page-content-cover'>")
    assert len(err) < 2000, f"取证串失控到 {len(err)} 字,会把 job.error 撑爆"


def test_cover_exception_aborts_publish_too(patched_sync_client, monkeypatch):
    """封面步抛异常同样整单弃发,并把 ``cover_exception`` 原样带进回执。

    异常与 error 在这里是**同一档**:两者都意味着封面没设上,而"没设上还照发"正是
    被推翻的那条老语义。
    """
    sc, holder = patched_sync_client
    fake, _seen = _cover_spy(raises=RuntimeError("封面弹窗炸了"))
    monkeypatch.setattr(sc, "apply_cover_change", fake)

    client = sc.SyncClient(account_id=1, cookies=[])
    r = client.publish_note("标题", "正文", [], None, None,
                            video_path="/data/a.mp4", cover_path="/data/cover.jpg")

    assert r["success"] is False
    assert r["error"].startswith("cover_failed_publish_aborted: ")
    assert "cover_exception: 封面弹窗炸了" in r["error"]
    assert "step7" not in holder["atomic"].calls


def test_cover_exception_text_is_truncated(patched_sync_client, monkeypatch):
    """异常原文按硬上限截断:playwright 的 TimeoutError 自带几 KB call log。

    这条 reason 会内插进 publish_job.error **长期躺在库里**。认出异常类型与首行现场
    400 字够了,全文在 worker 日志里 —— 取证不该变成永久债。
    """
    sc, _holder = patched_sync_client
    fake, _seen = _cover_spy(raises=RuntimeError("Timeout 30000ms exceeded.\n" + "call log " * 900))
    monkeypatch.setattr(sc, "apply_cover_change", fake)

    client = sc.SyncClient(account_id=1, cookies=[])
    r = client.publish_note("标题", "正文", [], None, None,
                            video_path="/data/a.mp4", cover_path="/data/cover.jpg")

    assert r["success"] is False
    assert "cover_exception: Timeout 30000ms exceeded." in r["error"], "截断把异常类型也切没了"
    # 头部保留、尾部切掉:整条 error 里 call log 的出现次数远小于原文的 900 次
    assert r["error"].count("call log") < 60, f"异常原文没截断,error 长 {len(r['error'])}"
    assert len(r["error"]) < 1500


def test_only_done_passes_the_cover_gate(patched_sync_client, monkeypatch):
    """**只有 done 才放行**:``skipped`` 这种"看着不像失败"的状态一样弃发。

    发布语境下 skipped 不该出现(新笔记不可能已有自定义封面,apply_cover_change 自己会
    判成 error)。它真出现就说明判据在这个页面上不成立 —— 那更不能发。闸写成"!= done"
    而不是"== error",差别正在这里:后者会把没见过的状态默认放行。
    """
    sc, holder = patched_sync_client
    fake, _seen = _cover_spy({"status": "skipped", "reason": "cover_already_custom: …"})
    monkeypatch.setattr(sc, "apply_cover_change", fake)

    client = sc.SyncClient(account_id=1, cookies=[])
    r = client.publish_note("标题", "正文", [], None, None,
                            video_path="/data/a.mp4", cover_path="/data/cover.jpg")

    assert r["success"] is False
    assert "cover_already_custom" in r["error"]
    assert "step7" not in holder["atomic"].calls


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
