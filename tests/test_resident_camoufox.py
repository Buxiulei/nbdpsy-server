"""真实 Camoufox 只使用临时 profile、离线页面和虚构账号。"""
from contextlib import ExitStack, suppress
import os
from pathlib import Path
import select
import signal
from tempfile import TemporaryDirectory

import pytest

from app.browser import account_window, sync_client


def _browser_pidfd(driver, profile):
    children = Path(f"/proc/{driver}/task/{driver}/children")
    pid, = [p for p in children.read_text().split()
            if Path(f"/proc/{p}/comm").read_text().strip() == "camoufox-bin"]
    fd = os.pidfd_open(int(pid))
    try:
        argv = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
        if os.fsencode(profile) not in argv or pid not in children.read_text().split():
            raise AssertionError("进程不属于测试 profile，拒绝发送信号")
        return fd
    except BaseException:
        os.close(fd)
        raise


def _cleanup_browser(fd):
    try:
        with suppress(ProcessLookupError):
            signal.pidfd_send_signal(fd, signal.SIGKILL)
    finally:
        os.close(fd)


@pytest.mark.slow
@pytest.mark.parametrize("fault", ["SIGKILL", "SIGSTOP", "driver_stop"])
def test_resident_camoufox_recovers(monkeypatch, tmp_path, fault):
    if not hasattr(os, "pidfd_open") or not Path("/proc/self/task").is_dir():
        pytest.skip("需要 Linux pidfd")
    camoufox = pytest.importorskip("camoufox")
    from camoufox.pkgman import camoufox_path

    try:
        executable = camoufox_path(download_if_missing=False) / "camoufox-bin"
    except FileNotFoundError:
        pytest.skip("需要预装 Camoufox")
    if not executable.is_file():
        pytest.skip("缺少 Camoufox 可执行文件")

    account = -9876
    cookies = [dict(name="mock", value="offline", domain=".example.org", path="/")]
    monkeypatch.setattr(sync_client, "kill_orphans", lambda _: None)
    monkeypatch.setattr(account_window, "PROBE_SECONDS", 4)
    # 固定预装二进制，跳过默认插件下载。浏览器断网，直接装入静态首页。
    monkeypatch.setattr(camoufox, "launch_options", lambda **kwargs: dict(
        executable_path=str(executable), headless=True, offline=True, service_workers="block",
        proxy={"server": "http://127.0.0.1:1"}, env={"HOME": str(tmp_path)},
    ))
    launch = camoufox.NewBrowser
    drivers = []
    browsers = []

    def offline_browser(pw, **kwargs):
        assert Path(kwargs["from_options"]["user_data_dir"]) == profile
        driver = pw._impl_obj._connection._transport._proc.pid
        drivers.append(driver)
        context = launch(pw, **kwargs)
        fd = _browser_pidfd(driver, profile)
        cleanup.callback(_cleanup_browser, fd)
        browsers.append(fd)
        page = context.pages[0]

        def offline_home(url, **options):
            assert url == "https://www.xiaohongshu.com/explore"
            page.set_content(
                '<a class="channel" href="https://www.xiaohongshu.com/user/profile/offline">我</a>',
                **options,
            )

        page.goto = offline_home
        return context

    monkeypatch.setattr(camoufox, "NewBrowser", offline_browser)

    def authorize(account_id, role):
        assert account_id == account and role in ("export", None)
        return "offline", cookies

    def inspect_tab(account_id):
        client = sync_client.SyncClient(account_id, cookies, headless=True)
        try:
            result = client.start()
            assert result["success"] and result["logged_in"], result
            assert len(client.context.pages) == 2
            previous = client.page.title()
            client.page.set_content("<title>离线导出</title>")
            return previous
        finally:
            client.stop()

    def sweep():
        # 同线程排队等上一项任务的完成回调把 pending 清零，再等保活真正完成。
        window = pool.windows[account]
        window.worker.submit(lambda: None).result(timeout=5)
        pool.sweep()
        return window.worker.submit(
            lambda: len(window.owner.context.pages)
        ).result(timeout=30)

    with TemporaryDirectory(dir=tmp_path) as data_dir, ExitStack() as cleanup:
        monkeypatch.setattr(account_window.settings, "DATA_DIR", data_dir)
        profile = sync_client.profile_dir(account)
        assert profile.is_relative_to(data_dir)
        with account_window.resident_windows(account, authorize) as pool:
            assert account_window.run_sync("export", inspect_tab, account) == ""
            assert sweep() == 2
            assert account_window.run_sync("export", inspect_tab, account) == "离线导出"
            fd, = browsers
            victim = fd
            if fault == "driver_stop":
                driver, = drivers
                victim = os.pidfd_open(driver)
                cleanup.callback(os.close, victim)
                parent = Path(f"/proc/{driver}/status").read_text().split("PPid:", 1)[1].split()[0]
                assert int(parent) == os.getpid()
            try:
                signal.pidfd_send_signal(victim, signal.SIGKILL if fault == "SIGKILL" else signal.SIGSTOP)
                assert sweep() == 1  # 只恢复主页，不能重放业务任务。
            finally:
                with suppress(ProcessLookupError):
                    signal.pidfd_send_signal(victim, signal.SIGCONT)
            assert select.select([fd], [], [], 2)[0]
            assert len(set(drivers)) == 2
            assert account_window.run_sync("export", inspect_tab, account) == ""
            assert len(browsers) == 2
            monkeypatch.setattr(account_window, "TAB_SECONDS", 0)
            assert sweep() == 1
            monkeypatch.setattr(account_window, "IDLE_SECONDS", 0)
            pool.sweep()
            assert not pool.windows
        assert all(select.select([fd], [], [], 2)[0] for fd in browsers)
        assert all(not Path(f"/proc/{pid}").exists() for pid in drivers)
