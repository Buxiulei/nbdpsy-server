"""@ 联想浮层**内部结构**取证:一次开面板,把行的构造拍下来(不建草稿、不发布)。

    用法(**cwd 必须是生产树**,见下):
      cd /home/roots/nbdpsy-server && \
      .venv/bin/python /home/roots/nbdpsy-worktrees/mention-rowof/scripts/probe_mention_structure.py \
          <account_id> <note_id> [--force]

## ⚠️ 为什么 cwd 必须是生产树

本脚本按分支代码跑(``sys.path`` 指向脚本所在的工作树),但**数据必须是生产的**:
``DATABASE_URL`` / ``DATA_DIR`` 都是相对路径,在工作树里跑会打到工作树自己的空
``./data/`` —— 门禁读到"0 个在飞任务、0 次会话"这种**假绿**(实测:工作树里
``browser_jobs`` 表根本不存在),浏览器 profile 也会是个没 cookie 的空目录。
所以:**代码来自工作树,cwd 来自生产树**,两边各取所需。

## 这一趟要回答什么(第一趟漏采的那块)

第一趟(``probe_mention_dropdown.py``,号 2,2026-08-17)已经证明:面板一直在弹、
生产采集器也收得到,``rowOf`` 折叠才是 job346 全败的真因(已修)。但**匹配规则**
还悬着 —— ``row_nickname()`` 只剥「小红书号:…」尾段,而行的完整文案到底是
「昵称 小红书号:x」还是「昵称 个性签名」,谁也没看过。不确证就改匹配,等于再赌一次
(这次故障的教训正是照未取证的 DOM 假设建模)。

所以本趟只采**结构**,三问:
1. **昵称是不是独立子元素**(能不能直接拿它比对,而不依赖整行文案格式);
2. **整行文案由哪几段组成**(昵称/小红书号/个性签名/其它);
3. **山寨行与真号行结构上有没有可用的区分特征**(认证标记挂在哪、长什么样)。

取证形态**双保险**:``outerHTML``(上限放到 20000,第一趟的 4000 太紧,截断的 DOM
不能拿来定判据)+ **结构骨架**(逐行逐子元素的 tag/class/display/rect/自有文本)。
骨架不受截断影响,是定判据的主证据;HTML 用来复核和落夹具。

## 纪律

- **全程拟人化**;注入的 JS 只读;
- **不走发布页、不传图 → 不产生草稿**:开的是**已发布笔记的更新页**(与
  ``capture_page_scene.py`` 同一条路),全程**不点「更新/提交」**,退出即弃;
- 正文只打一次 ``@人文薯`` 触发面板,采完 Escape + 回删,回读确认正文回到原样;
- 两道闸当场查:同号在飞/排队任务、一小时会话额度(探针不进 worker 的派单账本)。
"""

import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import asyncio  # noqa: E402

from app.browser.account_locks import account_locks  # noqa: E402
from app.browser.browser_gate import browser_slot  # noqa: E402
from app.browser import note_components as nc  # noqa: E402
from app.browser.sync_client import SyncClient  # noqa: E402
from app.browser.sync_human_actions import SyncHumanActions  # noqa: E402
from app.services.cookie_check import load_account_cookies  # noqa: E402

# 输出落**生产树**(cwd),与第一趟的取证放一起
OUT_DIR = Path("data/scene_captures")
SHOT_DIR = Path("data/debug_screenshots")
FIXTURE_DIR = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "pages"

PROBE_NAME = "人文薯"
POLL_S = 8.0

# 浮层结构:outerHTML(放宽到 20000)+ 逐行骨架。骨架里每一行带:
#   - 行本身:tag/id/class/display/rect/归一整行文案
#   - 行的每个后代:tag/class/display/rect/**自有文本**(只取直接子文本节点,
#     这样才分得清"昵称在哪个元素上" vs "整行文案是拼出来的")
#   - img/svg 的 alt/src/xlink:href(认证标记的载体候选)
_STRUCTURE_JS = r"""
() => {
    const clsOf = (n) => {
        const c = n && n.className;
        if (!c) return '';
        return typeof c === 'string' ? c : (c.baseVal || '');
    };
    const ownText = (n) => Array.from(n.childNodes)
        .filter((x) => x.nodeType === 3)
        .map((x) => x.nodeValue.trim())
        .join(' ').trim();
    const rectOf = (n) => {
        const r = n.getBoundingClientRect();
        return {x: Math.round(r.x), y: Math.round(r.y),
                w: Math.round(r.width), h: Math.round(r.height)};
    };
    const dump = (n) => ({
        tag: n.tagName,
        id: (n.id || '').slice(0, 40),
        cls: clsOf(n).toString().slice(0, 90),
        display: window.getComputedStyle(n).display,
        rect: rectOf(n),
        own_text: ownText(n).slice(0, 60),
        all_text: (n.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 80),
        alt: (n.getAttribute && n.getAttribute('alt')) || '',
        src: ((n.getAttribute && n.getAttribute('src')) || '').slice(0, 80),
        xlink: ((n.getAttribute && n.getAttribute('xlink:href')) || '').slice(0, 60),
    });
    const out = [];
    for (const el of document.querySelectorAll('[id^="tippy-"]')) {
        const r = el.getBoundingClientRect();
        if (r.width < 10 || r.height < 10) continue;
        // 行 = 高度 24..140 且不是 inline 的后代(与修复后的 rowOf 同一条判据)
        const rows = [...el.querySelectorAll('*')].filter((n) => {
            const rr = n.getBoundingClientRect();
            return rr.height >= 24 && rr.height < 140
                && window.getComputedStyle(n).display !== 'inline';
        }).map((n) => ({
            row: dump(n),
            children: [...n.querySelectorAll('*')].slice(0, 12).map(dump),
        }));
        out.push({
            id: el.id,
            cls: clsOf(el).toString(),
            rect: rectOf(el),
            row_like_count: rows.length,
            rows: rows.slice(0, 8),
            html: el.outerHTML.slice(0, 20000),
            html_truncated: el.outerHTML.length > 20000,
            html_full_len: el.outerHTML.length,
        });
    }
    return out;
}
"""

_EDITOR_JS = r"""
() => {
    const ed = document.querySelector("div[contenteditable='true'][data-placeholder*='正文']")
        || document.querySelector("div[contenteditable='true']");
    const text = ed ? (ed.innerText || '') : '';
    return {found: !!ed, text_len: text.length, text_tail: text.slice(-40)};
}
"""


def _gates(account_id: int) -> dict:
    """两道闸(读的是 **cwd 下**的生产库;工作树里跑会读到空库 → 见模块 docstring)。"""
    import sqlite3
    from datetime import timedelta

    from app.core.config import settings
    from app.services import browser_jobs_repo

    db = browser_jobs_repo.current_db_path()
    if not Path(str(db).replace("sqlite:///", "")).exists() and not Path(db).exists():
        raise RuntimeError(f"读不到生产库({db}) —— cwd 是不是没切到生产树?")
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        inflight = con.execute(
            "SELECT id, kind, status FROM browser_jobs WHERE account_id = ? "
            "AND status IN ('running','queued')", (account_id,)).fetchall()
        inflight += con.execute(
            "SELECT id, title, status FROM publish_jobs WHERE account_id = ? AND "
            "(status='publishing' OR (status='pending' AND (schedule_time IS NULL "
            "OR schedule_time <= datetime('now','+15 minutes'))))", (account_id,)).fetchall()
        cut = (datetime.now(timezone.utc) - timedelta(seconds=3600)).strftime("%Y-%m-%d %H:%M:%S")
        used = con.execute(
            "SELECT COUNT(*) FROM browser_jobs WHERE account_id = ? AND "
            "((status IN ('done','error') AND updated_at >= ?) OR status='running')",
            (account_id, cut)).fetchone()[0]
        used += con.execute(
            "SELECT COUNT(*) FROM publish_jobs WHERE account_id = ? AND "
            "((status='published' AND started_at >= ?) OR status='publishing')",
            (account_id, cut)).fetchone()[0]
    finally:
        con.close()
    cap = settings.ACCOUNT_HOURLY_SESSION_CAP
    return {"db": db, "inflight": inflight, "used": used, "cap": cap,
            "would_exceed": used + 1 > cap}


def probe(account_id: int, note_id: str, cookies) -> dict:
    started = time.monotonic()
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    result: dict = {"warnings": []}
    client = SyncClient(account_id, cookies)
    page = None
    try:
        start = client.start()
        if not start.get("success"):
            raise RuntimeError(f"浏览器启动失败: {start.get('error')}")
        page = client.page
        human = SyncHumanActions(page)

        # 已发布笔记的更新页:不传图、不产生草稿;全程不点「更新」,退出即弃
        nc.open_update_page(page, account_id, note_id)
        human.wait(1.2, 1.8, context="更新页停留")

        content_el = None
        for sel in ("div[contenteditable='true'][data-placeholder*='正文']",
                    "div[contenteditable='true'][placeholder*='正文']",
                    "div[contenteditable='true']"):
            content_el = page.query_selector(sel)
            if content_el is not None:
                break
        if content_el is None:
            raise RuntimeError("更新页找不到正文框")
        human.scroll_to_element(content_el)
        box = content_el.bounding_box() or {}
        human.click((box["x"] + box["width"] * 0.5, box["y"] + box["height"] * 0.5),
                    reason="聚焦正文框(结构取证)")
        human.press_key("Control+End", reason="光标移到正文末尾")
        base = page.evaluate(_EDITOR_JS)
        result["baseline_editor"] = base

        typed = f" @{PROBE_NAME}"
        human.type_text(None, typed, click_first=False)
        human.wait(1.5, 2.2, context="等 @ 面板")

        # 面板到了就收:每 400ms 看一眼,最多 POLL_S
        deadline, structure = time.monotonic() + POLL_S, []
        while time.monotonic() < deadline:
            structure = page.evaluate(_STRUCTURE_JS)
            if structure and structure[0]["row_like_count"] > 0:
                break
            page.wait_for_timeout(400)
        result["structure"] = structure
        result["editor_after_type"] = page.evaluate(_EDITOR_JS)
        shot = SHOT_DIR / f"mention_struct_a{account_id}_{ts}.png"
        try:
            page.screenshot(path=str(shot))
            result["screenshot"] = str(shot)
        except Exception as exc:  # noqa: BLE001
            result["warnings"].append(f"截图失败: {exc}")

        # 收手:关面板 + 回删(删一下回读一次,回到基线即停,绝不啃正文)
        human.press_key("Escape", reason="关面板")
        pressed = 0
        while pressed < 20:
            now = page.evaluate(_EDITOR_JS)
            if now["text_len"] <= base["text_len"] and now["text_tail"] == base["text_tail"]:
                break
            human.press_key("Backspace", reason="回删刚打的 @")
            pressed += 1
        after = page.evaluate(_EDITOR_JS)
        result["restore"] = {
            "backspaced": pressed, "len_after": after["text_len"],
            "restored": after["text_len"] == base["text_len"]
            and after["text_tail"] == base["text_tail"],
        }
        if not result["restore"]["restored"]:
            result["warnings"].append(
                f"正文未回到基线(现 {after['text_len']} 字,尾「{after['text_tail']}」)"
                f" —— **但本页从未点过「更新」,退出即弃,笔记不受影响**"
            )
        result["elapsed_s"] = round(time.monotonic() - started, 1)
        return {
            "scene": "mention_dropdown_structure",
            "captured_at": datetime.now(timezone.utc).isoformat(),
            "account_id": account_id,
            "note_id": note_id,
            "result": result,
            "note": "真号只读取证:更新页里打了一次 @昵称 采浮层结构,已回删;"
                    "**全程未点「更新」/「发布」**,不产生草稿,笔记原样。",
        }
    finally:
        client.stop()


async def main() -> None:
    if len(sys.argv) < 3:
        print(__doc__)
        sys.exit(2)
    account_id, note_id = int(sys.argv[1]), sys.argv[2]
    gates = _gates(account_id)
    if "--force" not in sys.argv:
        if gates["inflight"]:
            print("同号有在飞/排队任务,拒绝启动:\n  " + "\n  ".join(
                f"{str(j[0])[:8]} {j[1]} ({j[2]})" for j in gates["inflight"]))
            sys.exit(3)
        if gates["would_exceed"]:
            print(f"一小时会话额度 {gates['used']}/{gates['cap']},本次会破帽,拒绝启动。")
            sys.exit(4)
    print(f"[门禁] 库={gates['db']} 额度 {gates['used']}/{gates['cap']} 在飞={len(gates['inflight'])}")
    cookies = await load_account_cookies(account_id)
    if not cookies:
        print(f"账号 {account_id} 无可用 cookie")
        sys.exit(1)
    async with account_locks.get(account_id):
        async with browser_slot():
            snap = await asyncio.to_thread(probe, account_id, note_id, cookies)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out = OUT_DIR / f"mention_structure_a{account_id}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
    out.write_text(json.dumps(snap, ensure_ascii=False, indent=2), encoding="utf-8")
    r = snap["result"]
    print(f"已写 {out}")
    for pop in r.get("structure") or []:
        print(f"  浮层 {pop['id']} cls={pop['cls']!r} rect={pop['rect']} "
              f"行数={pop['row_like_count']} html_len={pop['html_full_len']} "
              f"截断={pop['html_truncated']}")
        for row in pop["rows"][:6]:
            print(f"    行 {row['row']['tag']}.{row['row']['cls'][:28]!r} "
                  f"h={row['row']['rect']['h']} 文案「{row['row']['all_text']}」")
            for ch in row["children"][:6]:
                if ch["own_text"] or ch["alt"] or ch["src"]:
                    print(f"       └ {ch['tag']}.{ch['cls'][:24]!r} 自有文本「{ch['own_text']}」"
                          f"{' alt=' + ch['alt'] if ch['alt'] else ''}")
    print(f"  回删: {r.get('restore')} | 警告: {r.get('warnings')}")


asyncio.run(main())
