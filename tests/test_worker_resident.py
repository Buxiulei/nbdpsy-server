"""离线子进程使用实际继承的控制管道，禁止启动真实账号或浏览器。"""
import asyncio
import json
import sys
from datetime import datetime, timedelta

import pytest

import app.worker as worker
from app.models.publish_job import PublishJob
from app.publish.policy import SUBMISSION_UNCERTAIN_ERROR
from app.worker import Supervisor


CHILD = """
import json, socket, sys, time
from pathlib import Path
log = Path(sys.argv[1])
def arg(flag):
    return sys.argv[sys.argv.index(flag) + 1]
with socket.socket(fileno=int(arg("--control-fd"))) as channel:
    stream = channel.makefile("rb")
    jobs = {"browser": arg("--browser-job-ids").split(",")}
    while True:
        with log.open("a") as f:
            print(json.dumps(jobs), file=f)
        if "hang" in jobs["browser"]:
            time.sleep(30)
        if "exit" in jobs["browser"]:
            break
        channel.sendall(b"READY\\n")
        command = stream.readline()
        if not command:
            break
        jobs = json.loads(command)
"""


@pytest.fixture
async def resident(monkeypatch, db_factory, tmp_path):
    spawn = asyncio.create_subprocess_exec
    log = tmp_path / "commands"

    async def launch(*args, **kwargs):
        return await spawn(sys.executable, "-c", CHILD, str(log), *args[3:], **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    monkeypatch.setattr(worker, "_memory_pressure", lambda: False)
    sup = Supervisor(db_factory, max_procs=2, proc_timeout=3, child_grace=1)
    try:
        yield sup, log
    finally:
        await sup._terminate_children()
        await sup._cancel_tasks()
        assert not sup._idle and not sup._procs


async def dispatch(sup, account_id, job, publish_ids=()):
    await sup._spawn_account_worker(account_id, list(publish_ids), [job])
    proc = sup._procs[account_id]
    await asyncio.wait_for(asyncio.gather(*sup._tasks), timeout=4)
    return proc


async def test_dispatch_reuses_same_process_across_batches(resident, monkeypatch):
    sup, log = resident
    sizes = []
    monkeypatch.setattr(sup, "_publish_video_sizes", lambda ids: sizes.append(ids) or [])
    first = await dispatch(sup, 1, "read")
    assert first.returncode is None and not sup._procs
    assert await dispatch(sup, 1, "export", [13]) is first
    assert sizes == [[], [13]]
    assert [json.loads(row) for row in log.read_text().splitlines()] == [
        {"browser": ["read"]}, {"browser": ["export"], "publish": [13]},
    ]
    await sup._terminate_children()
    assert first.returncode == 0


async def test_worker_expires_without_new_jobs(resident, monkeypatch):
    sup, _ = resident
    proc = await dispatch(sup, 1, "read")
    monkeypatch.setattr(worker, "_IDLE_SECONDS", 0)
    await sup.scan_once()
    assert proc.returncode == 0 and not sup._idle


async def test_memory_pressure_and_capacity_reclaim_oldest_idle(resident, monkeypatch):
    sup, _ = resident
    first = await dispatch(sup, 1, "read")
    second = await dispatch(sup, 2, "read")
    assert await dispatch(sup, 1, "reuse") is first
    third = await dispatch(sup, 3, "read")
    assert second.returncode == 0 and first.returncode is None
    assert list(sup._idle) == [1, 3]
    monkeypatch.setattr(worker, "_memory_pressure", lambda: True)
    await sup.scan_once()
    assert first.returncode == 0 and third.returncode is None
    assert list(sup._idle) == [3]


def test_memory_pressure_thresholds(monkeypatch):
    group = "/system.slice/nbdpsy-worker.service"
    files = {
        "/proc/meminfo": "MemAvailable: 10 kB\nMemTotal: 100 kB",
        "/proc/self/cgroup": f"0::{group}\n",
        f"/sys/fs/cgroup{group}/memory.current": str(12 * 1024**3),
    }
    monkeypatch.setattr(worker.Path, "read_text", lambda path: files[str(path)])
    assert not worker._memory_pressure()
    files[f"/sys/fs/cgroup{group}/memory.current"] = str(12 * 1024**3 + 1)
    assert worker._memory_pressure()
    files["/proc/self/cgroup"] = "0::/system.slice/other.service"
    assert not worker._memory_pressure()
    files["/proc/meminfo"] = "MemAvailable: 9 kB\nMemTotal: 100 kB"
    assert worker._memory_pressure()


async def test_active_worker_not_evicted_when_memory_is_low(resident, monkeypatch):
    sup, _ = resident
    proc = await dispatch(sup, 1, "read")
    await sup._spawn_account_worker(1, [], ["hang"])
    sup._child_grace = 0.2
    monkeypatch.setattr(worker, "_memory_pressure", lambda: True)
    await sup._reclaim_idle()
    assert sup._procs[1] is proc and proc.returncode is None
    assert not await sup._spawn_account_worker(1, [], ["second"])
    await sup._terminate_children()
    assert proc.returncode and not sup._procs


async def test_session_cap_applies_to_reused_workers(resident, monkeypatch):
    sup, log = resident
    proc = await dispatch(sup, 1, "read")
    sup._session_cap = 1

    async def at_cap(ids):
        return {1: 1}

    monkeypatch.setattr(sup, "_recent_session_counts", at_cap)
    assert await sup._dispatch_accounts([], [{"id": "next", "account_id": 1}]) == 0
    assert proc.returncode is None and len(log.read_text().splitlines()) == 1


async def test_worker_exit_between_batches_recovers(resident):
    sup, _ = resident
    first = await dispatch(sup, 1, "read")
    first.terminate()
    await first.wait()
    assert await dispatch(sup, 1, "next") is not first
    exited = await dispatch(sup, 1, "exit")
    assert exited.returncode == 0 and not sup._idle and not sup._procs


async def test_shutdown_waits_for_in_flight_work(resident):
    sup, _ = resident
    await sup._spawn_account_worker(1, [], ["read"])
    proc = sup._procs[1]
    sup.request_stop()
    # run() 先停后台服务，任何期间刚好结束的批次都要等到进程真正退出。
    await asyncio.wait_for(asyncio.gather(*sup._tasks), timeout=3)
    assert proc.returncode == 0 and not sup._idle


async def test_spawn_failure_releases_control_socket(resident, monkeypatch):
    sup, _ = resident
    sockets = []
    socketpair = worker.socket.socketpair

    def capture():
        sockets.extend(socketpair())
        return sockets

    async def broken(*args, **kwargs):
        raise OSError("离线模拟派生失败")

    monkeypatch.setattr(worker.socket, "socketpair", capture)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", broken)
    assert not await sup._spawn_account_worker(1, [], ["read"])
    assert len(sockets) == 2 and all(s.fileno() == -1 for s in sockets)
    assert not sup._tasks and not sup._idle and not sup._procs


def publishing(job_id, pid, *, account_id=1, status="publishing"):
    return PublishJob(
        id=job_id, account_id=account_id, title="offline", content="", images_json="[]",
        topics_json="[]", status=status, started_at=datetime.utcnow() - timedelta(hours=2),
        error=f"发布提交待核对（进程 {pid}）",
    )


async def test_batch_timeout_does_not_replay_or_touch_unclaimed_jobs(resident, db_factory):
    sup, log = resident
    proc = await dispatch(sup, 1, "read")
    async with db_factory() as session:
        session.add_all([
            publishing(1, proc.pid), publishing(2, proc.pid, status="pending"),
            publishing(3, proc.pid + 1), publishing(4, proc.pid, account_id=2),
            publishing(5, proc.pid),
        ])
        await session.commit()
    sup._proc_timeout = 0.25
    assert await dispatch(sup, 1, "hang", [1, 2, 3, 4]) is proc
    assert proc.returncode and not sup._idle and not sup._procs
    assert len(log.read_text().splitlines()) == 2
    async with db_factory() as session:
        marker = await session.get(PublishJob, 1)
        assert marker.status == "failed" and marker.error == SUBMISSION_UNCERTAIN_ERROR
        assert (await session.get(PublishJob, 2)).status == "pending"
        for job_id in (3, 4, 5):
            assert (await session.get(PublishJob, job_id)).status == "publishing"


async def test_abandoned_submit_marker_survives_supervisor_restart(db_factory):
    async with db_factory() as session:
        session.add(publishing(1, 123))
        await session.commit()
    assert await Supervisor(db_factory)._recover_stale_publish() == 1
    async with db_factory() as session:
        job = await session.get(PublishJob, 1)
        assert job.status == "failed" and job.error == SUBMISSION_UNCERTAIN_ERROR
