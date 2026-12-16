"""用离线创作页验证图文提交，任何请求都由本地响应。"""
from unittest.mock import Mock

import pytest
from playwright.sync_api import sync_playwright

from app.browser.atomic_tasks import XHSPublishAtomicTasks


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as pw, pw.chromium.launch() as browser:
        yield browser


@pytest.fixture
def submit(browser):
    with browser.new_context(device_scale_factor=2) as context:
        context.route("**/*", lambda route: route.fulfill(body="<body></body>", content_type="text/html"))
        page = context.new_page()
        page.goto("https://creator.xiaohongshu.com/publish/publish?source=official")
        page.set_default_timeout(1500)
        task = XHSPublishAtomicTasks(page, enable_debug=False)
        task.human.click = Mock(wraps=task.human.click)
        yield task


def test_no_guessing_when_publish_unavailable(submit):
    submit.page.set_content("""
        <button class="ce-btn bg-red">删除草稿</button>
        <button disabled>发布</button><xhs-publish-btn style="display:block;height:80px"></xhs-publish-btn>
        <script>window.clicks=0; document.onclick=()=>clicks++</script>
    """)
    result = submit.step7_click_publish_and_wait(max_wait=0)
    assert not result["success"]
    assert submit.page.evaluate("clicks") == 0
    submit.human.click.assert_not_called()


@pytest.mark.parametrize("mode", ["plain", "closed"])
@pytest.mark.parametrize("disable_during_scroll", [False, True])
def test_scroll_to_publish_with_real_wheel(submit, mode, disable_during_scroll):
    submit.page.set_content(f"""
        <div style="height:1600px"></div>
        <div id="mount" style="width:680px;height:90px"></div>
        <script>
            const closed = '{mode}' === 'closed';
            const host = closed ? mount.appendChild(document.createElement('xhs-publish-btn')) : mount;
            host.style = 'display:block;width:680px;height:90px';
            const root = closed ? host.attachShadow({{mode:'closed'}}) : mount;
            root.innerHTML = '<button style="width:120px;height:44px;background:#ff2442">发布</button>';
            window.events = [];
            document.onwheel = e => {{
                if (!e.isTrusted) return;
                events.push('wheel');
                if ({str(disable_during_scroll).lower()}) {{
                    if (closed) host.setAttribute('submit-loading', 'true');
                    else root.querySelector('button').disabled = true;
                }}
            }};
            root.querySelector('button').onclick = e => {{
                if (e.isTrusted) events.push('publish');
                history.pushState(null, '', '/publish/success');
            }};
        </script>
    """)
    result = submit.step7_click_publish_and_wait(max_wait=1)
    events = submit.page.evaluate("events")
    if disable_during_scroll:
        assert not result["success"] and set(events) == {"wheel"}
        submit.human.click.assert_not_called()
        return
    assert result["success"], result
    assert events[:-1] and set(events[:-1]) == {"wheel"}
    assert events[-1] == "publish"
    submit.human.click.assert_called_once()


@pytest.mark.parametrize("mode", ["open", "closed"])
def test_capture_short_lived_success_in_shadow(submit, mode):
    submit.page.set_content(f"""
        <button class="ce-btn bg-red">发布笔记</button>
        <xhs-publish-btn is-publish="true" is-save-draft="true" submit-text="发布" save-text="暂存离开"
            submit-disabled="false" submit-loading="false" save-disabled="false"
            style="display:block;width:680px;height:90px;text-align:center"></xhs-publish-btn>
        <script>
            window.clicks = 0;
            const root = document.querySelector('xhs-publish-btn').attachShadow({{mode:'{mode}'}});
            root.innerHTML = '<button>暂存离开</button>'
                + '<button style="width:120px;height:44px;background:#ff2442;color:white">发布</button>';
            root.querySelector('button:last-child').onclick = () => {{
                clicks++;
                history.pushState(null, '', '/publish/success');
                history.replaceState(null, '', '/publish/publish');
            }};
        </script>
    """)
    result = submit.step7_click_publish_and_wait(max_wait=1)
    assert result["success"] and result["note_url"].endswith("/publish/success")
    assert not result["note_id"]
    assert submit.page.evaluate("clicks") == 1
    submit.human.click.assert_called_once()


def test_disappearing_button_and_editor_text_are_not_confirmation(submit):
    submit.page.set_content("""
        <aside>已发布</aside><div contenteditable="true">发布成功</div>
        <div hidden>发布成功</div><button onclick="this.remove()">发布</button>
    """)
    result = submit.step7_click_publish_and_wait(max_wait=0.3)
    assert not result["success"] and result["submission_uncertain"]
    submit.human.click.assert_called_once()


def test_publish_no_second_click_on_unconfirmed_result(submit):
    submit.page.set_content('<button onclick="window.submitted = (window.submitted || 0) + 1">发布</button>')
    for _ in range(2):
        result = submit.step7_click_publish_and_wait(max_wait=0)
        assert not result["success"] and result["submission_uncertain"]
    assert submit.page.evaluate("window.submitted") == 1
    submit.human.click.assert_called_once()


def test_listener_cleanup_on_partial_setup(submit, monkeypatch):
    page = submit.page
    page.set_content("<button>发布</button>")
    on = page.on
    remove = Mock(wraps=page.remove_listener)

    def register(event, fn):
        if event == "response":
            raise RuntimeError("监听器注册失败")
        on(event, fn)

    monkeypatch.setattr(page, "on", register)
    monkeypatch.setattr(page, "remove_listener", remove)
    result = submit.step7_click_publish_and_wait(max_wait=0)
    assert not result["success"] and not result["submission_uncertain"]
    submit.human.click.assert_not_called()
    assert {call.args[0] for call in remove.call_args_list} == {"framenavigated", "request"}


@pytest.mark.parametrize("case", ["wrong_note", "unchanged", "refreshed", "verification"])
def test_edit_checks_current_document(submit, monkeypatch, case):
    from app.browser import note_components

    page = submit.page
    target = "a" * 24
    body = "内容设置" + ("<div class=slide-verify>验证</div>" if case == "verification" else "")
    page.route("**/publish/update**", lambda route: route.fulfill(content_type="text/html; charset=utf-8", body=body))
    monkeypatch.setattr(note_components, "_EDITOR_READY_TIMEOUT_S", 0.3)
    page.goto(note_components._UPDATE_URL.format(note_id=target))
    if case == "unchanged":
        monkeypatch.setattr(note_components, "_goto_creator", lambda *args: None)
    elif case == "wrong_note":
        monkeypatch.setattr(note_components, "_goto_creator",
                            lambda page, url: page.goto(url.replace(target, "b" * 24)))
    if case == "refreshed":
        note_components.open_update_page(page, 1, target)
    else:
        with pytest.raises(note_components.NoteComponentsError):
            note_components.open_update_page(page, 1, target)


def test_edit_stops_if_target_moves(submit, monkeypatch):
    from app.browser import note_components

    submit.page.set_content("""
        <xhs-publish-btn style="display:block;background:#ff2442;width:120px;height:50px"></xhs-publish-btn>
        <script>document.onclick = () => window.clicked = true</script>
    """)
    monkeypatch.setattr(submit.human, "wait", lambda *args, **kwargs: submit.page.evaluate(
        "document.querySelector('xhs-publish-btn').setAttribute('submit-loading','true')"))
    with pytest.raises(note_components.NoteComponentsError):
        note_components.click_publish(submit.page, submit.human)
    submit.human.click.assert_not_called()
    assert not submit.page.evaluate("window.clicked")


@pytest.mark.parametrize("action,expected", [
    ("history.pushState(null, '', '/login?next=/publish/success')", "登录"),
    ("document.body.innerHTML = '<div class=sso-login-wrapper>登 录</div>'", "登录"),
    ("document.body.innerHTML = '<div role=alert>最多添加10个话题</div>'", "最多添加10个话题"),
])
def test_rejection_is_not_success(submit, action, expected):
    submit.page.set_content(f'<button onclick="{action}">发布</button>')
    result = submit.step7_click_publish_and_wait(max_wait=1)
    assert not result["success"] and expected in result["error"]
    submit.human.click.assert_called_once()


def test_visible_success_toast(submit):
    submit.page.set_content("""
        <div role="status" hidden>发布成功</div>
        <button onclick="setTimeout(()=>document.querySelector('div').hidden=false, 120)">发布</button>
    """)
    result = submit.step7_click_publish_and_wait(max_wait=1)
    assert result["success"] and not result["note_id"]
    submit.human.click.assert_called_once()


def test_only_extract_note_id_from_trusted_paths(submit):
    note_id = "1234567890abcdef12345678"
    extract = submit._extract_note_id_from_url
    assert extract(f"https://www.xiaohongshu.com/explore/{note_id}") == note_id
    assert extract(f"https://creator.xiaohongshu.com/publish/success?noteId={note_id}") == note_id
    assert not extract(f"https://creator.xiaohongshu.com/login?next=/explore/{note_id}")
    assert not extract(f"https://example.com/explore/{note_id}")


def test_ambiguous_closed_shadow_is_never_clicked(submit):
    submit.page.set_content("""
        <xhs-publish-btn style="display:block;height:80px"></xhs-publish-btn>
        <script>
            const root = document.querySelector('xhs-publish-btn').attachShadow({mode:'closed'});
            root.innerHTML = '<style>button{width:120px;height:44px;background:#ff2442;margin:8px}</style>'
                + '<button>删除草稿</button><button>发布</button>';
        </script>
    """)
    assert not submit.step7_click_publish_and_wait(max_wait=0)["success"]
    submit.human.click.assert_not_called()


def test_waits_for_slow_response_without_resubmitting(submit):
    submit.page.set_content("""
        <button>发布</button>
        <script>
            window.clicks = 0;
            document.querySelector('button').onclick = () => {
                clicks++;
                setTimeout(() => history.pushState(null, '', '/publish/success'), 2150);
            };
        </script>
    """)
    assert submit.step7_click_publish_and_wait(max_wait=4)["success"]
    assert submit.page.evaluate("clicks") == 1
    submit.human.click.assert_called_once()


def test_ignore_status_like_text_inside_editor(submit):
    submit.page.set_content("""
        <div class="message-editor" contenteditable="true">发布成功</div>
        <button onclick="history.pushState(null, '', '/publish/success')">发布</button>
    """)
    result = submit.step7_click_publish_and_wait(max_wait=1)
    assert result["success"] and result["note_url"].endswith("/publish/success")
    submit.human.click.assert_called_once()


@pytest.mark.parametrize("attribute", ["submit-disabled", "submit-loading"])
def test_host_state_blocks_red_button(submit, attribute):
    submit.page.set_content(f"""
        <xhs-publish-btn {attribute}="true" style="display:block;height:80px"></xhs-publish-btn>
        <script>
            const root = document.querySelector('xhs-publish-btn').attachShadow({{mode:'closed'}});
            root.innerHTML = '<button style="width:120px;height:44px;background:#ff2442">发布</button>';
        </script>
    """)
    assert not submit.step7_click_publish_and_wait(max_wait=0)["success"]
    submit.human.click.assert_not_called()


@pytest.mark.parametrize("attrs", ["submit-text='暂存离开'", "is-publish='false'"])
def test_wrong_host_action_is_never_clicked(submit, attrs):
    submit.page.set_content(f"""
        <xhs-publish-btn {attrs}><button>发布</button></xhs-publish-btn>
    """)
    assert not submit.step7_click_publish_and_wait(max_wait=0)["success"]
    submit.human.click.assert_not_called()


def test_loading_must_clear_before_submit(submit):
    submit.page.set_content("""
        <xhs-publish-btn submit-disabled="false" submit-loading="true">发布</xhs-publish-btn>
        <script>
            setTimeout(()=>document.querySelector('xhs-publish-btn').setAttribute('submit-loading','false'), 150);
        </script>
    """)
    gate = submit.wait_for_submit_enabled(timeout=3)
    assert gate["ready"] and gate["observed"]["submit_loading"] == "false"


def test_account_restriction_in_fixed_toast(submit):
    submit.page.set_content("""
        <div class="d-new-toast" style="position:fixed" hidden>因违反社区规范禁止发笔记</div>
        <button onclick="document.querySelector('div').hidden=false">发布</button>
    """)
    result = submit.step7_click_publish_and_wait(max_wait=1)
    assert not result["success"] and result["account_restricted"]
    assert "禁止发笔记" in result["error"]
    submit.human.click.assert_called_once()


@pytest.mark.parametrize("success", [True, False])
def test_page_closes_after_submit(submit, success):
    submit.page.set_content("<button>发布</button>")

    def click_then_close(target, **_kwargs):
        target.click()
        if success:
            submit.page.evaluate("history.pushState(null, '', '/publish/success')")
        submit.page.close()
        raise RuntimeError("Target page has been closed")

    submit.human.click = Mock(side_effect=click_then_close)
    result = submit.step7_click_publish_and_wait(max_wait=1)
    assert result["success"] is success
    if not success:
        assert result["submission_uncertain"] and "人工核对" in result["error"]
    submit.human.click.assert_called_once()


@pytest.mark.parametrize("text", ["发布失败，网络异常", "内容审核中"])
def test_no_auto_retry_for_ambiguous_receipt(submit, text):
    submit.page.set_content(f"""
        <div class="d-new-toast" hidden>{text}</div>
        <button onclick="document.querySelector('div').hidden=false">发布</button>
    """)
    result = submit.step7_click_publish_and_wait(max_wait=0.2)
    assert not result["success"] and result["submission_uncertain"]
    assert "人工核对" in result["error"]
    submit.human.click.assert_called_once()


@pytest.mark.parametrize("redirect_first", [True, False])
def test_submit_receipt_identifies_this_note(submit, redirect_first):
    page = submit.page
    api = "https://edith.xiaohongshu.com/web_api/sns/v2/note"
    note_id = "1234567890abcdef12345678"
    page.route(api, lambda route: route.fulfill(
        headers={"Access-Control-Allow-Origin": "*"},
        json={"result": 0, "success": True, "data": {"id": note_id}},
    ))
    page.set_content(f"""
        <button>发布</button>
        <script>
            document.querySelector('button').onclick = () => {{
                {"history.pushState(null, '', '/publish/success');" if redirect_first else ""}
                setTimeout(() => fetch('{api}', {{method:'POST'}}), 120);
            }};
        </script>
    """)
    result = submit.step7_click_publish_and_wait(max_wait=1)
    assert result["success"] and result["note_id"] == note_id
    assert result["note_url"] == f"https://www.xiaohongshu.com/explore/{note_id}"
    submit.human.click.assert_called_once()


def test_unrelated_and_failed_receipts_do_not_confirm_submit(submit):
    page = submit.page
    api = "https://edith.xiaohongshu.com/web_api/sns/v2/note"
    body = {"result": 0, "success": True, "data": {"id": "1234567890abcdef12345678"}}
    responses = [body, body, body, {**body, "success": False}, {**body, "result": 1},
                 {**body, "data": {"id": "abc"}}, body]

    def reply(route):
        index = int(route.request.url.split("?")[-1])
        route.fulfill(status=500 if index == 6 else 200, json=responses[index],
                      headers={"Access-Control-Allow-Origin": "*"})

    page.route("**/web_api/sns/v2/**", reply)
    page.set_content(f"""
        <button>发布</button>
        <script>
            document.querySelector('button').onclick = async () => {{
                const api = '{api}';
                await fetch(api+'?0');
                await fetch(api+'/update?1', {{method:'POST'}});
                await fetch(api.replace('edith.', 'other.')+'?2', {{method:'POST'}});
                for (let i=3; i<=6; i++) await fetch(api+'?'+i, {{method:'POST'}});
                window.finished = true;
            }};
        </script>
    """)
    result = submit.step7_click_publish_and_wait(max_wait=0.7)
    assert page.evaluate("window.finished")
    assert not result["success"] and result["submission_uncertain"]
    submit.human.click.assert_called_once()


@pytest.mark.parametrize("status,result,identifier", [
    (500, 0, "1234567890abcdef12345678"),
    (200, 1, "1234567890abcdef12345678"),
    (200, 0, "unrelated"),
])
def test_invalid_receipt_cannot_supply_id_or_leak_listeners(submit, status, result, identifier):
    page = submit.page
    api = "https://edith.xiaohongshu.com/web_api/sns/v2/note"
    page.route(api, lambda route: route.fulfill(
        status=status, headers={"Access-Control-Allow-Origin": "*"},
        json={"result": result, "success": True, "data": {"id": identifier}},
    ))
    page.set_content(f"""
        <button onclick="fetch('{api}', {{method:'POST'}}).then(
            () => history.pushState(null, '', '/publish/success'))">发布</button>
    """)
    page.on = Mock(wraps=page.on)
    page.remove_listener = Mock(wraps=page.remove_listener)
    response = submit.step7_click_publish_and_wait(max_wait=2)
    assert response["success"] and not response["note_id"]
    for registration in page.on.call_args_list:
        page.remove_listener.assert_any_call(*registration.args)


@pytest.mark.parametrize("navigation", ["history.pushState(null, '', '/publish/success')",
                                        "location.assign('/publish/success')"])
def test_immediate_redirect_after_receipt(submit, navigation):
    page = submit.page
    api = "https://edith.xiaohongshu.com/web_api/sns/v2/note"
    note_id = "1234567890abcdef12345678"
    page.route(api, lambda route: route.fulfill(
        headers={"Access-Control-Allow-Origin": "*"},
        json={"result": 0, "success": True, "data": {"id": note_id}},
    ))
    page.set_content(f"""
        <button>发布</button>
        <script>
            document.querySelector('button').onclick = async () => {{
                const res = await fetch('{api}', {{method:'POST'}});
                if ((await res.json()).success) {navigation};
            }};
        </script>
    """)
    result = submit.step7_click_publish_and_wait(max_wait=2)
    assert result["success"]
    if navigation.startswith("history.") or result["note_id"]:
        assert result["note_id"] == note_id
    else:
        # Chromium 在整页跳转时可能已经销毁响应体，仍保留本次明确的成功页。
        assert result["note_url"].endswith("/publish/success")
    submit.human.click.assert_called_once()
