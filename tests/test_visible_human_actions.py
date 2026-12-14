"""只在断网的 Chromium 临时页面验证动作，不使用系统剪贴板。"""
from unittest.mock import Mock

import pytest
from playwright.sync_api import sync_playwright

from app.browser import keyboard_paste
from app.browser.sync_human_actions import SyncHumanActions


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as pw, pw.chromium.launch() as instance:
        yield instance


@pytest.fixture
def human(browser):
    with browser.new_context(offline=True, viewport={"width": 640, "height": 350}) as ctx:
        ctx.route("**/*", lambda route: route.abort())
        page = ctx.new_page()
        yield SyncHumanActions(page)


def test_nested_wheel_both_ways_and_click_once(human):
    page = human.page
    page.set_content("""
        <style>section {width:240px; height:125px; overflow:auto}</style>
        <div style="height:530px"></div>
        <section id="outer"><div style="height:470px"></div>
          <section id="inner">
            <button id="first">第一项</button>
            <div style="height:650px"></div>
            <button id="last"><span>最后一项</span></button>
          </section>
        </section>
        <script>
          window.events = [];
          document.addEventListener('wheel', e => events.push([e.isTrusted, Math.sign(e.deltaY)]));
          document.addEventListener('click', e => events.push([e.isTrusted, e.target.closest('button').id]));
        </script>
    """)
    human.click(page.query_selector("#last"))
    assert page.evaluate("scrollY > 0 && outer.scrollTop > 0 && inner.scrollTop > 0")
    human.click(page.query_selector("#first"))
    events = page.evaluate("events")
    assert all(trusted for trusted, _ in events)
    assert {value for _, value in events if isinstance(value, int)} == {-1, 1}
    assert [value for _, value in events if isinstance(value, str)] == ["last", "first"]


def test_scroll_without_progress_stops(human):
    human.page.set_content("""
        <div style="height:2000px"></div><button>不可达</button>
        <script>document.addEventListener('wheel', e => e.preventDefault(), {passive:false})</script>
    """)
    with pytest.raises(RuntimeError, match="无进展"):
        human.scroll_to_element(human.page.query_selector("button"))


@pytest.mark.parametrize("coordinates", [False, True])
def test_rechecks_hit_after_mouse_moves(human, coordinates):
    page = human.page
    page.set_content("""
        <button style="width:200px;height:60px" onmouseenter="mask.hidden=false">继续</button>
        <div hidden id="mask" style="position:fixed;inset:0"></div>
        <script>document.addEventListener('mousedown', () => window.pressed=true)</script>
    """)
    with pytest.raises(RuntimeError, match="遮挡"):
        human.click((75, 25) if coordinates else page.query_selector("button"))
    assert not page.evaluate("!!window.pressed")


def test_icon_in_zero_size_wrapper_and_fixed_coordinates(human):
    page = human.page
    page.set_content("""
        <div id="wrapper" style="width:0;height:0" onclick="window.clicks++">
          <svg width="40" height="24"><rect width="40" height="24" /></svg>
        </div>
        <script>window.clicks = 0;</script>
    """)
    human.click(page.query_selector("#wrapper"))
    human.click((19, 15))
    assert page.evaluate("clicks") == 2
    with pytest.raises(RuntimeError):
        human.click((-10, -10))


@pytest.mark.parametrize("redirect", ["onfocus", "onselect", "oninput"])
def test_rerouted_focus_never_receives_clear_or_paste(human, monkeypatch, redirect):
    page = human.page
    page.set_content(f"""
        <input id="intended" value="旧内容" {redirect}="other.focus()">
        <input id="other" value="保留">
    """)
    paste = Mock()
    monkeypatch.setattr(keyboard_paste, "paste_text", paste)
    with pytest.raises(RuntimeError):
        human.type_text(page.query_selector("#intended"), "新内容", clear_first=True)
    assert page.input_value("#other") == "保留"
    paste.assert_not_called()


def test_clears_focused_editor_then_pastes_once(human, monkeypatch):
    page = human.page
    page.set_content('<div contenteditable="true"><p>旧文</p></div>')
    paste = Mock()
    monkeypatch.setattr(keyboard_paste, "paste_text", paste)
    with pytest.raises(RuntimeError):
        human.type_text(None, "焦点不在编辑器")
    human.click(page.query_selector("[contenteditable]"))
    human.type_text(None, "甲\r\n乙\t丙", clear_first=True, click_first=False)
    assert page.text_content("[contenteditable]") == ""
    paste.assert_called_once_with(page, "甲\n乙 丙")


@pytest.mark.parametrize("attribute", ["disabled", 'aria-disabled="true"', 'class="is-disabled"',
                                       'submit-disabled="true"', 'submit-loading="true"'])
def test_never_presses_disabled_controls(human, attribute):
    page = human.page
    page.set_content(f"""
        <button {attribute}><span>发布</span></button>
        <script>document.addEventListener('mousedown', () => window.pressed=true)</script>
    """)
    with pytest.raises(RuntimeError, match="禁用"):
        human.click(page.query_selector("span"))
    assert not page.evaluate("!!window.pressed")


def test_waits_for_enabled_and_does_not_double_click(human):
    page = human.page
    page.set_content("""
        <button aria-disabled="true" onmouseenter="setTimeout(() => this.removeAttribute('aria-disabled'), 75)">
          发布
        </button>
        <script>
          window.observed = [];
          document.addEventListener('click', e => observed.push(e.target.matches('[aria-disabled]')));
        </script>
    """)
    human.click(page.query_selector("button"))
    assert page.evaluate("observed") == [False]


@pytest.mark.parametrize("attribute", ["readonly", 'aria-readonly="true"', 'aria-disabled="true"',
                                       'type="password"'])
def test_rejected_target_is_not_cleared(human, monkeypatch, attribute):
    page = human.page
    page.set_content(f'<input {attribute} value="保留">')
    paste = Mock()
    monkeypatch.setattr(keyboard_paste, "paste_text", paste)
    with pytest.raises(RuntimeError):
        human.type_text(page.query_selector("input"), "替换", clear_first=True)
    assert page.input_value("input") == "保留"
    paste.assert_not_called()


def test_shadow_scroll_does_not_hit_an_overlay_outside_the_host(human):
    page = human.page
    page.set_content("""
        <div id="host"></div>
        <script>
          const root = host.attachShadow({mode:'open'});
          root.innerHTML = '<section style="height:80px;overflow:auto">'
            + '<div style="height:300px"></div><button>选中</button></section>';
          window.hits = [];
          document.onclick = e => hits.push(e.target.id);
        </script>
    """)
    target = page.query_selector("button")
    human.click(target)
    page.add_style_tag(content="body::before {content:'';position:fixed;inset:0;z-index:10}")
    with pytest.raises(RuntimeError, match="遮挡"):
        human.click(target)
    assert page.evaluate("hits") == ["host"]
