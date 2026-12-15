"""在断网的本地页面复现切换私密后标题、正文滚出屏幕。"""
from unittest.mock import Mock

import pytest
from playwright.sync_api import sync_playwright

from app.browser.atomic_tasks import XHSPublishAtomicTasks
from app.browser import sync_human_actions


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as pw, pw.chromium.launch() as browser:
        yield browser


@pytest.fixture
def task(browser, monkeypatch):
    with browser.new_context(offline=True, viewport={"width": 800, "height": 480}) as context:
        page = context.new_page()
        page.set_default_timeout(1000)
        task = XHSPublishAtomicTasks(page, enable_debug=False)
        # 保留真实鼠标和键盘事件，缩短操作间隔。
        monkeypatch.setattr(sync_human_actions, "time", Mock())
        yield task


def test_fill_after_scrolling_to_visibility_options(task):
    page = task.page
    page.set_content("""
        <input type=text placeholder="搜索标题">
        <input hidden placeholder="填写标题">
        <input class=d-text placeholder="填写标题会有更多赞哦">
        <div contenteditable=true>其他编辑器</div>
        <div class="tiptap ProseMirror" contenteditable=true><p><br></p></div>
        <div style="height:1100px">私密</div>
    """)
    page.mouse.wheel(0, 1600)
    page.wait_for_function("scrollY > 400")
    assert page.locator(".d-text").bounding_box()["y"] < 0
    result = task.step5_fill_content("今日随笔", "第一行\r\n第二行\t有空格\n#话题")
    assert result["success"], result
    assert page.locator(".d-text").input_value() == "今日随笔"
    assert page.locator(".tiptap").inner_text().split() == ["第一行", "第二行", "有空格"]
    assert page.locator("input").first.input_value() == ""
    assert page.locator("div").first.inner_text() == "其他编辑器"


def test_editor_brought_into_view_with_wheel(task):
    task.page.set_content("""
        <input placeholder="搜索标题"><input hidden placeholder="填写标题">
        <div style="height:1100px"></div>
        <textarea placeholder="填写标题"></textarea>
        <script>document.onwheel = e => { window.wheeled = e.isTrusted }</script>
    """)
    assert task.ensure_editor_interactable()
    assert task.page.evaluate("!!window.wheeled")
    assert 0 < task.page.locator("textarea").bounding_box()["y"] < 480


def test_no_content_click_through_overlay(task):
    task.page.set_content("""
        <div contenteditable=true>正文</div>
        <div style="position:fixed;inset:0" onclick="window.clicked=true"></div>
    """)
    assert not task._focus_content_box(task._find_content_box(), "聚焦正文")
    assert not task.page.evaluate("!!window.clicked")


@pytest.mark.parametrize("obstacle", [
    '<div style="position:fixed;inset:0" onclick="window.clicked=true"></div>',
    '<input id="another"><script>titleBox.onfocus=()=>another.focus()</script>',
])
def test_no_typing_when_target_is_blocked_or_loses_focus(task, obstacle):
    task.page.set_content('<input id=titleBox placeholder="标题">' + obstacle)
    task.human.type_text = Mock()
    ok, _ = task._type_into_robust(["#titleBox"], "标题")
    assert not ok
    task.human.type_text.assert_not_called()
    assert not task.page.evaluate("!!window.clicked")


def test_truncation_rejected(task):
    task.page.set_content('<input maxlength=2 placeholder="标题"><textarea placeholder="正文"></textarea>')
    result = task.step5_fill_content("标题太长", "正文")
    assert not result["success"] and "标题" in result["error"]
    assert task.page.locator("textarea").input_value() == ""


def test_reacquire_replaced_input_and_clear_partial_text(task):
    task.page.set_content("""
        <input id=target value="上次残留">
        <script>target.onfocus = () => target.replaceWith(target.cloneNode())</script>
    """)
    ok, err = task._type_into_robust(["#target"], "新标题")
    assert ok, err
    assert task.page.locator("#target").input_value() == "新标题"


def test_ambiguous_visible_inputs_are_not_guessed(task):
    task.page.set_content('<input placeholder="标题"><input placeholder="标题"><input type=text>')
    task.human.click = Mock()
    result = task.step5_fill_content("标题", "正文")
    assert not result["success"]
    task.human.click.assert_not_called()


def test_body_truncation_is_not_reported_as_success(task):
    task.page.set_content('<textarea placeholder="标题"></textarea><textarea placeholder="正文" maxlength=2></textarea>')
    result = task.step5_fill_content("标题", "正文不能丢")
    assert not result["success"] and "正文" in result["error"]


@pytest.mark.parametrize("linked", [True, False])
def test_wait_for_topic_dropdown_and_verify_new_link(task, linked):
    page = task.page
    page.set_content("""
        <div class="tiptap ProseMirror" contenteditable=true><p>正文</p></div>
        <div style="position:absolute;top:100px" class="image-editor-control"><div>编辑</div></div>
        <div id="creator-editor-topic-container" class="items"
             style="display:none;position:absolute;top:120px;width:240px;height:70px;overflow:auto">
            <div class="item"><span class="name">#日常记录2026</span></div>
        </div>
        <script>
            const menu = document.querySelector('.items');
            const editor = document.querySelector('.tiptap');
            menu.onmousedown = e => e.preventDefault();
            menu.onclick = e => {
                window.chosen = e.target.closest('.item').querySelector('.name').innerText;
                menu.style.display = 'none';
                if (!window.link) return;
                editor.innerHTML = '<p>正文</p><p><a class="tiptap-topic" contenteditable="false">'
                    + '#日常记录<span class="content-hide">[话题]#</span></a></p>';
                editor.querySelector('a').dataset.topic = JSON.stringify({name:"日常记录",id:"17"});
            };
        </script>
    """)
    page.evaluate("""linked => {
        window.link = linked;
        for (let i=0; i<49; i++) {
            menu.insertAdjacentHTML('beforeend', '<div class="item"><span class="name">#'
                + (i===48 ? '日常记录' : '其他') + '</span><span>10万浏览</span></div>');
        }
    }""", linked)
    polls = 0

    def wait(*args, context=""):
        nonlocal polls
        if context == "等待话题下拉":
            polls += 1
            if polls == 2:
                page.evaluate("menu.style.display='block'")

    task.human.wait = wait
    result = task.step6_set_publish_options(tags=["日常记录"])
    assert page.evaluate("window.chosen") == "#日常记录"
    assert result["topics_applied"] == (["日常记录"] if linked else [])
    assert bool(result["topics_failed"]) is not linked


def test_partial_topic_cleanup_does_not_erase_body(task):
    task.page.set_content("""
        <div class="tiptap ProseMirror" contenteditable=true><p>正文不能被删除</p></div>
    """)
    task.human.type_text = lambda *args, **kwargs: task.page.keyboard.type("#日常")
    result = task.step6_set_publish_options(tags=["日常记录生活分享"])
    assert not result["topics_applied"]
    assert task.page.locator(".tiptap").inner_text().strip() == "正文不能被删除"


def test_hidden_exact_topic_cannot_be_clicked_through_overlay(task):
    task.page.set_content("""
        <div class="tiptap ProseMirror" contenteditable=true>正文</div>
        <div id="creator-editor-topic-container" class="items" style="position:absolute;top:170px">
            <div class="item"><span class="name">#日常</span></div>
        </div>
        <div style="position:fixed;inset:140px 0 0" onclick="window.hit=true"></div>
    """)
    result = task.step6_set_publish_options(tags=["日常"])
    assert result["topics_failed"][0]["reason"] == "topic_option_obscured"
    assert not task.page.evaluate("!!window.hit")
    assert task.page.locator(".tiptap").inner_text().strip() == "正文"


def test_topic_and_mentions_share_the_same_visible_editor(task):
    page = task.page
    page.set_content("""
        <div class="tiptap ProseMirror" hidden contenteditable=true>隐藏</div>
        <div data-placeholder=正文 contenteditable=true>其他编辑器</div>
        <div class="tiptap ProseMirror" contenteditable=true id=body>目标正文</div>
    """)
    target = task._find_content_box()
    assert target.get_attribute("id") == "body"
    assert task._focus_content_box(target, "话题和提及")
    assert page.evaluate("document.activeElement.id") == "body"
    page.evaluate("body.onfocus = () => document.querySelector('[data-placeholder]').focus(); body.blur()")
    assert not task._focus_content_box(target, "焦点被其他编辑器抢走")


def test_topic_menu_replaced_between_query_and_click(task, monkeypatch):
    page = task.page
    page.set_content("""
        <div class="tiptap ProseMirror" contenteditable=true>正文</div>
        <div id="creator-editor-topic-container" class="items" style="position:absolute;top:170px">
            <div class="item"><span class="name">#旧词</span></div>
            <div class="item"><span class="name">#日常</span></div>
        </div>
        <script>
            const menu = document.querySelector('.items');
            menu.onmousedown = e => e.preventDefault();
            menu.onclick = () => { window.clicked = true };
        </script>
    """)
    from playwright.sync_api import ElementHandle
    original = ElementHandle.eval_on_selector_all

    def refresh(el, selector, *args, **kwargs):
        result = original(el, selector, *args, **kwargs)
        page.evaluate("menu.replaceChildren(menu.firstElementChild)")
        return result

    monkeypatch.setattr(ElementHandle, "eval_on_selector_all", refresh)
    result = task.step6_set_publish_options(tags=["日常"])
    assert not page.evaluate("!!window.clicked")
    assert result["topics_failed"][0]["reason"] == "no_exact_match"
    assert page.locator(".tiptap").inner_text().strip() == "正文"


@pytest.mark.parametrize("name, topic_id, label, applied", [
    ("日常", "17", "#日常", True), ("日常", "", "#日常", False),
    ("其他", "17", "#日常", False), ("日常", "17", "#其他", False),
])
def test_legacy_topic_needs_a_new_matching_entity_in_this_editor(task, name, topic_id, label, applied):
    page = task.page
    page.set_content("""
        <div id=editor contenteditable=true>正文<a contenteditable=false
            data-topic='{"id":"old","name":"日常"}'>#日常</a>结尾</div>
        <div id=panel style="position:absolute;top:150px;width:240px">
            <div id=row>#日常</div><div>#日常记录</div>
        </div>
        <script>
            window.backspaces = 0;
            document.onkeydown = e => { if (e.key === 'Backspace') backspaces++ };
            row.onmousedown = e => e.preventDefault();
            row.onclick = e => {
                window.chosen = e.isTrusted;
                editor.lastChild.innerHTML = '<a contenteditable=false></a>';
                editor.lastChild.firstChild.textContent = window.link.label;
                editor.lastChild.firstChild.dataset.topic = JSON.stringify(window.link);
                getSelection().collapse(editor, editor.childNodes.length);
                panel.remove();
            };
        </script>
    """)
    page.evaluate("data => window.link = data", {"id": topic_id, "name": name, "label": label})
    result = task.step6_set_publish_options(["日常"])
    assert page.evaluate("window.chosen")
    assert result["topics_applied"] == (["日常"] if applied else [])
    assert [f["reason"] for f in result["topics_failed"]] == (
        [] if applied else ["topic_link_not_created"]
    )
    assert page.evaluate("backspaces") == 0
    assert page.locator("#editor a").count() == 2


def test_topic_input_stops_if_focus_moves_before_enter(task):
    page = task.page
    page.set_content("""
        <div id=editor contenteditable=true>正文</div><textarea id=other>不要改我</textarea>
        <script>
            editor.onkeyup = e => { if (e.key === 'End') other.focus() };
        </script>
    """)
    result = task.step6_set_publish_options(["#日常", "生活"])
    assert page.locator("#other").input_value() == "不要改我"
    assert not result["topics_applied"]
    assert [f["tag"] for f in result["topics_failed"]] == ["日常", "生活"]


def test_topic_cleanup_preserves_a_body_ending_with_the_same_emoji(task):
    body = "正文#日常👨‍👩‍👧‍👧"
    task.page.set_content(f'<div id=editor contenteditable=true>{body}</div>')
    result = task.step6_set_publish_options(["日常👨‍👩‍👧‍👧"])
    assert result["topics_failed"][0]["tag"] == "日常👨‍👩‍👧‍👧"
    assert task.page.locator("#editor").inner_text().strip() == body


def test_late_id_on_an_old_topic_is_not_new_selection(task):
    page = task.page
    page.set_content("""
        <div id=editor class="tiptap ProseMirror" contenteditable=true>正文<a id=old
            data-topic='{"name":"日常"}' contenteditable=false>#日常</a>结尾</div>
        <div id="creator-editor-topic-container" style="position:absolute;top:150px">
            <div class="item"><span class="name" id="term">#日常</span></div>
        </div>
        <script>
            term.onmousedown = e => e.preventDefault();
            term.onclick = () => { old.dataset.topic = JSON.stringify({id:"17", name:"日常"}) };
        </script>
    """)
    result = task.step6_set_publish_options(["日常"])
    assert "17" in page.locator("#old").get_attribute("data-topic")
    assert not result["topics_applied"]
    assert result["topics_failed"][0]["reason"] == "topic_link_not_created"
    assert page.locator("#editor").inner_text().strip() == "正文#日常结尾"
