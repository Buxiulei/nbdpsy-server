"""只读台账哨兵:队列僵死(整改 D)+ 视频笔记素脸(整改 E),住 **api 进程**。

**为什么住 api**:2026-08-22 晨,worker 的派发循环 08:13–09:09 僵死,20 单 queued 零
认领,journal 里一行痕迹都没有,靠发布失败才暴露。被监控者自己证明不了自己活着 ——
派发循环死了,它内部的任何自检也一起死。所以哨兵必须站在**另一个进程**里看着它。
api 进程是天然人选:它秒级起停、不碰浏览器、不吃账号会话闸。

**三个检查都是纯台账口径,零浏览器、零写库**:

- ``check_zombie_running``:在跑行过了回收门槛还没被回收 → 判 worker/回收侧已死。
  **它是另两项的前置**:队列僵死那项信任"该号有活在跑"这类解释,而僵尸行能永远提供
  这种解释(0.24.17 审查 P0);
- ``check_queue_stall``:queued 行等太久 + 派发层解释不了这次等待(连续两轮)→ 判派发侧僵死;
- ``check_bare_cover``:已发布的带封面视频笔记,过了阈值仍拿不出"封面真挂上"的凭据
  → 判素脸(2026-08-22 实测:历史带封面视频发布 43 篇,发布侧回执 43/43 全 error,
  近 7 天 18 篇全靠事后补救单救回 —— 封面此刻完全悬在补救那条路上)。

三条自律(哨兵绝不能变成新的脆弱层):

1. **只读**:两个检查都只 select,一个字都不写业务表;
2. **fail-safe**:DB 读失败 / 告警发不出去,只 warning 并跳过本轮,绝不外抛、绝不
   影响 api 主功能;
3. **不误报**:读失败 ≠ "零在跑"(A 族错误 —— 缺席当证据)。查询挂了就当本轮没看过,
   不是当作"没有在跑的任务"然后报僵死;文案也绝不写单一可能性,不知道就写不知道。

**素脸确认后自动转私密(整改 F)与它的语义边界**:

确认真素脸(能核对 + 过了宽限 + note_id 在手)时,除告警外还入队一条 ``note_visibility``
转「仅自己可见」——降级必须自动,不依赖人。几条边界写在这里,免得日后被当成 bug 改掉:

- **转私密是止血不是修好**。笔记转私密后**仍留在素脸扫描范围内**(照查 publish_jobs),
  判据不受影响;封面真补上时 recovered 照常触发,但那条恢复文案会额外说明"笔记还是
  仅自己可见,需人工转回公开"——只说"封面已补上"会让人以为一切复原;
- **幂等靠台账不靠内存**:每篇只入队一次,依据是 ``note_visibility`` 台账里有没有该
  note_id 的行。哨兵住 api、重启就忘,而"排没排过"必须跨重启成立,否则每次重启都给
  同一篇再排一次,同号会话闸(4 次/小时的风控红线)很快被这种重复灌满;
- **失败要再出一声**:转私密任务落 error = 笔记仍公开、素脸还挂着,而系统"以为"已经
  降级过了。这种假安全感比不做降级更危险,故单开一族告警,下一步是人工
  (非幂等任务不自动重排——重排可能把人工刚改回公开的笔记再藏一次)。

**已知盲区(如实记,别让后来人以为这三项覆盖全了)**:

- worker 死时若**恰好只有发布在飞**(没有任何 browser_jobs running 行),僵尸那项要等
  ``_zombie_publishing_after_s()``(约 100 分钟)才响 —— publish_jobs 没有心跳列,只有
  ``started_at``,而合法的大视频发布本就能跑很久,分不开;
- ``publish_jobs`` 的 **pending 积压**完全不在射程内(队列僵死只查 browser_jobs),
  它目前只有 worker 进程内的 ``_warn_publish_backlog`` 日志告警 —— 那还是"被监控者
  自证"的形状(DEBT #57);
- ``op_images`` 的活着判据是"还有同类 running",若长期只剩 1 条在跑而其余饿死,看不出来。
"""

import asyncio
import json
from datetime import datetime, timedelta, timezone

from loguru import logger
from sqlalchemy import func, select

from app.core.config import settings
from app.models.browser_job import BrowserJob
from app.models.publish_job import PublishJob
from app.models.published_note import PublishedNote
from app.models.xhs_account import XhsAccount
from app.services import ops_notify as _ops_notify
from app.services import queue_status
from app.services.browser_jobs_repo import STALE_AFTER_SECONDS
from app.services.queue_status import not_before_of

# 事件族(dedupe_key 前缀同名;recovered 用同一 event_type + 不同 key,见 _push 注释)
EVENT_QUEUE_STALL = "xhs.queue_stall"
EVENT_BARE_COVER = "xhs.bare_cover"
EVENT_ZOMBIE_RUNNING = "xhs.zombie_running"
EVENT_AUTO_PRIVATE_FAILED = "xhs.auto_private_failed"

# 非请求上下文的进程内直调,台账 operator_id 约定用 0(见 BrowserJob.operator_id 注释)
_SYSTEM_OPERATOR_ID = 0
# 转私密的目标档位(note_visibility 本期只做 0=公开 / 1=仅自己可见)
_PRIVACY_SELF_ONLY = 1

# 北京时间(给人看的时刻一律 +8:老板不读 UTC)
_TZ_BEIJING = timezone(timedelta(hours=8))


def _zombie_publishing_after_s() -> float:
    """``publishing`` 行判僵尸的门槛 = **子进程合法寿命的上界** + 一个巡检周期的余量。

    ⚠️ 这里**刻意不用 ``PUBLISH_JOB_TIMEOUT``(600s)**,尽管 worker 的
    ``_recover_stale_publish`` 用的就是它 —— 那个复位带一个本哨兵**复制不了**的护栏:
    「排除仍有存活子进程的账号」。子进程表是 worker 的进程内状态,只读台账里看不见。

    而子进程的合法寿命本就远超 600s:``_spawn_timeout_for`` 会按视频体积把硬超时抬到
    ``ACCOUNT_PROC_TIMEOUT + media_timeout_s(...)``,封顶 1800 + 3600 = 5400s(用户会传
    GB 级视频,一条传 30 分钟很正常)。拿 600s 当判据 = **每条大视频发布都报一次僵尸**。

    取上界 + ``QUEUE_STALL_AFTER_S`` 余量:过了这个点,supervisor 早该 SIGKILL 掉子进程
    并复位该行,它还在 = 回收侧没在跑。代价是 publish 那支的发现窗口比心跳那支慢
    (见模块 docstring 的"已知盲区")—— 但 worker 一死,``browser_jobs`` 的心跳行 900s
    内必然先响,这一支只是补上"死时恰好只有发布在飞"的那种形态。
    """
    return (
        settings.ACCOUNT_PROC_TIMEOUT
        + settings.VIDEO_UPLOAD_TIMEOUT_CAP_S
        + settings.QUEUE_STALL_AFTER_S
    )


def _bj(value: datetime | None) -> str:
    """naive UTC → 北京时间 "MM-DD HH:MM";空值给 "时刻不详"。"""
    if value is None:
        return "时刻不详"
    return (value.replace(tzinfo=timezone.utc).astimezone(_TZ_BEIJING)).strftime("%m-%d %H:%M")


def _loads(raw) -> dict:
    """JSON 串 → dict;坏值/空值当空 dict(解析不了不等于内容不存在,调用方据此判"未知")。"""
    if isinstance(raw, dict):
        return raw
    try:
        return json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        return {}


def _who(account: str, title: str = "") -> str:
    """把「谁」压进一个 20 字格:账号名优先完整,余量才给标题。

    名字不可截、标题可截 —— 截半个账号名既认不出是谁又像只有一个(0.24.17 定的禁令);
    标题是散文,截了仍认得出是哪篇。名字本身就超格时退回 ``_fit_line`` 的降级。
    """
    cap = _ops_notify.FIELD_MAX
    if len(account) > cap:
        return _fit_line([account], "", "个号")
    rest = cap - len(account) - 1
    # 少于 4 个字的标题残段没有信息量("EMD"),不如把整格让给名字
    if title and rest >= 4:
        return f"{account} {title[:rest]}"
    return account


def _with_tail(head: str, tail: str) -> str:
    """尾巴装得下才接上,装不下就只留头 —— 头是不能丢的那部分(通常是账号名)。

    比给每一段算预算更好:预算算错了是**各段各自没超、拼起来超**(结构牙抓到过),
    而这里只有一次判断,且丢的永远是次要信息。
    """
    return head + tail if len(head) + len(tail) <= _ops_notify.FIELD_MAX else head


def _fit_line(items: list[str], prefix: str, unit: str, cap: int | None = None) -> str:
    """一串名字拼成一行,装不下就降级成计数("涉及:3 个号")。

    宁可给个数也不给半个名字:被截断的名字("NBDpsy-亲密关…")既认不出是谁,又让人
    以为只有它一个。⛔ 账号一律写名称不写编号(老板明确要求:他脑子里只有名字)。

    ``cap`` 是**这一段**的字数预算,不是整格上限 —— 它常常要和别的内容共用一格
    (如 "最久38分 " + 账号段)。默认按整格算;调用方拼接时必须显式扣掉自己那部分,
    否则各段各自"没超"、拼起来照样超(结构牙 0.24.18 首轮就抓到这个)。
    """
    limit = _ops_notify.FIELD_MAX if cap is None else cap
    line = prefix + "、".join(items)
    if len(line) <= limit:
        return line
    # 只有一项时先试着把前缀让出来:那个名字本身就是全部信息,降成"1 个号"等于全丢
    if len(items) == 1 and len(items[0]) <= limit:
        return items[0]
    return f"{prefix}{len(items)} {unit}"


class QueueSentinel:
    """周期只读巡检:队列僵死 + 视频素脸;发现即双写告警(events + 微信端点)。

    结构套本仓既有组件模板(CookieChecker / EgressGuard):``start`` / ``_run_loop`` /
    ``stop``,``interval > 0`` 才注册。构造入参仅供测试注入小值/假件。

    **去重内存态**(裁定的设计):

    - 队列僵死:``dedupe_key = xhs.queue_stall:{事故首检 unix 秒}``,事故持续期间冻结
      同 key(只在开始与恢复各出一次声);
    - 素脸:``dedupe_key = xhs.bare_cover:{note_id}``(note_id 缺失时退回 job id),
      每篇一次。

    ⚠️ **内存态活不过进程重启**:api 重启后队列僵死会按新的首检时刻重新出一次声(同一
    起事故喊两次),素脸则因 key 由 note_id 派生、端点侧还有一层去重,重启至多换来一次
    ``dedupe_hit``。这是**刻意不落库**的取舍(哨兵不该为了自己的状态去写业务库),代价
    如实记在这里;素脸另有回看窗口封顶(见 ``BARE_COVER_LOOKBACK_S``)防老账反复喊。
    """

    def __init__(
        self,
        session_factory,
        *,
        interval: float | None = None,
        stall_after: float | None = None,
        bare_cover_after: float | None = None,
        lookback: float | None = None,
        max_alerts_per_cycle: int | None = None,
        notifier=None,
        events_path: str | None = None,
        auto_private: bool | None = None,
        visibility_starter=None,
    ) -> None:
        self._session_factory = session_factory
        self._interval = (
            interval if interval is not None
            else getattr(settings, "QUEUE_SENTINEL_INTERVAL", 120)
        )
        self._stall_after = (
            stall_after if stall_after is not None
            else getattr(settings, "QUEUE_STALL_AFTER_S", 600)
        )
        self._bare_cover_after = (
            bare_cover_after if bare_cover_after is not None
            else getattr(settings, "BARE_COVER_AFTER_S", 1800)
        )
        self._lookback = (
            lookback if lookback is not None
            else getattr(settings, "BARE_COVER_LOOKBACK_S", 604800)
        )
        self._max_alerts = (
            max_alerts_per_cycle if max_alerts_per_cycle is not None
            else getattr(settings, "BARE_COVER_MAX_ALERTS_PER_CYCLE", 3)
        )
        self._notifier = notifier if notifier is not None else _ops_notify
        self._events_path = events_path
        self._auto_private_enabled = (
            auto_private if auto_private is not None
            else getattr(settings, "AUTO_PRIVATE_ON_BARE_COVER", True)
        )
        # 入队转私密的注入点:默认走 REST 同一入口(note_visibility.start_change)。
        # 测试必须注入假件——它是**同步 sqlite 写**,真调会打到 db_module.engine 指的库,
        # 而单测的隔离库是 db_factory 另建的,两者不是同一个。
        # 队列僵死事故的首检时刻(unix 秒);None = 当前无在办事故
        self._stall_since: int | None = None
        # 僵尸在跑行事故的首检时刻(同上,独立一族)
        self._zombie_since: int | None = None
        # 上一轮"派发层解释不了"的 job id:连续两轮命中才出声(躲瞬时空窗,见 check_queue_stall)
        self._unexplained_prev: set[str] = set()
        self._start_visibility = visibility_starter
        # 已报过素脸的 dedupe_key(见类 docstring 的重启取舍)
        self._bare_alerted: set[str] = set()
        # 已报过「转私密失败」的可见性任务 id(同一次失败只喊一遍)
        self._auto_private_failed_alerted: set[str] = set()
        # 本轮从台账重算的「已转过私密」候选 key(**每轮重建,不是内存态**,重启不丢)
        self._auto_privated: set[str] = set()
        self._stop_event: asyncio.Event | None = None
        self._loop_task: asyncio.Task | None = None

    # ---------------- 生命周期 ----------------

    def start(self) -> None:
        self._stop_event = asyncio.Event()
        self._loop_task = asyncio.create_task(self._run_loop())

    async def _run_loop(self) -> None:
        # **先睡一轮再首检**:进程刚起来时队列的"积压"多半是自己重启造成的(worker 也在
        # 重启、任务还没被认领),立刻判定必误报。睡过一个周期再看,信号才是稳态的。
        await self._sleep(self._interval)
        while self._stop_event is not None and not self._stop_event.is_set():
            try:
                await self.check_once()
            except Exception:  # noqa: BLE001 — 哨兵异常绝不打断循环,更不外泄到 api
                logger.exception("[queue_sentinel] 巡检轮次异常(忽略,下轮重试)")
            await self._sleep(self._interval)

    async def check_once(self) -> dict:
        """跑一轮三项检查;单项异常不拖累其余。返回各自结论(供测试与排查)。

        **僵尸行检查排在队列僵死之前**,不是顺手排的:队列僵死那一项会把「该号有活在跑」
        当正常等待放过,而僵尸行恰恰能永远提供这个"解释"。两项一起看才不漏。
        """
        try:
            zombie = await self.check_zombie_running()
        except Exception:  # noqa: BLE001
            logger.exception("[queue_sentinel] 僵尸行检查异常")
            zombie = {"checked": False, "error": "exception"}
        try:
            stall = await self.check_queue_stall()
        except Exception:  # noqa: BLE001
            logger.exception("[queue_sentinel] 队列僵死检查异常")
            stall = {"checked": False, "error": "exception"}
        try:
            bare = await self.check_bare_cover()
        except Exception:  # noqa: BLE001
            logger.exception("[queue_sentinel] 素脸检查异常")
            bare = {"checked": False, "error": "exception"}
        return {"zombie_running": zombie, "queue_stall": stall, "bare_cover": bare}

    # ---------------- 检查零:僵尸在跑行(整改 D 的 P0 补丁)----------------

    async def check_zombie_running(self) -> dict:
        """``running``/``publishing`` 行过了回收门槛还在,本身就是「worker 死了」的信号。

        **为什么必须独立成一项**(0.24.17 审查 P0):队列僵死那一项信任 ``blocked_by``,
        而 ``account_busy`` / ``global_concurrency`` 这两个"解释"的依据,正是 running /
        publishing 行 —— 它们**只有 worker 自己回收**(api 侧无 janitor,见 server.py)。
        worker 连同子进程一起死(crash-loop,本仓实发过)会留下一地 running 行,心跳永不
        再动,却永远给得出解释:满载时死 → ``max_procs`` 条僵尸 → 全矩阵 queued 全被
        ``global_concurrency`` "解释" → **整改 D 要抓的那场事故,哨兵整体不响**。

        判据 casebook 的中间层族:**量具所信任的解释,正是它要抓的那场死亡留下的尸体。**
        所以不能靠"给 blocked_by 逐条验心跳"补,那只是把同一个信任链再拉长一节;要另起
        一个不依赖它的信号 —— 正常 worker 5s 一轮回收,尸体存在本身就是回收侧停摆的证据。
        队列为空时它照样能响,这是比队列僵死更早、更干净的信号。

        两族门槛不同(心跳有正向存活证据,发布没有):

        - ``browser_jobs``:``coalesce(heartbeat_at, updated_at)`` 超 ``STALE_AFTER_SECONDS``
          (900s,与 ``recover_stale`` 同一把尺)。心跳 300s 一次,三倍容错;
          ⚠️ 用 coalesce 而非 ``recover_stale`` 的"心跳为 NULL 即僵死":那边是**处置**
          (幂等类重置一下很便宜),这边是**告警**(误报烧的是人的注意力),成本不对称,
          故对刚认领还没写心跳的那一瞬取 ``updated_at`` 兜底,不抢跑。
        - ``publish_jobs``:``started_at`` 超 ``_zombie_publishing_after_s()``(理由见该函数)。

        DB 读失败**不判定**(与其余两项同一条纪律)。
        """
        now = datetime.utcnow()
        hb_cutoff = now - timedelta(seconds=STALE_AFTER_SECONDS)
        pub_cutoff = now - timedelta(seconds=_zombie_publishing_after_s())
        alive_at = func.coalesce(BrowserJob.heartbeat_at, BrowserJob.updated_at)
        try:
            async with self._session_factory() as session:
                browser_rows = (
                    await session.execute(
                        select(BrowserJob.id, BrowserJob.account_id, BrowserJob.kind, alive_at)
                        .where(BrowserJob.status == "running")
                        .where(alive_at < hb_cutoff)
                    )
                ).all()
                publish_rows = (
                    await session.execute(
                        select(PublishJob.id, PublishJob.account_id, PublishJob.started_at)
                        .where(PublishJob.status == "publishing")
                        .where(PublishJob.started_at.is_not(None))
                        .where(PublishJob.started_at < pub_cutoff)
                    )
                ).all()
                accounts = [r[1] for r in browser_rows] + [r[1] for r in publish_rows]
                names = await self._account_names(session, accounts)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[queue_sentinel] 僵尸行检查读库失败,本轮不判定(不误报): {exc}")
            return {"checked": False, "error": str(exc)}

        zombies = [
            {"id": jid, "account_id": acc, "kind": kind, "idle": (now - ts).total_seconds()}
            for jid, acc, kind, ts in browser_rows
        ] + [
            {"id": f"publish{jid}", "account_id": acc, "kind": "publish",
             "idle": (now - ts).total_seconds()}
            for jid, acc, ts in publish_rows
        ]
        if zombies:
            return await self._on_zombie(zombies, names, now)
        return await self._on_zombie_clear(now)

    async def _on_zombie(self, zombies: list[dict], names: dict[int, str], now: datetime) -> dict:
        """有僵尸行:首检出一次声,持续期间冻结同 key(与队列僵死同一套状态机)。"""
        first_seen = self._zombie_since
        if first_seen is not None:
            logger.warning(
                f"[queue_sentinel] 僵尸在跑行持续中(已报过 key={EVENT_ZOMBIE_RUNNING}:"
                f"{first_seen}):{len(zombies)} 条"
            )
            return {"checked": True, "zombies": len(zombies), "alerted": False,
                    "incident_ts": first_seen}
        first_seen = int(now.replace(tzinfo=timezone.utc).timestamp())
        self._zombie_since = first_seen
        longest = max(z["idle"] for z in zombies)
        accounts = sorted({names.get(z["account_id"], f"号{z['account_id']}")
                           for z in zombies if z["account_id"] is not None})
        logger.error(
            f"[queue_sentinel] ⚠️ {len(zombies)} 条在跑行过了回收门槛还没被回收"
            f"(最久 {int(longest // 60)} 分钟无心跳),涉及账号 {accounts}。"
            f"回收只有 worker 自己做,它停摆本身就说明 worker/派发循环已死;"
            f"⚠️ 此时队列僵死那一项会被这些僵尸行「解释」掉而静默,别拿它的沉默当正常"
        )
        self._zombie_since = first_seen
        await self._alert(
            EVENT_ZOMBIE_RUNNING,
            f"{EVENT_ZOMBIE_RUNNING}:{first_seen}",
            _ops_notify.compose_fields(
                keyword1="worker疑似已死",
                keyword2=f"僵尸{len(zombies)}条 最久{int(longest // 60)}分无心跳",
                first="worker 疑似已死",
                keyword4=_fit_line(accounts, "涉及:", "个号") if accounts else "无账号任务",
                remark="回收停摆,查 worker 与 systemd",
            ),
            subject=(
                f"worker 疑似已死:{len(zombies)} 条在跑行过了回收门槛未被回收,"
                f"最久 {int(longest // 60)} 分钟无心跳,涉及账号 {accounts}"
                f"(此时队列僵死告警会被这些行「解释」掉而静默)"
            ),
            evidence=[str(z["id"]) for z in zombies[:5]],
            next_="查 worker 进程/systemd 与派发心跳日志;回收停摆=worker 侧已停",
        )
        return {"checked": True, "zombies": len(zombies), "alerted": True,
                "incident_ts": first_seen}

    async def _on_zombie_clear(self, now: datetime) -> dict:
        """没有僵尸行:在办事故则推 ``:recovered`` 并清内存态。"""
        first_seen = self._zombie_since
        if first_seen is None:
            return {"checked": True, "zombies": 0, "alerted": False, "incident_ts": None}
        self._zombie_since = None
        lasted = int(now.replace(tzinfo=timezone.utc).timestamp()) - first_seen
        logger.info(f"[queue_sentinel] 僵尸在跑行已清空(持续 {lasted // 60} 分钟)")
        await self._alert(
            EVENT_ZOMBIE_RUNNING,
            f"{EVENT_ZOMBIE_RUNNING}:{first_seen}:recovered",
            _ops_notify.compose_fields(
                keyword1="worker回收已恢复",
                keyword2=f"僵尸行清空 持续{lasted // 60}分",
                first="worker 回收已恢复",
                keyword4="自动恢复,无需处理",
                remark="反复发生请查 worker 稳定性",
            ),
            subject=f"worker 回收已恢复:僵尸在跑行清空,事故持续 {lasted // 60} 分钟",
            evidence=[f"{EVENT_ZOMBIE_RUNNING}:{first_seen}"],
            status="done",
        )
        return {"checked": True, "zombies": 0, "alerted": True, "incident_ts": None}

    # ---------------- 检查一:队列僵死(整改 D)----------------

    async def check_queue_stall(self) -> dict:
        """queued 行等超阈值、且**派发层自己解释不了这次等待** → 判派发侧僵死。

        判据的核心是那句"解释不了":排队本身不是故障,**没有理由的排队**才是。所以逐条去问
        ``queue_status``(派发判据的唯一真源)——它给得出 ``blocked_by`` 就是正常等待:

        - ``account_busy``:该号有任务在跑,同号严格串行,后面的本来就该等;
        - ``session_cap``:同号一小时会话总闸满帽,系统自发任务延后派发。**这条最像僵死**
          ——满帽时 running=0、队列一动不动,单条能排 40 分钟以上。2026-08-07 生产上真出过
          这个局面(9 个号全满帽、11 条排队、running=0,见 ``queue_status`` 模块 docstring),
          签名与真僵死一模一样;不排掉它,这个哨兵迟早喊狼来了;
        - ``global_concurrency``:全局子进程封顶,余下账号排队等下轮。

        另两种也不算僵死:

        - 排期未到(payload 的 ``not_before``)—— 派发层这一轮压根看不见它;等待时长从
          **到点时刻**起算不从建单时刻起算(``_warn_publish_backlog`` 同款教训:把定时稿
          当僵尸任务,差点做出"pending 超 30 分钟置 failed"这种杀死定时发布的处置);
        - 无账号的 ``op_images`` 由 supervisor 进程内直接执行,还有同类在跑就说明那条路活着。

        **连续两轮成立才出声**:审查两镜头各抓到一个瞬时空窗(supervisor spawn→claim
        的秒级窗、长任务 done→下轮派发的 ≤5s 窗),那一刻确实"没有解释",但下一轮就没了。
        真僵死等得起 240s,空窗撑不过第二轮。

        ⚠️ 本项有一个**它自己看不见的盲区**:``account_busy`` / ``global_concurrency``
        这两个"解释"的依据是 running/publishing 行,而僵尸行能永远提供它们
        (见 ``check_zombie_running`` 的 P0 说明)。所以那一项是本项的前置,不是备份。

        DB 读失败**不判定**(返回 ``checked=False``):读不到不等于"没有在跑的任务"。
        """
        now = datetime.utcnow()
        try:
            async with self._session_factory() as session:
                rows = (
                    await session.execute(
                        select(
                            BrowserJob.id,
                            BrowserJob.account_id,
                            BrowserJob.kind,
                            BrowserJob.created_at,
                            BrowserJob.payload,
                            BrowserJob.operator_id,
                        ).where(BrowserJob.status == "queued")
                    )
                ).all()
                op_running = (
                    await session.scalar(
                        select(func.count())
                        .select_from(BrowserJob)
                        .where(BrowserJob.kind == "op_images", BrowserJob.status == "running")
                    )
                ) or 0
                stalled = await self._unexplained(session, rows, op_running, now)
                names = await self._account_names(
                    session, [row["account_id"] for row in stalled]
                )
        except Exception as exc:  # noqa: BLE001 — A 族:读挂了 ≠ 零在跑,本轮弃权
            logger.warning(f"[queue_sentinel] 队列检查读库失败,本轮不判定(不误报): {exc}")
            return {"checked": False, "error": str(exc)}

        # 连续两轮命中才出声(0.24.17 审查:两镜头各抓到一个瞬时空窗误报——supervisor
        # spawn→claim 的秒级窗、长任务 done→下轮派发的 ≤5s 窗。两者都撑不过第二轮,
        # 而真僵死等得起这 240s)。判据按 **job id 逐条**比对:上轮 A 卡、这轮 B 卡,
        # 是两个瞬时窗不是一场持续事故,不该凑成"连续两轮"。
        confirmed = [x for x in stalled if x["id"] in self._unexplained_prev]
        self._unexplained_prev = {x["id"] for x in stalled}
        if not stalled:
            # 一条都不剩才算恢复。**不能拿 confirmed 为空当恢复** —— 事故期间新卡住
            # 一条别的(confirmed 空、stalled 非空)会被误判成"好了",把在办事故销号。
            return await self._on_stall_clear(now)
        if confirmed:
            return await self._on_stall(confirmed, names, now)
        logger.info(
            f"[queue_sentinel] {len(stalled)} 条等待暂无解释,等下一轮复核再定"
            f"(瞬时空窗撑不过第二轮)"
        )
        return {"checked": True, "stalled": len(stalled), "confirmed": 0,
                "alerted": False, "incident_ts": self._stall_since}

    async def _unexplained(self, session, rows, op_running: int, now: datetime) -> list[dict]:
        """从 queued 行里挑出"等太久且派发层解释不了"的那些(判据见 check_queue_stall)。"""
        stalled: list[dict] = []
        for job_id, account_id, kind, created_at, payload, operator_id in rows:
            payload_dict = _loads(payload)
            not_before = not_before_of(payload_dict, job_id)
            if not_before is not None and not_before > now:
                continue  # 排期未到,派发层这一轮看不见它
            since = max(created_at, not_before) if not_before else created_at
            waited = (now - since).total_seconds()
            if waited < self._stall_after:
                continue
            if account_id is None:
                # op_images 无账号、不进账号队列,queue_status 给不出结论,单独判:
                # 还有同类在跑 = supervisor 进程内那条执行路还活着
                if op_running:
                    continue
            else:
                queue = await queue_status.for_browser_job(
                    {
                        "id": job_id,
                        "status": "queued",
                        "account_id": account_id,
                        "operator_id": operator_id,
                        "created_at": created_at,
                        "payload": payload_dict,
                    },
                    session,
                )
                if queue is None or queue.get("blocked_by"):
                    continue  # 派发层解释得了这次等待(号忙 / 会话闸 / 全局并发满)
            stalled.append(
                {"id": job_id, "account_id": account_id, "kind": kind, "waited": waited}
            )
        return stalled

    async def _on_stall(self, stalled: list[dict], names: dict[int, str], now: datetime) -> dict:
        """有僵死行:首检出一次声,持续期间冻结同 key(别每 2 分钟喊一遍)。"""
        first_seen = self._stall_since
        if first_seen is not None:
            logger.warning(
                f"[queue_sentinel] 队列僵死持续中(已报过 key={EVENT_QUEUE_STALL}:{first_seen}):"
                f"积压 {len(stalled)} 单"
            )
            return {"checked": True, "stalled": len(stalled), "confirmed": len(stalled),
                    "alerted": False, "incident_ts": first_seen}
        first_seen = int(now.replace(tzinfo=timezone.utc).timestamp())
        self._stall_since = first_seen
        longest = max(s["waited"] for s in stalled)
        kinds = sorted({s["kind"] for s in stalled})
        accounts = sorted({s["account_id"] for s in stalled if s["account_id"] is not None})
        # keyword2 只有 20 格,要装「谁 + 多久」。**谁优先**:名字是老板动手的依据,
        # 而"最久 N 分"在 k1 已经说了是僵死、量级也在 k1 —— 装不下就丢时长,绝不丢名字
        # (单账号时降级成"1 个号"等于把唯一有用的信息扔了,那是 0.24.18 预览时抓到的)。
        who = (
            _fit_line([names.get(a, f"号{a}") for a in accounts], "", "个号")
            if accounts else "无账号任务"
        )
        tail = f" 最久{int(max(s['waited'] for s in stalled) // 60)}分"
        account_line = who + tail if len(who) + len(tail) <= _ops_notify.FIELD_MAX else who
        logger.error(
            f"[queue_sentinel] ⚠️ 队列疑似僵死:{len(stalled)} 单 queued 无人认领,"
            f"最久等待 {int(longest // 60)} 分钟,类型 {kinds},涉及账号 {accounts}。"
            f"原因未知(worker 进程死/派发循环卡住/DB 写锁都可能),先看 worker 是否活着"
        )
        await self._alert(
            EVENT_QUEUE_STALL,
            f"{EVENT_QUEUE_STALL}:{first_seen}",
            _ops_notify.compose_fields(
                # 可见面只有这两格:第一格说"出了什么事 + 量级",第二格说"多久 + 谁"
                keyword1=f"队列僵死积压{len(stalled)}单",
                keyword2=account_line,
                first="小红书队列疑似僵死",
                keyword4=_fit_line(kinds, "类型:", "类"),
                # 判据纪律:原因未知就写未知,绝不替人押一个单一可能性。
                # ⚠️ 这两格看不见,处置指引真正的落点是 events 的 next 与 subject。
                remark="原因未知,先查 worker 活没活",
            ),
            subject=(
                f"队列疑似僵死:{len(stalled)} 单 queued 无人认领,最久 "
                f"{int(longest // 60)} 分钟,涉及账号 {[names.get(a, a) for a in accounts]}"
            ),
            evidence=[s["id"] for s in stalled[:5]],
            next_="查 worker 进程与派发心跳日志(原因未知:进程死/循环卡住/写锁均可能)",
        )
        return {"checked": True, "stalled": len(stalled), "confirmed": len(stalled),
                "alerted": True, "incident_ts": first_seen}

    async def _on_stall_clear(self, now: datetime) -> dict:
        """没有僵死行:在办事故则推 ``:recovered`` 并清内存态;本来就没事故则什么都不做。"""
        first_seen = self._stall_since
        if first_seen is None:
            return {"checked": True, "stalled": 0, "confirmed": 0, "alerted": False,
                    "incident_ts": None}
        self._stall_since = None
        lasted = int(now.replace(tzinfo=timezone.utc).timestamp()) - first_seen
        logger.info(f"[queue_sentinel] 队列已恢复(事故持续 {lasted // 60} 分钟)")
        await self._alert(
            EVENT_QUEUE_STALL,
            f"{EVENT_QUEUE_STALL}:{first_seen}:recovered",
            _ops_notify.compose_fields(
                keyword1="小红书队列已恢复",
                keyword2=f"积压清空 持续{lasted // 60}分",
                first="小红书队列已恢复",
                keyword4="自动恢复,无需处理",
                remark="如反复发生请查 worker 稳定性",
            ),
            subject=f"队列僵死已恢复:持续 {lasted // 60} 分钟后队列重新流动",
            evidence=[f"{EVENT_QUEUE_STALL}:{first_seen}"],
            status="done",
        )
        return {"checked": True, "stalled": 0, "confirmed": 0, "alerted": True,
                "incident_ts": None}

    # ---------------- 检查二:视频笔记素脸(整改 E)----------------

    async def check_bare_cover(self) -> dict:
        """已发布 + 带封面的**视频**任务,过阈值仍无"封面真挂上"的凭据 → 判素脸。

        **判据是效果不是动作**:补救单 status=done 只说明那次任务跑完了,不说明封面真
        换上了(它可能其余组件成功、封面那步失败仍落 done)。故只认两种凭据:

        - 发布回执 ``result_json.components.cover.status == "done"``;
        - 补救单(``note_components`` 且 payload 带 cover)结果里 ``applied.cover is True``
          或 ``components.cover.status == "done"``。

        **区分两类证据**(A 族纪律:缺席不是证据):回执明示 error 是"确认没挂上",回执
        整个缺失是"不知道挂没挂"。两种都出声(都得有人去看一眼),但文案不混为一谈。
        """
        now = datetime.utcnow()
        cutoff = now - timedelta(seconds=self._bare_cover_after)
        floor = now - timedelta(seconds=self._lookback)
        published_at_ = func.coalesce(PublishJob.published_at, PublishJob.started_at)
        try:
            async with self._session_factory() as session:
                rows = (
                    await session.execute(
                        select(
                            PublishJob.id,
                            PublishJob.account_id,
                            PublishJob.note_id,
                            PublishJob.title,
                            PublishJob.result_json,
                            published_at_.label("done_at"),
                        )
                        .where(PublishJob.status == "published")
                        .where(PublishJob.video_path.is_not(None), PublishJob.video_path != "")
                        .where(PublishJob.cover_path.is_not(None), PublishJob.cover_path != "")
                        .where(published_at_.is_not(None))
                        .where(published_at_ <= cutoff, published_at_ >= floor)
                        .order_by(published_at_)
                    )
                ).all()
                if not rows:
                    return await self._settle_bare([], [], now)
                remediated = await self._remediated_note_ids(session, floor)
                names = await self._account_names(session, [r[1] for r in rows])
                note_ids = [str(r[2] or "").strip() for r in rows if str(r[2] or "").strip()]
                visibility = await self._visibility_state(session, note_ids)
                already_private = await self._already_private(session, note_ids)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[queue_sentinel] 素脸检查读库失败,本轮不判定(不误报): {exc}")
            return {"checked": False, "error": str(exc)}

        bare: list[dict] = []
        healthy_keys: list[str] = []
        for job_id, account_id, note_id, title, result_json, done_at in rows:
            note_id = (note_id or "").strip()
            # dedupe key **恒定用 publish_job id**:note_id 会被台账联动事后回填,拿它
            # 当 key 会在回填那一刻漂移 —— 同一篇按新 key 再报一次,而 recovered 又对
            # 不上已经报过的旧 key(0.24.17 审查 P1)。job id 从建单起就不再变。
            key = f"{EVENT_BARE_COVER}:job{job_id}"
            receipt = ((_loads(result_json).get("components") or {}).get("cover") or {})
            if receipt.get("status") == "done" or (note_id and note_id in remediated):
                healthy_keys.append(key)
                continue
            if not note_id:
                # DEBT #56 裂行:发布行没落到 note_id,补救单**永远连不上**这篇 ——
                # 封面早补好了也照样查不到凭据。这不是"没封面",是"无法核对";
                # 写成没封面会指人去做一件可能已经做过的事,而真正该修的是台账联动。
                evidence_class = "台账缺note_id"
            elif receipt:
                evidence_class = "回执失败"
            else:
                evidence_class = "回执缺失"
            bare.append({
                "key": key,
                "job_id": job_id,
                "note_id": note_id,
                "account_id": account_id,
                # 这篇的转私密任务台账态:None=从没入过队 / queued|running|done|error
                "vis_status": (visibility.get(note_id) or {}).get("status"),
                "vis_job_id": (visibility.get(note_id) or {}).get("id"),
                "already_private": note_id in already_private,
                "title": title or "",
                "account": names.get(account_id, f"号{account_id}"),
                "done_at": done_at,
                # 三态互不通用:确认没挂上 / 不知道挂没挂 / 根本没法查
                "evidence_class": evidence_class,
                "checkable": bool(note_id),
            })
        # 「这篇被我们转过私密」按**台账**重算,不靠内存:恢复文案要据此说清
        # 「封面补上了,但笔记还私密着,得人工转回公开」。
        self._auto_privated = {
            f"{EVENT_BARE_COVER}:job{r[0]}"
            for r in rows
            if (visibility.get(str(r[2] or "").strip()) or {}).get("status") == "done"
        }
        return await self._settle_bare(bare, healthy_keys, now)

    async def _visibility_state(self, session, note_ids: list[str]) -> dict[str, dict]:
        """每篇笔记**最近一条**转私密任务的台账态:``{note_id: {"status", "id"}}``。

        这是自动转私密的**幂等真源**,而且刻意不用内存:哨兵住在 api 里,重启就忘;
        而"这篇有没有已经排过队"必须跨重启成立,否则每次重启都给同一篇再排一次,
        同号会话闸很快就被这种重复灌满(风控红线 4 次/小时)。台账天然满足这一点。

        只认 ``target_privacy=1`` 的行(转回公开那种不算,那是人工在往回改)。
        """
        if not note_ids:
            return {}
        rows = (
            await session.execute(
                select(BrowserJob.id, BrowserJob.payload, BrowserJob.status,
                       BrowserJob.created_at)
                .where(BrowserJob.kind == "note_visibility")
                .order_by(BrowserJob.created_at)
            )
        ).all()
        wanted = set(note_ids)
        latest: dict[str, dict] = {}
        for job_id, payload, status, _created in rows:
            data = _loads(payload)
            nid = str(data.get("note_id") or "").strip()
            if nid not in wanted or data.get("target_privacy") != _PRIVACY_SELF_ONLY:
                continue
            latest[nid] = {"status": status, "id": job_id}   # 按时间升序,最后一条即最近
        return latest

    async def _already_private(self, session, note_ids: list[str]) -> set[str]:
        """台账里**已经是仅自己可见**的笔记(``permission_code=1``)。

        用来省掉一次无谓的浏览器会话:运营已经手工藏起来的笔记再排一次转私密,
        执行层会回 ``skipped``(实查过:已是目标档位就点取消、不提交),结果无害,
        但白烧一次 camoufox —— 而同号一小时只有 4 次额度,那是风控红线不是配额。

        ``permission_code`` 为 NULL 是**未知**不是公开(台账口径写死过),未知就照常排队:
        真已私密最坏也就是一次 skipped,而漏转的代价是笔记素脸挂在公开面上。
        """
        if not note_ids:
            return set()
        rows = (
            await session.execute(
                select(PublishedNote.note_id).where(
                    PublishedNote.note_id.in_(note_ids),
                    PublishedNote.permission_code == _PRIVACY_SELF_ONLY,
                )
            )
        ).all()
        return {r[0] for r in rows}

    async def _auto_private(self, bare: list[dict], now: datetime) -> int:
        """确认真素脸 → 入队一条转私密任务(整改 F);返回本轮入队条数。

        **只对能核对的那档动手**:``note_id`` 缺失(「无法核对」档)一律不转 —— 转私密
        本身就需要 note_id 定位,而且"查不到凭据"不等于"没封面",凭一个查不了的判断去
        改线上可见性,错了没人拦得住。

        四道护栏:开关(``AUTO_PRIVATE_ON_BARE_COVER``)/ 单轮条数上限(系统性误判时
        不许批量转灭全矩阵)/ 台账幂等(每篇只入队一次,跨重启成立)/ 已私密不重排。

        入队失败**不重试也不吞**:记 warning,下一轮台账里仍查不到这篇的行,自然重来。
        """
        if not self._auto_private_enabled:
            return 0
        starter = self._start_visibility
        if starter is None:
            from app.services import note_visibility

            starter = note_visibility.start_change
        queued = 0
        for item in bare:
            if queued >= self._max_alerts:
                logger.info(
                    f"[queue_sentinel] 本轮转私密已达上限 {self._max_alerts} 条,余下的下轮再说"
                )
                break
            if not item["checkable"]:
                continue          # 无法核对 ≠ 素脸,不动线上可见性
            if item["vis_status"] is not None:
                continue          # 已经排过队(含失败:非幂等任务绝不自动重排,改走告警)
            if item["already_private"]:
                continue          # 已经是仅自己可见,省一次会话
            try:
                change_id = starter(
                    item["account_id"], item["note_id"], item["title"] or "",
                    _PRIVACY_SELF_ONLY, _SYSTEM_OPERATOR_ID,
                )
            except Exception as exc:  # noqa: BLE001 — 入队失败不许打断巡检
                logger.warning(
                    f"[queue_sentinel] 转私密入队失败(下轮重来) note_id={item['note_id']}: {exc}"
                )
                continue
            item["vis_status"] = "queued"
            item["vis_job_id"] = change_id
            queued += 1
            logger.warning(
                f"[queue_sentinel] 素脸确认,已排队转仅自己可见:账号 {item['account']} "
                f"《{item['title'][:20]}》 note_id={item['note_id']} change_id={change_id}"
            )
        return queued

    async def _alert_auto_private_failures(self, bare: list[dict], now: datetime) -> int:
        """转私密任务落了 error → **再出一声**(整改 F 的 fail-loud 闭环)。

        不补这一声,失败就是全静默:笔记仍然公开、素脸挂着,而系统"以为"自己已经降级过了
        —— 比不做自动降级更危险,因为它制造了一个没人再去看的假安全感。

        非幂等任务不自动重排(重排可能把人工刚改回公开的笔记再藏一次),所以这声告警的
        下一步是**人工**。
        """
        pushed = 0
        for item in bare:
            if item.get("vis_status") != "error":
                continue
            vis_job = str(item.get("vis_job_id") or "")
            if not vis_job or vis_job in self._auto_private_failed_alerted:
                continue
            self._auto_private_failed_alerted.add(vis_job)
            logger.error(
                f"[queue_sentinel] ⚠️ 自动转私密失败,笔记仍公开且素脸:账号 "
                f"{item['account']} note_id={item['note_id']} change_id={vis_job}"
            )
            await self._alert(
                EVENT_AUTO_PRIVATE_FAILED,
                f"{EVENT_AUTO_PRIVATE_FAILED}:{vis_job}",
                _ops_notify.compose_fields(
                    keyword1="转私密失败仍公开",
                    keyword2=_who(item["account"], item["title"]),
                    first="自动转私密失败",
                    keyword4="笔记仍公开素脸",
                    remark="需人工转私密并补封面",
                ),
                subject=(
                    f"自动转私密失败:{item['account']}《{item['title'][:20]}》"
                    f"note_id={item['note_id']} 仍是公开且没封面,需人工处置"
                ),
                evidence=[f"note_visibility_job={vis_job}", f"note_id={item['note_id']}"],
                next_="人工把该笔记转为仅自己可见并补封面(非幂等任务不自动重排)",
            )
            pushed += 1
        return pushed

    def _recovered_fields(self, key: str, now: datetime) -> dict:
        """单篇恢复的文案。**转过私密的那些不能只说"已补上"**。

        语义边界(0.24.18 裁决点名要想清楚的那个):转私密只是止血,不是修好。封面补上
        之后素脸判据自然消失、recovered 照常触发,但**笔记这时还是仅自己可见** ——
        只说"封面已补上"会让人以为一切复原,而实际上它还躺在只有自己看得见的地方。
        私密笔记仍在扫描范围内(publish_jobs 照查),所以判据本身不受转私密影响。
        """
        privated = key in self._auto_privated
        return _ops_notify.compose_fields(
            keyword1="笔记封面已补上",
            # 可见面必须自己说清"还没完":只说"已补上"会让人以为一切复原
            keyword2="仍私密 待人工转公开" if privated else "已确认挂上 自动核销",
            first="笔记封面已补上",
            keyword4="待人工转公开" if privated else "自动核销",
            remark="补封面后请人工转回公开" if privated else "凭据来自补救单回读",
        )

    async def _remediated_note_ids(self, session, floor: datetime) -> set[str]:
        """补救单里**封面真挂上了**的 note_id 集合(动作完成 ≠ 效果达成,只认回读为真的)。

        只扫 ``floor`` 之后建的补救单:补救必然发生在发布之后,而候选笔记全在回看窗口内,
        所以窗口外的补救单不可能对应任何候选 —— 台账逐月长大,这道过滤让开销不跟着长。
        """
        rows = (
            await session.execute(
                select(BrowserJob.payload, BrowserJob.result).where(
                    BrowserJob.kind == "note_components",
                    BrowserJob.status == "done",
                    BrowserJob.created_at >= floor,
                )
            )
        ).all()
        fixed: set[str] = set()
        for payload, result in rows:
            p = _loads(payload)
            note_id = str(p.get("note_id") or "").strip()
            if not note_id or not str(p.get("cover") or "").strip():
                continue
            res = _loads(result)
            applied = (res.get("applied") or {}).get("cover")
            comp = ((res.get("components") or {}).get("cover") or {}).get("status")
            if applied is True or comp == "done":
                fixed.add(note_id)
        return fixed

    async def _settle_bare(self, bare: list[dict], healthy_keys: list[str], now: datetime) -> dict:
        """比对内存态:新素脸出声、已修复推 recovered、滚出回看窗口的静默移出。"""
        bare_keys = {b["key"] for b in bare}
        new_bare = [b for b in bare if b["key"] not in self._bare_alerted]
        in_window = bare_keys | set(healthy_keys)
        recovered = sorted(self._bare_alerted & set(healthy_keys))
        # 滚出回看窗口的:不知道到底修没修,**不推 recovered**(那是替它宣布好了),
        # 只从内存态移出止损 —— 缺席不是证据,这条在两个方向上都成立。
        self._bare_alerted = (self._bare_alerted & in_window) - set(recovered) | bare_keys

        # **先转私密再推告警**:告警文案要说"已排队转私密",那就得是已经排了队的事实,
        # 顺序反了就成了预告(行动没发生就先宣布,正是本仓反复栽过的那类话术)。
        auto_queued = await self._auto_private(bare, now)
        if new_bare:
            await self._push_bare(new_bare, now)
        if recovered:
            await self._push_recovered(recovered, now)
        failed_alerts = await self._alert_auto_private_failures(bare, now)
        return {
            "checked": True,
            "bare": len(bare),
            "new_alerts": len(new_bare),
            "recovered": len(recovered),
            "auto_privated": auto_queued,
            "auto_private_failed_alerts": failed_alerts,
        }

    @staticmethod
    def _bare_copy(item: dict) -> dict:
        """一篇的告警文案。**能不能核对决定它说什么** —— 三态各有各的下一步动作。

        note_id 缺失那一档绝不说"没封面/去补封面":补救单是按 note_id 连回来的,连不上
        就等于查不到凭据,封面很可能早补好了。指人去补一遍已经做过的事,还把真正该修的
        台账联动盖过去 —— 缺席不是证据,这是同一条纪律在文案层的落法(0.24.17 审查 P1)。
        """
        if not item["checkable"]:
            return {
                "headline": "笔记封面无法核对",
                "first": "笔记封面无法核对",
                "keyword2": item["title"] or "(无标题)",
                "remark": "先修台账联动 DEBT#56",
                "subject": (
                    f"封面无法核对:{item['account']}《{item['title'][:20]}》"
                    f"发布 {_bj(item['done_at'])},台账没落到 note_id,补救单连不上这篇"
                    f"(不等于没封面,DEBT #56)"
                ),
                "next_": "先修 note_id 台账联动(DEBT #56);在那之前这篇封面无从核对",
            }
        # 已排队转私密的那些:文案说**排队**不说**已转**——这一刻任务还在队列里,
        # 说"已转仅自己可见"是把行动当成效果宣布,而它可能失败(失败另有一声告警)。
        privated = item.get("vis_status") in ("queued", "running", "done")
        return {
            # 可见面第一格:已排队转私密的要在这一格就说出来(它是处置结果,不是细节)
            "headline": "素脸已排队转私密" if privated else "视频笔记没封面",
            "first": "视频笔记没封面",
            "keyword2": "已排队转仅自己可见" if privated else (item["title"] or "(无标题)"),
            "remark": "补封面后人工转回公开" if privated else "去后台给这篇补封面",
            "subject": (
                f"视频笔记素脸:{item['account']}《{item['title'][:20]}》"
                f"发布 {_bj(item['done_at'])} 后仍无封面凭据({item['evidence_class']})"
                + ("；已自动排队转为仅自己可见,补封面后需人工转回公开" if privated else "")
            ),
            "next_": (
                "补封面(note-components 带 cover)后人工把笔记转回公开可见"
                if privated else "给这篇挂封面(note-components 带 cover),或核对是否真素脸"
            ),
        }

    async def _push_bare(self, new_bare: list[dict], now: datetime) -> None:
        """逐篇出声;单轮超过上限就合并成一条(events 仍逐篇留全量,不因合并丢证据)。"""
        for item in new_bare:
            logger.error(
                f"[queue_sentinel] ⚠️ 封面异常({item['evidence_class']}):账号 "
                f"{item['account']} 《{item['title'][:20]}》 "
                f"note_id={item['note_id'] or '(空)'} job={item['job_id']}"
            )
        if len(new_bare) <= self._max_alerts:
            for item in new_bare:
                copy = self._bare_copy(item)
                await self._alert(
                    EVENT_BARE_COVER,
                    item["key"],
                    _ops_notify.compose_fields(
                        keyword1=copy["headline"],
                        # 「谁」:账号名不可截,余量给标题
                        keyword2=_who(item["account"], item["title"]),
                        first=copy["first"],
                        keyword4=item["evidence_class"],
                        remark=copy["remark"],
                    ),
                    subject=copy["subject"],
                    evidence=[
                        f"publish_job={item['job_id']}",
                        f"note_id={item['note_id'] or '(空,见 DEBT #56)'}",
                    ],
                    next_=copy["next_"],
                )
            return
        # 合并:十几条同时炸只会把人刷屏,刷屏的告警等于没有告警
        accounts = sorted({b["account"] for b in new_bare})
        earliest = min(b["done_at"] for b in new_bare)
        # 逐篇进事故台账(合并只合并"推送"这一层)。**丢线程里做**:这是同步文件 IO,
        # 洪峰时刻正是条数最多的时候,串在 api 事件循环上等于挑最坏的时刻卡住它。
        for item in new_bare:
            copy = self._bare_copy(item)
            await asyncio.to_thread(
                self._notifier.append_event,
                f"{copy['first']}:{item['account']}《{item['title'][:20]}》"
                f"({item['evidence_class']})",
                type_="incident", status="failed",
                evidence=[f"publish_job={item['job_id']}",
                          f"note_id={item['note_id'] or '(空)'}"],
                next_=copy["next_"],
                path=self._events_path,
            )
        await self._alert(
            EVENT_BARE_COVER,
            f"{EVENT_BARE_COVER}:batch:{int(now.replace(tzinfo=timezone.utc).timestamp())}",
            _ops_notify.compose_fields(
                # 合并档不说"没封面":这批里可能混着"无法核对"那一档,一句话盖两种处境
                # 就把其中一种说错了
                keyword1=f"笔记封面异常{len(new_bare)}篇",
                # 同理:名字优先,"最早MM-DD HH:MM" 装得下才带
                keyword2=_with_tail(
                    _fit_line(accounts, "", "个号"), f" 最早{_bj(earliest)}"
                ),
                first=f"笔记封面异常 {len(new_bare)} 篇",
                keyword4="疑发布侧封面回归",
                remark="先查发布链封面步再逐篇补",
            ),
            subject=f"笔记封面异常 {len(new_bare)} 篇(单轮超上限已合并推送,逐篇明细见事故台账)",
            evidence=[b["key"] for b in new_bare[:5]],
            next_="先查发布链封面步是否整体回归,再逐篇补封面",
        )

    async def _push_recovered(self, recovered: list[str], now: datetime) -> None:
        """封面补上了 → 推 ``:recovered``;同样受单轮条数上限约束。"""
        if len(recovered) <= self._max_alerts:
            for key in recovered:
                await self._alert(
                    EVENT_BARE_COVER,
                    f"{key}:recovered",
                    self._recovered_fields(key, now),
                    subject=f"素脸已修复:{key}",
                    evidence=[key],
                    status="done",
                )
            return
        await self._alert(
            EVENT_BARE_COVER,
            f"{EVENT_BARE_COVER}:batch:{int(now.replace(tzinfo=timezone.utc).timestamp())}:recovered",
            _ops_notify.compose_fields(
                keyword1=f"笔记封面已补{len(recovered)}篇",
                keyword2=("其中有仍私密待转公开"
                          if any(k in self._auto_privated for k in recovered)
                          else "已确认挂上 自动核销"),
                first=f"笔记封面已补 {len(recovered)} 篇",
                keyword4="自动核销",
                remark=("其中转过私密的仍需人工转回公开"
                        if any(k in self._auto_privated for k in recovered)
                        else "凭据来自补救单回读"),
            ),
            subject=f"素脸已修复 {len(recovered)} 篇(合并推送)",
            evidence=recovered[:5],
            status="done",
        )

    # ---------------- 公共 ----------------

    async def _account_names(self, session, account_ids: list) -> dict[int, str]:
        """账号 id → 名称(⛔ 告警里一律写名称不写编号);查不到的留给调用方兜底。"""
        ids = sorted({a for a in account_ids if a is not None})
        if not ids:
            return {}
        rows = (
            await session.execute(
                select(XhsAccount.id, XhsAccount.name).where(XhsAccount.id.in_(ids))
            )
        ).all()
        return {row[0]: (row[1] or f"号{row[0]}") for row in rows}

    async def _alert(self, event_type: str, dedupe_key: str, fields: dict, **kwargs) -> None:
        """双写一条告警;**任何异常都吞掉** —— 告警发不出去不许影响巡检与 api。

        recovered 复用同一 ``event_type``、只换 ``dedupe_key``:端点侧的 event_type 是否
        接受新族值我们没实测过,而"恢复通知发不出去"比"恢复通知长得像新告警"更糟。
        文案里 first 一栏已写明"已恢复",人一眼分得清。
        """
        try:
            # 发送是同步阻塞 IO(httpx + 文件写),丢线程里做:api 的事件循环
            # 不能为了一条告警卡上 10 秒。
            await asyncio.to_thread(
                self._notifier.raise_alert,
                event_type, dedupe_key, fields,
                events_path=self._events_path, **kwargs,
            )
        except Exception:  # noqa: BLE001
            logger.exception("[queue_sentinel] 告警双写异常(已吞,不影响巡检)")

    async def _sleep(self, timeout: float) -> None:
        """可被 stop() 立即打断的休眠;未 start 时退化为普通 sleep(便于直接调 check_once 测试)。"""
        if self._stop_event is None:
            await asyncio.sleep(timeout)
            return
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            pass

    async def stop(self) -> None:
        if self._stop_event is not None:
            self._stop_event.set()
        if self._loop_task is not None:
            await self._loop_task
            self._loop_task = None
