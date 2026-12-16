"""离线测试。拦截所有页面请求，并核对「我」入口的鼠标事件与登录状态来源。"""
import pytest
from playwright.sync_api import sync_playwright

from app.browser.sync_client import SyncClient


USER = "a" * 24
PROFILE = f"https://www.xiaohongshu.com/user/profile/{USER}"
ME = "https://edith.xiaohongshu.com/api/sns/web/v2/user/me"
HOME = f"""
    <meta charset="utf-8">
    <a href="{PROFILE}"><span class="channel">我</span></a>
    <script>
    window.clicks = [];
    document.addEventListener('click', e => {{
        e.preventDefault();
        clicks.push(e.isTrusted);
        history.pushState(null, '', window.redirect || e.target.closest('a').href);
        document.body.insertAdjacentHTML('beforeend', '<span class="user-name">本人</span>');
    }});
    </script>
"""


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as pw, pw.chromium.launch() as instance:
        yield instance


@pytest.fixture
def page(browser):
    with browser.new_context(service_workers="block") as ctx:
        ctx.route("**/*", lambda route: route.fulfill(content_type="text/html", body=HOME))
        yield ctx.new_page()


@pytest.mark.parametrize("nested", [False, True])
def test_profile_uses_visible_me_button(page, nested):
    client = SyncClient(1, [])
    client.page = page
    if nested:
        html = HOME.replace('><span class="channel">我', ' class="channel"><span>我')
        page.route("**/explore", lambda route: route.fulfill(content_type="text/html", body=html))
    requests = []
    page.on("request", lambda req: requests.append(req.url))
    assert client._open_home()["logged_in"]
    result = client.check_login()
    assert result["status"] == "valid" and result["user_info"]["user_id"] == USER
    assert page.evaluate("clicks") == [True]
    assert requests == ["https://www.xiaohongshu.com/explore"]
    assert client._get_user_info(PROFILE)["user_id"] == USER
    assert page.evaluate("clicks") == [True]


@pytest.mark.parametrize("href", [PROFILE.replace(USER, "b" * 24), "https://example.org/" + USER])
def test_profile_rejects_wrong_link(page, href):
    client = SyncClient(1, [])
    client.page = page
    client._open_home()
    page.evaluate("url => document.querySelector('a').href = url", href)
    assert client.check_login()["status"] == "error"
    assert page.evaluate("clicks") == []


def test_profile_stops_on_login_challenge(page):
    client = SyncClient(1, [])
    client.page = page
    client._open_home()
    page.evaluate("window.redirect = '/website-login/captcha'")
    result = client.check_login("b" * 24)
    assert result["status"] == "captcha"
    assert result["user_info"] is None
    assert page.url.endswith("/website-login/captcha")


def test_login_observer_is_one_shot(page):
    client = SyncClient(1, [])
    client.page = page
    # 模拟网页自身的加载行为。探测函数不得额外请求 /user/me。
    html = f"""<meta charset="utf-8"><body><script>fetch('{ME}').then(r => r.json()).then(() => {{
         document.body.innerHTML = '<a href="{PROFILE}"><span class="channel">我</span></a>';
    }})</script></body>"""
    page.route("**/explore", lambda route: route.fulfill(content_type="text/html", body=html))
    page.route(ME, lambda route: route.fulfill(
        headers={"Access-Control-Allow-Origin": "*"}, json={"success": True, "data": {"guest": True}},
    ))
    requests = []
    page.on("request", lambda req: requests.append(req.url))
    assert not client._open_home()["logged_in"]
    assert client.check_login()["status"] == "invalid"
    assert requests.count(ME) == 1
    page.unroute("**/explore")
    client._open_home()
    assert page.evaluate("performance.getEntriesByType('navigation')[0].type") == "reload"
    assert client.check_login()["status"] == "valid"
    assert requests.count(ME) == 1


def test_login_observer_detached_after_failure(page, monkeypatch):
    client = SyncClient(1, [])
    client.page = page
    client._last_detect = {"api_logged_in": True}
    added, removed = [], []
    monkeypatch.setattr(page, "on", lambda event, fn: added.append((event, fn)))
    monkeypatch.setattr(page, "remove_listener", lambda event, fn: removed.append((event, fn)))
    monkeypatch.setattr(page, "goto", lambda *args, **kwargs: pytest.fail("断网"))
    with pytest.raises(pytest.fail.Exception, match="断网"):
        client._open_home()
    assert added and set(added) == set(removed)
    assert client._api_login_status() is None
