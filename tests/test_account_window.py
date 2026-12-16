"""跨任务、跨事件循环的账号窗口契约，不使用真实账号或网络。"""
import asyncio
from contextvars import ContextVar
import threading
from unittest.mock import Mock

import pytest

from app.browser import account_window as aw
from app.browser.sync_client import SyncClient

COOKIES = [{"name": "test", "value": "first"}]
trace = ContextVar("trace", default=None)


class Page:
    def __init__(self):
        self.closed = False
        self.hung = False

    def is_closed(self):
        return self.closed

    def close(self):
        self.closed = True

    def wait_for_function(self, *args, **kwargs):
        if self.hung:
            raise TimeoutError
        return Mock()

    def bring_to_front(self):
        assert not self.closed


class Context:
    def __init__(self, account_id):
        self.account_id = account_id
        self.created = []
        self.thread = threading.get_ident()

    @property
    def pages(self):
        return [p for p in self.created if not p.closed]

    def new_page(self):
        assert self.thread == threading.get_ident()
        page = Page()
        self.created.append(page)
        return page

    def close(self):
        assert self.thread == threading.get_ident()
        for page in self.pages:
            page.close()


@pytest.fixture
def launches(monkeypatch):
    contexts = []

    def detect(self):
        return {"is_logged_in": True, "profile_url":
                f"https://www.xiaohongshu.com/user/profile/{self.context.account_id}"}

    def launch(self):
        assert aw.current_window() is not None or self._window is not None
        self.context = Context(self.account_id)
        contexts.append(self.context)
        self.page = self.context.new_page()
        self._last_detect = detect(self)
        return {"success": True, "logged_in": True}

    monkeypatch.setattr(SyncClient, "_launch", launch)
    monkeypatch.setattr(SyncClient, "_detect_login", detect)
    monkeypatch.setattr(SyncClient, "_is_captcha", lambda self: False)
    return contexts


def authorize(account, role):
    return str(account), COOKIES


def borrow(account, cookies=COOKIES, *, popup=False):
    client = SyncClient(account, cookies)
    try:
        if not client.start().get("success"):
            return None
        assert len(client.context.pages) <= aw.MAX_TABS
        if popup:
            client.page = client.context.new_page()
            client.context.new_page()  # 非目标弹窗
        return client.context.thread, client.page, trace.get()
    finally:
        client.stop()


def sweep(pool, account=1):
    pool.sweep()
    if account in pool.windows:
        pool.windows[account].worker.submit(lambda: None).result(timeout=3)


def test_reuse(launches):
    with aw.resident_windows(1, authorize) as pool:
        first = asyncio.run(aw.run_browser("export", borrow, 1))
        assert asyncio.run(aw.run_browser("export", borrow, 1)) == first
        token = trace.set("callback")
        try:
            thread, page, value = aw.run_sync("publish", borrow, 1)
        finally:
            trace.reset(token)
        assert thread == first[0] != threading.get_ident()
        assert page is not first[1] and value == "callback"
        assert aw.run_sync("export", borrow, 1) == first
        assert len(launches) == 1
        with pytest.raises(RuntimeError):
            aw.run_sync("export", borrow, 2)
        assert len(pool.windows) == 1
    assert not launches[0].pages


def test_recovery(launches):
    with aw.resident_windows(1, authorize) as pool:
        first = aw.run_sync("export", borrow, 1)
        first[1].close()
        assert aw.run_sync("export", borrow, 1)[1] is not first[1]
        assert len(launches) == 1
        pool.windows[1].home.hung = True
        sweep(pool)
        assert not launches[0].pages and len(launches[1].pages) == 1
        pool.windows[1].home.close()
        sweep(pool)
        assert len(launches) == 3 and len(launches[-1].pages) == 1
        assert not pool.windows[1].tabs


def test_credential_rotation(launches):
    auth = Mock(return_value=("1", COOKIES))
    with aw.resident_windows(1, auth) as pool:
        assert aw.run_sync("export", borrow, 1)
        changed = [{"name": "test", "value": "second"}]
        auth.return_value = "1", changed
        assert aw.run_sync("export", borrow, 1) is None
        assert not launches[0].pages
        assert aw.run_sync("export", borrow, 1, changed)
        auth.return_value = "2", changed
        sweep(pool)
        assert not launches[1].pages
        assert aw.run_sync("export", borrow, 1, changed) is None
        assert not launches[2].pages


def test_guards(launches):
    auth = Mock(return_value=("1", COOKIES))
    with aw.resident_windows(1, auth):
        assert aw.run_sync("export", borrow, 1)
        assert aw.run_sync("export", borrow, 1, []) is None
        assert not launches[0].pages
        assert aw.run_sync("export", borrow, 1)
        auth.side_effect = RuntimeError
        assert aw.run_sync("export", borrow, 1) is None
        assert not launches[1].pages


def test_idle_reap(launches):
    with aw.resident_windows(1, authorize) as pool:
        pages = [aw.run_sync(role, borrow, 1)[1] for role in
                 ("export", "comments", "publish", "editor", "media")]
        assert [p.closed for p in pages] == [True, True, False, False, False]
        window = pool.windows[1]
        window.tabs["media"] = pages[-1], aw.monotonic() - aw.TAB_SECONDS
        sweep(pool)
        assert pages[-1].closed and not window.home.closed
        window.used -= aw.IDLE_SECONDS
        sweep(pool)
        assert not launches[0].pages and not pool.windows


def test_popup_cleanup(launches):
    with aw.resident_windows(1, authorize):
        first = aw.run_sync("publish", borrow, 1, popup=True)
        assert len(launches[0].pages) == 2
        assert aw.run_sync("publish", borrow, 1) == first


def test_account_limit(launches, monkeypatch):
    monkeypatch.setattr(aw.settings, "BROWSER_CONCURRENCY", 2)
    with aw.resident_windows(authorize=authorize) as pool:
        first = aw.run_sync("export", borrow, 1)
        second = aw.run_sync("export", borrow, 2)
        assert aw.run_sync("export", borrow, 1) == first
        aw.run_sync("export", borrow, 3)
        assert second[1].closed and not first[1].closed
        assert set(pool.windows) == {1, 3}
