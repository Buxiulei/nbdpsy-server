"""同一账号的同步 Playwright 对象始终在同一条线程上创建、检查、使用及关闭。"""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from contextvars import copy_context
from hashlib import sha256
import json
import os
from pathlib import Path
import signal
import sqlite3
import threading
from time import monotonic
from urllib.parse import urlsplit

from loguru import logger

from app.core.config import settings
from app.core.security import decrypt_cookies

IDLE_SECONDS = 20 * 60
TAB_SECONDS = 10 * 60
MAX_TABS = 4  # 包括用于核验身份的主页
PROBE_SECONDS = 8
_local = threading.local()
_pool = None


def authorize_window(db_path, account_id, role):
    """启动、借用、保活前重读账号。仅显式登录检查能重新验证失效的凭据。"""
    with closing(sqlite3.connect(db_path, timeout=settings.SQLITE_BUSY_TIMEOUT)) as conn:
        row = conn.execute(
            "SELECT user_id, login_cookies, status, cookie_status FROM xhs_accounts WHERE id=?",
            (account_id,),
        ).fetchone()
    if (not row or not row[1] or row[2] in ("disabled", "deleted", "restricted")
            or (role != "cookie_check" and row[3] not in ("unknown", "valid"))):
        return None, []
    return row[0], json.loads(decrypt_cookies(row[1]) or "[]")


def current_window():
    return getattr(_local, "window", None)


def _identity(cookies):
    encoded = sorted(json.dumps(c, sort_keys=True) for c in cookies)
    return sha256(json.dumps(encoded).encode()).digest()


def driver_gone(client):
    """同步驱动已退出时调用 page.close 会无限等待已退出的事件循环。"""
    if getattr(client, "_driver_aborted", False) is True:
        return True
    try:
        return client.playwright._impl_obj._connection._dispatcher_fiber.dead is True
    except AttributeError:
        return False


def _interrupt(client, *, driver_only=False):
    # 同步 Playwright 没有公开驱动句柄。只终止本次启动的独立管道，绝不按进程名全局查杀。
    try:
        proc = client.playwright._impl_obj._connection._transport._proc
    except AttributeError:
        return
    try:
        if proc.returncode is not None:
            return
        children = Path(f"/proc/{proc.pid}/task/{proc.pid}/children")
        for child in (() if driver_only else children.read_text().split()):
            fd = os.pidfd_open(int(child))
            try:
                if (Path(f"/proc/{child}/comm").read_text().strip() == "camoufox-bin"
                        and child in children.read_text().split()):
                    signal.pidfd_send_signal(fd, signal.SIGKILL)
                    # 让驱动回报 TargetClosed，避免同步调用在已经退出的 greenlet 上空转。
                    return
            finally:
                os.close(fd)
    except (AttributeError, OSError):
        pass
    try:
        if proc.returncode is None:
            client._driver_aborted = True
            proc.kill()
    except (AttributeError, OSError):
        pass


def abort_browser(account_id):
    pool = _pool
    if pool is None:
        return False
    with pool.lock:
        window = pool.windows.get(account_id)
        if window and window.role == "cookie_check":
            _interrupt(window.owner)
    return True


@contextmanager
def _bounded(client, seconds):
    done = threading.Event()

    def interrupt():
        _interrupt(client)
        if not done.wait(2):
            _interrupt(client, driver_only=True)

    timer = threading.Timer(seconds, interrupt)
    timer.daemon = True
    timer.start()
    try:
        yield
    finally:
        done.set()
        timer.cancel()
        timer.join()


class Window:
    def __init__(self, account_id, authorize):
        self.account_id = account_id
        self.authorize = authorize
        self.worker = ThreadPoolExecutor(1, thread_name_prefix=f"browser-{account_id}")
        self.pending = 0
        self.used = monotonic()
        self.owner = self.home = self.identity = self.user_id = None
        self.tabs = {}
        self.role = None

    def close(self):
        client = self.owner
        self.owner = self.home = self.identity = self.user_id = None
        self.tabs.clear()
        if client:
            with _bounded(client, PROBE_SECONDS):
                client._dispose()

    def _alive(self, page):
        if not page or page.is_closed() or driver_gone(self.owner):
            return False
        try:
            with _bounded(self.owner, PROBE_SECONDS):
                page.wait_for_function("() => !!document.documentElement", timeout=3000).dispose()
            return True
        except Exception:
            return False

    def _launch(self, client):
        # 读写共用上下文。发布及封面校验需要图片，不能继承只读任务的拦图设置。
        client.block_images = False
        client._driver_aborted = False
        self.owner = client
        with _bounded(client, 100):
            result = client._launch()
        if not result.get("success"):
            self.close()
            return result
        self.home = client.page
        self.identity = _identity(client.cookies)
        client.cookies = []
        return result

    def _verify(self, client, expected):
        detect = client._last_detect
        profile = urlsplit(detect.get("profile_url") or "")
        uid = profile.path.rstrip("/").split("/")[-1]
        if expected and uid and expected != uid:
            raise RuntimeError("当前登录账号与任务账号不符")
        self.user_id = expected or uid
        if self.role == "cookie_check":
            return
        if (not detect.get("is_logged_in") or profile.scheme != "https"
                or profile.netloc != "www.xiaohongshu.com" or not uid
                or profile.path.rstrip("/") != "/user/profile/" + uid
                or client._is_captcha()):
            raise RuntimeError("无法核实当前登录账号，请检查登录或验证提示")

    def acquire(self, client):
        try:
            if client.account_id != self.account_id or not client.cookies:
                raise RuntimeError("账号与窗口不匹配或登录态为空")
            expected = None
            if self.authorize:
                expected, latest = self.authorize(self.account_id, self.role)
                if not latest or _identity(latest) != _identity(client.cookies):
                    raise RuntimeError("登录态已变更，请重新获取账号")
            if self.owner and (self.identity != _identity(client.cookies)
                               or self.owner.headless != client.headless
                               or not self._alive(self.home)):
                self.close()
            page, _ = self.tabs.get(self.role, (None, None))
            if page and not self._alive(page):
                self.tabs.pop(self.role, None)
                if not self._alive(self.home):
                    self.close()
            if self.owner is None:
                result = self._launch(client)
                if not result.get("success"):
                    return result
            else:
                client.context = self.owner.context
                client.playwright = self.owner.playwright
                client.page = self.home
                if self.role == "cookie_check":
                    result = client._open_home()
                else:
                    client._last_detect = client._detect_login()
                    result = {"success": True, "logged_in": client._last_detect.get("is_logged_in")}
            self._verify(client, expected)
            if self.role != "cookie_check":
                page, _ = self.tabs.get(self.role, (None, None))
                if page is None:
                    self.trim(reserve=1)
                    page = client.context.new_page()
                client.page = page
                self.tabs[self.role] = page, monotonic()
            client.page.bring_to_front()
            return result
        except Exception:
            self.close()
            raise

    def clipboard_page(self, target):
        """复制用的本地空白页也占用标签配额，不能替换正在编辑的页面。"""
        if not self.owner or target.context is not self.owner.context:
            raise RuntimeError("输入目标不属于当前账号")
        source, _ = self.tabs.get("_clipboard", (None, None))
        if source is None or source.is_closed() or source.url != "about:blank":
            self.tabs.pop("_clipboard", None)
            # 平台登录流程可能已将编辑器切换到新的标签。
            self.tabs[self.role] = target, monotonic()
            self.trim(reserve=1)
            source = target.context.new_page()
        self.tabs["_clipboard"] = source, monotonic()
        return source

    def trim(self, reserve=0):
        if not self.owner:
            return
        with _bounded(self.owner, PROBE_SECONDS):
            self.tabs = {role: (page, used) for role, (page, used) in self.tabs.items()
                         if not page.is_closed() and monotonic() - used < TAB_SECONDS}
            while len(self.tabs) + reserve >= MAX_TABS:
                del self.tabs[min(self.tabs, key=lambda r: self.tabs[r][1])]
            keep = {self.home, *(page for page, _ in self.tabs.values())}
            for page in self.owner.context.pages:
                if page not in keep:
                    page.close()

    def release(self, client):
        if not self.owner:
            return
        if self.role != "cookie_check":
            if getattr(client, "_discard_page", False) or client.page.is_closed():
                self.tabs.pop(self.role, None)
            else:
                # 官方 SSO 有时弹出新标签，保留实际使用的那个。
                self.tabs[self.role] = client.page, monotonic()
        self.owner.page = self.home
        try:
            self.trim()
        except Exception:
            self.close()

    def maintain(self):
        if not self.owner:
            return
        try:
            cookies = []
            if self.authorize:
                expected, cookies = self.authorize(self.account_id, None)
                if (not cookies or self.identity != _identity(cookies)
                        or (expected and self.user_id != expected)):
                    self.close()
                    return
            if self._alive(self.home):
                for role, (page, _) in list(self.tabs.items()):
                    if not self._alive(page):
                        del self.tabs[role]
                if not self.home.is_closed() and not driver_gone(self.owner):
                    self.trim()
                    return
            client = self.owner
            self.close()
            if cookies:
                # 重新授权后只恢复主页。发布、评论和其他业务动作绝不重放。
                client.cookies = cookies
                if self._launch(client).get("success"):
                    self._verify(client, expected)
                    logger.info("账号 {} 已恢复浏览器窗口", self.account_id)
        except Exception:
            self.close()
            logger.warning("账号 {} 窗口已回收，等待下一次授权任务", self.account_id)

    def run(self, role, fn, args, kwargs):
        _local.window = self
        self.role = role
        try:
            return fn(self.account_id, *args, **kwargs)
        finally:
            self.role = None
            del _local.window


class _Pool:
    def __init__(self, account_id, authorize):
        self.account_id = account_id
        self.authorize = authorize
        self.windows = {}
        self.lock = threading.Lock()
        self.stop = threading.Event()

    def _retire(self, window):
        del self.windows[window.account_id]
        window.worker.submit(window.close)
        window.worker.shutdown()

    def submit(self, role, fn, account_id, args, kwargs):
        with self.lock:
            if self.stop.is_set() or self.account_id not in (None, account_id):
                raise RuntimeError("账号任务与当前进程不匹配")
            if account_id not in self.windows:
                if len(self.windows) >= max(1, settings.BROWSER_CONCURRENCY):
                    idle = [w for w in self.windows.values() if not w.pending]
                    if not idle:
                        raise RuntimeError("浏览器窗口均在使用中")
                    self._retire(min(idle, key=lambda w: w.used))
                self.windows[account_id] = Window(account_id, self.authorize)
            window = self.windows[account_id]
            window.pending += 1
            future = window.worker.submit(copy_context().run, window.run, role, fn, args, kwargs)

        def finished(_):
            with self.lock:
                window.pending -= 1
                window.used = monotonic()

        future.add_done_callback(finished)
        return future

    def sweep(self):
        with self.lock:
            for window in list(self.windows.values()):
                if window.pending:
                    continue
                if monotonic() - window.used >= IDLE_SECONDS:
                    self._retire(window)
                else:
                    window.worker.submit(window.maintain)

    def watch(self):
        while not self.stop.wait(60):
            self.sweep()


@contextmanager
def resident_windows(account_id=None, authorize=None):
    global _pool
    if _pool is not None:
        raise RuntimeError("窗口管理器已启动")
    pool = _pool = _Pool(account_id, authorize)
    watcher = threading.Thread(target=pool.watch, daemon=True)
    watcher.start()
    try:
        yield pool
    finally:
        pool.stop.set()
        watcher.join()
        for window in list(pool.windows.values()):
            pool._retire(window)
        _pool = None


def run_sync(role, fn, account_id, *args, **kwargs):
    if _pool is None:
        return fn(account_id, *args, **kwargs)
    return _pool.submit(role, fn, account_id, args, kwargs).result()


async def run_browser(role, fn, account_id, *args, **kwargs):
    if _pool is None:
        return await asyncio.to_thread(fn, account_id, *args, **kwargs)
    return await asyncio.wrap_future(_pool.submit(role, fn, account_id, args, kwargs))
