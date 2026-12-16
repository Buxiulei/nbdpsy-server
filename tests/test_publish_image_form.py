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
                area.innerHTML = '<label for=photo>上传图片</label>，或写文字生成图片<input class=upload-input type=file hidden multiple ' +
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


@pytest.mark.parametrize("search", ["", '<input placeholder="搜索笔记标题">'])
def test_reuse_empty_publish_page(upload, search):
    upload.page.set_content(FORM + search)
    upload.page.goto = Mock(side_effect=AssertionError("不应再次加载"))
    assert upload._fast_open_publish_page()
    upload.page.goto.assert_not_called()


@pytest.mark.parametrize("old", [
    '<input placeholder="填写标题" value="旧草稿">',
    '<div class=img-list><div class=img-container></div></div>',
    '<div role=dialog>有历史草稿</div>',
    '<div class="creator-tab active">发播客</div>',
])
def test_refresh_dirty_publish_page(upload, old):
    upload.page.set_content(FORM + old)
    upload.page.route("**/publish/publish*", lambda route: route.fulfill(content_type="text/html; charset=utf-8", body=FORM))
    upload.page.goto = Mock(wraps=upload.page.goto)
    assert upload._fast_open_publish_page()
    upload.page.goto.assert_called_once()


def test_popup_belongs_to_publishing_page(upload):
    opener = upload.page
    opener.context.route("**/publish/publish*", lambda route: route.fulfill(
        content_type="text/html; charset=utf-8", body=FORM))
    upload._fast_open_publish_page = Mock(return_value=False)
    upload.human.navigate = lambda url: opener.set_content("""
        <button class=reds-mask>关闭</button>
        <a target=_blank href="/publish/publish?source=official">发布笔记</a>
    """)
    click = upload.human.click

    def open_unrelated_tab(target, reason):
        if reason == "主站发布按钮":
            other = opener.context.new_page()
            other.goto("https://creator.xiaohongshu.com/publish/publish?source=other")
            opener.bring_to_front()
        click(target, reason=reason)

    upload.human.click = open_unrelated_tab
    result = upload.step1_open_publish_page()
    assert result["success"], result
    assert upload.page.opener() == opener
    assert upload.page.url.endswith("?source=official")


def test_popup_no_repeat_click(upload):
    upload._fast_open_publish_page = Mock(return_value=False)
    upload.human.navigate = lambda url: upload.page.set_content("""
        <button class=reds-mask>关闭</button>
        <a target=_blank href="/publish/publish?source=official">发布笔记</a>
    """)
    upload.human.click = Mock(side_effect=[None, RuntimeError("打开失败"), RuntimeError("不应重复")])
    result = upload.step1_open_publish_page()
    assert not result["success"]
    assert upload.human.click.call_count == 2  # 关闭遮罩、单击发布入口


@pytest.mark.parametrize("where", ["existing", "redirect", "popup"])
def test_verification_stops_navigation(upload, where):
    opener = upload.page
    captcha = FORM + '<div class=slide-verify>需要验证</div>'
    opener.context.route("**/publish/publish*", lambda route: route.fulfill(
        content_type="text/html; charset=utf-8", body=captcha))
    opener.goto = Mock(wraps=opener.goto)
    upload.human.navigate = Mock(side_effect=AssertionError("不应再次导航"))
    if where == "existing":
        opener.set_content(captcha)
    elif where == "popup":
        upload._fast_open_publish_page = Mock(return_value=False)
        upload.human.navigate = Mock(side_effect=lambda url: opener.set_content("""
            <button class=reds-mask>关闭</button>
            <a target=_blank href="/publish/publish?source=official">发布笔记</a>
        """))
    result = upload.step1_open_publish_page()
    assert not result["success"] and result["need_manual_login"]
    assert opener.goto.call_count == int(where == "redirect")
    assert upload.human.navigate.call_count == int(where == "popup")


def test_switch_ignores_offscreen_and_covered_tabs_and_stale_video_active(upload, images):
    upload.page.set_content(FORM)
    chosen = []
    upload.page.on("filechooser", lambda chooser: chosen.append(chooser.element.get_attribute("id")))
    result = upload.step2_upload_images(images)
    assert result == {"success": True, "uploaded_count": 2}
    assert upload.page.evaluate("video.files.length") == 0
    assert upload.page.evaluate("Array.from(photo.files, file => file.name)") == ["first.jpg", "second.png"]
    assert chosen == ["photo"]
    assert upload.human.click.call_count == 2  # 图文标签和「上传图片」


def test_hidden_image_input_alone_cannot_receive_files(upload, images):
    upload.page.set_content(FORM.replace('<label for=photo>上传图片</label>', ''))
    assert not upload.step2_upload_images(images)["success"]
    assert upload.page.evaluate("photo.files.length") == 0


def test_multiple_clickable_image_tabs_stop_before_click(upload):
    upload.page.set_content("""
        <div class=creator-tab>上传图文</div>
        <button>上传图文</button>
    """)
    assert not upload._click_image_text_tab()
    upload.human.click.assert_not_called()


@pytest.mark.parametrize("after_wheel", [False, True])
def test_vertical_duplicate_image_tab_stops_click(upload, after_wheel):
    upload.page.set_viewport_size({"width": 1280, "height": 720})
    upload.page.set_content(f"""
        <div style="height:{1500 if after_wheel else 0}px"></div>
        <button>上传图文</button>
        <div style="height:1200px"></div>
        <button id=second {'hidden' if after_wheel else ''}>上传图文</button>
        <script>document.onwheel = () => second.hidden = false;</script>
    """)
    assert not upload._click_image_text_tab()
    assert upload.page.evaluate("second.getBoundingClientRect().top >= innerHeight && !second.hidden")
    upload.human.click.assert_not_called()


@pytest.mark.parametrize("duplicate_after_scroll", [False, True])
def test_image_tab_rechecked_after_wheel(upload, duplicate_after_scroll):
    upload.page.set_content("""
        <button style="position:absolute;left:-8000px;top:1200px">上传图文</button>
        <div style="height:1500px"></div>
        <div class=creator-tab onclick="window.clicked=true"><span>上传图文</span></div>
        <button id=copy hidden>上传图文</button>
        <script>
            document.onwheel = e => {
                if (e.isTrusted) window.wheeled = true;
                if (window.showCopy) document.getElementById('copy').hidden = false;
            };
        </script>
    """)
    upload.page.evaluate("duplicate => window.showCopy = duplicate", duplicate_after_scroll)
    assert upload._click_image_text_tab() is not duplicate_after_scroll
    assert upload.page.evaluate("!!window.wheeled")
    assert upload.page.evaluate("!!window.clicked") is not duplicate_after_scroll
    assert upload.human.click.call_count == int(not duplicate_after_scroll)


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
    upload.human.click.assert_called_once()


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
