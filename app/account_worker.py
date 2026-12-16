"""账号子进程:一个账号串行执行任务，受 supervisor 管理时跨批次保留窗口。

CLI 契约(supervisor 派生调用)::

    python -m app.account_worker --account-id N [--publish-job-ids 1,2] \
        [--browser-job-ids h1,h2] [--db data/nbdpsy.db] [--control-fd N]

同进程串行:先发布任务(按 id 升序)后 browser jobs。每账号独立 OS 进程 + 独立
Camoufox 会话。未传控制连接时只执行一批。发布前另有去水印闸
(``dewatermark_all``,每张图做一次非整数
缩小 0.855 + PNG 重编码),任一张失败即整任务失败,绝不发未去水印的图。

台账纪律(全部 sqlite3 短事务,WAL 并发安全):
- publish 认领 = 乐观 ``UPDATE status pending->publishing``(rowcount=1 才算领到);
- browser job 认领 = ``browser_jobs_repo.claim_job_sync``(同款乐观 UPDATE);
- 发布终态语义 = ``app.publish.policy.decide_finish``(与 scheduler.finish 逐字节同源);
- 发布前冷却/日上限门:不满足 → 顺延 ``next_retry_at = now + uniform(MIN, MAX)`` 秒,
  不递增 retries、不执行;
- browser job 在跑期间心跳线程 300s touch ``heartbeat_at``(僵死判定 900s 归 supervisor);
- 进程退出码恒 0(个别 job 失败记录在台账行);任何异常兜底写终态,绝不留
  running/publishing 悬挂。发布进入提交阶段后结果不明的任务留给人工核对。
"""

import argparse
import asyncio
import json
import os
import random
import shutil
import socket
import sqlite3
import sys
import threading
from contextlib import ExitStack, closing
from functools import partial
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Optional

from loguru import logger

from app.browser import sync_client
from app.browser.account_window import authorize_window, resident_windows, run_sync
from app.browser.images import materialize_images
from app.core.config import settings
from app.core.security import decrypt_cookies
from app.imagegen.postprocess import dewatermark_all
from app.publish.policy import (
    SUBMISSION_UNCERTAIN_ERROR, cooldown_remaining_s, daily_cap_reached, decide_finish,
)

# browser job 在跑心跳周期(秒);supervisor 侧僵死判定阈值 900s,300s 留足 3 次机会
HEARTBEAT_INTERVAL_S = 300


def _browser_jobs_repo():
    """延迟导入 browser_jobs_repo(与 Agent A 并行开发,按契约签名调用)。

    函数内 import:测试可向 ``sys.modules`` 注入桩模块,不依赖真实现、不起浏览器。
    """
    from app.services import browser_jobs_repo

    return browser_jobs_repo


# ─────────────────────────── sqlite3 基础 ───────────────────────────


def _connect(db_path: str) -> sqlite3.Connection:
    """开一条短事务连接(busy_timeout 防并发写锁竞争立即报错)。"""
    conn = sqlite3.connect(db_path, timeout=settings.SQLITE_BUSY_TIMEOUT)
    conn.row_factory = sqlite3.Row
    return conn


def _fmt_dt(dt: datetime) -> str:
    """naive UTC datetime → SQLAlchemy sqlite 同款存储格式("YYYY-MM-DD HH:MM:SS.ffffff")。"""
    return dt.isoformat(sep=" ")


def _parse_dt(raw: Optional[str]) -> Optional[datetime]:
    """存储格式 → naive UTC datetime;空值 → None。"""
    if not raw:
        return None
    return datetime.fromisoformat(raw)


# ─────────────────────────── publish 侧 ───────────────────────────


def _load_publish_job(db_path: str, job_id: int) -> Optional[dict]:
    """回读一条 publish_jobs 行(dict);不存在 → None。"""
    with closing(_connect(db_path)) as conn:
        row = conn.execute(
            "SELECT * FROM publish_jobs WHERE id = ?", (job_id,)
        ).fetchone()
    return dict(row) if row is not None else None


def _load_account_cookies(db_path: str, account_id: int) -> list[dict]:
    """读账号加密 cookie 并解密回列表(语义 = scheduler._decrypt_account_cookies)。

    后台发布无 operator 上下文,不走 cookie_service 鉴权,直接解密(账号能被派发布
    本身即代表已授权)。空/无 cookie → []。
    """
    with closing(_connect(db_path)) as conn:
        row = conn.execute(
            "SELECT login_cookies FROM xhs_accounts WHERE id = ?", (account_id,)
        ).fetchone()
    if row is None or not row["login_cookies"]:
        return []
    plaintext = decrypt_cookies(row["login_cookies"])
    if not plaintext:
        return []
    return json.loads(plaintext)


def _publish_gate(db_path: str, account_id: int, job_id: int, prefix: str) -> bool:
    """发布前冷却/日上限门(契约:不满足 → 顺延、不递增 retries、不执行)。

    - 冷却:该号最近一条 published/publishing 的 started_at(自排除本 job),间隔现抽
      ``uniform(PUBLISH_MIN_INTERVAL_MIN, PUBLISH_MIN_INTERVAL_MAX)``(抖动化防节律指纹);
    - 日上限:当日(UTC 自然日)已 published 数达 ``PUBLISH_DAILY_CAP``;
    - 任一不满足:``next_retry_at = now + uniform(MIN, MAX)`` 顺延(保持 pending,
      下批派发再捞),返回 False 不执行。
    """
    now = datetime.utcnow()
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    with closing(_connect(db_path)) as conn:
        row = conn.execute(
            "SELECT started_at FROM publish_jobs"
            " WHERE account_id = ? AND status IN ('published', 'publishing')"
            " AND started_at IS NOT NULL AND id != ?"
            " ORDER BY started_at DESC LIMIT 1",
            (account_id, job_id),
        ).fetchone()
        last_started = _parse_dt(row["started_at"]) if row is not None else None
        published_today = conn.execute(
            "SELECT COUNT(*) FROM publish_jobs"
            " WHERE account_id = ? AND status = 'published' AND started_at >= ?",
            (account_id, _fmt_dt(today_start)),
        ).fetchone()[0]

    interval = random.uniform(
        settings.PUBLISH_MIN_INTERVAL_MIN, settings.PUBLISH_MIN_INTERVAL_MAX
    )
    remaining = cooldown_remaining_s(last_started, now, interval)
    cap_hit = daily_cap_reached(published_today, settings.PUBLISH_DAILY_CAP)
    if remaining <= 0 and not cap_hit:
        return True

    # 顺延:保持 pending、只推 next_retry_at,retries 不动
    delay = random.uniform(
        settings.PUBLISH_MIN_INTERVAL_MIN, settings.PUBLISH_MIN_INTERVAL_MAX
    )
    with closing(_connect(db_path)) as conn:
        conn.execute(
            "UPDATE publish_jobs SET next_retry_at = ?"
            " WHERE id = ? AND status = 'pending'",
            (_fmt_dt(now + timedelta(seconds=delay)), job_id),
        )
        conn.commit()
    logger.info(
        "{} publish job {} 冷却/日上限未满足(冷却剩余 {:.0f}s, 当日已发 {}),顺延 {:.0f}s",
        prefix, job_id, max(remaining, 0.0), published_today, delay,
    )
    return False


def _claim_publish(db_path: str, job_id: int, now: datetime) -> bool:
    """乐观认领:``UPDATE ... SET publishing WHERE status='pending'``,rowcount=1 才算领到。"""
    with closing(_connect(db_path)) as conn:
        cur = conn.execute(
            "UPDATE publish_jobs SET status = 'publishing', started_at = ?"
            " WHERE id = ? AND status = 'pending'",
            (_fmt_dt(now), job_id),
        )
        conn.commit()
        return cur.rowcount == 1


def _apply_publish_decision(
    db_path: str,
    job_id: int,
    decision: dict,
    note_id: str = "",
    note_url: str = "",
    result_json: str | None = None,
) -> None:
    """把 decide_finish 裁决落库(C1 守卫:仅 status='publishing' 可落,防越权覆盖)。"""
    now = datetime.utcnow()
    with closing(_connect(db_path)) as conn:
        if decision["status"] == "published":
            # 成功:回填 note、清 error;started_at 保留(冷却门的历史依据)
            conn.execute(
                "UPDATE publish_jobs SET status = 'published', note_id = ?,"
                " note_url = ?, error = NULL, result_json = ?"
                " WHERE id = ? AND status = 'publishing'",
                (note_id, note_url, result_json, job_id),
            )
            conn.commit()  # 终态先落定,再事后归档(归档失败不回滚发布)
            # 内容资产库:发布成功自动归档(幂等 + 绝不抛错阻断)。
            from app.services.content_archive import archive_published_job
            archive_published_job(db_path, job_id)
            # 矩阵互动:给矩阵内其余账号登记窗口内随机时刻的互动任务(幂等 + 绝不抛错阻断)。
            from app.services.matrix_interact import schedule_matrix_interact
            schedule_matrix_interact(db_path, job_id)
            # 发布后自动评论已摘除(2026-08-04 运营裁定:自动互动只点赞+收藏)——
            # schedule_note_comments 保留为模块能力,手工评论走 note-comments REST。
            # 发布笔记永久台账:T0 当场落行(纯 DB,内容侧字段全写死),再登记 T1 同步去
            # 补 note_id。**顺序不能颠倒**——台账行必须先于同步存在,否则同步回来的数据
            # 没有落点。两步都幂等 + 绝不抛错阻断;笔记进列表有延迟,T1 补不到留 pending_id
            # 交给定时同步,不重试。
            from app.services.note_ledger import (
                record_published_note,
                schedule_note_ledger_sync,
            )
            record_published_note(db_path, job_id)
            schedule_note_ledger_sync(db_path, job_id)
        elif decision["status"] == "pending":
            # 排重试:retries 递增 + next_retry_at 排期 + 回 pending
            next_retry = now + timedelta(seconds=decision["next_retry_delta_s"])
            conn.execute(
                "UPDATE publish_jobs SET status = 'pending', started_at = NULL,"
                " error = ?, retries = retries + 1, next_retry_at = ?"
                " WHERE id = ? AND status = 'publishing'",
                (decision["error"], _fmt_dt(next_retry), job_id),
            )
        else:
            # 终态 failed(need_manual_login / account_restricted / 重试耗尽)
            conn.execute(
                "UPDATE publish_jobs SET status = 'failed', started_at = NULL,"
                " error = ? WHERE id = ? AND status = 'publishing'",
                (decision["error"], job_id),
            )
        conn.commit()


def _submission_marker():
    return f"发布提交待核对（进程 {os.getpid()}）"


def _mark_submitting(db_path, account_id, job_id):
    # 按下发布按钮前先持久化。即使被看门狗终止，下一批也不能再点一次。
    with closing(_connect(db_path)) as conn:
        cur = conn.execute(
            "UPDATE publish_jobs SET error=? WHERE id=? AND account_id=? AND status='publishing'",
            (_submission_marker(), job_id, account_id),
        )
        if cur.rowcount != 1:
            raise RuntimeError("发布任务已不属于该账号或状态已改变")
        conn.commit()


def _requeue_if_hanging(db_path: str, job_id: int, prefix: str) -> None:
    """入口 finally 兜底。提交结果未知时转人工核对，其余悬挂任务可重试。

    正常路径 ``_apply_publish_decision`` 已把状态改走,这里的 UPDATE 命不中(rowcount=0)
    即 no-op;命中说明前面全挂了,按首档重试延迟(带 0.8~1.5 抖动)排期,绝不留悬挂。
    """
    delays = settings.retry_delays
    delay = (delays[0] if delays else 60) * random.uniform(0.8, 1.5)
    next_retry = datetime.utcnow() + timedelta(seconds=delay)
    with closing(_connect(db_path)) as conn:
        conn.execute(
            "UPDATE publish_jobs SET status='failed', error=?"
            " WHERE id=? AND status='publishing' AND error=?",
            (SUBMISSION_UNCERTAIN_ERROR, job_id, _submission_marker()),
        )
        cur = conn.execute(
            "UPDATE publish_jobs SET status = 'pending', started_at = NULL,"
            " next_retry_at = ? WHERE id = ? AND status = 'publishing'",
            (_fmt_dt(next_retry), job_id),
        )
        conn.commit()
    if cur.rowcount == 1:
        logger.warning(
            "{} publish job {} 落库路径全挂,finally 兜底归位 pending(next_retry {:.0f}s 后)",
            prefix, job_id, delay,
        )


def _execute_publish(db_path: str, account_id: int, job: dict):
    """物料化图片 + 去水印闸 + 通过账号窗口调用 ``sync_client.publish_once``。

    临时物料目录发布结束(无论成败)清理。返回 ``PublishResult``。

    视频任务(``video_path`` 非空)与播客任务(``audio_path`` 非空)**整条图片管线都
    跳过**:媒体是服务器侧现成文件,既不需要下载/解码物料化,也不需要去水印(那是给
    生图管线用的)。
    """
    cookies = _load_account_cookies(db_path, account_id)
    raw_images = json.loads(job["images_json"] or "[]")
    topics = json.loads(job["topics_json"] or "[]")
    # 正文末尾 @ 的账号:默认值早在建 job 时就落库了,这里只照读。老库没跑迁移时
    # SELECT * 出来没有这一列 → .get 兜底成 None → 不 @,与上线前逐字节一致。
    mentions = json.loads(job.get("mentions_json") or "[]")
    # 老库没跑迁移时 SELECT * 出来没有这一列 → .get 兜底成 None,与"图文任务"同义。
    video_path = job.get("video_path") or None
    audio_path = job.get("audio_path") or None
    cover_path = job.get("cover_path") or None
    workdir = Path(settings.UPLOAD_DIR) / f"job_{job['id']}"
    token = sync_client.before_publish.set(partial(_mark_submitting, db_path, account_id, job["id"]))
    try:
        if video_path or audio_path:
            image_paths = []
        else:
            image_paths = [str(p) for p in materialize_images(raw_images, workdir)]
            # fail-closed 去水印闸:生图侧的去水印只在生图那一刻跑,而发布任务存的是图片字节
            # 快照,判断不了"这张是否已清洗"→ 统一重做,任一张失败即抛异常整任务失败(交外层
            # decide_finish 落 error 排重试),绝不用原图发。
            # 同进程此刻绝无运行中的事件循环:publish 批全程 sync,browser job 的 asyncio.run
            # 严格排在所有 publish job 之后(见 main()),故 asyncio.run 安全。
            image_paths = asyncio.run(dewatermark_all(image_paths))
        # 三组件(值全空 = 不设置,发布链路跳过组件那一步)。job 是 SELECT * 出来的整行,
        # 没跑迁移的库里没有这三列 → .get 兜底成 None,与"不设置"同义。
        # ⚠️ 播客任务的 collection_id 列存的是**播客合集名称**(列级多态,见
        # app/models/publish_job.py),它单独走 podcast_collection 参数,绝不能喂给
        # 按 hex id 找笔记合集的组件链路 —— 那会拿名字去匹配 id,静默设不上。
        components = {
            field: (None if audio_path and field == "collection_id" else job.get(field))
            for field in ("collection_id", "quoted_note_id", "activity_id")
        }
        return run_sync(
            "publish", sync_client.publish_once,
            account_id, cookies, job["title"], job["content"], image_paths, topics,
            components,
            # 截图打上 job 标记,失败现场才能按 job 取回(GET /api/publish-jobs/{id}/artifacts)
            job_tag=str(job["id"]),
            video_path=video_path,
            cover_path=cover_path,
            audio_path=audio_path,
            podcast_collection=(job.get("collection_id") if audio_path else None),
            mentions=mentions,
        )
    finally:
        sync_client.before_publish.reset(token)
        shutil.rmtree(workdir, ignore_errors=True)


def run_publish_job(db_path: str, account_id: int, job_id: int) -> None:
    """处理一条发布任务:门 → 认领 → 发布 → 终态落库;异常兜底,绝不留 publishing。"""
    prefix = f"[account_worker a{account_id}]"
    job = _load_publish_job(db_path, job_id)
    if job is None or job["account_id"] != account_id or job["status"] != "pending":
        logger.info(
            "{} publish job {} 非 pending(当前 {}),跳过",
            prefix, job_id, job["status"] if job else "不存在",
        )
        return
    if not _publish_gate(db_path, account_id, job_id, prefix):
        return
    if not _claim_publish(db_path, job_id, datetime.utcnow()):
        logger.info("{} publish job {} 认领失败(已被别处处理),跳过", prefix, job_id)
        return
    try:
        result = _execute_publish(db_path, account_id, job)
        decision = decide_finish(
            result.success,
            bool(getattr(result, "need_manual_login", False)),
            bool(getattr(result, "account_restricted", False)),
            result.error,
            job["retries"],
            settings.retry_delays,
            submission_uncertain=bool(getattr(result, "submission_uncertain", False)),
        )
        applied = getattr(result, "applied", None)
        _apply_publish_decision(
            db_path,
            job_id,
            decision,
            note_id=getattr(result, "note_id", "") or "",
            note_url=getattr(result, "note_url", "") or "",
            # 回显"服务端实际应用了什么":话题逐个成败 + 三组件逐项结果。
            # 序列化失败不能拖垮发布落库 —— 回显是排查辅助,不是正确性依据。
            result_json=(json.dumps(applied, ensure_ascii=False) if applied else None),
        )
        logger.info("{} publish job {} 完成,终态 {}", prefix, job_id, decision["status"])
    except Exception as exc:
        # publish_once 内部已把可预期失败转成 PublishResult;能逃到这里的是载数据/物料化/
        # 落库等意外异常。兜底按普通失败裁决,交回重试/退避机制。
        logger.exception("{} publish job {} 执行异常,兜底转失败", prefix, job_id)
        if (_load_publish_job(db_path, job_id) or {}).get("error") == _submission_marker():
            return  # finally 保留待人工核对状态
        decision = decide_finish(
            False, False, False, str(exc), job["retries"], settings.retry_delays
        )
        try:
            _apply_publish_decision(db_path, job_id, decision)
        except Exception:
            logger.exception("{} publish job {} 兜底落库也失败", prefix, job_id)
    finally:
        # 悬挂兜底:仍卡 publishing 才命中(正常路径 no-op)
        _requeue_if_hanging(db_path, job_id, prefix)


# ─────────────────────────── browser job 侧 ───────────────────────────


def _resolve_execute(kind: str) -> Callable[[Optional[int], dict], Any]:
    """按 kind 解析各 service 的 ``execute`` 协程(统一成 (account_id, payload) 签名)。

    lambda 内取模块属性 = 调用时晚绑定,测试 monkeypatch ``execute`` 即生效。
    """
    if kind == "cookie_check":
        from app.services import cookie_check

        return lambda account_id, payload: cookie_check.execute(account_id, payload)
    if kind == "note_export":
        from app.services import note_export

        return lambda account_id, payload: note_export.execute(account_id, payload)
    if kind == "note_delete":
        from app.services import note_delete

        return lambda account_id, payload: note_delete.execute(account_id, payload)
    if kind == "matrix_interact":
        from app.services import matrix_interact

        return lambda account_id, payload: matrix_interact.execute(account_id, payload)
    if kind in ("note_comment", "note_comment_task"):
        # 发布后评论(note_comment_task)与手工单篇评论(note_comment)执行契约完全一致
        # (payload 同形、浏览器动作同一套),只是登记入口不同,故复用同一个 execute。
        from app.services import note_comment

        return lambda account_id, payload: note_comment.execute(account_id, payload)
    if kind == "interaction_backfill":
        from app.services import interaction_backfill

        return lambda account_id, payload: interaction_backfill.execute(
            account_id, payload
        )
    if kind == "audience_sync":
        from app.services import audience_sync

        return lambda account_id, payload: audience_sync.execute(account_id, payload)
    if kind == "note_components_read":
        from app.services import note_components_read

        return lambda account_id, payload: note_components_read.execute(account_id, payload)
    if kind == "note_media_sync":
        from app.services import note_media

        return lambda account_id, payload: note_media.execute(account_id, payload)
    if kind == "note_extract_comments":
        from app.services import note_extract_comments

        return lambda account_id, payload: note_extract_comments.execute(
            account_id, payload
        )
    if kind == "note_visibility":
        from app.services import note_visibility

        return lambda account_id, payload: note_visibility.execute(account_id, payload)
    if kind == "note_catalog":
        from app.services import note_components

        return lambda account_id, payload: note_components.execute_catalog(account_id, payload)
    if kind == "note_components":
        from app.services import note_components

        return lambda account_id, payload: note_components.execute(account_id, payload)
    if kind == "note_collection_batch":
        from app.services import note_collection_batch

        return lambda account_id, payload: note_collection_batch.execute(account_id, payload)
    if kind == "note_collection_create":
        from app.services import note_collection_create

        return lambda account_id, payload: note_collection_create.execute(account_id, payload)
    if kind == "note_ledger_sync":
        from app.services import note_ledger

        return lambda account_id, payload: note_ledger.execute(account_id, payload)
    if kind == "note_purpose_backfill":
        from app.services import note_purpose

        return lambda account_id, payload: note_purpose.execute(account_id, payload)
    if kind == "podcast_collection_create":
        from app.services import podcast_collection

        return lambda account_id, payload: podcast_collection.execute(account_id, payload)
    if kind == "draft_clean":
        from app.services import draft_clean

        return lambda account_id, payload: draft_clean.execute(account_id, payload)
    if kind == "op_images":
        from app.services import op_images

        # op_images 无账号绑定,execute 只收 payload
        return lambda account_id, payload: op_images.execute(payload)
    raise ValueError(f"未知 browser job kind: {kind}")


def _heartbeat_loop(
    db_path: str,
    job_id: str,
    stop_event: threading.Event,
    interval_s: float = HEARTBEAT_INTERVAL_S,
) -> None:
    """心跳守护线程体:每 interval_s touch 一次 heartbeat_at,stop_event 置位即退。"""
    while not stop_event.wait(interval_s):
        try:
            _browser_jobs_repo().heartbeat_sync(db_path, job_id)
        except Exception:
            logger.exception("browser job {} 心跳写入失败(不中断执行)", job_id)


def run_browser_job(
    db_path: str, account_id: int, job_id: str, worker_tag: str
) -> None:
    """处理一条 browser job:认领 → 心跳线程 → execute → 终态写回;异常兜底置 error。"""
    prefix = f"[account_worker a{account_id}]"
    repo = _browser_jobs_repo()
    row = repo.claim_job_sync(db_path, job_id, worker_tag)
    if row is None:
        logger.info("{} browser job {} 认领失败(非 queued),跳过", prefix, job_id)
        return
    kind = row.get("kind", "")
    payload = row.get("payload") or {}
    if isinstance(payload, str):  # 防御:repo 未反序列化时兜底解一次
        payload = json.loads(payload) if payload else {}

    stop_event = threading.Event()
    hb_thread = threading.Thread(
        target=_heartbeat_loop,
        args=(db_path, job_id, stop_event),
        daemon=True,
        name=f"heartbeat-{job_id}",
    )
    hb_thread.start()
    try:
        if row.get("account_id") not in (None, account_id):
            raise ValueError("任务和工作进程的账号不一致")
        execute = _resolve_execute(kind)
        result = asyncio.run(execute(row.get("account_id") or account_id, payload))
        if not isinstance(result, dict):
            result = {"error": f"execute 返回非 dict: {type(result).__name__}"}
        status = "error" if result.get("error") else "done"
        repo.finish_job_sync(db_path, job_id, status, result, worker_tag)
        logger.info("{} browser job {}({}) 完成,终态 {}", prefix, job_id, kind, status)
    except Exception as exc:
        # 任何异常(未知 kind / execute 崩 / asyncio 崩)兜底写 error 终态,绝不留 running
        logger.exception("{} browser job {}({}) 执行异常,兜底置 error", prefix, job_id, kind)
        try:
            repo.finish_job_sync(db_path, job_id, "error", {"error": str(exc)}, worker_tag)
        except Exception:
            logger.exception("{} browser job {} 兜底写终态也失败", prefix, job_id)
    finally:
        stop_event.set()
        hb_thread.join(timeout=5)


# ─────────────────────────── CLI 入口 ───────────────────────────


def _parse_int_ids(raw: str) -> list[int]:
    """逗号分隔 → int 列表,升序(publish 按 id 升序串行的契约)。"""
    return sorted(int(x) for x in raw.split(",") if x.strip())


def _parse_str_ids(raw: str) -> list[str]:
    """逗号分隔 → str 列表,保持传入顺序(browser job id 是 uuid/复合串)。"""
    return [x.strip() for x in raw.split(",") if x.strip()]


def main(argv: Optional[list[str]] = None) -> int:
    """CLI 主入口:同进程串行,先 publish(id 升序)后 browser jobs;退出码恒 0。"""
    parser = argparse.ArgumentParser(
        prog="python -m app.account_worker",
        description="账号子进程:串行执行该账号的 publish / browser 任务",
    )
    parser.add_argument("--account-id", type=int, required=True, help="账号 id")
    parser.add_argument(
        "--publish-job-ids", default="", help="逗号分隔的 publish_jobs id(可空)"
    )
    parser.add_argument(
        "--browser-job-ids", default="", help="逗号分隔的 browser_jobs id(可空)"
    )
    parser.add_argument("--db", default="data/nbdpsy.db", help="SQLite 数据库路径")
    parser.add_argument("--control-fd", type=int, help="supervisor 专用控制连接")
    args = parser.parse_args(argv)

    prefix = f"[account_worker a{args.account_id}]"
    publish_ids = _parse_int_ids(args.publish_job_ids)
    browser_ids = _parse_str_ids(args.browser_job_ids)
    worker_tag = f"account_worker:a{args.account_id}:pid{os.getpid()}"
    logger.info(
        "{} 启动:publish jobs {} / browser jobs {} / db {}",
        prefix, publish_ids, browser_ids, args.db,
    )

    with ExitStack() as stack:
        control = None
        if args.control_fd is not None:
            control = stack.enter_context(socket.socket(fileno=args.control_fd))
            control.set_inheritable(False)
            stream = stack.enter_context(control.makefile("rb"))
        stack.enter_context(resident_windows(args.account_id, partial(authorize_window, args.db)))
        while True:
            for job_id in publish_ids:
                try:
                    run_publish_job(args.db, args.account_id, job_id)
                except Exception:
                    logger.exception("{} publish job {} 处理崩溃(已跳过,继续后续)", prefix, job_id)
            for job_id in browser_ids:
                try:
                    run_browser_job(args.db, args.account_id, job_id, worker_tag)
                except Exception:
                    logger.exception("{} browser job {} 处理崩溃(已跳过,继续后续)", prefix, job_id)
            if control is None:
                break
            try:
                control.sendall(b"READY\n")
                line = stream.readline(65537)
            except ConnectionError:
                break
            if not line or not line.endswith(b"\n") or len(line) > 65536:
                break
            batch = json.loads(line)
            publish_ids = sorted(batch["publish"])
            browser_ids = batch["browser"]

    logger.info("{} 本批任务全部处理完毕,退出", prefix)
    return 0


if __name__ == "__main__":
    sys.exit(main())
