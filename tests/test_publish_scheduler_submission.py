"""单进程发布的提交标记、异常收尾和重启恢复。仅使用临时数据库。"""
from datetime import datetime, timedelta

import pytest

from app import account_worker
from app.browser import sync_client
from app.browser.account_window import resident_windows
from app.core import db
from app.core.config import settings
from app.models.publish_job import PublishJob
from app.publish.policy import SUBMISSION_UNCERTAIN_ERROR
from app.publish.scheduler import PublishScheduler


@pytest.mark.parametrize("outcome", ["publish_raises", "finish_raises", "success", "not_clicked"])
async def test_runner_submission_guard(db_factory, monkeypatch, tmp_path, outcome):
    monkeypatch.setattr(db, "engine", db_factory.kw["bind"])
    monkeypatch.setattr(settings, "UPLOAD_DIR", str(tmp_path))
    async with db_factory() as session:
        job = PublishJob(account_id=75, title="离线", content="", images_json="[]",
                         topics_json="[]", video_path="offline.mp4")
        session.add(job)
        await session.commit()
    scheduler = PublishScheduler(db_factory)
    seen = []

    def publish(*args, **kwargs):
        sync_client.before_publish.get()()
        marked = account_worker._load_publish_job(db.engine.url.database, job.id)
        seen.append((marked["status"], marked["error"]))
        if outcome == "publish_raises":
            raise RuntimeError("发布后浏览器退出")
        if outcome == "not_clicked":
            return sync_client.PublishResult(success=False, error="未找到发布按钮，未点击")
        return sync_client.PublishResult(success=True, note_id="offline")

    if outcome == "finish_raises":
        async def finish(*args):
            raise RuntimeError("落库失败")

        monkeypatch.setattr(scheduler, "finish", finish)
    monkeypatch.setattr(sync_client, "publish_once", publish)
    with resident_windows(job.account_id):
        await scheduler._publish_runner(job.id)
    assert not scheduler._in_flight
    assert sync_client.before_publish.get() is None
    assert seen == [("publishing", account_worker._submission_marker())]
    async with db_factory() as session:
        row = await session.get(PublishJob, job.id)
        if outcome == "success":
            assert (row.status, row.note_id, row.error) == ("published", "offline", None)
        elif outcome == "not_clicked":
            assert (row.status, row.retries) == ("pending", 1)
        else:
            assert (row.status, row.error) == ("failed", SUBMISSION_UNCERTAIN_ERROR)
            assert row.retries == 0 and row.next_retry_at is None


async def test_recovery_only_requeues_before_submission(db_factory):
    scheduler = PublishScheduler(db_factory)
    stale = datetime.utcnow() - timedelta(seconds=settings.PUBLISH_JOB_TIMEOUT + 5)
    marker = "发布提交待核对（进程 98765）"
    async with db_factory() as session:
        jobs = [
            PublishJob(account_id=76, title="离线", content="", images_json="[]",
                       topics_json="[]", status="publishing", started_at=started, error=error)
            for started, error in [(stale, marker), (stale, "上传失败"), (stale, marker),
                                   (datetime.utcnow(), marker)]
        ]
        session.add_all(jobs)
        await session.commit()
    scheduler._in_flight.add(jobs[2].id)
    assert await scheduler.recover_stale() == 2
    assert await scheduler.scan_once() == [jobs[1].id]
    async with db_factory() as session:
        rows = [await session.get(PublishJob, job.id) for job in jobs]
        assert (rows[0].status, rows[0].error) == ("failed", SUBMISSION_UNCERTAIN_ERROR)
        assert rows[0].started_at is None and rows[0].retries == 0
        assert (rows[1].status, rows[1].error) == ("pending", "上传失败")
        assert all((row.status, row.error) == ("publishing", marker) for row in rows[2:])
