"""AI 用量台账模型:每次上游 AI 调用落一行(第一期只有 gpt-image-2 生图)。

设计见 NBDpsy 仓 `docs/2026-07-28-LLM用量监控真实现-设计方案.md` §3.2(T5)。本表是
NBDpsy 管理后台「LLM 监控」页的**跨库数据源**:NBDpsy 侧 scheduler 每 30 分钟带
admin apikey 调 `GET /api/admin/ai-usage?after_id=<游标>` 增量拉走,写进它自己的
`llm_call_logs` 账本并按价目表估算金额。故本表只管**如实记录**,不算钱、不聚合
(两库各算一套口径必然漂移)。

契约要点:

- **自增 id 即跨库游标**:对端按 `id > after_id` 增量拉,故 id 必须单调不复用——
  建表带 `sqlite_autoincrement`(sqlite 默认的 rowid 主键在删掉最大行后会复用该 id,
  会让对端漏拉)。本表只增不删,配合 AUTOINCREMENT 双保险。
- **成功与失败都入账**:失败行 `success=False` + `error`(`image_count=0`)。只记成功
  会让失败在监控页凭空消失,`success`/`error` 两列成死列。
- **`created_at` 存 naive UTC**(与全仓 `datetime.utcnow` 基准一致),REST 读回补
  `+00:00` 显式偏移(见 0.14.0 的口径统一)。
- **token 字段可空 = 上游未返回**(如实"未记录"),绝不用 0 冒充——0 会被对端读成
  "免费",而 NULL 才能触发它的「未记录」标注。
- `kind` 为二期预留(`asr`/`llm`/`tts`…同表加行即可,对端拉取管道零改动)。
"""

from datetime import datetime

from sqlalchemy import DateTime, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base


class AiUsageLog(Base):
    """一次上游 AI 调用的用量记录(成功/失败都有行)。"""

    __tablename__ = "ai_usage_log"
    # 跨库游标依赖 id 单调不复用:sqlite 无此选项时删掉最大行后 rowid 会被复用
    __table_args__ = {"sqlite_autoincrement": True}

    id: Mapped[int] = mapped_column(primary_key=True)
    # 事件时刻(naive UTC;REST 读回带 +00:00)。对端以此为账本 created_at,非拉取时刻
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, index=True
    )
    # 调用大类:image(第一期);二期扩 asr / llm / tts / translate
    kind: Mapped[str] = mapped_column(default="image")
    # 上游模型名(如 gpt-image-2),取当次实际请求值
    model: Mapped[str] = mapped_column()
    # 生图调用形态:generate(文生图)| edit(锚点法改图)
    request_kind: Mapped[str] = mapped_column()

    # ── usage(上游未返回则全 NULL,不估算不伪造)──
    input_tokens: Mapped[int | None] = mapped_column(nullable=True)
    output_tokens: Mapped[int | None] = mapped_column(nullable=True)
    # gpt-image-2 的 input_tokens_details 分项(计价按分项精确算)
    image_input_tokens: Mapped[int | None] = mapped_column(nullable=True)
    text_input_tokens: Mapped[int | None] = mapped_column(nullable=True)
    cached_input_tokens: Mapped[int | None] = mapped_column(nullable=True)

    # 上游本次返回的图片张数(失败为 0)
    image_count: Mapped[int] = mapped_column(default=0)
    # 当次请求实际用的尺寸与质量档(不是读配置当时值——配置会改,账要能追溯)
    image_size: Mapped[str | None] = mapped_column(nullable=True)
    image_quality: Mapped[str | None] = mapped_column(nullable=True)

    success: Mapped[bool] = mapped_column(default=False)
    # 关联业务任务(生图为 op_images 的 session_id);无上下文时为 NULL
    job_id: Mapped[str | None] = mapped_column(nullable=True)
    # 失败分类，不保存可能含提示词或凭据的原始异常
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
