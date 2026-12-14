"""视频笔记更新页结构只读探针:回答「视频笔记的正文编辑面长什么样」。

    在已配置的项目根目录运行
    .venv/bin/python scripts/probe_video_note_edit_page.py <account_id> <note_id> [--video-type] [--markers TEXT1 TEXT2] [--force]

    --video-type 使用视频更新页地址。
    --markers 同时在页面和正文中检查两个指定文本，结果按 first、second 标记。
              例如 --markers "示例片段甲" "示例片段乙"。省略时标为未检查。
    --force 跳过排队任务和会话额度检查。

## 这一趟要回答什么

视频笔记正文编辑动工前的取证:类型闸(note_components_rest `_IMAGE_NOTE_TYPES`)
一直把视频笔记挡在编辑面外,**视频笔记的更新页正文框/标题框结构从未取证过**。照未取证的
DOM 建模是本仓把 @ 整个改死过一次的成因(0.24.9 教训),所以放开类型闸之前必须先看一眼:

1. 标题框 / 正文编辑器(图文用的 `_TITLE_INPUT` / `_BODY_EDITOR` 选择器)在视频更新页
   是否同样命中、矩形多大;
2. 正文当前文本读得出来吗(read_body_value 那条 JS 是否适用),是否包含指定的检测串;
3. 视频更新页特有的区块:封面区 / 视频播放器在哪,**图片预览区(hover 遮罩宿主)存不存在**
   ——遮罩三修的几何在视频页是否适用取决于它;
4. 图数/话题等其它编辑面与图文页的异同。

## 纪律

- **全程只读**:只 goto + evaluate + 截图,零点击零悬停零输入;
- 两道闸当场查(同号在飞/排队、一小时会话额度);
- 探针不进 worker 派单账本(DEBT #18 已知盲区),跑前人工确认同号没有排队任务。
"""

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

if __name__ == "__main__" and any(arg in ("-h", "--help") for arg in sys.argv[1:]):
    print(__doc__)
    sys.exit(0)


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import asyncio  # noqa: E402

from app.browser.account_locks import account_locks  # noqa: E402
from app.browser.browser_gate import browser_slot  # noqa: E402
from app.browser.note_components import open_update_page  # noqa: E402
from app.browser.note_editing import _BODY_EDITOR, _TITLE_INPUT, read_body_value  # noqa: E402
from app.browser.sync_client import SyncClient  # noqa: E402
from app.services.cookie_check import load_account_cookies  # noqa: E402

OUT_DIR = Path("data/scene_captures")
SHOT_DIR = Path("data/debug_screenshots")

# 结构快照:每个关注区块只取 存在性 + 矩形 + 截断 outerHTML,不做任何判断
_STRUCT_JS = r"""(sels) => {
    const cap = (s, n) => String(s || '').slice(0, n);
    const rectOf = (el) => {
        const r = el.getBoundingClientRect();
        return {x: Math.round(r.x), y: Math.round(r.y),
                w: Math.round(r.width), h: Math.round(r.height)};
    };
    const snap = (sel, htmlCap) => {
        const els = document.querySelectorAll(sel);
        if (!els.length) return {present: false, count: 0};
        const el = els[0];
        return {present: true, count: els.length, rect: rectOf(el),
                html_head: cap(el.outerHTML, htmlCap)};
    };
    const body = document.body.innerText || '';
    return {
        url: location.href,
        viewport: {w: window.innerWidth, h: window.innerHeight},
        title_input: snap(sels.title, 400),
        body_editor: snap(sels.body, 2500),
        contenteditable_count: document.querySelectorAll("[contenteditable='true']").length,
        cover_section: snap('.publish-page-content-cover', 800),
        video_player: snap('video', 400),
        img_preview_area: snap('.img-preview-area', 400),
        content_settings_present: body.includes('内容设置'),
        body_text_len: body.length,
        hotline_in_page: sels.markers ? {
            first: body.includes(sels.markers[0]),
            second: body.includes(sels.markers[1]),
        } : null,
    };
}"""


def _gates(account_id: int) -> dict:
    """两道闸(读 cwd 下的生产库),与 probe_mention_link_identity.py 同口径。"""
    import sqlite3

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
    return {"inflight": inflight, "used": used, "cap": cap,
            "would_exceed": used + 1 > cap}


def probe(account_id: int, note_id: str, cookies, *, video_type=False, markers=None) -> dict:
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    result: dict = {"marker_check": "未检查（未传 --markers）" if not markers else "未检查（尚未读取页面）"}
    client = SyncClient(account_id, cookies)
    try:
        start = client.start()
        if not start.get("success"):
            raise RuntimeError(f"浏览器启动失败: {start.get('error')}")
        page = client.page

        SHOT_DIR.mkdir(parents=True, exist_ok=True)
        if video_type:
            # 假设验证:深链模板把 noteType=normal 写死(note_components._UPDATE_URL),
            # 视频笔记直接「加载失败」;换 noteType=video 纯捕获,不设就绪断言
            from app.browser.note_components import _UPDATE_URL, _goto_creator
            url = _UPDATE_URL.format(note_id=note_id).replace(
                "noteType=normal", "noteType=video")
            _goto_creator(page, url)
            page.wait_for_timeout(8000)
        else:
            try:
                open_update_page(page, account_id, note_id)   # 深链+等「内容设置」,零点击
            except Exception as exc:  # noqa: BLE001
                # 就绪判据(「内容设置」文案)可能是图文页专属 —— 失败也要把现场带回来:
                # 页面此刻长什么样,正是要回答的问题
                result["open_error"] = f"{type(exc).__name__}: {exc}"
        page.wait_for_timeout(2000)
        page.screenshot(path=str(SHOT_DIR / f"video_edit_a{account_id}_{ts}.png"))

        result["struct"] = page.evaluate(
            _STRUCT_JS, {"title": _TITLE_INPUT, "body": _BODY_EDITOR, "markers": markers})
        result["final_url"] = page.url
        try:
            result["body_text_head"] = (page.inner_text("body") or "")[:400]
        except Exception:  # noqa: BLE001
            result["body_text_head"] = None
        # 正文读回走生产同一条 JS:探针的意义之一就是验证这把尺子在视频页也量得动
        body = read_body_value(page)
        result["body_read_back_len"] = None if body is None else len(body)
        result["body_head"] = None if body is None else body[:160]
        result["body_tail"] = None if body is None else body[-200:]
        result["hotline_in_body"] = None if body is None or not markers else {
            "first": markers[0] in body, "second": markers[1] in body}
        if markers:
            result["marker_check"] = "页面已检查，正文不可读" if body is None else "已检查"
    except Exception as exc:  # noqa: BLE001
        result["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        try:
            client.stop()
        except Exception:  # noqa: BLE001
            pass
    return {"account_id": account_id, "note_id": note_id,
            "captured_at": datetime.now().isoformat(), "result": result}


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("account_id", type=int)
    parser.add_argument("note_id")
    parser.add_argument("--video-type", action="store_true")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--markers", nargs=2, metavar=("TEXT1", "TEXT2"))
    args = parser.parse_args()
    if args.markers and not all(text.strip() for text in args.markers):
        parser.error("--markers 需要两个非空检测串")
    account_id, note_id = args.account_id, args.note_id
    gates = _gates(account_id)
    if not args.force:
        if gates["inflight"]:
            print("同号有在飞/排队任务,拒绝启动:", gates["inflight"])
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
            snap = await asyncio.to_thread(
                probe, account_id, note_id, cookies, video_type=args.video_type, markers=args.markers)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out = OUT_DIR / f"video_edit_a{account_id}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
    out.write_text(json.dumps(snap, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"已写 {out}")
    print(json.dumps(snap["result"], ensure_ascii=False, indent=2)[:2400])


if __name__ == "__main__":
    asyncio.run(main())
