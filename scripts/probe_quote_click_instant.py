"""引用弹窗**点击瞬间**真号只读取证(不改 app/,不提交任何东西)。

    用法: .venv/bin/python scripts/probe_quote_click_instant.py <account_id> <note_id> <quoted_note_id> [--force]

0.24.5 把"候选卡在滚动容器可视区外照点"修掉之后,一条引用任务**仍然失败,且新判据
没触发**——报的还是 ``quote_card_select_not_applied``,说明代码认定卡片就在可视区里、
点了两次、确认钮恒 disabled。几何假设已经不够用,要的是**点击那一瞬**的现场证据。

## 三个待验假设

1. **落点被别的元素盖住** —— ``elementFromPoint(卡心)`` 返回的不是卡片后代,
   或者真实点击事件的 target 不在卡片里(本仓 closed-shadow 吞点击同族)。
2. **选中热区是特定子元素** —— 卡片中心是无响应留白,只有封面图/标题/某个
   ``cursor:pointer`` 的子元素才是热区。
3. **需要别的事件形态** —— ``mousedown``/``mouseup``/``click`` 的时序或 target 不对,
   事件根本没冒泡到卡片(被 ``stopPropagation`` 吃掉)。

## 仪表(全部只读)

- **事件录像机**:window 上 capture + bubble 各挂一路 **passive** 监听
  (pointerdown/mousedown/mouseup/click),记 target、composedPath 前 6 层、clientX/Y、
  ``isTrusted``、``defaultPrevented``。这是"点击到底打在谁身上、有没有冒泡到卡片"
  的**直接**证据,不靠推理。
- **命中链**:``elementFromPoint`` 往上 8 层,带 ``pointer-events`` / ``z-index`` /
  ``position`` / 矩形,并回答"它是不是候选卡的后代"。
- **弹窗指纹 diff**:点前点后把弹窗内全部元素的 ``tag.class`` 拍下来做集合差 ——
  选中态挂了什么 class 由 diff 自己说,不猜。
- **对照组**:目标卡整条热区阶梯都点不上时,去点**另一张**候选卡。它要是选上了,
  就证明"点击机制本身没问题,是这一篇被平台拒",反之证明"我们的点击选不上任何卡"。
  这一步同时把**选中态的 class 标记**白送出来(下一版修复的回读判据可以用它)。

## 纪律(与 capture_page_scene / probe_quote_modal_mechanics 一致)

- **全程拟人化** ``SyncHumanActions``;注入的 JS 只做**只读求值**与 **passive 监听**。
- **绝不点「确认引用」、绝不提交**;收尾点「取消」关弹窗(Escape 关不掉这条产品线)。
- 起浏览器前查 ``browser_jobs`` / ``publish_jobs`` 在飞任务(跨进程唯一共享真相)。
- xsec_token 一律抹掉。
"""

import json
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

if __name__ == "__main__" and any(arg in ("-h", "--help") for arg in sys.argv[1:]):
    print(__doc__)
    sys.exit(0)


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import asyncio  # noqa: E402

from app.browser.account_locks import account_locks  # noqa: E402
from app.browser.browser_gate import browser_slot  # noqa: E402
from app.browser import note_components as nc  # noqa: E402
from app.browser.sync_client import SyncClient  # noqa: E402
from app.browser.sync_human_actions import SyncHumanActions  # noqa: E402
from app.services.cookie_check import load_account_cookies  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
OUT_DIR = ROOT / "data" / "scene_captures"
SHOT_DIR = ROOT / "data" / "debug_screenshots"

SESSION_BUDGET_S = 12 * 60          # 自设 deadline:超了就直奔收尾
SCROLL_ROUNDS = 12                  # 为靠后的候选笔记预留滚动次数
_TOKEN_RE = re.compile(r"(xsec_token=)[^&\"'\s]+")

# ─────────────────────────── 只读 JS 仪表 ───────────────────────────

# 事件录像机:passive 监听,**不改变页面行为**。capture 与 bubble 各一路 ——
# bubble 收不到 = 中途被 stopPropagation 吃掉(假设 3 的直接判据)。
_RECORDER_INSTALL_JS = r"""
() => {
    if (window.__probe_evt) { window.__probe_evt.length = 0; return 'reset'; }
    window.__probe_evt = [];
    const desc = (n) => {
        if (!n || !n.tagName) return String(n);
        const cls = (n.className || '').toString().replace(/\s+/g, '.').slice(0, 70);
        return n.tagName.toLowerCase() + (cls ? '.' + cls : '');
    };
    const rec = (phase) => (e) => {
        if (window.__probe_evt.length > 300) return;
        const path = (e.composedPath ? e.composedPath() : []).slice(0, 6).map(desc);
        window.__probe_evt.push({
            type: e.type,
            phase: phase,
            t: Math.round(performance.now()),
            x: Math.round(e.clientX || 0),
            y: Math.round(e.clientY || 0),
            trusted: e.isTrusted,
            default_prevented: e.defaultPrevented,
            target: desc(e.target),
            path: path,
            in_note_card: path.some((p) => p.indexOf('note-card') >= 0),
        });
    };
    for (const t of ['pointerdown', 'mousedown', 'mouseup', 'click']) {
        window.addEventListener(t, rec('capture'), {capture: true, passive: true});
        window.addEventListener(t, rec('bubble'), {capture: false, passive: true});
    }
    return 'installed';
}
"""

_RECORDER_DRAIN_JS = r"""
() => {
    const e = window.__probe_evt || [];
    window.__probe_evt = [];
    return e;
}
"""

# 命中链:落点下面到底是谁、它是不是候选卡的后代、路上有没有 pointer-events/z-index 异常。
_HIT_JS = r"""
(a) => {
    const [card, pt] = a;
    const top = document.elementFromPoint(pt[0], pt[1]);
    const r = card ? card.getBoundingClientRect() : null;
    const out = {
        point: pt,
        card_rect: r ? {x: Math.round(r.x), y: Math.round(r.y),
                        w: Math.round(r.width), h: Math.round(r.height)} : null,
        hit_is_card_descendant: (card && top) ? (card === top || card.contains(top)) : null,
        chain: [],
    };
    let el = top;
    for (let i = 0; i < 8 && el && el.tagName; i++) {
        const cs = getComputedStyle(el);
        const b = el.getBoundingClientRect();
        out.chain.push({
            tag: el.tagName,
            cls: (el.className || '').toString().slice(0, 110),
            pointer_events: cs.pointerEvents,
            z_index: cs.zIndex,
            position: cs.position,
            opacity: cs.opacity,
            cursor: cs.cursor,
            rect: {x: Math.round(b.x), y: Math.round(b.y),
                   w: Math.round(b.width), h: Math.round(b.height)},
        });
        el = el.parentElement;
    }
    return out;
}
"""

# 候选卡子树:outerHTML(找 input/label/data-selected/role 这类结构线索)+ 全部子元素矩形。
_CARD_DUMP_JS = r"""
(el) => {
    const dump = (n) => {
        const r = n.getBoundingClientRect();
        const cs = getComputedStyle(n);
        const attrs = {};
        for (const a of n.attributes) attrs[a.name] = a.value.slice(0, 120);
        return {
            tag: n.tagName,
            cls: (n.className || '').toString(),
            attrs: attrs,
            cursor: cs.cursor,
            pointer_events: cs.pointerEvents,
            text: (n.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 40),
            rect: {x: Math.round(r.x), y: Math.round(r.y),
                   w: Math.round(r.width), h: Math.round(r.height)},
        };
    };
    return {
        self: dump(el),
        html: el.outerHTML.slice(0, 2200),
        children: [...el.querySelectorAll('*')].map(dump),
    };
}
"""

# 卡片内**候选热区**:cursor:pointer 或带 role/onclick/input 特征的后代,返回它们在
# querySelectorAll('*') 里的下标(与 Python 端 card.query_selector_all('*') 同序)。
_HOTSPOT_CANDIDATES_JS = r"""
(el) => {
    const kids = [...el.querySelectorAll('*')];
    const out = [];
    kids.forEach((n, i) => {
        const cs = getComputedStyle(n);
        const clickish = cs.cursor === 'pointer' || n.hasAttribute('onclick')
            || n.hasAttribute('role') || n.tagName === 'INPUT' || n.tagName === 'LABEL'
            || n.tagName === 'BUTTON' || n.tagName === 'A';
        if (!clickish) return;
        const r = n.getBoundingClientRect();
        out.push({
            index: i, tag: n.tagName,
            cls: (n.className || '').toString().slice(0, 110),
            cursor: cs.cursor,
            rect: {x: Math.round(r.x), y: Math.round(r.y),
                   w: Math.round(r.width), h: Math.round(r.height)},
        });
    });
    return out;
}
"""

# 弹窗指纹:全部元素的 tag.class,点前点后做集合差 —— 选中态挂什么 class 由 diff 说了算。
_MODAL_SIG_JS = r"""
() => {
    const modal = document.querySelector('.d-modal.select-note-modal');
    const sig = [];
    if (modal) {
        for (const el of [modal, ...modal.querySelectorAll('*')]) {
            sig.push(el.tagName.toLowerCase() + '|' + (el.className || '').toString().trim());
        }
    }
    return {
        modals_on_page: document.querySelectorAll('.d-modal.select-note-modal').length,
        sig: sig,
    };
}
"""

# 点卡之后平台的反馈浮层(会自己消失,必须最先读)。
_TOAST_JS = r"""
() => {
    const out = [];
    for (const el of document.querySelectorAll('.d-new-toast, .d-new-toast .d-toast-description')) {
        const r = el.getBoundingClientRect();
        if (r.width <= 0 || r.height <= 0) continue;
        const text = (el.innerText || '').replace(/\s+/g, ' ').trim();
        if (!text) continue;
        out.push({
            cls: (el.className || '').toString().slice(0, 120),
            text: text.slice(0, 120),
            rect: {x: Math.round(r.x), y: Math.round(r.y),
                   w: Math.round(r.width), h: Math.round(r.height)},
        });
    }
    return out;
}
"""

# 弹窗里全部按钮(确认钮当前形态 + 有没有第二颗同名按钮)。
_BUTTONS_JS = r"""
() => [...document.querySelectorAll('.d-modal.select-note-modal button, .d-modal.select-note-modal [class*="btn"]')]
    .map((el) => {
        const r = el.getBoundingClientRect();
        return {
            tag: el.tagName,
            cls: (el.className || '').toString().slice(0, 160),
            text: (el.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 30),
            disabled: el.hasAttribute('disabled'),
            rect: {x: Math.round(r.x), y: Math.round(r.y),
                   w: Math.round(r.width), h: Math.round(r.height)},
        };
    })
"""


def _scrub(value):
    """抹掉 xsec_token:会过期的凭据不该落盘。"""
    if isinstance(value, str):
        return _TOKEN_RE.sub(r"\1SCRUBBED", value)
    if isinstance(value, dict):
        return {k: ("SCRUBBED" if k in ("xsec_token", "token") else _scrub(v))
                for k, v in value.items()}
    if isinstance(value, list):
        return [_scrub(v) for v in value]
    return value


def _inflight_jobs(account_id: int) -> list:
    """只读查在飞任务(照抄 capture_page_scene 的跨进程撞车门禁)。"""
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


def probe(account_id: int, note_id: str, cookies, quoted_note_id: str) -> dict:  # noqa: C901
    started = time.monotonic()
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    api: list = []
    shots: list = []
    seen_notes: list = []          # 累计候选 (id, 标题),顺序即到达顺序

    def on_resp(resp):
        try:
            url = resp.url or ""
        except Exception:  # noqa: BLE001
            return
        if nc._POSTED_API_MARK not in url:
            return
        try:
            body = resp.json()
        except Exception:  # noqa: BLE001
            return
        notes = ((body or {}).get("data") or {}).get("notes") or []
        known = {n[0] for n in seen_notes}
        for n in notes:
            nid = str((n or {}).get("id") or "").strip()
            if nid and nid not in known:
                known.add(nid)
                seen_notes.append((nid, str((n or {}).get("display_title") or "")))
        api.append({"url": url, "ts": round(time.monotonic() - started, 2), "count": len(notes)})

    def over_budget() -> bool:
        return time.monotonic() - started > SESSION_BUDGET_S

    client = SyncClient(account_id, cookies)
    result: dict = {"attempts": []}
    try:
        start = client.start()
        if not start.get("success"):
            raise RuntimeError(f"浏览器启动失败: {start.get('error')}")
        page = client.page
        page.on("response", on_resp)
        human = SyncHumanActions(page)

        def shot(name: str) -> None:
            path = SHOT_DIR / f"quote_click_a{account_id}_{ts}_{name}.png"
            try:
                page.screenshot(path=str(path))
                shots.append(str(path))
            except Exception as exc:  # noqa: BLE001 — 截图失败不打断取证
                result.setdefault("warnings", []).append(f"截图 {name} 失败: {exc}")

        # ── 开编辑页 + 开引用弹窗 ─────────────────────────────
        nc.open_update_page(page, account_id, note_id)
        human.wait(1.0, 1.6, context="编辑页停留")
        entry = page.query_selector(nc._QUOTE_CONTAINER)
        if entry is None:
            raise RuntimeError("没找到引用笔记入口")
        human.click(entry, reason="打开引用笔记弹窗(取证)")
        human.wait(2.0, 3.0, context="等弹窗与首页候选渲染")
        deadline = time.monotonic() + 8
        last, quiet = len(api), time.monotonic()
        while time.monotonic() < deadline:
            if len(api) > last:
                last, quiet = len(api), time.monotonic()
            elif time.monotonic() - quiet >= 1.5:
                break
            page.wait_for_timeout(300)
        page.evaluate(_RECORDER_INSTALL_JS)
        shot("01_modal_open")

        # ── 翻页到目标出现(生产同款落点与节奏)────────────────
        rounds = 0
        for _ in range(SCROLL_ROUNDS):
            if any(n[0] == quoted_note_id for n in seen_notes) or over_budget():
                break
            cards = page.query_selector_all(nc._QUOTE_NOTE_CARD)
            anchor = nc._pick_scroll_anchor(page, cards)
            if anchor is None:
                result.setdefault("warnings", []).append("弹窗里没有滚动容器也没有候选卡")
                break
            human.hover(anchor, reason="移进引用候选列表准备滚动")
            human.scroll("down")
            human.wait(1.6, 2.2, context="等懒加载下一页")
            rounds += 1
        ids = [n[0] for n in seen_notes]
        title = next((t for i_, t in seen_notes if i_ == quoted_note_id), "")
        result["target"] = {
            "note_id": quoted_note_id,
            "found_in_api": quoted_note_id in ids,
            "index": ids.index(quoted_note_id) if quoted_note_id in ids else None,
            "candidates_total": len(seen_notes),
            "title": title,
            "scroll_rounds": rounds,
        }
        page.evaluate(_RECORDER_DRAIN_JS)   # 翻页阶段的事件不要污染点击取证

        # ── 生产同款认卡:平台标题在全部卡片里唯一命中那一张 ──
        cards = page.query_selector_all(nc._QUOTE_NOTE_CARD)
        norm_title = nc._norm(title)
        hits = [c for c in cards if norm_title and norm_title in nc._norm(c.inner_text())]
        result["card_hits"] = {"title": norm_title, "hits": len(hits), "cards": len(cards)}
        if len(hits) != 1:
            result["fatal"] = "认卡失败(标题不唯一命中),后续点击取证跳过"
            shot("02_card_not_found")
            return _finish(result, page, api, shots, started, account_id, note_id)

        card = hits[0]
        view = nc._bring_card_into_view(page, human, card)
        result["bring_into_view"] = view
        result["card_before"] = page.evaluate(_CARD_DUMP_JS, card)
        result["hotspot_candidates"] = page.evaluate(_HOTSPOT_CANDIDATES_JS, card)
        result["confirm_before"] = nc._quote_confirm_state(page)
        result["buttons_before"] = page.evaluate(_BUTTONS_JS)
        sig_before = page.evaluate(_MODAL_SIG_JS)
        result["modals_on_page"] = sig_before["modals_on_page"]
        shot("02_target_in_view")

        # ── 点击瞬间取证:一步一抓 ─────────────────────────────
        def attempt(name: str, target, card_for_dump) -> dict:
            """点一次并把**点前/点后**两侧证据都抓下来。"""
            base_sig = set(page.evaluate(_MODAL_SIG_JS)["sig"])
            box = target.bounding_box() if target is not None else None
            point = [box["x"] + box["width"] / 2, box["y"] + box["height"] / 2] if box else None
            hit_before = page.evaluate(_HIT_JS, [card_for_dump, point]) if point else None
            page.evaluate(_RECORDER_DRAIN_JS)
            human.click(target, random_offset=False, reason=f"选中候选卡({name})")
            human.wait(0.8, 1.3, context="等选中态生效")
            toast = page.evaluate(_TOAST_JS)              # 会自己消失,最先读
            events = page.evaluate(_RECORDER_DRAIN_JS)
            confirm = nc._quote_confirm_state(page)
            dump = page.evaluate(_CARD_DUMP_JS, card_for_dump)
            after = page.evaluate(_MODAL_SIG_JS)
            hit_after = page.evaluate(_HIT_JS, [card_for_dump, point]) if point else None
            return {
                "hot_zone": name,
                "click_point": point,
                "hit_before_click": hit_before,
                "hit_after_click": hit_after,
                "events": events,
                "event_summary": {
                    "types": sorted({e["type"] for e in events}),
                    "bubble_click_reached_window": any(
                        e["type"] == "click" and e["phase"] == "bubble" for e in events),
                    "any_in_note_card": any(e.get("in_note_card") for e in events),
                    "trusted": all(e.get("trusted") for e in events) if events else None,
                },
                "toast": toast,
                "confirm_after": confirm,
                "card_cls_after": dump["self"]["cls"],
                "child_classes_after": [c["cls"] for c in dump["children"]],
                "modal_sig_added": sorted(set(after["sig"]) - base_sig)[:40],
                "modal_sig_removed": sorted(base_sig - set(after["sig"]))[:40],
                "selected": bool(confirm.get("enabled")),
            }

        ladder = [("card_center", card)]
        cover = card.query_selector(".note-card__cover-img") or card.query_selector("img")
        if cover is not None:
            ladder.append(("cover_img", cover))
        title_el = card.query_selector(".note-card__title") or card.query_selector("[class*='title']")
        if title_el is not None:
            ladder.append(("title_text", title_el))
        kids = card.query_selector_all("*")
        for spot in (result["hotspot_candidates"] or [])[:2]:
            i = spot["index"]
            if 0 <= i < len(kids):
                ladder.append((f"pointer_child_{i}_{spot['cls'].split()[0] if spot['cls'] else spot['tag']}",
                               kids[i]))

        for name, target in ladder:
            if over_budget():
                result.setdefault("warnings", []).append("预算耗尽,热区阶梯提前结束")
                break
            try:
                step = attempt(name, target, card)
            except Exception as exc:  # noqa: BLE001 — 单级失败不毁整轮取证
                step = {"hot_zone": name, "error": str(exc)[:200], "selected": False}
            result["attempts"].append(step)
            if step.get("selected"):
                break
        shot("03_after_target_ladder")

        # ── 对照组:目标全点不上时,去点另一张候选卡 ───────────
        if not any(a.get("selected") for a in result["attempts"]) and not over_budget():
            # 排目标那张用**文案**判,不用句柄比较:两个句柄可能指向同一元素却不相等
            others = [c for c in page.query_selector_all(nc._QUOTE_NOTE_CARD)
                      if norm_title not in nc._norm(c.inner_text())]
            control = None
            for c in others:
                try:
                    box = c.bounding_box()
                except Exception:  # noqa: BLE001
                    continue
                state = nc._card_view_state(page, c)
                if box and state.get("inside") is not False:
                    control = c
                    break
            if control is not None:
                try:
                    step = attempt("control_other_card", control, control)
                except Exception as exc:  # noqa: BLE001
                    step = {"hot_zone": "control_other_card", "error": str(exc)[:200],
                            "selected": False}
                step["control_title"] = nc._norm(control.inner_text())[:40]
                result["attempts"].append(step)
                shot("04_after_control")
                # 对照组选上了 → 再点回目标,看选中态会不会转移(直接判"这一篇被拒")
                if step.get("selected") and not over_budget():
                    try:
                        back = attempt("target_after_control", card, card)
                    except Exception as exc:  # noqa: BLE001
                        back = {"hot_zone": "target_after_control", "error": str(exc)[:200],
                                "selected": False}
                    back["control_card_cls_now"] = nc._safe_class(control)
                    result["attempts"].append(back)
                    shot("05_target_after_control")
            else:
                result.setdefault("warnings", []).append("找不到可视区内的对照候选卡")

        result["buttons_after"] = page.evaluate(_BUTTONS_JS)
        return _finish(result, page, api, shots, started, account_id, note_id)
    finally:
        try:
            nc._close_quote_modal(page, human)   # 收尾必关:弹窗盖住发布按钮是老事故
        except Exception:  # noqa: BLE001
            pass
        client.stop()


def _finish(result, page, api, shots, started, account_id, note_id) -> dict:
    try:
        result["url"] = page.url
    except Exception:  # noqa: BLE001
        pass
    result["elapsed_s"] = round(time.monotonic() - started, 1)
    result["screenshots"] = shots
    return _scrub({
        "scene": "quote_click_instant",
        "captured_at": datetime.now(timezone.utc).isoformat(),
        "account_id": account_id,
        "source_note_id": note_id,
        "api": api,
        "result": result,
        "note": "真号只读取证:只开弹窗/滚动/点候选卡,绝未点「确认引用」、未提交;"
                "xsec_token 已抹除。",
    })


async def main() -> None:
    if len(sys.argv) < 4:
        print(__doc__)
        sys.exit(2)
    account_id, note_id, quoted = int(sys.argv[1]), sys.argv[2], sys.argv[3]
    cookies = await load_account_cookies(account_id)
    if not cookies:
        print(f"账号 {account_id} 无可用 cookie")
        sys.exit(1)
    if "--force" not in sys.argv:
        blockers = _inflight_jobs(account_id)
        if blockers:
            print(
                f"账号 {account_id} 有在飞浏览器任务,取证会与其互杀会话,拒绝启动:\n  "
                + "\n  ".join(f"{j[0][:8]} {j[1]} ({j[2]})" for j in blockers)
            )
            sys.exit(3)
    async with account_locks.get(account_id):
        async with browser_slot():
            snapshot = await asyncio.to_thread(probe, account_id, note_id, cookies, quoted)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    SHOT_DIR.mkdir(parents=True, exist_ok=True)
    out = OUT_DIR / f"quote_click_instant_a{account_id}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
    out.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8")
    r = snapshot["result"]
    print(f"已写 {out}")
    print(f"  目标: {r.get('target')}")
    print(f"  认卡: {r.get('card_hits')} / 进可视区: {(r.get('bring_into_view') or {}).get('ok')}")
    for a in r.get("attempts", []):
        print(f"  [{a.get('hot_zone')}] selected={a.get('selected')} "
              f"hit_in_card={(a.get('hit_before_click') or {}).get('hit_is_card_descendant')} "
              f"evt={a.get('event_summary')} toast={[t['text'] for t in (a.get('toast') or [])][:1]}")
    print(f"  截图 {r.get('screenshots')}")


asyncio.run(main())
