"""笔记正文里的 @ 到底指向谁:读**已发布笔记详情页**上 @ 链接的 userid 与主页认证态。

    用法(cwd 必须是生产树,理由同 probe_mention_structure.py):
      cd /home/roots/nbdpsy-server && \
      .venv/bin/python scripts/probe_mention_link_identity.py <account_id> <note_url> [--force]

## 这一趟要回答什么

0.24.9 上线后首次真号验证(job348)证明 @ 能挂上了,但**全链路没有任何地方记下"挂给了谁"**:
发布回执只有昵称字符串、笔记实读(read-components / notes/extract)也只返回纯文本
「@人文薯」。而平台存在**与官方号逐字同名的山寨号**(2026-08-17 取证实见两个「人文薯」),
所以「@ 对了没有」目前系统答不了 —— 这正是本脚本要补的那一格(债务台账 #29)。

判据用**性质本身**:@ 在详情页是一个真链接,href 里带 userid;把 userid 取回来,
再打开该主页读认证标记,就能回答"这个 @ 指向的是不是官方本人",不靠肉眼、不靠昵称字符串。

## 纪律

- **全程只读**:只 goto + 读 DOM,不点赞不收藏不评论不关注,不在正文里输入任何字符;
- 两道闸当场查(同号在飞/排队、一小时会话额度) —— 探针不进 worker 的派单账本;
- 主页只读认证区,不滚动加载笔记流(减少暴露面)。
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
from app.browser.sync_client import SyncClient  # noqa: E402
from app.browser.sync_human_actions import SyncHumanActions  # noqa: E402
from app.services.cookie_check import load_account_cookies  # noqa: E402

OUT_DIR = Path("data/scene_captures")
SHOT_DIR = Path("data/debug_screenshots")

# 正文里的 @ 链接:取 href(带 userid)+ 文案 + 矩形。
# 不限定容器 class(那是结构假设),改用**性质**:文案以 @ 开头的链接。
_LINKS_JS = r"""
() => {
    const out = [];
    for (const a of document.querySelectorAll('a')) {
        const t = (a.innerText || '').replace(/\s+/g, ' ').trim();
        if (!t.startsWith('@')) continue;
        const r = a.getBoundingClientRect();
        out.push({
            text: t.slice(0, 40),
            href: a.getAttribute('href') || '',
            cls: (typeof a.className === 'string' ? a.className : '').slice(0, 60),
            rect: {x: Math.round(r.x), y: Math.round(r.y),
                   w: Math.round(r.width), h: Math.round(r.height)},
        });
    }
    return out;
}
"""

# 主页认证态:昵称、红书号、认证文案、粉丝数、认证图标是否**渲染出来**
# (只认渲染出来的那一枚 —— 平台会给多枚图标挂 display:none,见 0.24.9 的教训)
_PROFILE_JS = r"""
() => {
    const vis = (n) => {
        const s = window.getComputedStyle(n);
        const r = n.getBoundingClientRect();
        return s.display !== 'none' && s.visibility !== 'hidden'
            && r.width > 0 && r.height > 0;
    };
    const txt = (sel) => {
        const n = document.querySelector(sel);
        return n ? (n.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 80) : null;
    };
    const icons = [];
    for (const n of document.querySelectorAll('img, svg, use')) {
        const cls = (typeof n.className === 'string' ? n.className
                     : (n.className && n.className.baseVal) || '');
        const src = (n.getAttribute && n.getAttribute('src')) || '';
        const xl = (n.getAttribute && n.getAttribute('xlink:href')) || '';
        const blob = (cls + ' ' + src + ' ' + xl).toLowerCase();
        if (!/verif|official|authent|certif|red-v|badge/.test(blob)) continue;
        icons.push({tag: n.tagName, cls: String(cls).slice(0, 60),
                    src: src.slice(0, 80), xlink: xl.slice(0, 60),
                    rendered: vis(n)});
    }
    const body = (document.body.innerText || '').replace(/\s+/g, ' ');
    return {
        url: location.href,
        nickname: txt('.user-nickname') || txt('.nickname') || txt('h1'),
        red_id: (body.match(/小红书号[:：]\s*([0-9A-Za-z_-]+)/) || [])[1] || null,
        follower_text: (body.match(/(粉丝\s*[\d.]+\s*[万kK]?)/) || [])[1] || null,
        auth_text: (body.match(/(专业认证|官方认证|企业认证|个人认证|已认证)/) || [])[1] || null,
        verify_icons: icons.slice(0, 8),
        verify_icon_rendered: icons.some((i) => i.rendered),
        body_head: body.slice(0, 300),
    };
}
"""


def _gates(account_id: int) -> dict:
    """两道闸(读 cwd 下的生产库)。与 probe_mention_structure.py 同一口径。"""
    import sqlite3
    from datetime import timedelta

    from app.core.config import settings
    from app.services import browser_jobs_repo

    db = browser_jobs_repo.current_db_path()
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        inflight = con.execute(
            "SELECT id, kind, status FROM browser_jobs WHERE account_id = ? "
            "AND status IN ('running','queued')", (account_id,)).fetchall()
        cut = (datetime.now(timezone.utc) - timedelta(seconds=3600)).strftime("%Y-%m-%d %H:%M:%S")
        used = con.execute(
            "SELECT COUNT(*) FROM browser_jobs WHERE account_id = ? AND "
            "((status IN ('done','error') AND updated_at >= ?) OR status='running')",
            (account_id, cut)).fetchone()[0]
    finally:
        con.close()
    cap = settings.ACCOUNT_HOURLY_SESSION_CAP
    return {"db": db, "inflight": inflight, "used": used, "cap": cap,
            "would_exceed": used + 1 > cap}


def probe(account_id: int, note_url: str, cookies) -> dict:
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

        page.goto(note_url, wait_until="domcontentloaded", timeout=45000)
        human.wait(2.0, 3.0, context="笔记详情页加载")
        SHOT_DIR.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(SHOT_DIR / f"mention_link_a{account_id}_{ts}_note.png"))

        links = page.evaluate(_LINKS_JS)
        result["at_links"] = links
        result["note_body"] = page.evaluate(
            "() => (document.querySelector('#detail-desc') || document.body).innerText"
            ".replace(/\\s+/g,' ').trim().slice(0,300)")
        # 正文区 outerHTML:判「@心理薯 是真锚点还是纯文本」只能看它本身的标签,
        # 不能靠"链接列表里没扫到"反推(那是拿缺席当证据)。
        result["desc_html"] = page.evaluate(
            "() => { const n = document.querySelector('#detail-desc');"
            " return n ? n.outerHTML.slice(0, 4000) : null; }")

        # 逐个 @ 链接打开主页读认证态(只读,不关注不互动)。
        # ⚠️ **默认不做**:本仓有「他人主页触发验证墙」的实锤(创作中心安全、他人主页不安全),
        # 而 href 里的 userid 本身已是硬标识 —— 为一个可由别处核对的信息去冒验证墙的险
        # 不划算。要读主页必须显式 --with-profile。
        profiles = []
        for ln in (links if "--with-profile" in sys.argv else []):
            href = ln.get("href") or ""
            if not href:
                continue
            url = href if href.startswith("http") else f"https://www.xiaohongshu.com{href}"
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=45000)
                human.wait(1.5, 2.5, context="主页加载")
                prof = page.evaluate(_PROFILE_JS)
                prof["from_at_text"] = ln["text"]
                prof["from_href"] = href
                page.screenshot(path=str(
                    SHOT_DIR / f"mention_link_a{account_id}_{ts}_{ln['text'].strip('@')[:8]}.png"))
                profiles.append(prof)
            except Exception as exc:  # noqa: BLE001
                result["warnings"].append(f"打开 {url} 失败: {exc}")
        result["profiles"] = profiles
    except Exception as exc:  # noqa: BLE001
        result["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        try:
            client.stop()
        except Exception:  # noqa: BLE001
            pass
    return {"account_id": account_id, "note_url": note_url,
            "captured_at": datetime.now().isoformat(), "result": result}


async def main() -> None:
    if len(sys.argv) < 3:
        print(__doc__)
        sys.exit(2)
    account_id, note_url = int(sys.argv[1]), sys.argv[2]
    gates = _gates(account_id)
    if "--force" not in sys.argv:
        if gates["inflight"]:
            print("同号有在飞/排队任务,拒绝启动:\n  " + "\n  ".join(
                f"{str(j[0])[:8]} {j[1]} ({j[2]})" for j in gates["inflight"]))
            sys.exit(3)
        if gates["would_exceed"]:
            print(f"一小时会话额度 {gates['used']}/{gates['cap']},本次会破帽,拒绝启动。")
            sys.exit(4)
    print(f"[门禁] 额度 {gates['used']}/{gates['cap']} 在飞={len(gates['inflight'])}")
    cookies = await load_account_cookies(account_id)
    if not cookies:
        print(f"账号 {account_id} 无可用 cookie")
        sys.exit(1)
    async with account_locks.get(account_id):
        async with browser_slot():
            snap = await asyncio.to_thread(probe, account_id, note_url, cookies)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out = OUT_DIR / f"mention_link_a{account_id}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
    out.write_text(json.dumps(snap, ensure_ascii=False, indent=2), encoding="utf-8")
    r = snap["result"]
    print(f"已写 {out}")
    print(f"正文: {r.get('note_body')}")
    for ln in r.get("at_links") or []:
        print(f"  @链接 {ln['text']!r} → href={ln['href']}")
    for p in r.get("profiles") or []:
        print(f"  主页 {p.get('from_at_text')!r}: 昵称={p.get('nickname')!r} "
              f"红书号={p.get('red_id')} 粉丝={p.get('follower_text')} "
              f"认证文案={p.get('auth_text')!r} 认证图标渲染={p.get('verify_icon_rendered')}")
    if r.get("error"):
        print("错误:", r["error"])
    if r.get("warnings"):
        print("警告:", r["warnings"])


if __name__ == "__main__":
    asyncio.run(main())
