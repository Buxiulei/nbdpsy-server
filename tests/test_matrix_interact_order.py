"""发布后互动在取本轮上限前按发布时间排序。使用临时库和离线浏览器替身。"""

import sqlite3
from datetime import datetime

from app.services import matrix_interact as svc
from app.services.note_ledger import record_published_note
from tests.test_matrix_interact import (
    _add_account, _add_published_job, _note, _payload_of, jobs_db, no_browser,
)


def test_schedule_stores_one_time_per_publication_and_keeps_the_existing_window(jobs_db):
    _add_account(jobs_db, 1, "发布者", "valid", user_id="pub-uid")
    _add_account(jobs_db, 2, "甲", "valid")
    _add_account(jobs_db, 3, "乙", "valid")
    _add_published_job(jobs_db, 20, 1, "先登记")
    _add_published_job(jobs_db, 10, 1, "后登记")
    before = datetime.utcnow()
    jobs = svc.schedule_matrix_interact(jobs_db, 20)
    first = _payload_of(jobs_db, jobs[0])
    assert svc.schedule_matrix_interact(jobs_db, 10) == jobs
    left, right = [_payload_of(jobs_db, job) for job in jobs]
    assert left["not_before"] == first["not_before"]
    assert left["notes"] == right["notes"]
    assert [n["title"] for n in left["notes"]] == ["先登记", "后登记"]
    old, new = [datetime.fromisoformat(n["registered_at"]) for n in left["notes"]]
    assert before <= old <= new <= datetime.utcnow()


async def test_actual_publish_time_wins_before_limit_and_carry_over(jobs_db, no_browser, monkeypatch):
    calls, _, _ = no_browser
    monkeypatch.setattr(svc.settings, "MATRIX_INTERACT_ROUND_LIMIT", 2)
    _add_account(jobs_db, 1, "发布者", "valid", user_id="pub-uid")
    for job_id in [99, 3, 12]:
        _add_published_job(jobs_db, job_id, 1, str(job_id))
    for job_id in [99, 3]:
        assert record_published_note(jobs_db, job_id)
    with sqlite3.connect(jobs_db) as db:
        db.execute("UPDATE publish_jobs SET published_at='2026-12-10 09:00:00'")
        db.execute("UPDATE published_notes SET published_at='2026-12-11 09:00:00'")
        db.execute("UPDATE published_notes SET platform_published_at='2026-12-09 09:00:00' "
                   "WHERE source_publish_job_id=99")
    notes = [dict(_note(str(i), i), registered_at="2026-12-14 09:00:00") for i in [99, 3, 12]]
    result = await svc.execute(2, {"notes": notes})
    assert calls == ["3", "12"]
    assert result["remaining"] == [notes[0]]
    assert _payload_of(jobs_db, result["carry_over_job_id"])["notes"] == [notes[0]]


async def test_registration_fallback_utc_ties_and_unknowns_are_stable(jobs_db, no_browser):
    calls, _, _ = no_browser
    payload = dict(_note("顶层旧篇", 88), registered_at="2026-12-10T08:00:00+08:00")
    payload["notes"] = [
        _note("未知一", 9),
        dict(_note("较新", 2), registered_at="2026-12-10 01:00:00"),
        dict(_note("未知二", 8), registered_at="bad"),
        dict(_note("同刻", 7), registered_at="2026-12-10T00:00:00Z"),
    ]
    await svc.execute(2, payload)
    assert calls == ["较新", "顶层旧篇", "同刻", "未知一", "未知二"]


async def test_newest_first_survives_budget_exhaustion(jobs_db, no_browser, monkeypatch):
    calls, _, _ = no_browser
    monkeypatch.setattr(svc, "ROUND_BUDGET_SECONDS", 0)
    notes = [dict(_note(str(i), i), registered_at=f"2026-12-{i:02d} 12:00:00") for i in [1, 3, 2]]
    result = await svc.execute(2, {"notes": notes})
    assert calls == ["3"]
    assert result["remaining"] == [notes[2], notes[0]]
    assert _payload_of(jobs_db, result["carry_over_job_id"])["notes"] == result["remaining"]


async def test_database_lock_does_not_silently_fall_back_to_queue_order(no_browser, monkeypatch):
    from sqlalchemy.exc import OperationalError

    def locked():
        raise OperationalError("SELECT", {}, sqlite3.OperationalError("database is locked"))

    monkeypatch.setattr(svc, "get_session", locked)
    result = await svc.execute(2, {"notes": [_note("甲", 2), _note("乙", 5)]})
    assert "database is locked" in result["error"]
    assert no_browser[0] == []
