"""发布调度器:DB 状态机 + 启动恢复 + 重试排期(替代 celery beat/worker)。

状态机:``pending → publishing(started_at) → published | failed``;失败按
``settings.retry_delays`` 排期重试(``retries`` + ``next_retry_at``),耗尽转 ``failed``。

- ``scan_once``:选到期 pending job(schedule_time / next_retry_at 空或已到)。
- ``recover_stale``:超时且已进入提交阶段的任务交给人工核对，其余僵死任务回到 ``pending``。
- ``mark_publishing``:``UPDATE ... WHERE status='pending'`` 原子占用,rowcount 判是否真占到,
  防"扫表 + 队列"双重处理同一 job。
- ``finish``:成功写 note_id/url 置 published;失败排期重试或置 failed。
- ``start``/``stop``:lifespan 循环——每个 poll 周期先 recover_stale 再 scan_once→submit;可停。

时间统一用 ``datetime.utcnow()``(naive UTC),与模型 ``created_at`` 一致。
"""

import asyncio
import json
import random
import shutil
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Awaitable, Callable

from loguru import logger
from sqlalchemy import or_, select, update

from app.browser import sync_client
from app.browser.account_window import run_browser
from app.browser.browser_gate import browser_slot
from app.browser.images import materialize_images
from app.core.config import settings
from app.core.security import decrypt_cookies
from app.imagegen.postprocess import dewatermark_all
from app.models.publish_job import PublishJob
from app.models.xhs_account import XhsAccount
from app.publish.policy import SUBMISSION_UNCERTAIN_ERROR
from app.publish.queue import AccountLocks, PublishQueue
from app.publish.recovery import stale_publish_update


def _decrypt_account_cookies(account: XhsAccount | None) -> list[dict]:
    """直接解密账号 login_cookies 回列表。

    后台发布流程无 operator 上下文,不走 cookie_service.get_cookies 的 access 鉴权,
    直接解密即可(账号能被派发布本身即代表已授权)。空/无 cookie → 返回 []。
    """
    if account is None or not account.login_cookies:
        return []
    plaintext = decrypt_cookies(account.login_cookies)
    if not plaintext:
        return []
    return json.loads(plaintext)


def make_publish_runner(
    session_factory,
    scheduler: "PublishScheduler",
    account_locks: AccountLocks,
) -> Callable[[int], Awaitable]:
    """构造真实发布 runner:载 job+account+cookie → 原子占用 → per-account 锁 → 线程发布 → 落状态机。

    返回 ``async runner(job_id)``。``sync_client.publish_once`` 的真实浏览器调用经
    ``run_browser`` 进入账号窗口线程,不阻塞事件循环;测试可 monkeypatch
    ``sync_client.publish_once`` 验证状态机而不起浏览器。
    """

    from app import account_worker
    from app.services import browser_jobs_repo

    async def publish_runner(job_id: int) -> None:
        # 先轻量取 account_id 给 per-account 锁做键;非 pending 直接退(可能已被处理/取消)。
        async with session_factory() as session:
            job0 = await session.get(PublishJob, job_id)
            if job0 is None or job0.status != "pending":
                return
            account_id = job0.account_id

        # per-account 串行临界区:冷却门 + 原子占用 + 发布**全部在锁内**。关键——冷却门必须
        # 在锁内复核,这样同账号兄弟 job 的 started_at(已 mark_publishing 落库)在锁内可见,
        # 杜绝『锁外冷却门被同账号并发批量(PUBLISH_CONCURRENCY)绕过 → 冷却塌缩成秒级连发』
        # 这一封号高频指纹。不同账号各持独立锁,互不阻塞、照常并行。
        async with account_locks.get(account_id):
            # 0. 账号级发布冷却门(锁内复核):距上次发布不足抖动间隔则顺延本 job(保持 pending、
            #    推后 next_retry_at),不占用不发布,下轮 scan 再捞。cooldown_gate 已 id!=job_id
            #    自排除,只看兄弟 job。
            if not await scheduler.account_cooldown_gate(job_id):
                return

            # 1. 原子占用:占不到(别处已处理 / 非 pending)直接退,防双重发布。
            if not await scheduler.mark_publishing(job_id):
                return

            # C1:占用成功后立刻登记在途 —— 真发布可能墙钟 > PUBLISH_JOB_TIMEOUT,
            #     recover_stale 据此排除本 job,避免"僵死误判 → 复位 → 重投 → 二次发布"。
            scheduler._in_flight.add(job_id)

            # 临时物料目录:URL/base64 图片落成本地文件的落盘处,发布结束(无论成败)清理。
            workdir = Path(settings.UPLOAD_DIR) / f"job_{job_id}"

            # 2. 提交前异常按原策略重试，提交阶段或落库时中断则先核对持久化标记。
            try:
                # 2a. 载 job + account + cookie(会话内取尽所需字段,出会话不再触发 lazy load)
                async with session_factory() as session:
                    job = await session.get(PublishJob, job_id)
                    if job is None:
                        return
                    account = await session.get(XhsAccount, job.account_id)
                    title = job.title
                    content = job.content
                    raw_images = json.loads(job.images_json or "[]")
                    video_path = job.video_path or None
                    audio_path = job.audio_path or None
                    cover_path = job.cover_path or None
                    topics = json.loads(job.topics_json or "[]")
                    # 正文末尾 @ 的账号:默认值建 job 时已落库,这里只照读。
                    # 老任务(本功能上线前建的)是 NULL → 不 @,与上线前逐字节一致。
                    mentions = json.loads(job.mentions_json or "[]")
                    # 三组件(全 None = 不设置,跳过组件那一步)。
                    # ⚠️ 播客任务的 collection_id 列存的是**播客合集名称**(列级多态,见
                    # app/models/publish_job.py),不能喂给按 hex id 找笔记合集的组件链路 ——
                    # 它单独走 podcast_collection 参数。
                    components = {
                        "collection_id": None if audio_path else job.collection_id,
                        "quoted_note_id": job.quoted_note_id,
                        "activity_id": job.activity_id,
                    }
                    podcast_collection = job.collection_id if audio_path else None
                    cookies = _decrypt_account_cookies(account)

                # 2b. 图片物料化:images_json 存的是 URL/base64(远程 agent 供图),而 publish_once
                #     的 set_input_files 只认本地文件路径 —— 先落成本地文件再传。下载/解码是阻塞
                #     I/O,下沉到线程避免卡事件循环;物料化失败照样落到下面兜底 finish(fail)。
                # 视频/播客任务整条图片管线都跳过:媒体是服务器侧现成文件,既不用物料化,
                # 也不用去水印(那是给生图管线用的)。
                if video_path or audio_path:
                    image_paths = []
                else:
                    paths = await asyncio.to_thread(materialize_images, raw_images, workdir)
                    # 2b'. fail-closed 去水印闸(与 account_worker._execute_publish 同源):发布任务
                    #      存的是图片字节快照,判断不了"这张是否已清洗"→ 统一重做,任一张失败即抛
                    #      异常,落到下面兜底 finish(fail) 排重试,绝不用原图发。
                    image_paths = await dewatermark_all([str(p) for p in paths])

                # 2c. 全局浏览器并发闸 + 线程内跑 sync 发布(per-account 串行已由外层锁保证)。
                #     browser_slot 封顶总 camoufox 数,超出排队;publish 不 block_images(保真)。
                async with browser_slot():
                    mark = partial(
                        account_worker._mark_submitting, browser_jobs_repo.current_db_path(),
                        account_id, job_id,
                    )
                    token = sync_client.before_publish.set(mark)
                    try:
                        result = await run_browser(
                            "publish", sync_client.publish_once, account_id,
                            cookies, title, content, image_paths, topics, components,
                            video_path=video_path,
                            cover_path=cover_path,
                            audio_path=audio_path,
                            podcast_collection=podcast_collection,
                            mentions=mentions,
                        )
                    finally:
                        sync_client.before_publish.reset(token)

                # 2d. 落状态机(成功→published;失败→重试排期或 failed)
                await scheduler.finish(job_id, result)
            except Exception as exc:
                logger.exception("发布 runner 处理 job {} 异常,兜底转失败", job_id)
                # 即使 finish 本身出错，也不能让可能已发出的任务进入自动重试。
                async with session_factory() as session:
                    marked = await session.execute(
                        update(PublishJob).where(
                            PublishJob.id == job_id,
                            PublishJob.account_id == account_id,
                            PublishJob.status == "publishing",
                            PublishJob.error == account_worker._submission_marker(),
                        ).values(status="failed", started_at=None, error=SUBMISSION_UNCERTAIN_ERROR)
                    )
                    await session.commit()
                    if marked.rowcount:
                        return
                await scheduler.finish(
                    job_id, sync_client.PublishResult(success=False, error=str(exc))
                )
            finally:
                # C1:无论成败先撤销在途登记(finish 已落终态/重排),之后此 job 若再僵死可回收
                scheduler._in_flight.discard(job_id)
                # 清理临时物料目录(成功 / 失败 / 提前 return 都清;不存在则忽略)
                shutil.rmtree(workdir, ignore_errors=True)

    return publish_runner


class PublishScheduler:
    """发布调度器:持有会话工厂 + 注入的 runner,驱动状态机与 lifespan 循环。

    ``publish_runner`` 缺省时自建真实 runner(``make_publish_runner`` 绑定自身),测试可注入
    假 runner 只验状态机与队列。
    """

    def __init__(
        self,
        session_factory,
        publish_runner: Callable[[int], Awaitable] | None = None,
        account_locks: AccountLocks | None = None,
        poll_interval: float = 5.0,
    ) -> None:
        self._session_factory = session_factory
        self._account_locks = account_locks or AccountLocks()
        self._publish_runner = publish_runner or make_publish_runner(
            session_factory, self, self._account_locks
        )
        self._queue = PublishQueue(settings.PUBLISH_CONCURRENCY)
        self._poll_interval = poll_interval
        self._stop_event: asyncio.Event | None = None
        self._loop_task: asyncio.Task | None = None
        # C1:本进程当前真发布中的 job id(runner 占用后登记、finally 撤销)。recover_stale
        # 据此排除在途 job,防"墙钟超时误判僵死 → 复位 → 重投 → 二次发布"。进程重启后天然为空
        # → 所有 publishing 均可回收,崩溃恢复语义不变。
        self._in_flight: set[int] = set()

    def submit(self, job_id: int) -> None:
        """把 job_id 立即投入内部队列(publish_note 无定时发布走此路径,免等下个 scan 周期)。

        与 scan 循环共用同一队列 + runner;即便扫表也捞到同一 job,``mark_publishing`` 的
        原子占用保证只处理一次,重复 submit 安全。
        """
        self._queue.submit(job_id)

    async def scan_once(self) -> list[int]:
        """选可发布的 pending job id:schedule_time 与 next_retry_at 均为空或已到期,按 id 升序。"""
        now = datetime.utcnow()
        async with self._session_factory() as session:
            stmt = (
                select(PublishJob.id)
                .where(PublishJob.status == "pending")
                .where(
                    or_(
                        PublishJob.schedule_time.is_(None),
                        PublishJob.schedule_time <= now,
                    )
                )
                .where(
                    or_(
                        PublishJob.next_retry_at.is_(None),
                        PublishJob.next_retry_at <= now,
                    )
                )
                .order_by(PublishJob.id)
            )
            result = await session.execute(stmt)
            return list(result.scalars().all())

    async def recover_stale(self) -> int:
        """回收超时任务，提交前中断的回到 pending，提交结果不明的留给人工核对。"""
        now = datetime.utcnow()
        cutoff = now - timedelta(seconds=settings.PUBLISH_JOB_TIMEOUT)
        async with self._session_factory() as session:
            stmt = stale_publish_update(cutoff)
            # C1:排除本进程在途 job —— runner 已占用且仍在真发布中,墙钟超时不等于僵死,
            # 复位会触发 scan 重投 + 二次发布。集合空(如进程重启后)则不加约束,崩溃恢复语义不变。
            if self._in_flight:
                stmt = stmt.where(PublishJob.id.not_in(self._in_flight))
            result = await session.execute(stmt)
            await session.commit()
            return result.rowcount

    async def account_cooldown_gate(self, job_id: int) -> bool:
        """账号级发布冷却门:占用前检查该账号最近一次发布距今是否满足抖动间隔。

        取该账号最近一条 ``published``/``publishing`` job 的 ``started_at``,间隔每次用
        ``random.uniform(PUBLISH_MIN_INTERVAL_MIN, PUBLISH_MIN_INTERVAL_MAX)`` 现抽(抖动化,
        避免固定节律指纹)。距今 < 间隔则不发,把本 job 的 ``next_retry_at`` 顺延到
        ``now + 剩余``、保持 pending(不丢 job,下轮 scan 再捞),返回 ``False`` 让 runner 直接退;
        满足间隔 / 无历史发布 / job 非 pending 均返回 ``True`` 放行(占用交 mark_publishing 把关)。
        """
        now = datetime.utcnow()
        async with self._session_factory() as session:
            job = await session.get(PublishJob, job_id)
            # 非 pending 不在此门处理(可能已被占用/取消),放行给 mark_publishing 原子裁决
            if job is None or job.status != "pending":
                return True
            account_id = job.account_id
            stmt = (
                select(PublishJob.started_at)
                .where(PublishJob.account_id == account_id)
                .where(PublishJob.status.in_(("published", "publishing")))
                .where(PublishJob.started_at.is_not(None))
                .where(PublishJob.id != job_id)
                .order_by(PublishJob.started_at.desc())
                .limit(1)
            )
            last_started = (await session.execute(stmt)).scalar_one_or_none()
            if last_started is None:
                return True
            interval = random.uniform(
                settings.PUBLISH_MIN_INTERVAL_MIN, settings.PUBLISH_MIN_INTERVAL_MAX
            )
            elapsed = (now - last_started).total_seconds()
            if elapsed >= interval:
                return True
            # 冷却未到:顺延本 job(保持 pending),推后 next_retry_at 到剩余间隔之后
            job.next_retry_at = now + timedelta(seconds=interval - elapsed)
            await session.commit()
            logger.info(
                "账号 {} 发布冷却中(距上次 {:.0f}s < 间隔 {:.0f}s),job {} 顺延 {:.0f}s",
                account_id, elapsed, interval, job_id, interval - elapsed,
            )
            return False

    async def mark_publishing(self, job_id: int) -> bool:
        """原子占用:``UPDATE ... SET status='publishing', started_at=now WHERE id=job_id AND status='pending'``。

        返回是否真占到(rowcount==1)。同一 pending job 两处并发调用只一处返回 True,
        防扫表与队列双重处理。
        """
        now = datetime.utcnow()
        async with self._session_factory() as session:
            stmt = (
                update(PublishJob)
                .where(PublishJob.id == job_id)
                .where(PublishJob.status == "pending")
                .values(status="publishing", started_at=now)
            )
            result = await session.execute(stmt)
            await session.commit()
            return result.rowcount == 1

    async def finish(self, job_id: int, result) -> None:
        """落发布结果:成功→published 写 note_id/url;失败→重试排期或耗尽转 failed。

        ``result`` 为 ``sync_client.PublishResult``(鸭子类型:success/note_id/note_url/
        error/need_manual_login)。失败时若 ``retries < len(retry_delays)`` 则按
        ``retry_delays[retries]`` 排下次重试并回 pending(retries+1、next_retry_at 排期);
        否则置 failed 写 error。

        - C1 守卫:仅 ``status=='publishing'`` 的 job 可被落终态/重排,非 publishing 一律
          no-op —— 防"僵死复位后被别处 runner 重占的复活 job / 已 cancel 的 job"被越权覆盖。
        - I1:``need_manual_login=True``(cookie/SSO 坏)重试无用 → 直接置 failed,**不排重试、
          retries 不递增**,免每次都拉 Camoufox 再 SSO 失败徒劳消耗。
        """
        now = datetime.utcnow()
        async with self._session_factory() as session:
            job = await session.get(PublishJob, job_id)
            if job is None:
                return
            # C1 守卫:非 publishing 态不落 —— 复活的重复 runner / 已 cancel 的 job 不被覆盖
            if job.status != "publishing":
                return
            _archive_after_publish = False
            if result.success:
                job.status = "published"
                job.note_id = result.note_id
                job.note_url = result.note_url
                job.error = None
                _archive_after_publish = True  # 提交后事后归档(见 commit 之后)
            elif getattr(result, "need_manual_login", False):
                # I1:需人工登录 —— 重试也只会反复 SSO 失败,直接终态 failed,不排重试、不增 retries
                job.status = "failed"
                job.started_at = None
                job.error = result.error or "需要人工登录/重新扫码"
            elif getattr(result, "account_restricted", False):
                # F3:账号被小红书判违规禁发 —— 重发也发不出且是更强高频封号信号,直接终态
                # failed,不排重试、不增 retries(与 need_manual_login 同源:重试无益且有害)
                job.status = "failed"
                job.started_at = None
                job.error = result.error or "账号被小红书限制发布(违规/处罚态)"
            elif getattr(result, "submission_uncertain", False):
                # 平台可能已收稿，保留现场提示供人工核对。
                job.status = "failed"
                job.started_at = None
                job.error = result.error or SUBMISSION_UNCERTAIN_ERROR
            else:
                delays = settings.retry_delays
                if job.retries < len(delays):
                    # 还有重试额度:按当前 retries 取延迟,乘 random.uniform(0.8,1.5) 抖动排下次,
                    # 再回 pending —— 去掉固定 120/600/1800 的可指纹退避节律。
                    delay = delays[job.retries] * random.uniform(0.8, 1.5)
                    job.next_retry_at = now + timedelta(seconds=delay)
                    job.retries += 1
                    job.status = "pending"
                    job.started_at = None
                    job.error = result.error
                else:
                    # 重试耗尽:终态 failed
                    job.status = "failed"
                    job.started_at = None
                    job.error = result.error
            await session.commit()
        # 内容资产库:发布成功自动归档(all 模式回滚位;终态已 commit,归档事后独立,
        # sync 归档下沉线程不卡事件循环;幂等 + 绝不抛错阻断)。
        if _archive_after_publish:
            try:
                from app.services import browser_jobs_repo
                from app.services.content_archive import archive_published_job

                await asyncio.to_thread(
                    archive_published_job, browser_jobs_repo.current_db_path(), job_id
                )
            except Exception:  # noqa: BLE001 — 归档绝不阻断发布终态
                logger.warning(f"[content_archive] scheduler 归档 job={job_id} 异常(忽略)")
            # 矩阵互动:给矩阵内其余账号登记窗口内随机时刻的互动任务(幂等 + 绝不抛错阻断)。
            try:
                from app.services import browser_jobs_repo
                from app.services.matrix_interact import schedule_matrix_interact

                await asyncio.to_thread(
                    schedule_matrix_interact, browser_jobs_repo.current_db_path(), job_id
                )
            except Exception:  # noqa: BLE001 — 登记绝不阻断发布终态
                logger.warning(f"[matrix_interact] scheduler 登记 job={job_id} 异常(忽略)")
            # 发布后自动评论已摘除(2026-08-04 运营裁定:自动互动只点赞+收藏)。
            # 发布笔记永久台账:T0 当场落行(纯 DB)→ 再登记 T1 同步补 note_id。
            # 顺序不能颠倒(台账行须先于同步存在);两步都幂等 + 绝不抛错阻断。
            try:
                from app.services import browser_jobs_repo
                from app.services.note_ledger import (
                    record_published_note,
                    schedule_note_ledger_sync,
                )

                db_path = browser_jobs_repo.current_db_path()
                await asyncio.to_thread(record_published_note, db_path, job_id)
                await asyncio.to_thread(schedule_note_ledger_sync, db_path, job_id)
            except Exception:  # noqa: BLE001 — 登记绝不阻断发布终态
                logger.warning(f"[note_ledger] scheduler 登记 job={job_id} 异常(忽略)")

    def start(self) -> None:
        """启动 lifespan 循环:起队列 worker,后台协程每 poll 周期 recover_stale→scan→submit。"""
        self._stop_event = asyncio.Event()
        self._queue.start(self._publish_runner)
        self._loop_task = asyncio.create_task(self._run_loop())

    async def _run_loop(self) -> None:
        """后台调度循环:每 poll_interval 先回收僵死 publishing(recover_stale),再扫到期 job 入队。

        recover_stale 放在循环内每轮先跑(而非仅启动一次):runner 兜底失效 / 进程被信号打断
        留下的 publishing 僵死 job 无需等下次重启,下一个 poll 周期即被复位重排。
        """
        while not self._stop_event.is_set():
            try:
                await self.recover_stale()
            except Exception:
                logger.exception("发布调度器僵死回收失败")
            try:
                for job_id in await self.scan_once():
                    self._queue.submit(job_id)
            except Exception:
                logger.exception("发布调度器扫表失败")
            # 可被 stop() 立即唤醒的休眠
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(), timeout=self._poll_interval
                )
            except asyncio.TimeoutError:
                pass

    async def stop(self) -> None:
        """优雅停:置停止信号 → 等调度循环退出 → 停队列 worker。"""
        if self._stop_event is not None:
            self._stop_event.set()
        if self._loop_task is not None:
            await self._loop_task
            self._loop_task = None
        await self._queue.stop()
