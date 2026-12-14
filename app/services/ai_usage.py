"""AI 用量记账:把每次上游 AI 调用(第一期只有 gpt-image-2 生图)落一行台账。

设计见 NBDpsy 仓 `docs/2026-07-28-LLM用量监控真实现-设计方案.md` §3.2(T5)。
表结构与跨库游标契约见 `app/models/ai_usage_log.py`。

三条纪律:

1. **记账绝不炸主流程**。`record_image_call` 内部把一切异常吞掉打日志——生图这钱已经
   付了,不能因为写台账失败把成品弄丢(沿用 `openai_image._log_usage` 的全防御哲学)。
2. **成功与失败都入账**。在 generate 与 edit 的上游重试结束后记录结果，
   失败行 `success=False` + `error`,张数 0。
   只挂成功分支会让失败调用在监控页凭空消失。
3. **usage 缺失落 NULL,不估算不伪造**。中转实现常不返回 usage(见 `_log_usage`
   注释);对端(NBDpsy)据 NULL 显示「未记录」,若落 0 会被读成"免费"。

一次逻辑上游调用只记一行。429 和超时重试的实际次数由 upstream_attempts 单独记录。
"""

from dataclasses import dataclass
from datetime import timezone
from typing import Any

from loguru import logger
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_session
from app.models.ai_usage_log import AiUsageLog


@dataclass(frozen=True)
class ImageCallMeta:
    """一次生图上游调用的记账元信息(由调用方按**当次实际请求参数**填)。

    `image_quality` 必须取当次请求真正传给上游的值,不能事后读配置——配置会改,
    改完就再也逆推不出历史那批图是什么质量档(账也就对不上了)。
    """

    request_kind: str          # generate(文生图)| edit(锚点法改图)
    model: str
    image_size: str
    image_quality: str
    job_id: str | None = None  # 关联业务任务(生图为 op_images 的 session_id)


def _int_or_none(value: Any) -> int | None:
    """把 usage 字段安全转 int;取不到/不是数返回 None(= 上游未记录)。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value)


def _detail(details: Any, key: str) -> Any:
    """读 usage.input_tokens_details 的某个分项。

    官方 SDK 给的是带属性的对象,中转/旧版本可能拍成普通 dict——两种形态都认,
    取不到返回 None(下游按"未记录"处置)。
    """
    if isinstance(details, dict):
        return details.get(key)
    return getattr(details, key, None)


def extract_image_usage(response: Any) -> dict[str, int | None]:
    """从上游 images 响应里摘出 usage 分项;全防御,取不到的字段一律 None。

    gpt-image-2 的 usage 形态:`input_tokens` / `output_tokens` / `total_tokens` +
    `input_tokens_details.{image_tokens,text_tokens,cached_tokens}`。中转实现常整块
    不返回,此时全 None(如实"未记录")。
    """
    empty: dict[str, int | None] = {
        "input_tokens": None,
        "output_tokens": None,
        "image_input_tokens": None,
        "text_input_tokens": None,
        "cached_input_tokens": None,
    }
    try:
        usage = getattr(response, "usage", None)
        if usage is None:
            return empty
        details = getattr(usage, "input_tokens_details", None)
        return {
            "input_tokens": _int_or_none(getattr(usage, "input_tokens", None)),
            "output_tokens": _int_or_none(getattr(usage, "output_tokens", None)),
            "image_input_tokens": _int_or_none(_detail(details, "image_tokens")),
            "text_input_tokens": _int_or_none(_detail(details, "text_tokens")),
            "cached_input_tokens": _int_or_none(_detail(details, "cached_tokens")),
        }
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"[ai_usage] usage 解析失败(按未记录处理): {type(exc).__name__}")
        return empty


async def record_image_call(
    meta: ImageCallMeta,
    *,
    response: Any = None,
    error_code: str | None = None,
) -> None:
    """落一行生图用量台账，只接收固定错误分类，避免记录上游响应正文。

    `error_code` 非空 = 上游调用失败(`success=False`、张数 0);否则按 `response` 记
    usage 与张数。**本函数不抛异常**——任何写库/解析失败只打日志。
    """
    try:
        failed = error_code is not None
        usage = {} if failed else extract_image_usage(response)
        row = AiUsageLog(
            kind="image",
            model=meta.model,
            request_kind=meta.request_kind,
            image_size=meta.image_size,
            image_quality=meta.image_quality,
            job_id=meta.job_id,
            success=not failed,
            image_count=0 if failed else _response_image_count(response),
            error=error_code,
            **usage,
        )
        async with get_session() as session:
            session.add(row)
            await session.commit()
    except Exception as exc:  # noqa: BLE001 — 记账绝不炸生图主流程
        logger.warning(f"[ai_usage] 用量记账失败(忽略,不影响生图): {type(exc).__name__}")


def _response_image_count(response: Any) -> int:
    """上游本次返回的图片张数;取不到按 0(全防御)。"""
    try:
        return len(getattr(response, "data", None) or [])
    except Exception:  # noqa: BLE001
        return 0


def row_view(row: AiUsageLog) -> dict:
    """把台账行序列化为对外视图(跨库拉取契约)。

    `created_at` 库里存 naive UTC,读回补 `+00:00` 显式偏移(与 publish-jobs 0.14.0
    定的口径一致):数值不变,只把它本就代表的 UTC 标注出来,消除"裸串被当本地时间"
    的歧义——消费方按事件时刻入账,不能读成北京时间。
    """
    return {
        "id": row.id,
        "created_at": (
            row.created_at.replace(tzinfo=timezone.utc).isoformat()
            if row.created_at
            else None
        ),
        "kind": row.kind,
        "model": row.model,
        "request_kind": row.request_kind,
        "input_tokens": row.input_tokens,
        "output_tokens": row.output_tokens,
        "image_input_tokens": row.image_input_tokens,
        "text_input_tokens": row.text_input_tokens,
        "cached_input_tokens": row.cached_input_tokens,
        "image_count": row.image_count,
        "image_size": row.image_size,
        "image_quality": row.image_quality,
        "success": row.success,
        "job_id": row.job_id,
        "error": row.error,
    }


async def list_after(
    session: AsyncSession, *, after_id: int = 0, limit: int = 500
) -> list[AiUsageLog]:
    """按游标取增量行:`id > after_id`,升序,最多 limit 条。

    只吐原始行不做聚合——聚合口径统一留在消费方(NBDpsy)一侧做,两库各算一套必漂移。
    """
    result = await session.execute(
        select(AiUsageLog)
        .where(AiUsageLog.id > after_id)
        .order_by(AiUsageLog.id.asc())
        .limit(limit)
    )
    return list(result.scalars().all())
