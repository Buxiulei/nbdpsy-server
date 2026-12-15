"""断网 Chromium 实测下拉候选的行身份与可信鼠标事件。"""

import pytest
from playwright.sync_api import Error, sync_playwright

from app.browser.dropdown_row import guarded_row
from app.browser.mention_dropdown import (
    COLLECT_MENTION_ANCHORS_JS,
    resolve_mention_option,
    select_mention_anchor,
)
from app.browser.sync_human_actions import SyncHumanActions
from app.browser.topic_dropdown import resolve_topic_option


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as pw, pw.chromium.launch() as browser:
        yield browser


@pytest.fixture
def page(browser):
    with browser.new_context(offline=True, service_workers="block", viewport={"width": 720, "height": 440}) as ctx:
        ctx.route("**/*", lambda route: route.abort())
        yield ctx.new_page()


def option(page, kind, *, overlay="", above="", hover=""):
    text = "演示" if kind == "mention" else "#演示"
    page.set_content(f"""
        <style>
            #panel {{position:absolute;left:20px;top:110px;width:240px;height:112px;overflow:auto}}
            .row {{height:48px}}
        </style>
        <div id="panel">{above}<div class="row" id="target">{text}</div>
            <div class="row">其他</div></div>{overlay}
        <script>
            const row = document.querySelector('#target');
            row.onmouseenter = () => {{ {hover} }};
            window.events = [];
            for (const k of ['wheel', 'click'])
                document.addEventListener(k, e => events.push([k, e.target.id, e.isTrusted]), true);
        </script>
    """)
    if kind == "modern":
        row = page.query_selector("#target")
        try:
            return guarded_row(row, text)
        finally:
            row.dispose()
    resolve = resolve_mention_option if kind == "mention" else resolve_topic_option
    result = resolve(page, "演示", editor_rect={"x": 0, "y": 0, "width": 390, "height": 50})
    assert result["success"] and result["matched"] == text
    return result["element"]


@pytest.mark.parametrize("kind", ["mention", "topic", "modern"])
def test_cover_never_gets_a_click(page, kind):
    cover = '<button style="position:fixed;inset:100px 0 0;z-index:10" id="cover">无关按钮</button>'
    row = option(page, kind, overlay=cover)
    try:
        with pytest.raises(RuntimeError):
            SyncHumanActions(page).click(row)
        assert page.evaluate("events") == []
    finally:
        row.dispose()


@pytest.mark.parametrize("kind", ["mention", "topic", "modern"])
@pytest.mark.parametrize("hover", [
    "row.textContent = '另一项'",
    "row.replaceWith(row.cloneNode(true))",
    "row.dataset.id = 'another-user'",
    "row.parentNode.appendChild(row)",
    "row.style.transform = 'translateY(12px)'",
])
def test_hover_invalidates_previous_selection(page, kind, hover):
    row = option(page, kind, hover=hover)
    try:
        with pytest.raises(RuntimeError):
            SyncHumanActions(page).click(row)
        assert page.evaluate("events") == []
    finally:
        row.dispose()


@pytest.mark.parametrize("kind", ["mention", "topic", "modern"])
def test_wheel_exposes_the_row_instead_of_clicking_through_the_panel(page, kind):
    beside = '<button id="other" style="position:absolute;top:308px;left:5px;height:60px;width:240px">无关按钮</button>'
    row = option(page, kind, overlay=beside, above='<div style="height:200px">前面的内容</div>')
    try:
        SyncHumanActions(page).click(row)
        events = page.evaluate("events")
        assert events[0][0] == "wheel" and all(e[2] for e in events)
        assert [e for e in events if e[0] == "click"] == [["click", "target", True]]
    finally:
        row.dispose()


def test_mention_verification_uses_last_twelve_nodes_and_utf16_start(page):
    page.set_content('<div id="editor">🍀' + '<a>@演示</a>' * 13
                     + """<a data-user='{"userId":true}'>@演示</a></div>""")
    result = page.locator("#editor").evaluate(COLLECT_MENTION_ANCHORS_JS, "演示")
    assert result["text"] == "🍀" + "@演示" * 14
    assert len(result["nodes"]) == 12
    assert result["nodes"][-1]["chain"][0]["start"] == 2 + 13 * 3
    assert not select_mention_anchor(result, "演示")["success"]


def test_detached_editor_cannot_confirm_a_mention(page):
    page.set_content('<div id="editor"><a data-user-id="stale">@演示</a></div>')
    editor = page.query_selector("#editor")
    page.set_content('<div id="editor">正文</div>')
    with pytest.raises(Error, match="正文编辑器已脱离页面"):
        editor.evaluate(COLLECT_MENTION_ANCHORS_JS, "演示")
