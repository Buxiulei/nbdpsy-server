"""发布页 @ 联想浮层**触发与可见性**真号取证(只读取证,绝不发布)。

    用法: .venv/bin/python scripts/probe_mention_dropdown.py <account_id> <一张图片路径> [--force]

## 为什么要这一趟

0.24.7 首个带 @ 的真号发布(job 346)三个 @ 全报 ``mention_dropdown_not_shown``:
回执里 ``layers_seen=14``(与不打 @ 时的页面常驻层数一样)、``item_count=0``、
``candidates=[]``、被拒层全是页头元素。同一次会话、同一个正文框,``#话题`` 的下拉
生产每天成功(340-345 单单 5/5)。也就是说:**采集那一刻,页面上没有任何一个
「position:absolute/fixed + 可见 + 不在 contenteditable 里 + 10..800×10..600」的
元素带着可点行**。两种互斥的解释,静态代码分不开:

- **H1 浮层压根没弹**:``@`` 这条触发链与 ``#`` 不同构 —— 平台要的可能是点工具栏
  「@ 用户」按钮(主仓 ``_insert_one_mention`` 的主路径就是点 ``#showMentionEl``,
  键盘 ``@`` 只是兜底),或者要求 ``@`` 前是行首/真空格(我们打的前导空格在
  contenteditable 行尾会被浏览器转成 ``&nbsp;``),或者要求 ``@`` 之后停一下再打名字。
- **H2 弹了但采集器看不见**:``COLLECT_MENTION_LAYERS_JS`` 的前置过滤(position 必须
  absolute/fixed、尺寸窗口 10..800×10..600、``closest('[contenteditable]')`` 排除)
  是照着话题下拉写的,@ 面板(带头像、可能带自己的搜索框)未必落在同一个窗口里。
  主仓实证过的容器是 ``#mentionList.mention-select-container.active`` —— 它的
  position / 尺寸 / 挂载点本仓**从未取证**(``tests/test_mention_dropdown_realdom.py``
  的那份 DOM 是手写的,不是采回来的)。

本脚本一趟把两者分开:每个刺激动作之后,用**比生产宽得多**的普查(不设尺寸窗口、
不排 contenteditable、连 position:static 但 id/class 带 mention 字样的都收)去数
页面上多了什么,并对每个候选标注"生产采集器收不收它、被哪一条前置过滤挡掉"。

## 对照组(证伪仪表本身)

阶段 A1 先打 ``#心理`` 走一遍同一套普查:话题下拉是**已知会弹**的,它必须在普查里
现形。它现不了形 = 仪表坏了,别拿它的沉默去判 @ 的死活;它现形了,才有资格说
"@ 之后什么都没多出来"。顺带这也是本仓第一次拿到真话题下拉的 DOM 指纹
(id / class / position / 尺寸 / 行数),后面判据要收紧就有地面真值了。

## 五个刺激(顺序即执行顺序,每步之间把正文恢复原样)

- A1 ``#心理``      —— 对照组,验仪表
- B  ``@``          —— 光秃秃一个 @,前面是句号(不带空格)
- C  `` @`` + ``人文薯`` —— 生产同款:前导空格 + 整串敲完(两段分别普查,好看清
                            "@ 那一刻弹没弹" 与 "打完名字还在不在")
- D  换行后 ``@``    —— 行首触发(排除"前导空格被转成 &nbsp; 导致正则不认"的可能)
- E  点工具栏「@ 用户」按钮 —— 主仓主路径;顺带把按钮本身的 id/class 采下来
                            (是不是 ``#showMentionEl``)

## 纪律

- **全程拟人化** ``SyncHumanActions``;注入的 JS 只做**只读求值**,不派事件不改 DOM。
- **绝不点「发布」**;收尾**只删本篇**(按标题 ``测试｜勿发`` 在图文 tab 里唯一命中才删)。
  ⛔ **禁用 ``clean_drafts`` 全清**:这批矩阵号多为收来的个人号,草稿箱可能有号主私人
  存稿,未验证不能当它不存在 —— 全清是对可能存在的他人数据做不可逆删除(发布线裁决,
  2026-08-16)。认卡不唯一或找不到就**宁可不删**,把草稿留箱、在结果里写明,交人工处理。
- 起浏览器前查 ``browser_jobs`` / ``publish_jobs`` 在飞任务:跨进程会话互杀已经出过
  三起,**每次开探针前都要重查一遍在飞与排队**(--force 只在协调员确认无在飞时用)。
- 输出 JSON 落 ``data/scene_captures/``,截图落 ``data/debug_screenshots/``。
"""

import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import asyncio  # noqa: E402

from app.browser.account_locks import account_locks  # noqa: E402
from app.browser.atomic_tasks import XHSPublishAtomicTasks  # noqa: E402
from app.browser.browser_gate import browser_slot  # noqa: E402
from app.browser import draft_cleaner as dc  # noqa: E402
from app.browser.sync_client import SyncClient  # noqa: E402
from app.browser.sync_human_actions import SyncHumanActions  # noqa: E402
from app.services.cookie_check import load_account_cookies  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
OUT_DIR = ROOT / "data" / "scene_captures"
SHOT_DIR = ROOT / "data" / "debug_screenshots"

SESSION_BUDGET_S = 14 * 60      # 自设 deadline:超了就直奔收尾清草稿
POLL_S = 8.0                    # 每个刺激后盯多久(生产只等 1.5-2.5s 就采一次)
POLL_INTERVAL_S = 0.4
TITLE = "测试｜勿发"
BODY = "今天的云很好看，记录一下。"
PROBE_NAME = "人文薯"           # 与 job 346 同一个目标昵称,好跟回执对齐

# ─────────────────────────── 只读 JS 仪表 ───────────────────────────

# 普查:比生产采集器**宽**得多 —— 收两类元素
#   ① 任何 position:absolute/fixed 的元素(生产的起点)
#   ② id/class 带 mention/suggest/dropdown/popup… 字样的元素,**不管 position 是什么**
#      (H2 里"面板不是 absolute 所以生产永远看不见"这条就靠它证实/证伪)
# 每条都标注 collected(生产采集器收不收)与 drop_reason(被哪一条前置过滤挡掉)。
_CENSUS_JS = r"""
(args) => {
    const [name, full] = args;
    const RE = /mention|at-?user|user-?list|user-?select|suggest|dropdown|drop-down|popper|popup|select-container|tribute|panel/i;
    const clsOf = (n) => {
        const c = n && n.className;
        if (!c) return '';
        return typeof c === 'string' ? c : (c.baseVal || '');
    };
    // "像不像一层可点的列表":沿用生产的行判据(≤60 字、宽高 >5、高 <140)
    const rowsOf = (el) => {
        let n = 0;
        const texts = [];
        for (const c of el.querySelectorAll('div, li, a, span, p')) {
            const t = (c.innerText || '').trim().replace(/\s+/g, ' ');
            if (!t || t.length > 60) continue;
            const r = c.getBoundingClientRect();
            if (r.width <= 5 || r.height <= 5 || r.height >= 140) continue;
            n++;
            if (texts.length < 6) texts.push(t);
            if (n >= 60) break;
        }
        return {n: n, texts: texts};
    };
    const out = [];
    for (const el of document.querySelectorAll('*')) {
        const cs = getComputedStyle(el);
        const idcls = (el.id || '') + ' ' + clsOf(el);
        const mentionish = RE.test(idcls);
        const floating = cs.position === 'absolute' || cs.position === 'fixed';
        if (!mentionish && !floating) continue;
        const r = el.getBoundingClientRect();
        const hidden = cs.display === 'none' || cs.visibility === 'hidden'
            || parseFloat(cs.opacity) === 0;
        const inCE = !!(el.closest && el.closest('[contenteditable]'));
        const sizeOK = r.width >= 10 && r.height >= 10 && r.width <= 800 && r.height <= 600;
        let drop = null;
        if (!floating) drop = 'position:' + cs.position;
        else if (hidden) drop = 'hidden';
        else if (inCE) drop = 'inside_contenteditable';
        else if (!sizeOK) drop = 'size:' + Math.round(r.width) + 'x' + Math.round(r.height);
        const rows = (hidden || r.width <= 0 || r.height <= 0) ? {n: 0, texts: []} : rowsOf(el);
        const text = (el.innerText || '').replace(/\s+/g, ' ').trim();
        out.push({
            sig: el.tagName + '#' + (el.id || '') + '.' + idcls.trim().slice(0, 50)
                 + '@' + Math.round(r.x) + ',' + Math.round(r.y)
                 + ',' + Math.round(r.width) + 'x' + Math.round(r.height),
            tag: el.tagName,
            id: (el.id || '').slice(0, 60),
            cls: clsOf(el).toString().slice(0, 90),
            position: cs.position,
            z: cs.zIndex,
            hidden: hidden,
            in_contenteditable: inCE,
            rect: {x: Math.round(r.x), y: Math.round(r.y),
                   w: Math.round(r.width), h: Math.round(r.height)},
            rows: rows.n,
            row_texts: rows.texts,
            has_name: text.indexOf(name) >= 0,
            text: text.slice(0, 120),
            mentionish: mentionish,
            collected_by_prod: drop === null,     // 生产采集器会把它当一"层"
            drop_reason: drop,                    // 被哪一条前置过滤挡掉
        });
    }
    // 主仓实证过的两个 id:本仓从未验证过它们在创作页存不存在,直接问
    const grab = (id) => {
        const el = document.getElementById(id);
        if (!el) return null;
        const cs = getComputedStyle(el);
        const r = el.getBoundingClientRect();
        return {
            id: id, cls: clsOf(el).toString().slice(0, 120), position: cs.position,
            display: cs.display, visibility: cs.visibility,
            rect: {x: Math.round(r.x), y: Math.round(r.y),
                   w: Math.round(r.width), h: Math.round(r.height)},
            li_count: el.querySelectorAll('li').length,
            input_count: el.querySelectorAll('input').length,
            html: el.outerHTML.slice(0, 1500),
        };
    };
    // 真下拉的**内部结构**:2026-08-17 首跑没采它,导致"行的完整文案到底是
    // 「昵称」还是「昵称 小红书号:x」还是「昵称 个性签名」"判不了 —— 而匹配判据
    // (row_nickname 只剥「小红书号:…」尾段)的死活全押在这上面。带 outerHTML 回来。
    const popups = [...document.querySelectorAll('[id^="tippy-"]')].map((el) => {
        const r = el.getBoundingClientRect();
        return {
            id: el.id,
            rect: {x: Math.round(r.x), y: Math.round(r.y),
                   w: Math.round(r.width), h: Math.round(r.height)},
            html: el.outerHTML.slice(0, 4000),
        };
    });
    const interesting = out.filter((e) => e.mentionish || e.rows > 0 || e.has_name);
    return {
        total: out.length,
        floating_total: out.filter((e) => e.position === 'absolute' || e.position === 'fixed').length,
        prod_layers: out.filter((e) => e.collected_by_prod).length,
        entries: full ? out.slice(0, 140) : interesting.slice(0, 40),
        interesting_count: interesting.length,
        popups: popups,
        legacy: {showMentionEl: grab('showMentionEl'), mentionList: grab('mentionList')},
    };
}
"""

# 编辑器现场:焦点在哪(名字打进了正文还是打进了面板自己的搜索框)、正文尾巴、
# 正文尾部 HTML(mention 实体会以特殊节点落地,纯文本不会)、光标矩形。
_EDITOR_JS = r"""
() => {
    const ed = document.querySelector("div[contenteditable='true'][data-placeholder*='正文']")
        || document.querySelector("div[contenteditable='true'][placeholder*='正文']")
        || document.querySelector("div[contenteditable='true']");
    const ae = document.activeElement;
    const clsOf = (n) => {
        const c = n && n.className;
        if (!c) return '';
        return typeof c === 'string' ? c : (c.baseVal || '');
    };
    let caret = null;
    try {
        const sel = document.getSelection();
        if (sel && sel.rangeCount > 0) {
            const cr = sel.getRangeAt(0).getBoundingClientRect();
            caret = {x: Math.round(cr.x), y: Math.round(cr.y), h: Math.round(cr.height)};
        }
    } catch (e) { caret = null; }
    const text = ed ? (ed.innerText || '') : '';
    return {
        editor_found: !!ed,
        editor_rect: ed ? (() => { const r = ed.getBoundingClientRect();
            return {x: Math.round(r.x), y: Math.round(r.y),
                    w: Math.round(r.width), h: Math.round(r.height)}; })() : null,
        text_len: text.length,
        text_tail: text.slice(-60),
        html_tail: ed ? ed.innerHTML.slice(-600) : '',
        active: ae ? {
            tag: ae.tagName,
            id: (ae.id || '').slice(0, 60),
            cls: clsOf(ae).toString().slice(0, 90),
            contenteditable: ae.getAttribute ? ae.getAttribute('contenteditable') : null,
            in_editor: !!(ed && (ed === ae || ed.contains(ae))),
            placeholder: ae.getAttribute ? (ae.getAttribute('placeholder') || '') : '',
        } : null,
        caret: caret,
    };
}
"""

# 正文框下面那一排工具:「# 话题 ∨」「@ 用户」「☺ 表情」。要的是**按钮本身的 id/class**
# —— 主仓点的是 #showMentionEl,本仓从来没验过创作页这颗按钮叫什么。
_TOOLBAR_JS = r"""
() => {
    const clsOf = (n) => {
        const c = n && n.className;
        if (!c) return '';
        return typeof c === 'string' ? c : (c.baseVal || '');
    };
    const out = [];
    for (const el of document.querySelectorAll('div, span, button, a, svg, use')) {
        const t = (el.innerText || '').trim().replace(/\s+/g, ' ');
        if (!t || t.length > 6) continue;
        if (!/^(话题|用户|表情|@ ?用户|# ?话题)$/.test(t)) continue;
        const r = el.getBoundingClientRect();
        if (r.width <= 0 || r.height <= 0) continue;
        out.push({
            text: t,
            tag: el.tagName,
            id: (el.id || '').slice(0, 60),
            cls: clsOf(el).toString().slice(0, 90),
            rect: {x: Math.round(r.x), y: Math.round(r.y),
                   w: Math.round(r.width), h: Math.round(r.height)},
            html: el.outerHTML.slice(0, 400),
        });
    }
    // 同名会命中一串嵌套祖先,按面积从小到大排:最小的那个才是按钮本体
    out.sort((a, b) => a.rect.w * a.rect.h - b.rect.w * b.rect.h);
    return out.slice(0, 12);
}
"""


def delete_own_draft(page, human, title: str) -> dict:
    """收尾:**只删本趟留下的那一篇**草稿(图文 tab 里标题唯一命中 ``title`` 的那张)。

    与 ``clean_drafts`` 的区别是**故意**的,不是偷懒:那个函数删光四类 tab 的全部草稿,
    而这批矩阵号多为收来的个人号,草稿箱里可能躺着号主自己的私人存稿 —— 没验证过就
    当它不存在,等于替别人做不可逆删除(发布线 2026-08-16 裁决)。

    三道闸,任何一道不过就**不删**并如实回执(草稿留箱,人工处理):
    ① 图文 tab 里命中标题的卡**必须恰好一张**(0 张=没建起来/标题没落上,多张=同名歧义);
    ② 确认弹窗文案必须含「删除」(照抄 draft_cleaner 的防误删闸);
    ③ 删完 tab 计数必须**恰好减一**,否则记异常 —— 计数不减说明点空了,减多了说明删错了。
    """
    page.goto("https://creator.xiaohongshu.com/publish/publish?source=official",
              wait_until="domcontentloaded", timeout=40000)
    human.wait(2.0, 3.0, context="发布页加载(收尾删本篇草稿)")
    entry = page.evaluate(dc._ENTRY_JS)
    if not entry:
        return {"deleted": 0, "skipped": "draftbox_not_found", "note": "草稿留箱待人工"}
    human.click((entry["x"], entry["y"]), reason="草稿箱入口")
    human.wait(1.5, 2.5, context="草稿箱加载")

    tab = page.evaluate(dc._TAB_COUNT_JS, "图文")
    if not tab or tab["n"] == 0:
        return {"deleted": 0, "skipped": "no_image_drafts", "tab": tab,
                "note": "图文 tab 为空,没什么可删"}
    human.click((tab["x"], tab["y"]), reason="图文笔记 tab")
    human.wait(1.5, 2.5, context="图文草稿列表加载")

    before = page.evaluate(dc._TAB_COUNT_JS, "图文")
    cards = page.evaluate(dc._CARDS_JS) or []
    hits = [c for c in cards if title in (c.get("text") or "")]
    if len(hits) != 1:
        return {"deleted": 0, "skipped": f"title_match_{len(hits)}",
                "cards_seen": [c.get("text") for c in cards][:8],
                "note": "认卡不唯一/未命中,宁可不删;草稿留箱,请发布线记台账人工处理"}

    card = hits[0]
    human.hover((card["x"] + card["w"] * 0.5, card["y"] + card["h"] * 0.5),
                reason="悬停本篇草稿卡")
    human.wait(0.5, 0.9, context="等删除操作位显出")
    btn = page.evaluate(dc._FIND_DELETE_JS, card)
    if not btn:
        return {"deleted": 0, "skipped": "delete_button_not_found",
                "note": "草稿留箱待人工"}
    human.click((btn["x"], btn["y"]), reason="草稿删除按钮(仅本篇)")
    confirm = None
    for _ in range(8):
        time.sleep(0.5)
        confirm = page.evaluate(dc._CONFIRM_JS)
        if confirm.get("found"):
            break
    if not (confirm and confirm.get("found")):
        human.press_key("Escape", reason="没等到确认弹窗,收手")
        return {"deleted": 0, "skipped": "confirm_dialog_absent", "note": "草稿留箱待人工"}
    if not confirm.get("mentionsDelete") or confirm.get("noBtn"):
        human.press_key("Escape", reason="弹窗文案不含「删除」,拒点")
        return {"deleted": 0, "skipped": "confirm_dialog_unexpected",
                "dialog": confirm.get("dialogText"), "note": "草稿留箱待人工"}
    human.click((confirm["x"], confirm["y"]), reason=f"确认删除({confirm['btn']})")

    after = None
    for _ in range(10):
        time.sleep(0.8)
        after = page.evaluate(dc._TAB_COUNT_JS, "图文")
        if after and before and after["n"] < before["n"]:
            break
    delta = (before["n"] - after["n"]) if (before and after) else None
    return {"deleted": 1 if delta == 1 else 0, "count_before": before["n"] if before else None,
            "count_after": after["n"] if after else None, "delta": delta,
            "anomaly": None if delta == 1 else f"计数变化 {delta},非恰好减一,请人工核对草稿箱",
            "card_text": card.get("text")}


def _inflight_jobs(account_id: int) -> list:
    """只读查在飞/排队任务(照抄 probe_quote_click_instant 的跨进程撞车门禁)。"""
    import sqlite3

    from app.services import browser_jobs_repo

    con = sqlite3.connect(f"file:{browser_jobs_repo.current_db_path()}?mode=ro", uri=True)
    try:
        rows = con.execute(
            "SELECT id, kind, status FROM browser_jobs "
            "WHERE account_id = ? AND status IN ('running', 'queued')",
            (account_id,),
        ).fetchall()
        rows += [
            (str(r[0]), f"publish:{r[1]}", r[2])
            for r in con.execute(
                "SELECT id, title, status FROM publish_jobs "
                "WHERE account_id = ? AND (status = 'publishing' OR "
                "(status = 'pending' AND (schedule_time IS NULL "
                "OR schedule_time <= datetime('now', '+15 minutes'))))",
                (account_id,),
            ).fetchall()
        ]
        return rows
    finally:
        con.close()


def _session_quota(account_id: int) -> dict:
    """该号**当前一小时窗口**已经开了几次真号浏览器会话,离系统红线还有多少余量。

    为什么探针必须自己查这个:``worker._dispatch_accounts`` 的 ``_apply_session_cap``
    只管**它自己派的**任务,探针不走派单、``account_locks`` 又只是进程内的,所以这道
    风控总闸对探针**结构上无效** —— 探针是"总闸账本外的会话"。2026-08-16 实测到号 11
    窗口内已 6 次会话(系统帽 4,超红线 50%),那条 note_ledger_sync 正是被闸拦着不派,
    而我这一趟若照跑,就是在一个已超帽的号上再叠第 5 次。闸存在的理由是防「AI 托管」
    判定,绕过它去取证等于拿账号换证据。

    行判据与 ``_recent_session_counts`` 对齐(终态行按 updated_at 落窗口 + 全部 running
    行 + publish 行按 started_at / publishing 在飞),口径不一致的门禁比没有门禁更坏。
    """
    import sqlite3
    from datetime import datetime, timedelta, timezone

    from app.core.config import settings
    from app.services import browser_jobs_repo

    cap = settings.ACCOUNT_HOURLY_SESSION_CAP
    cut = (datetime.now(timezone.utc) - timedelta(seconds=3600)).strftime("%Y-%m-%d %H:%M:%S")
    con = sqlite3.connect(f"file:{browser_jobs_repo.current_db_path()}?mode=ro", uri=True)
    try:
        n = con.execute(
            "SELECT COUNT(*) FROM browser_jobs WHERE account_id = ? AND "
            "((status IN ('done', 'error') AND updated_at >= ?) OR status = 'running')",
            (account_id, cut),
        ).fetchone()[0]
        n += con.execute(
            "SELECT COUNT(*) FROM publish_jobs WHERE account_id = ? AND "
            "((status = 'published' AND started_at >= ?) OR status = 'publishing')",
            (account_id, cut),
        ).fetchone()[0]
    finally:
        con.close()
    # 探针自己要占一次,所以判据是"跑完之后会不会破帽",不是"现在破没破"
    return {"used": n, "cap": cap, "after_probe": n + 1, "would_exceed": n + 1 > cap}


def probe(account_id: int, image_path: str, cookies) -> dict:  # noqa: C901
    started = time.monotonic()
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    result: dict = {"stages": [], "warnings": []}
    shots: list = []

    def over_budget() -> bool:
        return time.monotonic() - started > SESSION_BUDGET_S

    client = SyncClient(account_id, cookies)
    page = None
    try:
        start = client.start()
        if not start.get("success"):
            raise RuntimeError(f"浏览器启动失败: {start.get('error')}")
        page = client.page
        human = SyncHumanActions(page)

        def shot(name: str) -> None:
            path = SHOT_DIR / f"mention_probe_a{account_id}_{ts}_{name}.png"
            try:
                page.screenshot(path=str(path))
                shots.append(str(path))
            except Exception as exc:  # noqa: BLE001 — 截图失败不打断取证
                result["warnings"].append(f"截图 {name} 失败: {exc}")

        def census(full: bool = False) -> dict:
            return page.evaluate(_CENSUS_JS, [PROBE_NAME, full])

        def editor() -> dict:
            return page.evaluate(_EDITOR_JS)

        # ── 开发布页 → 传图 → 进编辑器 → 填标题正文(生产同款前置)──────
        atomic = XHSPublishAtomicTasks(page, job_tag="mention_probe")
        r = atomic.step1_open_publish_page()
        page = atomic.page                       # step1 可能切了新窗口
        human = SyncHumanActions(page)
        result["step1"] = r
        if not r.get("success"):
            raise RuntimeError(f"打不开发布页: {r.get('error')}")
        r = atomic.step2_upload_images([image_path])
        result["step2"] = {k: v for k, v in r.items() if k != "screenshot"}
        if not r.get("success"):
            raise RuntimeError(f"传图失败: {r.get('error')}")
        r = atomic.step3_wait_for_upload_processing(max_wait=30)
        result["step3"] = {k: v for k, v in r.items() if k != "screenshot"}
        if not r.get("success"):
            raise RuntimeError(f"等上传失败: {r.get('error')}")
        if not r.get("edit_page_loaded", False):
            r = atomic.step4_enter_edit_page()
            result["step4"] = {k: v for k, v in r.items() if k != "screenshot"}
            if not r.get("success"):
                raise RuntimeError(f"进编辑页失败: {r.get('error')}")
        r = atomic.step5_fill_content(TITLE, BODY)
        result["step5"] = {k: v for k, v in r.items() if k != "screenshot"}
        if not r.get("success"):
            raise RuntimeError(f"填正文失败: {r.get('error')}")

        content_el = atomic._find_content_box()
        if content_el is None:
            raise RuntimeError("找不到正文框(选择器与生产同一份,它失效的话 @ 也没得谈)")
        if not atomic._focus_content_box(content_el, reason="聚焦正文框(@ 取证)"):
            raise RuntimeError("正文框聚焦失败(生产同款判据),后续刺激无意义")
        human.press_key("Control+End", reason="光标移到正文末尾")

        result["toolbar"] = page.evaluate(_TOOLBAR_JS)
        result["baseline"] = {"census": census(full=True), "editor": editor()}
        baseline_len = result["baseline"]["editor"]["text_len"]
        baseline_tail = result["baseline"]["editor"]["text_tail"]
        base_sigs = {e["sig"] for e in result["baseline"]["census"]["entries"]}
        shot("00_baseline")

        def restore() -> dict:
            """把正文恢复到基线:Escape 关浮层,然后**每删一下就回读一次**,回到基线即停。

            不按"我打了几个字"盲删 —— 面板若把字吃进了自己的搜索框,正文里就没有那几个字,
            盲删会啃掉正文本身(生产 ``residual_typed_len`` 同一条纪律)。

            也**不按"多出了几个字符"一次性算好删几下**:那是拿字符数当按键数的代理,换行一按
            就是两个字符(``\\n\\n``),而一下 Backspace 又可能整段合并 —— 首跑 D 阶段就是这么
            多删了一下,把正文的「。」啃掉了(号 2,2026-08-17)。改成"删一下回读一次、等于
            基线就收手",判据直接是**性质本身**(正文回到原样了没有),不再依赖任何换算。
            """
            try:
                human.press_key("Escape", reason="关掉可能开着的浮层")
            except Exception as exc:  # noqa: BLE001
                result["warnings"].append(f"restore Escape 异常: {exc}")
            before = editor()
            pressed = 0
            while pressed < 40:
                state = editor()
                if state["text_len"] <= baseline_len and state["text_tail"] == baseline_tail:
                    break
                if state["text_len"] < baseline_len:
                    break   # 已经短于基线:再删就是啃正文,立刻收手(下面照实记警告)
                human.press_key("Backspace", reason="回删本阶段打进去的字")
                pressed += 1
            after = editor()
            out = {"extra_chars_before": before["text_len"] - baseline_len,
                   "backspaced": pressed,
                   "text_tail_after": after["text_tail"], "len_after": after["text_len"]}
            if after["text_len"] != baseline_len or after["text_tail"] != baseline_tail:
                out["restored"] = False
                result["warnings"].append(
                    f"恢复后正文与基线不一致(长度 {after['text_len']} vs {baseline_len},"
                    f"尾「{after['text_tail']}」vs「{baseline_tail}」)"
                )
            else:
                out["restored"] = True
            return out

        def poll(label: str) -> dict:
            """刺激之后盯 POLL_S 秒:每 tick 只记**相对基线新增**的候选,别把 JSON 撑爆。

            生产只在 1.5-2.5s 后采一次;这里把整条时间线记下来,"面板来得晚"这条
            假设当场就能证实或排除。
            """
            timeline = []
            first_hit = None
            deadline = time.monotonic() + POLL_S
            while time.monotonic() < deadline:
                t_ms = int((POLL_S - (deadline - time.monotonic())) * 1000)
                c = census(full=False)
                new = [e for e in c["entries"] if e["sig"] not in base_sigs]
                tick = {
                    "t_ms": t_ms,
                    "total": c["total"],
                    "prod_layers": c["prod_layers"],
                    "new_count": len(new),
                    "new": new[:6],
                    "legacy_present": {
                        k: bool(v) for k, v in (c.get("legacy") or {}).items()
                    },
                }
                timeline.append(tick)
                if first_hit is None and new:
                    first_hit = t_ms
                time.sleep(POLL_INTERVAL_S)
            return {"first_new_layer_ms": first_hit, "timeline": timeline}

        def stage(name: str, desc: str, act) -> None:
            if over_budget():
                result["warnings"].append(f"超预算,跳过阶段 {name}")
                return
            step: dict = {"stage": name, "desc": desc}
            try:
                act()
                step["poll"] = poll(name)
                step["census_after"] = census(full=True)
                step["editor_after"] = editor()
                shot(f"{name}")
            except Exception as exc:  # noqa: BLE001 — 一个阶段炸掉不该带走其余取证
                step["error"] = str(exc)[:300]
            finally:
                try:
                    step["restore"] = restore()
                except Exception as exc:  # noqa: BLE001
                    step["restore_error"] = str(exc)[:200]
            result["stages"].append(step)

        # ── A1 对照组:话题下拉(已知会弹)必须在普查里现形,否则是仪表坏了 ──
        stage("A1_hash_control", "打 #心理:验仪表 + 采真话题下拉的 DOM 指纹",
              lambda: human.type_text(None, "#心理", click_first=False))

        # ── B 光秃秃一个 @(前面是句号,不带空格)──────────────────
        stage("B_at_only", "只打一个 @(前字符是句号)",
              lambda: human.type_text(None, "@", click_first=False))

        # ── C 生产同款:前导空格 + @ 分两段,好分清"@ 那一刻"与"打完名字" ──
        def _c_at():
            human.type_text(None, " @", click_first=False)

        stage("C1_space_at", "生产同款前半段:空格 + @", _c_at)

        def _c_full():
            human.type_text(None, f" @{PROBE_NAME}", click_first=False)

        stage("C2_space_at_name", f"生产同款整串: @{PROBE_NAME}(与 job346 逐字一致)", _c_full)

        # ── D 换行后行首 @:排掉"前导空格在行尾被转成 &nbsp;、触发正则不认"这条 ──
        def _d():
            human.press_key("Enter", reason="另起一行(@ 行首触发取证)")
            human.type_text(None, "@", click_first=False)

        stage("D_newline_at", "换行后行首打 @", _d)

        # ── E 工具栏「@ 用户」按钮:主仓主路径(#showMentionEl)在创作页的对应物 ──
        def _e():
            btn = next((b for b in (page.evaluate(_TOOLBAR_JS) or [])
                        if "用户" in b["text"]), None)
            if btn is None:
                raise RuntimeError("工具栏里没找到「@ 用户」按钮")
            result["mention_button"] = btn
            human.click((btn["rect"]["x"] + btn["rect"]["w"] / 2,
                         btn["rect"]["y"] + btn["rect"]["h"] / 2),
                        reason="点工具栏「@ 用户」按钮(取证)")

        stage("E_toolbar_button", "点工具栏「@ 用户」按钮", _e)

        # 按钮那条若把面板打开了,再补一次"面板开着时打名字"的观察:名字进正文还是进面板
        if result["stages"] and result["stages"][-1].get("poll", {}).get("first_new_layer_ms") is not None:
            def _e2():
                human.type_text(None, PROBE_NAME, click_first=False)

            stage("E2_button_then_name", "面板开着时打昵称:看字落到正文还是面板搜索框", _e2)

        result["elapsed_s"] = round(time.monotonic() - started, 1)
        result["screenshots"] = shots
        return {
            "scene": "mention_dropdown_trigger",
            "captured_at": datetime.now(timezone.utc).isoformat(),
            "account_id": account_id,
            "result": result,
            "note": "真号取证:只在发布编辑器里打字/点工具栏按钮,**绝未点发布**;"
                    "收尾只删本篇草稿(标题唯一命中才删),未动草稿箱里的其它草稿。",
        }
    finally:
        # 收尾:关掉可能开着的浮层,再把这趟留下的草稿删干净(草稿只存本地 profile,
        # 不清就会一直堆在草稿箱里)
        try:
            if page is not None:
                SyncHumanActions(page).press_key("Escape", reason="收尾关浮层")
        except Exception:  # noqa: BLE001
            pass
        try:
            if page is not None:
                result["cleanup"] = delete_own_draft(page, SyncHumanActions(page), TITLE)
        except Exception as exc:  # noqa: BLE001
            result["cleanup"] = {"deleted": 0, "error": str(exc)[:200]}
            result["warnings"].append(f"删本篇草稿失败(草稿留箱,需人工处理): {exc}")
        client.stop()


async def main() -> None:
    if len(sys.argv) < 3:
        print(__doc__)
        sys.exit(2)
    account_id, image_path = int(sys.argv[1]), sys.argv[2]
    if not Path(image_path).is_file():
        print(f"图片不存在: {image_path}")
        sys.exit(2)
    cookies = await load_account_cookies(account_id)
    if not cookies:
        print(f"账号 {account_id} 无可用 cookie")
        sys.exit(1)
    quota = _session_quota(account_id)
    if "--force" not in sys.argv:
        blockers = _inflight_jobs(account_id)
        if blockers:
            print(
                f"账号 {account_id} 有在飞/排队任务,取证会与其互杀会话,拒绝启动:\n  "
                + "\n  ".join(f"{j[0][:8]} {j[1]} ({j[2]})" for j in blockers)
            )
            sys.exit(3)
        # 风控总闸:探针不进 worker 的派单账本,不自己查就等于绕过它(2026-08-16 号 11 实例)
        if quota["would_exceed"]:
            print(
                f"账号 {account_id} 一小时窗口内已开 {quota['used']} 次浏览器会话,"
                f"系统红线 {quota['cap']} —— 本次取证会是第 {quota['after_probe']} 次,破帽,拒绝启动。\n"
                f"  这道闸 worker 派单时会自己过,但探针不走派单、account_locks 也只是进程内的,\n"
                f"  所以只能在这里自查。换个余量够的号,或等窗口滑出后再来。"
            )
            sys.exit(4)
    print(f"[门禁] 账号 {account_id} 会话额度 {quota['used']}/{quota['cap']}(本次跑完 {quota['after_probe']})")
    async with account_locks.get(account_id):
        async with browser_slot():
            snapshot = await asyncio.to_thread(probe, account_id, image_path, cookies)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    SHOT_DIR.mkdir(parents=True, exist_ok=True)
    out = OUT_DIR / f"mention_dropdown_a{account_id}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
    out.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8")
    r = snapshot["result"]
    print(f"已写 {out}")
    print(f"  工具栏: {[(b['text'], b['tag'], b['id'], b['cls'][:30]) for b in (r.get('toolbar') or [])[:4]]}")
    print(f"  基线层数: total={r['baseline']['census']['total']} "
          f"prod_layers={r['baseline']['census']['prod_layers']}")
    for s in r.get("stages", []):
        p = s.get("poll") or {}
        print(f"  [{s['stage']}] 首个新层 {p.get('first_new_layer_ms')}ms | "
              f"末态 prod_layers={(s.get('census_after') or {}).get('prod_layers')} | "
              f"正文尾「{(s.get('editor_after') or {}).get('text_tail')}」 | "
              f"焦点在编辑器={(((s.get('editor_after') or {}).get('active')) or {}).get('in_editor')} | "
              f"恢复={s.get('restore')} {s.get('error', '')}")
    print(f"  清草稿: {r.get('cleanup')} | 警告: {r.get('warnings')}")
    print(f"  截图 {r.get('screenshots')}")


asyncio.run(main())
