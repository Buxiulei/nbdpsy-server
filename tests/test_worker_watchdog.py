"""完全模拟 supervisor、账号进程、Playwright 和独立进程组中的浏览器。"""
import os
import signal
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import worker
from app.browser import profile_guard


@pytest.fixture
def simulated_worker(monkeypatch):
    parents = {100: 10, 200: 100, 300: 200, 301: 201, 201: 101}
    profile = Path("/fake/account_5")
    argv = {
        100: ["python", "-m", "app.account_worker", "--account-id", "5"],
        300: ["camoufox-bin", "-profile", str(profile)],
        301: ["camoufox-bin", "-profile", str(profile)],
    }
    scanned = [(pid, argv[pid].copy()) for pid in (300, 301)]
    events = []
    monkeypatch.setattr(profile_guard, "profile_dir", lambda n: Path(f"/fake/account_{n}"))
    monkeypatch.setattr(profile_guard, "_read_argv", argv.__getitem__)
    monkeypatch.setattr(profile_guard, "_parent_pid", parents.__getitem__)
    monkeypatch.setattr(profile_guard, "iter_camoufox_procs", lambda: scanned)
    monkeypatch.setattr(profile_guard, "os", SimpleNamespace(
        getpid=lambda: 10, path=os.path, sep=os.sep,
        pidfd_open=lambda pid: pid + 1000, close=lambda fd: events.append(("close", fd)),
    ))
    monkeypatch.setattr(profile_guard, "signal", SimpleNamespace(
        SIGKILL=signal.SIGKILL,
        pidfd_send_signal=lambda fd, sig: events.append(("browser", fd, sig)),
    ))
    monkeypatch.setattr(worker, "os", SimpleNamespace(
        getpgid=lambda pid: pid, killpg=lambda pgid, sig: events.append(("group", pgid, sig)),
    ))
    return SimpleNamespace(pid=100, returncode=None), parents, argv, events


def test_worker_watchdog_only_kills_its_browser(simulated_worker):
    proc, _, _, events = simulated_worker
    worker.Supervisor._kill_process_group(proc)
    assert events == [
        ("browser", 1300, signal.SIGKILL),
        ("close", 1300), ("close", 1301),
        ("group", 100, signal.SIGKILL),
    ]


@pytest.mark.parametrize("invalid", ["foreign", "wrong_command", "wrong_account", "stale_pid", "exited"])
def test_worker_watchdog_fails_closed(simulated_worker, invalid):
    proc, parents, argv, events = simulated_worker
    if invalid == "foreign":
        parents[100] = 11
    elif invalid == "wrong_command":
        argv[100][2] = "other.worker"
    elif invalid == "wrong_account":
        argv[300][-1] = "/fake/account_50"
    elif invalid == "stale_pid":
        argv[300][0] = "other-program"
    else:
        proc.returncode = 0
    worker.Supervisor._kill_process_group(proc)
    assert not any(event[0] == "browser" for event in events)
    if proc.returncode is not None:
        assert not events


def test_worker_watchdog_requires_local_lease(simulated_worker, monkeypatch):
    _, parents, _, events = simulated_worker
    parents[200] = 10
    path = Path("/fake/account_5")
    lease = SimpleNamespace(closed=True)
    monkeypatch.setattr(profile_guard, "_leases", {(10, path): lease})
    profile_guard.kill_owned_browser(path)
    assert not any(event[0] == "browser" for event in events)
    lease.closed = False
    profile_guard.kill_owned_browser(path)
    assert [e for e in events if e[0] == "browser"] == [("browser", 1300, signal.SIGKILL)]


def test_worker_watchdog_still_reaps_group_on_lookup_error(simulated_worker, monkeypatch):
    proc, _, _, events = simulated_worker

    def denied(pid):
        raise PermissionError

    monkeypatch.setattr(profile_guard, "_read_argv", denied)
    worker.Supervisor._kill_process_group(proc)
    assert events == [("group", 100, signal.SIGKILL)]
