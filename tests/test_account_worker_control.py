"""真实 account_worker CLI 与继承的本机控制通道，使用临时库和无浏览器的测试任务。"""
import asyncio
import json
import os
from pathlib import Path
import socket
import sys

from app.models.browser_job import BrowserJob


async def test_real_account_worker_protocol(db_factory, tmp_path):
    account_id = 87654321
    url = db_factory.kw["bind"].url
    assert Path(url.database).parent == tmp_path
    jobs = ["offline_1", "offline_2", "offline_3"]
    async with db_factory() as session:
        # 未注册的 kind 会在认领后、进入任何浏览器操作前被拒绝。
        session.add_all([
            BrowserJob(id=job, kind="offline_unknown", account_id=account_id, operator_id=0,
                       payload="{}", status="queued") for job in jobs
        ])
        await session.commit()

    # 从临时目录启动，不加载仓库的 .env，也不依赖 CI 存在 .venv。
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1]),
               DATABASE_URL=str(url), DATA_DIR=str(tmp_path))
    parent, child = socket.socketpair()
    with parent, child:
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "app.account_worker", "--account-id", str(account_id),
            "--db", url.database, "--browser-job-ids", jobs[0], "--control-fd", str(child.fileno()),
            cwd=tmp_path, env=env, pass_fds=(child.fileno(),),
        )
        child.close()
        try:
            reader, writer = await asyncio.open_connection(sock=parent)
            try:
                for i, job in enumerate(jobs):
                    if i:
                        writer.write(json.dumps({"publish": [], "browser": [job]}).encode() + b"\n")
                        await writer.drain()
                    assert await asyncio.wait_for(reader.readline(), timeout=20) == b"READY\n"
                    async with db_factory() as session:
                        row = await session.get(BrowserJob, job)
                        assert row.status == "error" and "offline_unknown" in row.result
                        assert row.claimed_by == f"account_worker:a{account_id}:pid{proc.pid}"
                        if i + 1 < len(jobs):
                            assert (await session.get(BrowserJob, jobs[i + 1])).status == "queued"
            finally:
                writer.close()
                await writer.wait_closed()
            assert await asyncio.wait_for(proc.wait(), timeout=10) == 0
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
