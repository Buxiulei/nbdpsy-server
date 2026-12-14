"""用 Chromium 复现详情页的图标和逐项回执。所有请求均由隔离上下文拦截。"""

from functools import partial

import pytest
from playwright.sync_api import sync_playwright

from app.browser import matrix_interact as mi

NOTE = "0123456789abcdef01234567"
ORIGIN = "https://www.xiaohongshu.com"
API = "https://edith.xiaohongshu.com/api/sns/web/v1/note/"
HTML = """
<style>
  button {display:inline-flex; align-items:center; gap:38px; padding:5px}
  svg {width:26px; height:26px}
  .covered::after {content:""; position:fixed; inset:0; z-index:1}
  .offscreen .like-wrapper {position:fixed; top:-100px}
  .no-pointer svg {pointer-events:none}
  .like-lottie {display:none}
  :is(.lottie,.animated) .like-lottie {display:block; position:absolute; width:26px; height:26px; z-index:1}
</style>
<body class="MODE" data-clicks="[]">
  <div id="noteContainer" class="note-container">
    <div class="author">
      <div class="author-wrapper"><a href="/user/profile/author">作者</a></div>
    </div>
    <div class="interaction-container">
      <div class="author-container">
        <div class="author-wrapper"><a href="/user/profile/author">作者</a></div>
      </div>
      <!-- comments -->
    </div>
    <div id="detail-title">测试笔记</div>
    <div class="engage-bar">
      <button class="like-wrapper like-active" data-action="like">
        <span class="like-lottie"></span>
        <svg class="reds-icon like-icon"><use href="#LIKE_ICON" xlink:href="#LIKE_ICON"/></svg>1
      </button>
      <button class="collect-wrapper" data-action="collect">
        <svg><use href="/sprite.svg#COLLECT_ICON"/></svg>2
      </button>
    </div>
  </div>
  <div class="like-wrapper" data-action="feed"><svg><use href="#like"/></svg></div>
  <script>
    // 模拟前端乐观更新。服务端拒绝或回执串到别篇时，图标也会先亮。
    // Camoufox 将页面变量和测试脚本隔离，通过 DOM 记录收到的鼠标事件。
    function record(click) {
      const {dataset} = document.body;
      dataset.clicks = JSON.stringify([...JSON.parse(dataset.clicks), click]);
    }
    document.addEventListener("click", event => {
      const button = event.target.closest("[data-action]");
      if (!button) return record(["outside"]);
      const action = button.dataset.action;
      const r = button.querySelector(":scope > svg").getBoundingClientRect();
      const onIcon = event.clientX >= r.left && event.clientX <= r.right
                  && event.clientY >= r.top && event.clientY <= r.bottom;
      const mode = document.body.className;
      const like = action === "like";
      if (like && ["lottie","animated"].includes(mode) && !event.target.closest(".like-lottie"))
        return record(["miss"]);
      record([action, event.isTrusted, onIcon]);
      const use = button.querySelector(":scope > svg use");
      if (mode !== "stale" || like) use.setAttribute("href", like ? "#liked" : "/sprite.svg#collected");
      if (like) use.setAttributeNS("http://www.w3.org/1999/xlink", "xlink:href", "#liked");
      if (mode === "silent" && like) return;
      const id = mode === "other" && like ? "unrelated" : "NOTE";
      const path = mode === "similar" && like ? "dislike" : action;
      fetch("API" + path, {method:"POST", body:JSON.stringify({[like ? "note_oid" : "note_id"]:id})});
    });
  </script>
</body>
"""


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as pw:
        instance = pw.chromium.launch(args=["--host-resolver-rules=MAP * ~NOTFOUND"])
        yield instance
        instance.close()


@pytest.fixture
def run(browser, monkeypatch):
    context = browser.new_context(service_workers="block")
    page = context.new_page()
    monkeypatch.setattr(mi, "_open_note_by_title", lambda *args, **kwargs: page.url)
    monkeypatch.setattr(mi, "_browse_note", lambda human: None)
    monkeypatch.setattr(mi.SyncHumanActions, "wait", lambda *args, **kwargs: None)
    monkeypatch.setattr(mi.SyncHumanActions, "hover", lambda self, point, **kw: page.mouse.move(*point))
    monkeypatch.setattr(mi, "_icon_action", partial(mi._icon_action, verify_timeout_s=0.8))

    def start(mode="", like="like_b", collect="collect"):
        url = ORIGIN + "/explore/" + ("unrelated" if mode == "wrong-note" else NOTE)
        html = (HTML.replace("MODE", mode).replace("LIKE_ICON", like)
                .replace("COLLECT_ICON", collect).replace("NOTE", NOTE).replace("API", API))
        if mode == "animated":
            html = html.replace("</span>", '<svg><rect width="26" height="26"/></svg></span>')
        elif mode == "conflict":
            html = html.replace('xlink:href="#like"', 'xlink:href="#liked"')
        elif mode in ("wrong-author", "commenter-only"):
            html = html.replace("/profile/author", "/profile/someone-else")
        elif mode == "feed-only":
            html = (html[:html.index('<div class="engage-bar">')] + "</div>"
                    + html[html.index('<div class="like-wrapper"'):])
        if mode in ("commenter-only", "other-commenter"):
            commenter = "author" if mode == "commenter-only" else "other"
            html = html.replace("<!-- comments -->", f"""
              <div class="comment-item"><div class="author-wrapper">
                <div class="author"><a href="/user/profile/{commenter}">评论者</a></div>
              </div></div>
            """)

        def intercept(route):
            req = route.request
            if req.url == url:
                return route.fulfill(content_type="text/html; charset=utf-8", body=html)
            if req.url.startswith(API) and req.method == "POST":
                ok = not (mode == "reject" and req.url == API + "collect")
                return route.fulfill(headers={"access-control-allow-origin": ORIGIN},
                                     json={"success": ok, "code": 0 if ok else 300012})
            route.abort()

        context.route("**/*", intercept)
        page.goto(url)

        def attempt():
            result = mi.interact_with_note(page, 1, "author", "测试笔记", note_id=NOTE)
            statuses = tuple(result["actions"][k]["status"] for k in ("like", "collect"))
            assert bool(result.get("error")) == ("error" in statuses)
            return statuses, page.evaluate("JSON.parse(document.body.dataset.clicks)")

        return attempt

    yield start
    context.close()


@pytest.mark.parametrize("mode", ["other-commenter", "commenter-only"])
def test_commenter_neither_blocks_nor_proves_note_ownership(run, mode):
    if mode == "commenter-only":
        assert run(mode)() == (("error", "error"), [])
    else:
        assert run(mode)() == (("done", "done"), [["like", True, True], ["collect", True, True]])


@pytest.mark.parametrize("mode,icon", [
    ("", "like_b"), ("no-pointer", "like"), ("lottie", "like_b"), ("animated", "like_b"),
])
def test_real_mouse_hits_icons_once_and_replay_skips(run, mode, icon):
    attempt = run(mode, like=icon)
    clicks = [["like", True, True], ["collect", True, True]]
    assert attempt() == (("done", "done"), clicks)
    assert attempt() == (("skipped", "skipped"), clicks)


@pytest.mark.parametrize("like,collect,expected,clicked", [
    ("liked", "collect", ("skipped", "done"), "collect"),
    ("like_b", "collected", ("done", "skipped"), "like"),
    ("unknown", "collect", ("error", "done"), "collect"),
])
def test_only_missing_known_action_is_clicked(run, like, collect, expected, clicked):
    assert run(like=like, collect=collect)() == (expected, [[clicked, True, True]])


@pytest.mark.parametrize("mode", ["covered", "wrong-note", "wrong-author", "offscreen", "feed-only", "conflict"])
def test_no_click_through_or_outside_detail(run, mode):
    assert run(mode, like="like", collect="collected")() == (
        ("error", "skipped") if mode in ("offscreen", "conflict") else ("error", "error"), []
    )


@pytest.mark.parametrize("mode", ["silent", "other", "similar", "reject", "stale"])
def test_receipt_and_icon_must_agree_for_each_action(run, mode):
    expected = ("done", "error") if mode in ("reject", "stale") else ("error", "done")
    assert run(mode)() == (expected, [["like", True, True], ["collect", True, True]])
