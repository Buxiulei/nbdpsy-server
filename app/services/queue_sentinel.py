"""只读台账哨兵:队列僵死(整改 D)+ 视频笔记素脸(整改 E),住 **api 进程**。

**为什么住 api**:2026-08-22 晨,worker 的派发循环 08:13–09:09 僵死,20 单 queued 零
认领,journal 里一行痕迹都没有,靠发布失败才暴露。被监控者自己证明不了自己活着 ——
派发循环死了,它内部的任何自检也一起死。所以哨兵必须站在**另一个进程**里看着它。
api 进程是天然人选:它秒级起停、不碰浏览器、不吃账号会话闸。

**两个检查都是纯台账口径,零浏览器、零写库**:

- ``check_queue_stall``:queued 行等太久 + 该号没有任何在跑任务 → 判派发侧僵死;
- ``check_bare_cover``:已发布的带封面视频笔记,过了阈值仍拿不出"封面真挂上"的凭据
  → 判素脸(2026-08-22 实测:历史带封面视频发布 43 篇,发布侧回执 43/43 全 error,
  近 7 天 18 篇全靠事后补救单救回 —— 封面此刻完全悬在补救那条路上)。

三条自律(哨兵绝不能变成新的脆弱层):

1. **只读**:两个检查都只 select,一个字都不写业务表;
2. **fail-safe**:DB 读失败 / 告警发不出去,只 warning 并跳过本轮,绝不外抛、绝不
   影响 api 主功能;
3. **不误报**:读失败 ≠ "零在跑"(A 族错误 —— 缺席当证据)。查询挂了就当本轮没看过,
   不是当作"没有在跑的任务"然后报僵死;文案也绝不写单一可能性,不知道就写不知道。
"""

import asyncio
import json
from datetime import datetime, timedelta, timezone

from loguru import logger
from sqlalchemy import func, select

from app.core.config import settings
from app.models.browser_job import BrowserJob
from app.models.publish_job import PublishJob
from app.models.xhs_account import XhsAccount
from app.services import ops_notify as _ops_notify
from app.services import queue_status
from app.services.queue_status import not_before_of

# 事件族(dedupe_key 前缀同名;recovered 用同一 event_type + 不同 key,见 _push 注释)
EVENT_QUEUE_STALL = "xhs.queue_stall"
EVENT_BARE_COVER = "xhs.bare_cover"

# 北京时间(给人看的时刻一律 +8:老板不读 UTC)
_TZ_BEIJING = timezone(timedelta(hours=8))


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


def _fit_line(items: list[str], prefix: str, unit: str) -> str:
    """一串名字拼成一行,20 字格装不下就降级成计数("涉及:3 个号")。

    宁可给个数也不给半个名字:被截断的名字("NBDpsy-亲密关…")既认不出是谁,又让人
    以为只有它一个。⛔ 账号一律写名称不写编号(老板明确要求:他脑子里只有名字)。
    """
    line = prefix + "、".join(items)
    if len(line) > _ops_notify.FIELD_MAX:
        return f"{prefix}{len(items)} {unit}"
    return line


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
        # 队列僵死事故的首检时刻(unix 秒);None = 当前无在办事故
        self._stall_since: int | None = None
        # 已报过素脸的 dedupe_key(见类 docstring 的重启取舍)
        self._bare_alerted: set[str] = set()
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
        """跑一轮两项检查;单项异常不拖累另一项。返回两项各自的结论(供测试与排查)。"""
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
        return {"queue_stall": stall, "bare_cover": bare}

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

        if stalled:
            return await self._on_stall(stalled, names, now)
        return await self._on_stall_clear(now)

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
            return {"checked": True, "stalled": len(stalled), "alerted": False,
                    "incident_ts": first_seen}
        first_seen = int(now.replace(tzinfo=timezone.utc).timestamp())
        self._stall_since = first_seen
        longest = max(s["waited"] for s in stalled)
        kinds = sorted({s["kind"] for s in stalled})
        accounts = sorted({s["account_id"] for s in stalled if s["account_id"] is not None})
        account_line = (
            _fit_line([names.get(a, f"号{a}") for a in accounts], "涉及:", "个号")
            if accounts else "无账号任务"
        )
        logger.error(
            f"[queue_sentinel] ⚠️ 队列疑似僵死:{len(stalled)} 单 queued 无人认领,"
            f"最久等待 {int(longest // 60)} 分钟,类型 {kinds},涉及账号 {accounts}。"
            f"原因未知(worker 进程死/派发循环卡住/DB 写锁都可能),先看 worker 是否活着"
        )
        await self._alert(
            EVENT_QUEUE_STALL,
            f"{EVENT_QUEUE_STALL}:{first_seen}",
            {
                "first": "小红书队列疑似僵死",
                "keyword1": f"积压 {len(stalled)} 单",
                "keyword2": f"最久等 {int(longest // 60)} 分钟",
                "keyword3": account_line,
                "keyword4": _fit_line(kinds, "类型:", "类"),
                # 判据纪律:原因未知就写未知,绝不在告警里替人押一个单一可能性
                "remark": "原因未知,先查 worker 活没活",
            },
            subject=(
                f"队列疑似僵死:{len(stalled)} 单 queued 无人认领,最久 "
                f"{int(longest // 60)} 分钟,涉及账号 {[names.get(a, a) for a in accounts]}"
            ),
            evidence=[s["id"] for s in stalled[:5]],
            next_="查 worker 进程与派发心跳日志(原因未知:进程死/循环卡住/写锁均可能)",
        )
        return {"checked": True, "stalled": len(stalled), "alerted": True,
                "incident_ts": first_seen}

    async def _on_stall_clear(self, now: datetime) -> dict:
        """没有僵死行:在办事故则推 ``:recovered`` 并清内存态;本来就没事故则什么都不做。"""
        first_seen = self._stall_since
        if first_seen is None:
            return {"checked": True, "stalled": 0, "alerted": False, "incident_ts": None}
        self._stall_since = None
        lasted = int(now.replace(tzinfo=timezone.utc).timestamp()) - first_seen
        logger.info(f"[queue_sentinel] 队列已恢复(事故持续 {lasted // 60} 分钟)")
        await self._alert(
            EVENT_QUEUE_STALL,
            f"{EVENT_QUEUE_STALL}:{first_seen}:recovered",
            {
                "first": "小红书队列已恢复",
                "keyword1": "积压已被认领",
                "keyword2": f"持续 {lasted // 60} 分钟",
                "keyword3": "无需处理",
                "keyword4": "自动恢复",
                "remark": "如反复发生请查 worker 稳定性",
            },
            subject=f"队列僵死已恢复:持续 {lasted // 60} 分钟后队列重新流动",
            evidence=[f"{EVENT_QUEUE_STALL}:{first_seen}"],
            status="done",
        )
        return {"checked": True, "stalled": 0, "alerted": True, "incident_ts": None}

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
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[queue_sentinel] 素脸检查读库失败,本轮不判定(不误报): {exc}")
            return {"checked": False, "error": str(exc)}

        bare: list[dict] = []
        healthy_keys: list[str] = []
        for job_id, account_id, note_id, title, result_json, done_at in rows:
            note_id = (note_id or "").strip()
            key = f"{EVENT_BARE_COVER}:{note_id}" if note_id else f"{EVENT_BARE_COVER}:job{job_id}"
            receipt = ((_loads(result_json).get("components") or {}).get("cover") or {})
            if receipt.get("status") == "done" or (note_id and note_id in remediated):
                healthy_keys.append(key)
                continue
            bare.append({
                "key": key,
                "job_id": job_id,
                "note_id": note_id,
                "title": title or "",
                "account": names.get(account_id, f"号{account_id}"),
                "done_at": done_at,
                # 回执缺失 ≠ 回执说失败:两者都要人看一眼,但不能写成同一句话
                "evidence_class": "回执失败" if receipt else "回执缺失",
            })
        return await self._settle_bare(bare, healthy_keys, now)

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

        if new_bare:
            await self._push_bare(new_bare, now)
        if recovered:
            await self._push_recovered(recovered, now)
        return {
            "checked": True,
            "bare": len(bare),
            "new_alerts": len(new_bare),
            "recovered": len(recovered),
        }

    async def _push_bare(self, new_bare: list[dict], now: datetime) -> None:
        """逐篇出声;单轮超过上限就合并成一条(events 仍逐篇留全量,不因合并丢证据)。"""
        for item in new_bare:
            logger.error(
                f"[queue_sentinel] ⚠️ 视频笔记素脸:账号 {item['account']} "
                f"《{item['title'][:20]}》 note_id={item['note_id'] or '(空)'} "
                f"job={item['job_id']} 证据={item['evidence_class']}"
            )
        if len(new_bare) <= self._max_alerts:
            for item in new_bare:
                await self._alert(
                    EVENT_BARE_COVER,
                    item["key"],
                    {
                        "first": "视频笔记没封面",
                        "keyword1": f"账号 {item['account']}",
                        "keyword2": item["title"] or "(无标题)",
                        "keyword3": f"发布 {_bj(item['done_at'])}",
                        "keyword4": item["evidence_class"],
                        "remark": "去后台给这篇补封面",
                    },
                    subject=(
                        f"视频笔记素脸:{item['account']}《{item['title'][:20]}》"
                        f"发布 {_bj(item['done_at'])} 后仍无封面凭据({item['evidence_class']})"
                    ),
                    evidence=[
                        f"publish_job={item['job_id']}",
                        f"note_id={item['note_id'] or '(空,见 DEBT #56)'}",
                    ],
                    next_="给这篇挂封面(note-components 带 cover),或核对是否真素脸",
                )
            return
        # 合并:十几条同时炸只会把人刷屏,刷屏的告警等于没有告警
        accounts = sorted({b["account"] for b in new_bare})
        earliest = min(b["done_at"] for b in new_bare)
        for item in new_bare:  # 逐篇进事故台账,合并只合并"推送"这一层
            self._notifier.append_event(
                f"视频笔记素脸:{item['account']}《{item['title'][:20]}》({item['evidence_class']})",
                type_="incident", status="failed",
                evidence=[f"publish_job={item['job_id']}", f"note_id={item['note_id'] or '(空)'}"],
                next_="给这篇挂封面(note-components 带 cover)",
                path=self._events_path,
            )
        await self._alert(
            EVENT_BARE_COVER,
            f"{EVENT_BARE_COVER}:batch:{int(now.replace(tzinfo=timezone.utc).timestamp())}",
            {
                "first": f"视频笔记没封面 {len(new_bare)} 篇",
                "keyword1": _fit_line(accounts, "涉及:", "个号"),
                "keyword2": f"最早 {_bj(earliest)}",
                "keyword3": "逐篇见事故台账",
                "keyword4": "疑发布侧封面回归",
                "remark": "先查发布链封面步再逐篇补",
            },
            subject=f"视频笔记素脸 {len(new_bare)} 篇(单轮超上限已合并推送,逐篇明细见上)",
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
                    {
                        "first": "笔记封面已补上",
                        "keyword1": "此前报过素脸",
                        "keyword2": "已确认挂上",
                        "keyword3": "无需处理",
                        "keyword4": "自动核销",
                        "remark": "凭据来自补救单回读",
                    },
                    subject=f"素脸已修复:{key}",
                    evidence=[key],
                    status="done",
                )
            return
        await self._alert(
            EVENT_BARE_COVER,
            f"{EVENT_BARE_COVER}:batch:{int(now.replace(tzinfo=timezone.utc).timestamp())}:recovered",
            {
                "first": f"笔记封面已补 {len(recovered)} 篇",
                "keyword1": "此前报过素脸",
                "keyword2": "已确认挂上",
                "keyword3": "无需处理",
                "keyword4": "自动核销",
                "remark": "凭据来自补救单回读",
            },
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
