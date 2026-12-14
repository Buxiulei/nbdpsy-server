"""在离线创作页重放图文切换和图片预览，所有网络请求都在本地响应。"""
import shutil
from unittest.mock import Mock

import pytest
from playwright.sync_api import sync_playwright

from app.browser.atomic_tasks import XHSPublishAtomicTasks


@pytest.fixture(scope="module")
def browser():
    channel = "chrome" if shutil.which("google-chrome") else None
    with sync_playwright() as pw, pw.chromium.launch(channel=channel) as browser:
        yield browser


@pytest.fixture
def upload(browser):
    with browser.new_context() as context:
        context.route("**/*", lambda route: route.fulfill(content_type="text/html", body="<body></body>"))
        page = context.new_page()
        page.goto("https://creator.xiaohongshu.com/publish/publish?source=official")
        task = XHSPublishAtomicTasks(page, enable_debug=False)
        task.human.wait = lambda *a, **kw: page.wait_for_timeout(20)
        task.human.click = Mock(wraps=task.human.click)
        yield task


@pytest.fixture
def images(tmp_path):
    paths = [tmp_path / name for name in ("first.jpg", "second.png")]
    for path in paths:
        path.write_bytes(b"offline")
    return [str(path) for path in paths]


FORM = """
    <div class="creator-tab active">上传视频</div>
    <div class=creator-tab style="position:absolute;left:-9710px;top:84px">上传图文</div>
    <div class=creator-tab style="position:absolute;left:380px;top:84px">上传图文</div>
    <div class=creator-tab style="position:absolute;left:380px;top:84px" onclick="switchTab()">
        <span class=title>上传图文</span>
    </div>
    <input type=file multiple id=video accept=".mp4,.mov,.flv,.mkv">
    <img src="https://avatar.xhscdn.com/avatar.png">
    <div class=drag-over id=area>拖拽视频到此</div>
    <div class=img-list></div>
    <script>
        function switchTab() {
            setTimeout(() => {
                area.innerHTML = '上传图片，或写文字生成图片<input class=upload-input type=file hidden multiple ' +
                    'accept=".jpg,.jpeg,.png,.webp" id=photo onchange="preview()">';
            }, 30);
        }
        function preview() {
            const url = document.createElement('canvas').toDataURL();
            const html = '<div class=img-container><img class="img preview" src="' + url + '"></div>';
            document.querySelector('.img-list').innerHTML = html.repeat(photo.files.length);
        }
    </script>
"""


def test_switch_ignores_offscreen_and_covered_tabs_and_stale_video_active(upload, images):
    upload.page.set_content(FORM)
    result = upload.step2_upload_images(images)
    assert result == {"success": True, "uploaded_count": 2}
    assert upload.page.evaluate("video.files.length") == 0
    assert upload.page.evaluate("Array.from(photo.files, file => file.name)") == ["first.jpg", "second.png"]
    upload.human.click.assert_called_once()


@pytest.mark.parametrize("count", [0, 1, 3])
def test_avatar_and_incorrect_preview_count_do_not_confirm_upload(upload, images, count):
    upload.page.set_content(FORM.replace("html.repeat(photo.files.length)", f"html.repeat({count})"))
    upload.page.evaluate("switchTab()")
    upload.page.wait_for_selector("#photo", state="attached")
    result = upload.step2_upload_images(images)
    assert not result["success"]
    assert upload.page.evaluate("photo.files.length") == 2
    assert upload.page.evaluate("video.files.length") == 0


def test_legacy_untyped_input_needs_image_mode_evidence(upload, images):
    upload.page.set_content(FORM.replace('accept=".jpg,.jpeg,.png,.webp"', ''))
    upload.page.evaluate("switchTab()")
    upload.page.wait_for_selector("#photo", state="attached")
    assert upload.step2_upload_images(images)["success"]
    upload.human.click.assert_not_called()


@pytest.mark.parametrize("html", [
    '<div class=drag-over>拖拽视频到此<input type=file multiple class=upload-input></div>',
    '<div class=drag-over>上传图片<input type=file multiple class=upload-input accept=".mp4,.mov"></div>',
    '<input placeholder="填写标题"><div class=img-list><div class=img-container>1</div></div>'
    '<input type=file multiple accept=".jpg,.png">',
])
def test_video_and_existing_draft_are_not_upload_targets(upload, html):
    upload.page.set_content(html)
    assert not upload._image_mode_ready()
    assert not upload._ensure_image_mode(tries=1)
    upload.human.click.assert_not_called()


def test_inactive_photo_panel_must_not_receive_files(upload):
    upload.page.set_content("""
        <div class=drag-over>拖拽视频到此<input type=file accept=".mp4,.mov"></div>
        <div class=drag-over hidden><input class=upload-input type=file multiple accept="image/*"></div>
    """)
    assert not upload._image_mode_ready()


def test_broken_previews_do_not_count_as_uploaded(upload, images):
    upload.page.set_content(FORM.replace("document.createElement('canvas').toDataURL()", "'data:image/png,broken'"))
    result = upload.step2_upload_images(images)
    assert not result["success"]
    assert upload.page.locator(".img-list .img-container").count() == len(images)


@pytest.mark.parametrize("inactive", ["hidden", "style='display:none'", "aria-hidden='true'"])
def test_inactive_upload_panel_without_drag_over_is_ignored(upload, images, inactive):
    upload.page.set_content(FORM + f"""
        <section {inactive}><div>
            <input id=stale class=upload-input hidden type=file multiple accept="image/*">
        </div></section>
    """)
    assert not upload._image_mode_ready()
    assert upload.step2_upload_images(images)["success"]
    assert upload.page.evaluate("stale.files.length") == 0
    assert upload.page.evaluate("photo.files.length") == len(images)


@pytest.mark.parametrize("field", [
    '<input hidden placeholder="填写标题">',
    '<input type=search placeholder="标题">',
    '<input placeholder="搜索笔记标题">',
    '<textarea role=searchbox placeholder="标题"></textarea>',
])
def test_hidden_title_or_search_does_not_block_image_tab(upload, field):
    upload.page.set_content(FORM + field)
    assert not upload._check_edit_page_loaded()
    assert upload._ensure_image_mode(tries=1)
    upload.human.click.assert_called_once()


def test_timed_out_upload_does_not_open_someone_elses_draft(upload):
    upload.page.set_content("""
        <span>草稿箱(1)</span><span>图文笔记(1)</span>
        <button onclick="document.body.innerHTML='<input placeholder=填写标题>'">编辑</button>
    """)
    upload._find_element_with_retry = Mock(return_value=None)
    result = upload.step3_wait_for_upload_processing(max_wait=0)
    assert not result["success"] and "超时" in result["error"]
    upload.human.click.assert_not_called()


def test_continue_edit_on_current_page_still_opens_form(upload):
    upload.page.set_content("""
        <button onclick="document.querySelector('textarea').hidden=false">继续编辑</button>
        <textarea placeholder="填写标题" hidden></textarea>
    """)
    result = upload.step3_wait_for_upload_processing(max_wait=1)
    assert result["success"] and result["continue_button_found"]
    assert upload.step4_enter_edit_page()["success"]
    assert upload._check_edit_page_loaded()
    upload.human.click.assert_called_once()
