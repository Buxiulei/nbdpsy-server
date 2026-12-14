"""ORM 模型包:集中导入全部核心表,使其注册到 app.core.db.Base.metadata。

`import app.models` 即触发全部模型注册,init_db() / 测试 db fixture 的 create_all
以及 Alembic autogenerate(env.py 导入本包)据此感知全部表结构。
"""

from app.models.ai_usage_log import AiUsageLog
from app.models.audience_event import AudienceEvent
from app.models.audience_self_userid import AudienceSelfUserid
from app.models.audience_sync_state import AudienceSyncState
from app.models.browser_job import BrowserJob
from app.models.content_archive import ContentArchive
from app.models.note_deletion import NoteDeletion
from app.models.note_interaction import NoteInteraction
from app.models.note_metric import NoteMetric, NoteMetricDaily
from app.models.operator import Operator, OperatorAccountAccess
from app.models.psych_glossary import PsychGlossary
from app.models.publish_job import PublishJob
from app.models.published_note import PublishedNote
from app.models.retention_run import RetentionRun
from app.models.risk_event import RiskEvent
from app.models.style_profile import StyleProfile, StyleProfileVersion
from app.models.upload_batch import UploadBatch
from app.models.video_asset import VideoAsset
from app.models.video_clip import VideoClip
from app.models.video_job import VideoJob
from app.models.xhs_account import XhsAccount

__all__ = [
    "Operator",
    "OperatorAccountAccess",
    "XhsAccount",
    "PublishJob",
    "BrowserJob",
    "ContentArchive",
    "PublishedNote",
    "NoteDeletion",
    "RetentionRun",
    "NoteInteraction",
    "RiskEvent",
    "NoteMetric",
    "NoteMetricDaily",
    "UploadBatch",
    "VideoAsset",
    "VideoClip",
    "VideoJob",
    "PsychGlossary",
    "StyleProfile",
    "StyleProfileVersion",
    "AiUsageLog",
    "AudienceEvent",
    "AudienceSelfUserid",
    "AudienceSyncState",
]
