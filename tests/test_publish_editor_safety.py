"""离线编辑器。保留真实的鼠标、滚轮和剪贴板事件，候选和链接由本地页面生成。"""
from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright

from app.browser.atomic_tasks import XHSPublishAtomicTasks


@pytest.fixture(scope="module")
def safety_browser():
    with sync_playwright() as pw:
        channel = None if Path(pw.chromium.executable_path).is_file() else "chrome"
        with pw.chromium.launch(channel=channel) as browser:
            yield browser


@pytest.fixture
def publish_editor(safety_browser):
    with safety_browser.new_context(offline=True, service_workers="block",
                                    viewport={"width": 780, "height": 450}) as context:
        page = context.new_page()
        page.set_default_timeout(1500)
        task = XHSPublishAtomicTasks(page, enable_debug=False)
        task.human.wait = lambda *args, **kwargs: page.wait_for_timeout(20)
        yield task


_EDITOR = """
    <style>
        #editor {width:390px; min-height:40px}
        #panel {position:absolute; left:20px; top:110px; width:240px; height:112px; overflow:auto}
        #panel > div {height:56px}
    </style>
    <div id=editor class="tiptap ProseMirror" contenteditable=true>这是我的测试正文</div>
    <script>
        window.events = [];
        for (const type of ['click', 'wheel', 'paste', 'keydown']) {
            document.addEventListener(type, e => {
                if (e.isTrusted) events.push([type, e.target.id, e.key || '']);
            }, true);
        }
    </script>
"""
_MENTION = """
    <div id=panel><div id=row>演示</div><div>其他</div></div>
    <script>
        row.onmousedown = e => e.preventDefault();
        row.onclick = () => {
            editor.innerHTML = '这是我的测试正文 <a class="tiptap-at" contenteditable=false>@演示</a>';
            editor.querySelector('a').dataset.user = JSON.stringify({userId:'sample123', nickname:'演示'});
            panel.remove();
        };
    </script>
"""
_LEGACY = _EDITOR.replace("tiptap ProseMirror", "legacy") + """
    <div id=panel><div id=row>#演示</div><div>#其他</div></div>
"""


@pytest.mark.parametrize("mention", [True, False])
def test_candidate_under_overlay_is_never_clicked(publish_editor, mention):
    task = publish_editor
    task.page.set_content((_EDITOR + _MENTION if mention else _LEGACY) + """
        <button id=overlay style="position:fixed;inset:100px 0 0 0;z-index:10">其他操作</button>
    """)
    result = (task.step6b_add_mentions(["演示"]) if mention
              else task.step6_set_publish_options(tags=["演示"]))
    assert ["click", "overlay", ""] not in task.page.evaluate("events")
    assert not result["mentions_applied" if mention else "topics_applied"]
    assert result["mentions_failed" if mention else "topics_failed"]


def test_mention_scrolls_to_the_real_row(publish_editor):
    task = publish_editor
    task.page.set_content(_EDITOR + _MENTION.replace(
        "<div id=row>", '<div style="height:200px">其他候选</div><div id=row>'
    ) + """
        <button id=below style="position:absolute;top:308px;left:5px;height:60px;width:240px">
            下拉框外的其他操作
        </button>
    """)
    result = task.step6b_add_mentions(["演示"])
    events = task.page.evaluate("events")
    assert ["click", "below", ""] not in events
    assert any(kind == "wheel" for kind, _, _ in events)
    assert ["click", "row", ""] in events
    assert result["mentions_applied"][0]["user_id"] == "sample123"


def test_editor_accepts_a_trusted_selection(publish_editor):
    task = publish_editor
    task.page.set_content(_EDITOR + _MENTION)
    result = task.step6b_add_mentions(["演示"])
    events = task.page.evaluate("events")
    assert ["paste", "editor", ""] in events
    assert ["click", "row", ""] in events
    assert result["mentions_applied"] == [{"name": "演示", "user_id": "sample123", "official": False}]


def test_legacy_topic_requires_a_link(publish_editor):
    task = publish_editor
    task.page.set_content(_LEGACY)
    result = task.step6_set_publish_options(tags=["演示"])
    assert not result["topics_applied"]
    assert result["topics_failed"][0]["tag"] == "演示"


def test_topic_changed_during_hover_is_not_clicked(publish_editor):
    task = publish_editor
    task.page.set_content(_EDITOR + """
        <div id="creator-editor-topic-container"
             style="position:absolute;top:140px;width:240px;height:80px;overflow:auto">
            <div style="height:300px">其他候选</div>
            <div class=item><span id=term class=name>#演示</span></div>
        </div>
        <script>term.onmouseenter = () => { term.textContent = '#其他' };</script>
    """)
    result = task.step6_set_publish_options(tags=["演示"])
    assert task.page.locator("#term").inner_text() == "#其他"
    events = task.page.evaluate("events")
    assert any(kind == "wheel" for kind, _, _ in events)
    assert ["click", "term", ""] not in events
    assert not result["topics_applied"]


@pytest.mark.parametrize("name", ["演示", "演示👨‍👩‍👧‍👧"])
def test_mention_cleanup_never_erases_body(publish_editor, name):
    task = publish_editor
    # 模拟编辑器截断粘贴内容，另一个用例保留完整的组合表情。
    task.page.set_content(_EDITOR + ("" if name != "演示" else """
        <script>
            editor.oninput = e => {
                if (e.inputType !== 'insertFromPaste') return;
                editor.textContent = '这是我的测试正文 @';
                getSelection().collapse(editor, editor.childNodes.length);
            };
        </script>
    """))
    result = task.step6b_add_mentions([name])
    assert result["mentions_failed"][0]["mention"] == name
    assert task.page.locator("#editor").inner_text().strip() == "这是我的测试正文"


def test_mention_cleanup_stops_on_focus_loss(publish_editor):
    task = publish_editor
    task.page.set_content(_EDITOR + """
        <input id=other value="保留原来的输入">
        <script>
            editor.oninput = () => setTimeout(() => {
                other.focus();
                other.setSelectionRange(other.value.length, other.value.length);
            }, 0);
        </script>
    """)
    task.step6b_add_mentions(["演示"])
    assert ["keydown", "other", "Backspace"] not in task.page.evaluate("events")
    assert task.page.locator("#other").input_value() == "保留原来的输入"


@pytest.mark.parametrize("event", ["keydown", "beforeinput"])
@pytest.mark.parametrize("redirect", ["getSelection().collapse(editor.firstChild, 1)",
                                     "other.focus(); other.setSelectionRange(2, 2)"])
def test_backspace_target_changes_during_keypress(publish_editor, event, redirect):
    from app.browser.editor_input import cleanup_editor_suffix

    page = publish_editor.page
    page.set_content(_EDITOR.replace("这是我的测试正文", "正文 @演示") + f"""
        <input id=other value="保留">
        <script>editor.on{event} = e => {{
            if (e.key === 'Backspace' || e.inputType === 'deleteContentBackward') {{
                {redirect};
            }}
        }}</script>
    """)
    editor = page.query_selector("#editor")
    publish_editor.human.click(editor, reason="聚焦正文")
    page.keyboard.press("Control+End")
    assert not cleanup_editor_suffix(page, editor, "正文", " @演示")
    assert page.locator("#editor").text_content() == "正文 @演示"
    assert page.locator("#other").input_value() == "保留"
