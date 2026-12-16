"""只用离线的临时浏览器和本地测试页面。"""
from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright

from app.browser import keyboard_paste
from app.browser.keyboard_paste import paste_text


def _open_browser(pw):
    return pw.chromium.launch(**({} if Path(pw.chromium.executable_path).is_file() else {"channel": "chrome"}))


@pytest.fixture
def browser():
    with sync_playwright() as pw, _open_browser(pw) as browser:
        yield browser


def test_resident_copy_page(browser, monkeypatch):
    from types import SimpleNamespace
    from app.browser.account_window import Window

    window = Window(-1, None)
    with browser.new_context(offline=True) as context:
        window.owner = SimpleNamespace(context=context)
        window.home = context.new_page()
        window.role = "publish"
        page = context.new_page()
        page.set_content("<textarea></textarea>")
        target = page.locator("textarea")
        monkeypatch.setattr(keyboard_paste, "current_window", lambda: window)
        target.click()
        for text in ("第一段", "第二段"):
            paste_text(page, text)
            source, _ = window.tabs["_clipboard"]
            assert source.url == "about:blank" and not source.locator("textarea").count()
            assert source.evaluate("typeof window.copied") == "undefined"
            assert len(context.pages) == 3
            if text == "第一段":
                first = source
            assert source is first
        assert target.input_value() == "第一段第二段"
    window.worker.shutdown()


@pytest.mark.parametrize("editor", ["<textarea></textarea>", '<div contenteditable="true"></div>'])
def test_keyboard_paste_round_trip(browser, editor):
    with browser.new_context(offline=True) as context:
        page = context.new_page()
        page.set_content(editor)
        page.evaluate("""() => {
            window.seen = [];
            document.addEventListener("paste", e => seen.push([e.isTrusted, e.clipboardData.getData("text/plain")]));
        }""")
        target = page.locator("textarea, div[contenteditable]")
        target.focus()
        text = "中文👩‍🏫 <&> </textarea>\n换行🙂"
        paste_text(page, text)
        assert page.evaluate("seen") == [[True, text]]
        assert target.evaluate("el => el.value ?? el.innerText") == text
        assert context.pages == [page]
        page.keyboard.press("ControlOrMeta+v")
        assert page.evaluate("seen.at(-1)") == [True, " "]


def test_keyboard_paste_lost_focus(browser, monkeypatch):
    with browser.new_context(offline=True) as context:
        page = context.new_page()
        page.set_content("<input><textarea></textarea>")
        page.locator("input").focus()
        bring = page.bring_to_front
        monkeypatch.setattr(page, "bring_to_front", lambda: (bring(), page.locator("textarea").focus()))
        with pytest.raises(RuntimeError):
            paste_text(page, "不能串写")
        assert page.locator("input").input_value() == page.locator("textarea").input_value() == ""
        assert context.pages == [page]


def test_keyboard_paste_blocked(browser):
    with browser.new_context(offline=True) as context:
        page = context.new_page()
        page.set_content('<input onpaste="event.preventDefault();document.querySelector(\'textarea\').focus()"><textarea></textarea>')
        page.locator("input").focus()
        with pytest.raises(RuntimeError):
            paste_text(page, "不要重试")
        assert page.locator("input").input_value() == page.locator("textarea").input_value() == ""
        assert context.pages == [page]


def test_keyboard_paste_readonly(browser):
    with browser.new_context(offline=True) as context:
        page = context.new_page()
        page.set_content("<textarea readonly>原文</textarea>")
        page.locator("textarea").focus()
        with pytest.raises(RuntimeError):
            paste_text(page, "拒绝")
        assert page.locator("textarea").input_value() == "原文"
        assert context.pages == [page]


def test_keyboard_paste_accounts(browser):
    with browser.new_context(offline=True) as first, browser.new_context(offline=True) as second:
        a, b = first.new_page(), second.new_page()
        for page, text in [(a, "甲的标题"), (b, "乙的标题")]:
            page.set_content("<input>")
            page.bring_to_front()
            page.locator("input").focus()
            paste_text(page, text)
        assert a.locator("input").input_value() == "甲的标题"
        assert b.locator("input").input_value() == "乙的标题"


def test_keyboard_paste_child(browser):
    with browser.new_context(offline=True) as context:
        page = context.new_page()
        page.set_content('<div contenteditable="true"><p>正文</p></div>')
        page.locator("div").click()
        page.keyboard.press("ControlOrMeta+End")
        page.keyboard.press("Enter")
        paste_text(page, "#日常")
        assert page.locator("div").inner_text().split() == ["正文", "#日常"]


@pytest.mark.parametrize("interrupt", [
    """onkeydown="if (event.key === 'v') document.querySelector('textarea').focus()" """,
    """onpaste="document.querySelector('textarea').focus()" """,
    """onbeforeinput="document.querySelector('textarea').focus()" """,
    """onbeforeinput="event.preventDefault()" """,
])
def test_keyboard_paste_race(browser, interrupt):
    with browser.new_context(offline=True) as context:
        page = context.new_page()
        page.set_content(f'<input {interrupt}><textarea></textarea>')
        page.locator("input").focus()
        with pytest.raises(RuntimeError):
            paste_text(page, "焦点改变时不应写入")
        assert page.locator("input").input_value() == page.locator("textarea").input_value() == ""
        page.keyboard.press("ControlOrMeta+v")
        if "focus()" in interrupt:
            assert page.locator("textarea").input_value() == " "


def test_keyboard_copy_fails_closed(browser, monkeypatch):
    source_html = keyboard_paste._source_html
    monkeypatch.setattr(keyboard_paste, "_source_html", lambda text: source_html(text) + """
        <script>
        document.addEventListener("copy", e => {
            if (e.target.id === "source") e.preventDefault();
        });
        </script>""")
    with browser.new_context(offline=True) as context:
        page = context.new_page()
        page.set_content('<input onpaste="window.received = true">')
        page.locator("input").focus()
        with pytest.raises(RuntimeError, match="复制"):
            paste_text(page, "复制失败")
        assert page.locator("input").input_value() == ""
        assert not page.evaluate("window.received")
        assert context.pages == [page]


def test_keyboard_lock_busy(tmp_path, monkeypatch):
    from unittest.mock import Mock

    assert keyboard_paste._LOCK.is_relative_to(Path.home() / ".cache" / "nbdpsy")
    lock_path = tmp_path / "private" / "clipboard.lock"
    monkeypatch.setattr(keyboard_paste, "_LOCK", lock_path)
    monkeypatch.setattr(keyboard_paste, "_LOCK_TIMEOUT", 0.03)
    page = Mock()
    with keyboard_paste._open_clipboard_lock() as busy:
        if keyboard_paste.os.name == "posix":
            assert lock_path.parent.stat().st_mode & 0o777 == 0o700
        assert keyboard_paste._try_lock(busy)
        with pytest.raises(RuntimeError, match="剪贴板锁超时"):
            paste_text(page, "锁忙时不可粘贴")
    page.context.new_page.assert_not_called()
    page.keyboard.press.assert_not_called()


@pytest.mark.skipif(keyboard_paste.os.name != "posix", reason="仅 POSIX 有效用户标识")
def test_keyboard_lock_wrong_owner(tmp_path, monkeypatch):
    from types import SimpleNamespace

    lock_path = tmp_path / "private" / "clipboard.lock"
    lock_path.parent.mkdir(mode=0o700)
    monkeypatch.setattr(keyboard_paste, "_LOCK", lock_path)
    monkeypatch.setattr(keyboard_paste, "os", SimpleNamespace(name="posix", geteuid=lambda: -1))
    with pytest.raises(PermissionError):
        keyboard_paste._open_clipboard_lock()
    assert not lock_path.exists()
