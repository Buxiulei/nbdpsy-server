"""运维告警出声:``events.jsonl`` 追加 + 主后端微信推送端点(哑管道)。

**为什么单独一层**(2026-08-22 事故 + DEBT #54):worker 派发循环僵死 56 分钟,
journal 里一行痕迹都没有,靠发布失败才暴露;而 egress_guard 那种"只 ``logger.error``
不出声"的告警连报六天没人读 —— **日志不是告警**。凡是需要人动手的信号,必须走到人。

两个 sink,**次序固定:先本地台账、后远端推送**:

1. ``events.jsonl``(NBDpsy 秘书状态层,只追加):本机文件,不依赖网络与密钥,是
   事故的第一手台账。先写它保证"推送挂了事故也留痕";
2. 内部告警端点(主后端持有服务号 access_token,本服务**绝不自建推送**):HMAC 签名
   POST,失败**本身也写一条 events**(否则"告警失败"成了新的静默失败)。

**fail-safe 是本模块的硬契约**:所有公开函数都吞异常、都不抛。哨兵是来发现脆弱的,
它自己绝不能变成新的脆弱层 —— 告警链路挂掉最多是"没出声",绝不能把 api 主功能拖下水。

⛔ **密钥只进 HMAC,不进任何日志/返回值/事件行**。签完的 body 字节一个都不许再动
(重新序列化、改键序都会让签名失效,而端点报的是 401 不是"body 变了")。
"""

import hashlib
import hmac
import json
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
from loguru import logger

from app.core.config import settings

# 微信模板字段实测长度上限:keyword 每格 20 字,remark 30 字(超了端点不报错,是**静默截断**)
FIELD_MAX = 20
REMARK_MAX = 30
# 模板的六个槽,**一个都不能少**:端点严格反序列化,缺一个直接 400
# `missing field keywordN`(2026-08-22 真发单变量实测)。clamp_fields 只截长不补缺,
# 所以"少给一个槽"这种错在发出去之前没有任何人拦得住 —— 故有下面那道 compose。
FIELD_KEYS = ("first", "keyword1", "keyword2", "keyword3", "keyword4", "remark")
# ⚠️ **keyword3 是时间槽**:端点把它映到微信模板的 time6,格式不对回 47003
# "data.time6.value invalid" → 502 all_delivery_failed。同日三发实测:
# "链路验收" 连败两发,"2026-08-22 17:10" 一发即 200 delivered=1。
# 换句话说,往这个槽里放文案 = 那条告警的微信腿静默死(events 腿照常,更难发现)。
TIME_SLOT_KEY = "keyword3"
TIME_SLOT_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$")
# 槽缺值时的占位:空串没验过会不会也触发 47003/400,给个明确的字面值最稳
_SLOT_PLACEHOLDER = "无"
# 推送 HTTP 超时(秒):告警是旁路,不值得为它卡住哨兵循环
_TIMEOUT_S = 10
# events.jsonl 的 actor 标识(秘书状态层按它认哪条线写的)
ACTOR = "xhs-server-sentinel"
# 北京时间(events.jsonl 的 ts 口径,与其它线一致)
_TZ_BEIJING = timezone(timedelta(hours=8))


def clamp(text, cap: int) -> str:
    """按模板格上限截断(超长补省略号);None/非串归一成空串。

    截断而不是报错:**告警宁可缺尾巴也不能断更**(端点对超长是静默截断,我们自己截
    至少能保证"要你做什么"那半句留在前面)。
    """
    s = "" if text is None else str(text)
    return s if len(s) <= cap else s[: cap - 1] + "…"


def slot_time(value: datetime | None = None) -> str:
    """北京时间 ``YYYY-MM-DD HH:MM`` —— ``keyword3``(time6 槽)唯一合法的形状。

    传 naive UTC 时刻(库里的时间都是这个口径)会被换算成北京时间;不传取此刻。
    """
    if value is None:
        return datetime.now(_TZ_BEIJING).strftime("%Y-%m-%d %H:%M")
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(_TZ_BEIJING).strftime("%Y-%m-%d %H:%M")


def compose_fields(
    *, first: str, keyword1: str, keyword2: str, when, keyword4: str, remark: str
) -> dict:
    """构造六槽齐全、``keyword3`` 恒为时间的 fields。**所有告警路径只准走这里。**

    存在的理由是把两类"发出去才知道"的错挡在编译期一侧:①少给一个槽 → 400;
    ②``keyword3`` 放文案 → 47003 静默死。两者都不会在本地测出来,只会在真发时暴露,
    而告警恰恰是那种"平时不发、要发的时候必须成"的东西。

    ``when``:该告警的代表时刻(naive UTC 或 datetime;``None`` = 此刻)。语义由调用方
    按告警类型定 —— 新事故给事发/首检时刻,恢复给恢复时刻,素脸给那篇的发布时刻。
    """
    return {
        "first": first,
        "keyword1": keyword1,
        "keyword2": keyword2,
        TIME_SLOT_KEY: slot_time(when),
        "keyword4": keyword4,
        "remark": remark,
    }


def _ensure_slots(fields: dict, event_type: str) -> dict:
    """发送前最后一道:补齐缺的槽、修掉不合法的时间槽,**并大声记 ERROR**。

    为什么是"修"不是"拒发":修完那条告警至少还能到人,拒发就只剩没人读的 events 腿
    (DEBT #54 的老病)。**修本身是 bug 的证据**,所以日志按 ERROR 记、结构牙在 CI 里
    盯着 —— 真出现"被修过"的告警,说明有条路径绕开了 compose_fields。
    """
    fixed = dict(fields or {})
    missing = [k for k in FIELD_KEYS if not str(fixed.get(k) or "").strip()]
    for key in missing:
        fixed[key] = _SLOT_PLACEHOLDER
    slot = str(fixed.get(TIME_SLOT_KEY) or "")
    bad_slot = not TIME_SLOT_RE.match(slot)
    if bad_slot:
        fixed[TIME_SLOT_KEY] = slot_time()
    if missing or bad_slot:
        logger.error(
            f"[ops_notify] 告警字段不合契约已就地修补(有路径绕开了 compose_fields):"
            f"event_type={event_type} 缺槽={missing} 时间槽非法={bad_slot!r}"
        )
    # 槽是固定六个:多出来的键一律丢掉(端点严格反序列化,多一个也可能 400)
    return {k: fixed[k] for k in FIELD_KEYS}


def clamp_fields(fields: dict) -> dict:
    """整份字段按 first/keyword* → 20 字、remark → 30 字截断。"""
    return {
        k: clamp(v, REMARK_MAX if k == "remark" else FIELD_MAX)
        for k, v in (fields or {}).items()
    }


def append_event(
    subject: str,
    *,
    type_: str = "incident",
    status: str = "failed",
    evidence: list | None = None,
    next_: str | None = None,
    path: str | None = None,
) -> bool:
    """往 events.jsonl 追加一行事件;成功返回 True,任何失败只 warning 返回 False。

    ⛔ **只追加**(``"a"`` 模式,O_APPEND 并发安全)。多条线在同一个文件上写,任何
    read-modify-write 都会静默吃掉别人刚写的行 —— 那个事故已经发生过。

    ``evidence=[]`` 是合法值(表示未验证),与"没有这个键"语义不同,故恒给数组。
    """
    line = {
        "ts": datetime.now(_TZ_BEIJING).strftime("%Y-%m-%dT%H:%M:%S+08:00"),
        "actor": ACTOR,
        "type": type_,
        "subject": subject,
        "status": status,
        "evidence": list(evidence or []),
    }
    if next_:
        line["next"] = next_
    target = Path(path or settings.OPS_EVENTS_PATH)
    try:
        with target.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(line, ensure_ascii=False) + "\n")
        return True
    except Exception as exc:  # noqa: BLE001 — 告警链路绝不抛
        logger.warning(f"[ops_notify] events 追加失败(不影响主流程): {exc}")
        return False


def notify(event_type: str, dedupe_key: str, fields: dict) -> dict:
    """POST 内部告警端点;返回 ``{ok, status, delivered, failed, dedupe_hit, error}``。

    三键(URL/SOURCE/SECRET)任一为空 = 推送未配置,直接返回 ``error="notify_not_configured"``
    而**不算异常** —— 开发/测试环境本就不该外发,那是配置态不是故障。

    ``dedupe_hit=True`` 视为**未证实送达**,不计 ok(端点认为这条重复了,没真推给人;
    见发布健康巡检设计 §0 判据表)。
    """
    url = (settings.NBDPSY_WECHAT_NOTIFY_URL or "").strip()
    source = (settings.NBDPSY_WECHAT_NOTIFY_SOURCE or "").strip()
    secret = settings.NBDPSY_WECHAT_NOTIFY_SECRET or ""
    if not (url and source and secret):
        logger.info(f"[ops_notify] 推送未配置,跳过(仍已写 events) event_type={event_type}")
        return {"ok": False, "status": None, "delivered": 0, "failed": 0,
                "dedupe_hit": False, "error": "notify_not_configured"}

    # 签名对象是**发出去的那串字节**,故先定 body 串再签,签完原样发(⛔ 不许再序列化一次)
    body = json.dumps(
        {
            "event_type": event_type,
            "audience": ["tag:ops_alerts"],
            "dedupe_key": dedupe_key,
            "fields": clamp_fields(_ensure_slots(fields, event_type)),
        },
        ensure_ascii=False,
    )
    ts = str(int(time.time()))
    sig = hmac.new(
        secret.encode("utf-8"), f"{ts}\n{body}".encode("utf-8"), hashlib.sha256
    ).hexdigest()
    try:
        resp = httpx.post(
            url,
            content=body.encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "X-Source": source,
                "X-Timestamp": ts,
                "X-Signature": "sha256=" + sig,
            },
            timeout=_TIMEOUT_S,
        )
        try:
            data = resp.json() if resp.content else {}
        except Exception:  # noqa: BLE001 — 端点返回非 JSON 时不掩盖 HTTP 状态
            data = {}
        delivered = int(data.get("delivered") or 0)
        dedupe_hit = bool(data.get("dedupe_hit"))
        ok = resp.status_code == 200 and delivered >= 1
        result = {
            "ok": ok,
            "status": resp.status_code,
            "delivered": delivered,
            "failed": int(data.get("failed") or 0),
            "dedupe_hit": dedupe_hit,
            # ⛔ 只回状态码,不回 body 原文:端点回执里可能带 openid 之类的收件人信息
            "error": None if ok else f"http_{resp.status_code}",
        }
        if ok:
            logger.info(f"[ops_notify] 告警已推送 event_type={event_type} key={dedupe_key}")
        else:
            logger.warning(
                f"[ops_notify] 告警推送未证实送达 event_type={event_type} key={dedupe_key} "
                f"status={resp.status_code} delivered={delivered} dedupe_hit={dedupe_hit}"
            )
        return result
    except Exception as exc:  # noqa: BLE001 — 网络/DNS/超时一律吞掉
        logger.warning(f"[ops_notify] 告警推送异常(不影响主流程) event_type={event_type}: {exc}")
        return {"ok": False, "status": None, "delivered": 0, "failed": 0,
                "dedupe_hit": False, "error": f"exception: {exc}"}


def raise_alert(
    event_type: str,
    dedupe_key: str,
    fields: dict,
    *,
    subject: str,
    evidence: list | None = None,
    next_: str | None = None,
    status: str = "failed",
    events_path: str | None = None,
) -> dict:
    """双写一条告警:先 events.jsonl,后推送;推送失败再补一条 events。返回 notify 的结果。

    次序不可颠倒:本地台账是无依赖的那一层,先落它才能保证"推送链路整条挂掉,事故仍留痕"。
    """
    append_event(
        subject, type_="incident", status=status,
        evidence=evidence, next_=next_, path=events_path,
    )
    result = notify(event_type, dedupe_key, fields)
    if not result.get("ok") and result.get("error") != "notify_not_configured":
        # 告警失败本身也是事故:不写下来,"没人收到告警"就成了新的静默失败。
        # **但"推送没配"不是故障**(三键出厂即空,开发/测试环境本就该是这样):给它也补一条
        # failed,等于每出一次真事故就往共享台账多写一行假事故,还指人去查一个刻意留空的
        # 配置。配置态与故障态混写,台账就不再是可信的事故计数(0.24.17 审查 P2)。
        append_event(
            f"告警推送未送达({event_type}):{result.get('error')}",
            type_="incident", status="failed",
            evidence=[dedupe_key], next_="查 wechat-notify 端点与三键配置",
            path=events_path,
        )
    return result
