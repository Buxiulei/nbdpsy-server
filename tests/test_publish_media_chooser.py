"""离线重放视频和播客上传，核对可见入口、原生选择框和实际接收文件的 input。"""
from unittest.mock import Mock

import pytest
from playwright.sync_api import sync_playwright

from app.browser import sync_human_actions
from app.browser.atomic_tasks import XHSPublishAtomicTasks


@pytest.fixture(scope="module")
def media_browser():
    with sync_playwright() as pw, pw.chromium.launch() as browser:
        yield browser


@pytest.fixture
def media_task(media_browser, monkeypatch):
    with media_browser.new_context(offline=True, service_workers="block") as context:
        context.route("**/*", lambda route: route.abort())
        page = context.new_page()
        page.set_default_timeout(1000)
        choosers = []
        page.on("filechooser", lambda chooser: choosers.append(chooser.element.get_attribute("id")))
        monkeypatch.setattr(sync_human_actions, "time", Mock())
        yield XHSPublishAtomicTasks(page, enable_debug=False), choosers


@pytest.fixture
def media_paths(tmp_path):
    paths = {}
    for name in ("video.mp4", "audio.mp3", "cover.jpg"):
        path = tmp_path / name
        path.write_bytes(b"offline")
        paths[path.stem] = str(path)
    return paths


CLICKS = """
    <script>
        window.clicks = [];
        document.addEventListener('click', e => {
            if (e.isTrusted && e.target.matches('button,label')) clicks.push(e.target.innerText);
        });
    </script>
"""
VIDEO = CLICKS + """
    <div id=failure hidden>上传失败</div>
    <div class="drag-over">
        <label for="other">上传图片</label>
        <input hidden type=file class=upload-input id=other accept=".jpg,.png">
    </div>
    <div class="drag-over">
        <label for="video">上传视频</label>
        <input hidden type=file class=upload-input id=video accept=".mp4,.mov">
    </div>
"""
PODCAST = CLICKS + """
    <div class="creator-tab active">发播客</div>
    <button class=upload-button onclick="modal.hidden=false">上传音频</button>
    <div class=audio-upload-modal hidden id=modal>
        <div id=failure hidden>上传失败</div>
        <div><label for="cover">上传封面</label>
            <input hidden type=file class=upload-input id=cover accept=".jpg,.png"></div>
        <div><label for="audio">选择音频</label>
            <input hidden type=file class=upload-input id=audio accept=".mp3,.wav"></div>
    </div>
"""


@pytest.mark.parametrize("media", ["video", "audio"])
@pytest.mark.parametrize("stale", ["editor", "files", "verification"])
def test_upload_rejects_prior_editor_or_files(media_task, media_paths, media, stale):
    task, choosers = media_task
    html = VIDEO if media == "video" else PODCAST
    if stale == "editor":
        html += '<input placeholder="填写标题" value="旧草稿">'
    if stale == "verification":
        html += '<div class=slide-verify>验证</div>'
    task.page.set_content(html)
    if stale == "files":
        task.page.locator("#" + media).set_input_files(media_paths[media])
    upload = task.step2v_upload_video if media == "video" else task.step2a_upload_audio
    result = upload(media_paths[media])
    assert not result["success"]
    if stale == "verification":
        assert result["need_manual_login"]
    assert not choosers
    assert not task.page.evaluate("clicks")


def test_video_uses_visible_chooser(media_task, media_paths):
    task, choosers = media_task
    task.page.set_content(VIDEO)
    result = task.step2v_upload_video(media_paths["video"])
    assert result["success"], result
    assert task.page.evaluate("other.files.length") == 0
    assert task.page.evaluate("video.files[0].name") == "video.mp4"
    assert task.page.evaluate("clicks") == ["上传视频"]
    assert choosers == ["video"]


@pytest.mark.parametrize("extension", [".mov", ".MKV", ".rmvb"])
def test_video_uses_own_extension_without_mp4(media_task, tmp_path, extension):
    task, choosers = media_task
    task.page.set_content(VIDEO.replace(".mp4,.mov", extension))
    path = tmp_path / ("clip" + extension.lower())
    path.write_bytes(b"offline")
    result = task.step2v_upload_video(str(path))
    assert result["success"], result
    assert choosers == ["video"]
    assert task.page.evaluate("video.files[0].name") == path.name


@pytest.mark.parametrize("extension,accept", [(".rm", ".rmvb"), (".exe", "video/*")])
def test_video_rejects_partial_or_unsupported_extension(media_task, tmp_path, extension, accept):
    task, choosers = media_task
    task.page.set_content(VIDEO.replace(".mp4,.mov", accept))
    path = tmp_path / ("clip" + extension)
    path.write_bytes(b"offline")
    assert not task.step2v_upload_video(str(path))["success"]
    assert choosers == []


@pytest.mark.parametrize("with_cover", [True, False])
def test_podcast_routes_audio_and_cover(media_task, media_paths, with_cover):
    task, choosers = media_task
    task.page.set_content(PODCAST)
    cover = media_paths["cover"] if with_cover else None
    result = task.step2a_upload_audio(media_paths["audio"], cover)
    assert result["success"], result
    assert result["audio_cover"]["status"] == ("done" if with_cover else "skipped")
    assert task.page.evaluate("clicks") == ["上传音频", "选择音频"] + (["上传封面"] if with_cover else [])
    assert choosers == (["audio", "cover"] if with_cover else ["audio"])
    assert task.page.evaluate("audio.files[0].name") == "audio.mp3"
    assert task.page.evaluate("cover.files[0]?.name") == ("cover.jpg" if with_cover else None)


def test_podcast_ignores_inputs_outside_modal(media_task, media_paths):
    task, choosers = media_task
    task.page.set_content("""
        <label for=staleAudio>选择音频</label>
        <input hidden type=file class=upload-input id=staleAudio accept=".mp3,.wav">
        <label for=stale>上传封面</label>
        <input hidden type=file class=upload-input id=stale accept=".jpg,.png">
    """ + PODCAST)
    result = task.step2a_upload_audio(media_paths["audio"], media_paths["cover"])
    assert result["success"], result
    assert task.page.evaluate("stale.files.length") == 0
    assert task.page.evaluate("staleAudio.files.length") == 0
    assert choosers == ["audio", "cover"]
    assert task.page.evaluate("audio.files[0].name") == "audio.mp3"
    assert task.page.evaluate("cover.files[0].name") == "cover.jpg"


@pytest.mark.parametrize("target,wrong", [("video", "other"), ("audio", "cover"), ("cover", "audio")])
def test_media_rejects_wrong_chooser(media_task, media_paths, target, wrong):
    task, choosers = media_task
    task.page.set_content(VIDEO if target == "video" else PODCAST)
    # 点击时页面改绑到另一输入框，不能向这个选择框提交文件。
    task.page.locator(f"label[for={target}]").evaluate("(el, id) => el.onclick = () => el.htmlFor = id", wrong)
    if target == "video":
        result = task.step2v_upload_video(media_paths["video"])
    else:
        result = task.step2a_upload_audio(media_paths["audio"], media_paths["cover"])
    assert not result["success"] and result["error"], result
    assert choosers == (["audio", wrong] if target == "cover" else [wrong])
    if target == "cover":
        assert result["audio_cover"]["status"] == "error"
        assert task.page.evaluate("audio.files[0].name") == "audio.mp3"
        assert task.page.evaluate("cover.files.length") == 0
    else:
        assert task.page.locator("input").evaluate_all("els => els.every(el => !el.files.length)")


@pytest.mark.parametrize("target", ["video", "audio", "cover"])
def test_media_rejects_immediate_upload_error(media_task, media_paths, target):
    task, choosers = media_task
    task.page.set_content(VIDEO if target == "video" else PODCAST)
    task.page.locator(f"#{target}").evaluate("el => el.oninput = () => failure.hidden = false")
    if target == "video":
        result = task.step2v_upload_video(media_paths["video"])
    else:
        result = task.step2a_upload_audio(media_paths["audio"], media_paths["cover"])
    assert not result["success"] and "上传失败" in result["error"], result
    assert choosers == (["audio", "cover"] if target == "cover" else [target])
    if target == "cover":
        assert result["audio_cover"]["status"] == "error"


@pytest.mark.parametrize("media", ["video", "audio"])
def test_media_upload_error_overrides_ready(media_task, media):
    task, _ = media_task
    failed = CLICKS + "<div class=upload-error>上传失败</div>"
    if media == "video":
        task.page.set_content(failed + "<div class=cover-container>检测为高清视频</div>")
        result = task.step3v_wait_for_video_processing(max_wait=3)
    else:
        task.page.set_content(failed + "<button>去发布</button>")
        result = task.step3a_wait_for_audio_upload(max_wait=3)
    assert not result["success"] and "上传失败" in result["error"], result
    assert task.page.evaluate("clicks") == []
