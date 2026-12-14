"""发布后互动和历史补量都必须分别确认点赞和收藏。"""

from unittest.mock import AsyncMock, Mock

import pytest

from app.http import interaction_backfill_rest as rest
from app.services import browser_jobs_repo as jobs
from app.services import interaction_backfill as backfill
from app.services import matrix_interact as matrix
from tests.rest_helpers import ADMIN_KEY, bearer, make_operator, rest_client, seed_account


def _result(like, collect):
    return {
        "note_id": "n",
        "actions": {
            key: {"status": value} for key, value in (("like", like), ("collect", collect))
            if value is not None
        },
    }


@pytest.fixture(params=[matrix, backfill])
def summarize(request):
    def call(*results):
        targets = [{"note_id": "n"} for _ in results]
        outcome = {"results": results}
        if request.param is matrix:
            return matrix._summarize(targets, [], outcome)
        return backfill._summarize(targets, outcome)

    return call


def test_counts_distinguish_new_and_existing(summarize):
    result = summarize(_result("skipped", "done"), _result("skipped", "skipped"))
    assert result["complete"] == result["handled"] == 2
    assert result["failed"] == 0 and "error" not in result
    assert result["liked"] == result["collected"] == 2
    assert result["action_counts"] == {
        "like": {"done": 0, "skipped": 2, "error": 0},
        "collect": {"done": 1, "skipped": 1, "error": 0},
    }


@pytest.mark.parametrize("failed_action", ["like", "collect"])
@pytest.mark.parametrize("status", ["error", None, "unknown"])
def test_unverified_action_cannot_mark_round_done(summarize, failed_action, status):
    actions = {"like": "done", "collect": "done"}
    actions[failed_action] = status
    result = summarize(_result(**actions), _result("done", "done"))
    assert result["handled"] == 2 and result["complete"] == result["failed"] == 1
    assert result["action_counts"][failed_action]["error"] == 1
    assert sum(result["action_counts"][failed_action].values()) == 2
    assert "部分完成" in result["error"]
    assert len(result["notes"]) == 2


def test_both_actions_absent_is_not_success(summarize):
    result = summarize({"note_id": "n", "error": "note_not_found"})
    assert result["failed"] == 1 and result["complete"] == 0
    assert result["error"]
    assert result["action_counts"]["like"]["error"] == 1
    assert result["action_counts"]["collect"]["error"] == 1


def test_empty_round_is_not_an_action_failure(summarize):
    result = summarize()
    assert result["complete"] == result["failed"] == result["handled"] == 0
    assert "error" not in result
    assert result["action_counts"] == backfill._empty_result()["action_counts"]
    assert all(not sum(c.values()) for c in result["action_counts"].values())


@pytest.mark.parametrize("service", [matrix, backfill])
@pytest.mark.parametrize("like", [None, "done"])
def test_wall_stops_round_and_preserves_action_evidence(monkeypatch, service, like):
    client = Mock()
    client.start.return_value = {"success": True}
    monkeypatch.setattr(service, "SyncClient", Mock(return_value=client))
    entry = _result(like, None)
    wall = {"wall_type": "scan_qr"}
    perform = Mock(return_value=(entry, wall))
    monkeypatch.setattr(service, "_interact_one", perform)
    outcome = service._interact_sync(1, [], [{}, {}])
    perform.assert_called_once()
    assert outcome["wall"] == wall
    assert outcome["results"] == ([entry] if like else [])
    client.stop.assert_called_once()


async def test_poll_partial_preserves_counts_without_raw_diagnostics(monkeypatch):
    entry = _result("error", "done")
    entry.update(error="sensitive-url", forensics={"url": "sensitive-url"})
    result = backfill._summarize([{}], {"results": [entry]})
    result.update(reason="do_not_override", status="done", queue="do_not_override")
    row = {"status": "error", "result": result}
    monkeypatch.setattr(rest, "load_job", AsyncMock(return_value=row))
    view = await rest.get_interaction_backfill_endpoint("job")
    assert view["status"] == "error" and view["reason"] == result["error"]
    assert view["queue"] is None and "sensitive-url" not in str(view)
    assert view["action_counts"]["collect"]["done"] == view["collected"] == 1
    assert view["notes"] == [{"note_id": "n", "like": "error", "collect": "done"}]


async def test_poll_unknown_remains_unknown(monkeypatch):
    row = {"status": "error", "result": {"error": "aborted", "unknown": True, "handled": 3}}
    monkeypatch.setattr(rest, "load_job", AsyncMock(return_value=row))
    view = await rest.get_interaction_backfill_endpoint("job")
    assert view == {"status": "unknown", "reason": "aborted", "queue": None}


async def test_partial_result_survives_job_storage_and_access_check(tmp_path, monkeypatch):
    async with rest_client(tmp_path, monkeypatch) as client:
        account = await seed_account("测试", "user", [{"name": "a1", "value": "x"}])
        await make_operator("other")
        job = await jobs.enqueue(backfill.JOB_KIND, {}, 0, account_id=account)
        result = backfill._summarize([{}], {"results": [_result("skipped", "error")]})
        await jobs._run_inline(job, AsyncMock(return_value=result))
        path = f"/api/interaction-backfills/{job}"
        assert (await client.get(path, headers=bearer("other"))).status_code == 403
        response = await client.get(path, headers=bearer(ADMIN_KEY))
        assert response.status_code == 200
        view = response.json()
        assert view["status"] == "error" and view["failed"] == 1
        assert view["action_counts"]["like"]["skipped"] == 1
        assert view["notes"] == [{"note_id": "n", "like": "skipped", "collect": "error"}]
