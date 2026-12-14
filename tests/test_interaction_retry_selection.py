"""历史补量只重试指定账号仍未成功的动作。"""

from datetime import datetime, timedelta
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import select

import app.core.db as db
from app.models.note_interaction import NoteInteraction
from app.services import interaction_backfill as svc
from tests.test_interaction_backfill import (
    _add_account,
    _add_interaction,
    _add_note,
    _mark_done,
    no_browser,
    wired_db,
)


async def _plan(actor=2, **kwargs):
    async with db.async_session() as session:
        return await svc.plan_round(session, "all", actor_account_id=actor, **kwargs)


async def _rows():
    async with db.async_session() as session:
        return {r.action: r for r in (await session.execute(select(NoteInteraction))).scalars()}


async def test_retry_intersects_actor_errors_and_existing_gates(wired_db, monkeypatch):
    old = datetime.utcnow() - timedelta(days=2)
    for actor in (1, 2, 3):
        await _add_account(actor)
    for note in ("partial", "new", "other", "outside", "fixed", "cooling"):
        await _add_note(1, note)
    await _add_note(1, "private", permission_code=1)
    await _add_note(2, "self")
    await _add_interaction(2, "partial", "collect", "done", old)
    await _add_interaction(3, "other", "like", "error", old)
    await _mark_done(2, "fixed", old)
    for note in ("partial", "outside", "self", "private"):
        await _add_interaction(2, note, "like", "error", old)
    await _add_interaction(2, "cooling", "like", "error")

    ids = ["partial", "new", "other", "fixed", "cooling", "self", "private", "partial"]
    plan = await _plan(retry_note_ids=ids)
    assert [n["note_id"] for n in plan["targets"]] == ["partial"]
    assert plan["targets"][0]["completed_actions"] == ("collect",)
    regular = {n["note_id"]: n for n in (await _plan())["targets"]}
    assert regular["partial"]["completed_actions"] == ("collect",)
    assert "new" in regular and "outside" in regular
    monkeypatch.setattr(svc.settings, "INTERACTION_PAUSED_ACTOR_IDS", "2")
    assert not (await _plan(retry_note_ids=ids))["targets"]


async def test_invalid_retry_scope_never_falls_back_to_all(wired_db, monkeypatch):
    await _add_account(1)
    await _add_account(2)
    await _add_note(1, "candidate")
    await _add_interaction(2, "candidate", status="error", done_at=datetime.utcnow() - timedelta(days=2))
    cookies = AsyncMock(return_value=[])
    monkeypatch.setattr(svc, "load_account_cookies", cookies)
    for invalid in (None, [], "", "candidate", {"candidate": 1}, [" "], ["candidate", 1], ["candidate", ""]):
        if invalid is not None:
            assert not (await _plan(retry_note_ids=invalid))["targets"]
        result = await svc.execute(2, {"scope": "all", "retry_note_ids": invalid})
        assert result.get("error") or not result["picked"]
    cookies.assert_not_awaited()


@pytest.mark.parametrize("prior,missing,prior_state", [
    ("collect", "like", "done"), ("like", "collect", "skipped"),
])
async def test_retry_only_missing_and_preserve_original_evidence(
    wired_db, no_browser, monkeypatch, prior, missing, prior_state
):
    old = datetime.utcnow() - timedelta(days=2)
    await _add_account(1)
    await _add_account(2)
    await _add_note(1, "partial")
    await _add_note(1, "new")
    await _add_interaction(2, "partial", prior, prior_state, old, "original")
    await _add_interaction(2, "partial", missing, "error", old)
    browser = Mock(return_value={"actions": {missing: {"status": "done"}}})
    monkeypatch.setattr(svc, "interact_with_note", browser)
    payload = {"scope": "all", "retry_note_ids": ["partial", "new"]}
    result = await svc.execute(2, payload)
    browser.assert_called_once()
    assert browser.call_args.kwargs["completed_actions"] == (prior,)
    assert browser.call_args.kwargs["note_id"] == "partial"
    assert result["complete"] == 1 and result["action_counts"][prior]["skipped"] == 1
    assert (await svc.execute(2, payload))["picked"] == 0
    browser.assert_called_once()
    # 旧任务的迟到错误不能覆盖任何已成功动作。
    await svc._record_outcome(2, [{"note_id": "partial", "actions": {}, "error": "late"}])
    rows = await _rows()
    assert (rows[prior].status, rows[prior].done_at, rows[prior].detail) == (prior_state, old, "original")
    assert rows[missing].status == "done" and rows[missing].done_at > old


async def test_locate_failure_keeps_completed_action_but_wall_before_open_is_not_handled(
    wired_db, no_browser, monkeypatch
):
    old = datetime.utcnow() - timedelta(days=2)
    await _add_account(1)
    await _add_account(2)
    await _add_note(1, "partial")
    await _add_interaction(2, "partial", "like", "done", old)
    await _add_interaction(2, "partial", "collect", "error", old)
    target = (await _plan())["targets"][0]
    monkeypatch.setattr(svc, "interact_with_note", Mock(side_effect=svc.MatrixInteractError("note_not_found")))
    result = await svc.execute(2, {"scope": "all", "retry_note_ids": ["partial"]})
    assert result["liked"] == 1 and result["collected"] == 0 and result["failed"] == 1
    assert result["notes"][0]["error"] == "note_not_found"
    rows = await _rows()
    assert rows["like"].done_at == old and rows["collect"].done_at > old
    monkeypatch.setattr(svc, "_wall_if_any", lambda *args: {"wall_type": "scan_qr"})
    outcome = svc._interact_sync(2, [], [target])
    assert outcome["wall"] and not outcome["results"]


async def test_verify_only_is_bound_to_the_requested_note_and_missing_action(
    wired_db, no_browser, monkeypatch
):
    old = datetime.utcnow() - timedelta(days=2)
    await _add_account(1)
    await _add_account(2)
    await _add_note(1, "partial")
    await _add_interaction(2, "partial", "like", "error", old)
    await _add_interaction(2, "partial", "collect", "done", old)
    browser = Mock(return_value={"actions": {"like": {"status": "skipped"}}})
    monkeypatch.setattr(svc, "interact_with_note", browser)
    payload = {"scope": "all", "retry_note_ids": ["partial"]}
    for bad in (None, [], {"partial": "like"}, {"partial": ["other"]}, {"partial": []}):
        assert "error" in await svc.execute(2, {**payload, "verify_only": bad})
    browser.assert_not_called()
    result = await svc.execute(2, {**payload, "verify_only": {"partial": ["like", "collect"]}})
    browser.assert_called_once()
    assert browser.call_args.kwargs["completed_actions"] == ("collect",)
    assert browser.call_args.kwargs["verify_only_actions"] == ("like",)
    assert result["complete"] == 1


async def test_internal_retry_scope_requires_same_actor_and_valid_ids(wired_db, monkeypatch):
    plan = AsyncMock(return_value={"targets": [], "reason": "nothing left"})
    monkeypatch.setattr(svc, "plan_round", plan)
    payload = {"scope": "retry", "actor_account_id": 2, "retry_note_ids": ["n"]}
    for invalid in (
        {"scope": "retry", "actor_account_id": 2},
        {"scope": "retry", "retry_note_ids": ["n"]},
        {**payload, "actor_account_id": 3},
        {**payload, "retry_note_ids": None},
    ):
        assert "error" in await svc.execute(2, invalid)
    plan.assert_not_awaited()
    assert (await svc.execute(2, payload))["picked"] == 0
    plan.assert_awaited_once()
    assert plan.await_args.args[1:4] == (svc.SCOPE_NEWCOMER, None, 2)
    assert plan.await_args.kwargs == {"retry_note_ids": ["n"]}
    assert "retry" not in svc.SCOPES
