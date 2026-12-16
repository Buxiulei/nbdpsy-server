"""合集和活动 GET 应走账号任务队列。仅使用隔离数据库和模拟浏览器。"""

import asyncio
import time
from unittest.mock import AsyncMock, Mock

import pytest

from app import account_worker
from app.browser.account_window import resident_windows
from app.services import browser_jobs_repo as repo
from app.services import note_components as svc
from tests.rest_helpers import ADMIN_KEY, bearer, get_root_admin, rest_client, seed_account

_COOKIES = [{"name": "a1", "value": "test-only", "domain": ".xiaohongshu.com"}]
_CATALOG = {
    "collections": [{"id": "c", "name": "测试合集"}],
    "activities": [{"id": "a", "name": "测试活动", "desc": ""}],
}


async def test_catalog_queue_roundtrip(tmp_path, monkeypatch):
    browser = Mock()
    monkeypatch.setattr(svc, "SyncClient", browser)
    monkeypatch.setattr(svc, "browser_read_catalog", Mock(return_value=_CATALOG))
    async with rest_client(tmp_path, monkeypatch) as client:
        account = await seed_account("目录号", "catalog", _COOKIES)
        operator = await get_root_admin()
        request = asyncio.create_task(client.get(
            f"/api/accounts/{account}/collections?note_id=n", headers=bearer(ADMIN_KEY)
        ))
        try:
            async with asyncio.timeout(3):
                while not (jobs := await repo.list_dispatchable()):
                    assert not request.done(), "目录 GET 必须交给账号 worker"
                    await asyncio.sleep(0.01)
                browser.assert_not_called()
                job, = jobs
                assert job["account_id"] == account and job["operator_id"] == operator.id
                assert job["kind"] == "note_catalog"
                assert set(job["payload"]) == {"note_id", "start_by"}
                assert job["payload"]["note_id"] == "n" and job["payload"]["start_by"] > time.time()
                with resident_windows(account) as pool:
                    await asyncio.to_thread(
                        account_worker.run_browser_job, repo.current_db_path(), account, job["id"], "worker"
                    )
                    assert set(pool.windows) == {account}
                response = await request
            assert response.json() == {"collections": _CATALOG["collections"], "note_id": "n"}
            browser.return_value.stop.assert_called_once()
        finally:
            if not request.done():
                request.cancel()
                await asyncio.gather(request, return_exceptions=True)


async def test_catalog_inline_mode(tmp_path, monkeypatch):
    browser = Mock()
    monkeypatch.setattr(svc, "SyncClient", browser)
    monkeypatch.setattr(svc, "browser_read_catalog", Mock(return_value=_CATALOG))
    async with rest_client(tmp_path, monkeypatch) as client:
        account = await seed_account("目录号", "catalog", _COOKIES)
        monkeypatch.setenv("NBDPSY_ROLE", "all")
        async with asyncio.timeout(3):
            response = await client.get(
                f"/api/accounts/{account}/activities?note_id=n&keywords=*",
                headers=bearer(ADMIN_KEY),
            )
        assert response.json()["total"] == 1 and response.json()["activities"][0]["id"] == "a"
        browser.assert_called_once()
        assert not await repo.list_dispatchable()


async def test_catalog_does_not_start_after_expiry(monkeypatch):
    browser = Mock()
    cookies = AsyncMock(return_value=_COOKIES)
    monkeypatch.setattr(svc, "SyncClient", browser)
    monkeypatch.setattr(svc, "load_account_cookies", cookies)
    result = await svc.execute_catalog(1, {"note_id": "n", "start_by": time.time() - 1})
    assert "超时" in result["error"]
    cookies.assert_not_awaited()
    # 即使在账号锁或线程池中排队到过期，也不能再启动浏览器。
    assert "超时" in svc._catalog_sync(1, _COOKIES, "n", time.time() - 1)["error"]
    browser.assert_not_called()


async def test_catalog_timeout(tmp_path, monkeypatch):
    monkeypatch.setattr(svc, "_CATALOG_QUEUE_S", 0)
    monkeypatch.setattr(svc, "SyncClient", Mock(side_effect=AssertionError("不能启动浏览器")))
    async with rest_client(tmp_path, monkeypatch) as client:
        account = await seed_account("目录号", "catalog", _COOKIES)
        async with asyncio.timeout(3):
            response = await client.get(
                f"/api/accounts/{account}/collections?note_id=n", headers=bearer(ADMIN_KEY)
            )
        assert response.status_code == 502 and "排队超时" in response.json()["detail"]
        assert not await repo.list_dispatchable()
        svc.SyncClient.assert_not_called()


@pytest.mark.parametrize("claimed", [False, True])
async def test_catalog_cancellation(tmp_path, monkeypatch, claimed):
    monkeypatch.setattr(svc, "SyncClient", Mock(side_effect=AssertionError("不能启动浏览器")))
    async with rest_client(tmp_path, monkeypatch) as client:
        account = await seed_account("目录号", "catalog", _COOKIES)
        request = asyncio.create_task(client.get(
            f"/api/accounts/{account}/collections?note_id=n", headers=bearer(ADMIN_KEY)
        ))
        async with asyncio.timeout(3):
            while not (jobs := await repo.list_dispatchable()):
                assert not request.done()
                await asyncio.sleep(0.01)
            job, = jobs
            if claimed:
                assert await repo.claim_job(job["id"], "worker")
            request.cancel()
            with pytest.raises(asyncio.CancelledError):
                await request
        row = await repo.get_job(job["id"])
        if claimed:
            assert row["status"] == "running"
        else:
            assert row is None


@pytest.mark.parametrize("account, result", [(2, _CATALOG), (1, {"activities": []})])
async def test_catalog_wrong_account(monkeypatch, account, result):
    row = {"account_id": account, "kind": "note_catalog", "status": "done", "result": result}
    monkeypatch.setattr(repo, "get_job", AsyncMock(return_value=row))
    response = await svc._wait_for_catalog("job", 1, time.time() + 10)
    assert "error" in response and "collections" not in response
