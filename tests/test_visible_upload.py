"""在本地 HTML 上用真实 chooser 验证点击位置、目标身份和停止条件。"""
import shutil
from unittest.mock import Mock

import pytest
from playwright.sync_api import FileChooser, sync_playwright

from app.browser import visible_upload
from app.browser.sync_human_actions import SyncHumanActions


@pytest.fixture(scope="module")
def upload_page():
    channel = "chrome" if shutil.which("google-chrome") else None
    with sync_playwright() as pw, pw.chromium.launch(channel=channel) as browser:
        with browser.new_context(offline=True) as context:
            yield context.new_page()


@pytest.fixture
def local_files(tmp_path, upload_page):
    files = [tmp_path / name for name in ("one.jpg", "two.jpg")]
    for path in files:
        path.write_bytes(b"offline")
    human = SyncHumanActions(upload_page)
    human.click = Mock(wraps=human.click)
    return human, files


@pytest.mark.parametrize("html", [
    "<input id=pick type=file multiple>",
    "<label for=pick>上传图片</label><input hidden id=pick type=file multiple>",
    "<label>上传图片<input hidden id=pick type=file multiple></label>",
    """<div class=drag-over><input hidden id=pick type=file multiple accept=".jpg,.png">
        <button onclick="pick.showPicker()">上传图片</button><button>写文字生成图片</button></div>""",
    """<div class=upload-wrapper><input hidden id=pick type=file multiple>
        <button class=upload-button onclick="pick.showPicker()"><span>上传视频</span></button></div>""",
    """<div class=d-modal><input hidden id=pick type=file multiple>
        <button class=btn-upload onclick="pick.showPicker()">上传图片</button></div>""",
    """<div class=img-upload-area><input hidden id=pick type=file multiple accept=".jpg,.png">
        <input hidden type=file accept=".jpg,.png"><input hidden type=file accept=".pdf,.doc">
        <div class=entry onclick="pick.showPicker()"><svg class=add-img-icon width=24 height=24></svg></div></div>""",
    """<div class=audio-upload-modal><input hidden type=file accept=".mp3">
        <div style="position:relative;width:160px">上传音频封面
        <input id=pick class=upload-input type=file multiple accept=".jpg"
            style="position:absolute;inset:0;width:100%;height:100%;opacity:0"></div></div>""",
])
def test_visible_entry_opens_matching_chooser(upload_page, local_files, html):
    human, files = local_files
    upload_page.set_content(html)
    field = upload_page.locator("#pick")
    visible_upload.choose_files(upload_page, human, field, files)
    human.click.assert_called_once()
    assert human.click.call_args.kwargs["random_offset"] is False
    assert human.click.call_args.kwargs["reason"]
    assert field.evaluate("el => Array.from(el.files, f => f.name)") == ["one.jpg", "two.jpg"]


@pytest.mark.parametrize("html", [
    "<input id=pick type=file>",
    "<input id=pick type=file multiple disabled>",
    "<input id=pick type=file multiple aria-label='附件'>",
    "<input id=pick type=file multiple accept='.pdf,.docx'>",
    "<input id=pick type=file multiple style='opacity:0'>",
    """<div style="position:relative;width:160px;height:50px">
        <input id=pick class=upload-input type=file multiple
            style="position:absolute;inset:0;width:100%;height:100%;opacity:0"></div>""",
    """<div style="position:relative;width:160px"><span style="opacity:0">上传音频封面</span>
        <input id=pick class=upload-input type=file multiple
            style="position:absolute;inset:0;width:100%;height:100%;opacity:0"></div>""",
    "<input id=pick type=file multiple style='position:absolute;top:2000px'>",
    "<input id=pick type=file multiple><div style='position:fixed;inset:0'></div>",
    "<div><input hidden id=pick type=file multiple><button>发布</button></div>",
    "<div><input hidden id=pick type=file multiple><button class=upload-button>上传附件</button></div>",
    """<div><input hidden id=pick type=file multiple>
        <button>上传图片</button><button>上传图片</button></div>""",
    """<div><input hidden id=pick type=file multiple><input hidden type=file>
        <button>上传图片</button></div>""",
])
def test_ambiguous_or_unsafe_entry_not_clicked(upload_page, local_files, html):
    human, files = local_files
    upload_page.set_content(html)
    with pytest.raises(RuntimeError):
        visible_upload.choose_files(upload_page, human, upload_page.query_selector("#pick"), files)
    human.click.assert_not_called()
    assert upload_page.evaluate("window.scrollY") == 0


@pytest.mark.parametrize("handler", [
    "other.showPicker()",
    "pick.showPicker(); pick.disabled = true",
    "pick.showPicker(); pick.multiple = false",
    "pick.showPicker(); pick.replaceWith(pick.cloneNode())",
])
def test_wrong_or_changed_chooser_gets_no_files(upload_page, local_files, handler):
    human, files = local_files
    upload_page.set_content(f"""<input hidden type=file multiple id=pick>
        <input hidden type=file multiple id=other><button onclick="{handler}">上传图片</button>""")
    field = upload_page.query_selector("#pick")
    with pytest.raises(RuntimeError):
        visible_upload.choose_files(upload_page, human, field, files, trigger=upload_page.query_selector("button"))
    human.click.assert_called_once()
    assert field.evaluate("el => el.files.length") == 0
    assert upload_page.locator("#other").evaluate("el => el.files.length") == 0


def test_temporary_handles_disposed(upload_page, local_files, monkeypatch):
    human, files = local_files
    upload_page.set_content('<label for=pick>上传图片</label><input type=file id=pick hidden multiple>')
    field = upload_page.locator("#pick")
    trigger = upload_page.locator("label")
    disposals = []
    for locator in (field, trigger):
        owned = locator.element_handle()
        disposed = Mock(wraps=owned.dispose)
        monkeypatch.setattr(owned, "dispose", disposed)
        monkeypatch.setattr(locator, "element_handle", Mock(return_value=owned))
        disposals.append(disposed)
    visible_upload.choose_files(upload_page, human, field, files, trigger=trigger)
    for dispose in disposals:
        dispose.assert_called_once()


def test_explicit_trigger_is_checked(upload_page, local_files):
    human, files = local_files
    upload_page.set_content("""<input hidden type=file id=pick>
        <button hidden onclick="pick.showPicker()">上传</button>
        <button onclick="pick.showPicker()">选取素材</button>""")
    field = upload_page.query_selector("#pick")
    with pytest.raises(RuntimeError):
        visible_upload.choose_files(upload_page, human, field, files[:1], trigger=upload_page.query_selector("button[hidden]"))
    human.click.assert_not_called()
    visible_upload.choose_files(upload_page, human, field, files[:1], trigger=upload_page.query_selector("button:visible"))
    assert field.evaluate("el => el.files[0].name") == "one.jpg"


@pytest.mark.parametrize("selector", ["#other", "label span", "button"])
def test_wrong_explicit_trigger_not_clicked(upload_page, local_files, selector):
    human, files = local_files
    upload_page.set_content("""<input hidden type=file id=pick><input type=file id=other>
        <label for=other><span>上传图片</span></label><button>发布</button>""")
    with pytest.raises(RuntimeError):
        visible_upload.choose_files(upload_page, human, upload_page.query_selector("#pick"), files[:1],
                                    trigger=upload_page.query_selector(selector))
    human.click.assert_not_called()


def test_missing_chooser_stops_after_one_click(upload_page, local_files, monkeypatch):
    human, files = local_files
    monkeypatch.setattr(visible_upload, "_CHOOSER_TIMEOUT_MS", 300)
    upload_page.set_content("<div><input type=file multiple hidden><button>上传图片</button></div>")
    with pytest.raises(RuntimeError, match="选择器"):
        visible_upload.choose_files(upload_page, human, upload_page.query_selector("input"), files)
    human.click.assert_called_once()
    assert upload_page.evaluate("document.querySelector('input').files.length") == 0


@pytest.mark.parametrize("selection", [slice(1), slice(None, None, -1)])
def test_unexpected_file_selection_stops(upload_page, local_files, monkeypatch, selection):
    human, files = local_files
    upload_page.set_content("<input type=file multiple>")
    deliver = FileChooser.set_files
    monkeypatch.setattr(FileChooser, "set_files", lambda chooser, paths: deliver(chooser, paths[selection]))
    with pytest.raises(RuntimeError, match="文件列表"):
        visible_upload.choose_files(upload_page, human, upload_page.query_selector("input"), files)
    human.click.assert_called_once()


def test_foreign_page_cannot_trigger_click(upload_page, local_files):
    human, files = local_files
    upload_page.set_content("<input type=file multiple>")
    with upload_page.context.new_page() as foreign:
        foreign.set_content("<input type=file multiple>")
        with pytest.raises(RuntimeError):
            visible_upload.choose_files(upload_page, human, foreign.query_selector("input"), files)
    human.click.assert_not_called()
