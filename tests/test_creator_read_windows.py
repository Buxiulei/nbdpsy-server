"""断网测试，同一标签连续导出、翻页及提前停止评论采集。"""
from pathlib import Path
from unittest.mock import Mock

import pytest
from playwright.sync_api import ElementHandle, sync_playwright

from app.browser import creator_export, creator_note_list, note_comments_read
from app.browser.sync_human_actions import SyncHumanActions
from app.services import note_extract_comments


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as pw, pw.chromium.launch() as instance:
        yield instance


@pytest.fixture
def page(browser, monkeypatch):
    monkeypatch.setattr(SyncHumanActions, "wait", lambda *a, **kw: None)
    with browser.new_context(offline=True, service_workers="block") as ctx:
        ctx.route("**/*", lambda route: route.abort())
        yield ctx.new_page()


def test_repeat_export_reuses_analysis_and_cleans_download(page, monkeypatch, tmp_path):
    home = "https://creator.xiaohongshu.com/creator/home"
    visits, files = [], []

    def respond(route):
        visits.append(route.request.url)
        route.fulfill(content_type="text/html", body="""
        <meta charset="utf-8">
        <button class="d-sub-menu" onclick="menu.hidden = false">数据看板</button>
        <button class="d-menu-item" id="menu" hidden
          onclick="board.hidden = false; history.pushState({}, '', '/data')">内容分析</button>
        <section id="board" hidden>
          <table><tbody><tr><td>样例</td></tr></tbody></table>
          <a href="data:text/plain,first" download="sample.xlsx"
             onclick="if(!event.isTrusted)return false; this.href = 'data:text/plain,' + (++n)">导出数据</a>
        </section>
        <script>let n = 0</script>""")

    page.route(home, respond)
    page.on("download", lambda item: files.append(item.path()))
    monkeypatch.setattr(creator_export, "parse_export_xlsx", lambda path, _: Path(path).read_text())
    assert creator_export.export_notes(page, 1, str(tmp_path), "a") == "1"
    assert creator_export.export_notes(page, 1, str(tmp_path), "b") == "2"
    assert visits == [home]
    assert len(files) == 2 and all(not file.exists() for file in files)


def test_ledger_reused_tab_refreshes_and_releases_each_observer(page, monkeypatch):
    batches = iter(["first", "second"])
    page.route(creator_note_list._NOTE_MANAGER_URL, lambda route: route.fulfill(
        content_type="text/html", body="""
        <div style="height: 1500px"></div>
        <div class="note-card" style="height: 60px">笔记</div>
        <script>fetch('/api/galaxy/v2/creator/note/user/posted?tab=0&page=0')</script>"""))
    page.route("**/posted?*", lambda route: route.fulfill(json={"data": {"notes": [{"id": next(batches)}]}}))
    monkeypatch.setattr(creator_note_list, "_NEXT_BATCH_TIMEOUT_S", 0.05)
    monkeypatch.setattr(creator_note_list, "_EMPTY_SCROLL_RETRIES", 1)
    disposed = []
    dispose = ElementHandle.dispose
    monkeypatch.setattr(ElementHandle, "dispose", lambda el: disposed.append(dispose(el)))
    for expected in ("first", "second"):
        assert creator_note_list.fetch_posted_notes(page, 1) == [{"id": expected}]
        assert page.evaluate("scrollY") > 0
        assert not page._impl_obj.listeners("response")
    assert len(disposed) >= 2


def test_creator_challenge_never_retries(page, monkeypatch, tmp_path):
    page.route("https://creator.xiaohongshu.com/**", lambda route: route.fulfill(
        content_type="text/html", body="<script>history.replaceState({}, '', '/website-login/captcha')</script>"))
    visits = []
    page.on("request", lambda req: visits.append(req.url) if req.is_navigation_request() else None)
    monkeypatch.setattr(creator_note_list, "_FIRST_BATCH_FAST_S", 0)
    monkeypatch.setattr(creator_note_list, "_FIRST_BATCH_TIMEOUT_S", 0)
    with pytest.raises(creator_note_list.CreatorNoteListError, match="need_manual_login"):
        creator_note_list.fetch_posted_notes(page, 1)
    with pytest.raises(creator_export.CreatorExportError, match="need_manual_login"):
        creator_export.export_notes(page, 1, str(tmp_path), "challenge")
    client = Mock(page=page)
    client.start.return_value = {"success": True}
    monkeypatch.setattr(note_extract_comments, "SyncClient", lambda *a, **kw: client)
    note = "a" * 24
    result = note_extract_comments._fetch_sync(
        1, [], {"note_id": note, "note_url": "https://www.xiaohongshu.com/explore/" + note}
    )
    assert "wall" in result
    assert visits == [creator_note_list._NOTE_MANAGER_URL]


def test_comment_handles_released_with_early_limit(page, monkeypatch):
    page.set_content("""
        <div class="parent-comment"><div class="comment-item" id="comment-1">
        <span class="note-text">示例</span></div>
        <div class="comment-item-sub" id="comment-sub">回复</div></div>
        <div class="parent-comment">下一条</div>""")
    handles = []
    dispose = ElementHandle.dispose
    monkeypatch.setattr(ElementHandle, "dispose", lambda el: handles.append(dispose(el)))
    result = note_comments_read.read_note_comments(page, SyncHumanActions(page), max_count=1)
    assert result["comments"][0]["text"] == "示例"
    assert len(handles) >= 5  # 两条父记录、首个主楼、正文、子回复


def test_comment_page_reuse_refreshes_only_the_same_note(page, monkeypatch):
    note = "a" * 24
    url = "https://www.xiaohongshu.com/explore/" + note
    texts = iter(["第一次", "第二次"])
    page.route(url, lambda route: route.fulfill(content_type="text/html", body=f"""
        <meta charset="utf-8">
        <div style="height: 1600px"></div>
        <div class="parent-comment"><div class="comment-item" id="comment-1">
        <span class="note-text">{next(texts)}</span></div></div>"""))
    client = Mock(page=page)
    client.start.return_value = {"success": True}
    monkeypatch.setattr(note_extract_comments, "SyncClient", lambda *a, **kw: client)
    for expected in ("第一次", "第二次"):
        result = note_extract_comments._fetch_sync(1, [], {"note_id": note, "note_url": url, "max_count": 1})
        assert result["comments"][0]["text"] == expected
        assert page.evaluate("scrollY") > 0
    wrong = note_extract_comments._fetch_sync(1, [], {"note_id": "b" * 24, "note_url": url})
    assert "error" in wrong
