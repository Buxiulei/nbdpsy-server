"""两种发布调度模式共用的超时恢复语句。"""
from datetime import datetime

from sqlalchemy import case, update

from app.models.publish_job import PublishJob
from app.publish.policy import SUBMISSION_UNCERTAIN_ERROR


def stale_publish_update(cutoff: datetime):
    """调用方追加在途排除条件，提交标记和任务状态在同一条 UPDATE 内核对。"""
    submitted = PublishJob.error.startswith("发布提交待核对（进程 ")
    return (
        update(PublishJob)
        .where(PublishJob.status == "publishing", PublishJob.started_at <= cutoff)
        .values(
            status=case((submitted, "failed"), else_="pending"),
            error=case((submitted, SUBMISSION_UNCERTAIN_ERROR), else_=PublishJob.error),
            started_at=None,
        )
    )
