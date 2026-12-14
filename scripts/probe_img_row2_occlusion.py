"""更新页图片区**第二行删除按钮遮挡**的真号只读取证(不改 app/,不点任何删除)。

    用法: .venv/bin/python scripts/probe_img_row2_occlusion.py <account_id> <note_id> [--force]

## 要钉死的假设

在 1440×847 的窗口删除第 7 张图时，曾两次遇到相同的落点错误:

    close_point_mismatch: 落点 (443,229) 上是 tag='DIV' class='img-list-footer'
    所属图容器文案=None,不是第 7 张图的删除按钮,拒绝点击

推断(仅由夹具几何 + 落点坐标反推,**未直接观测**):7 张图在 1440 宽的栅格里换行到
第二行;图片区一换行就折叠成「一行卡片 + 一条约 38px 功能条」,第二行卡片的删除按钮
(夹具实测 y=219..239)整条压在这条 ``.img-list-footer`` 底下。

夹具 ``tests/fixtures/pages/update_editor_images_12.json`` 的支撑数(2560 宽,12 图):
  - 第一行卡片 y=138 / 删除按钮 y=129(20×20,中心 y=139)
  - 第二行卡片 y=228 / 删除按钮 y=219(20×20,**中心 y=229**)← 与生产落点 y 逐位吻合
  - 删除按钮中心恒为「卡片 x + 81」,即压在卡片**右上角**上,水平/垂直各只进卡 1px
  - ``.img-upload-area`` 自身高度只有 130(y 128..258),两行卡片却跨 138..310

``img-list-footer`` 这个 class **全仓库零命中、任何夹具都没采过** —— 所以离线回放
测试不可能发现它,只能来真号看一眼。

## 仪表(全部只读)

- **堆叠链** ``document.elementsFromPoint``:返回该点上**整条**绘制顺序,直接显出
  "footer 压在 close-btn 上面"。比生产用的 ``elementFromPoint``(只给最顶层)硬一档,
  能同时证明「按钮确实在那里」和「footer 盖住了它」两件事。
- **逐卡对照**:对第 1 / 6 / 7 张各 hover 一次,量 close-btn 矩形、算落点、取堆叠链。
  第 6 张(第一行末)应当干净、第 7 张(第二行首)应当被盖 —— 这条边界就是判据。
- **落点扫描**(``_ANCHOR_SWEEP_JS``):在「按钮 ∩ 卡片」交集里 3×3 撒点,逐点复刻生产
  判据(落在 close-btn 上**且**归属卡片序号对得上)。单看交集中心不够——中心被盖不代表
  整块都被盖。这一遍直接回答:**这个删除按钮上还有没有任何一点点得到?** 一个都没有
  → anchor 方案判死,真修法只能先展开图片区;有 → 连"最低可用点"一起交出去。
  (示例中第 7 张的交集是 x 433..444 / y 228..239,中心 (438.5, 233.5)、最低可到 y≈237;
  能不能逃掉全看 footer 的 bottom 落在这段的哪里,所以 footer 上下边缘单列成字段。)
- **展开控件按文案找**:``area`` 内 innerText 含「展开」且**子元素都不含**的最内层节点,
  连 class / 矩形 / cursor / 中心落点归属一起采。不靠 class 猜——它全仓零选择器零夹具;
  取最内层是因为祖先容器的 innerText 也含「展开」,取到祖先等于又回到"点容器中点"。
- **生产复现**:直接调 ``note_editing_images._locate_close_button``(它**只滚动/悬停/
  测量/命中检测,零点击**),拿回生产同款 verdict,证明探针与生产走的是同一条路。
- **几何全景**:viewport、``.img-upload-area`` 矩形与折叠态文案、全部 ``.img-container``
  矩形 —— 用来核对"每行几格、第 7 张落第几行第几列"。
- **结构未知就留 HTML**:``.img-upload-area`` 的 outerHTML 带硬上限落盘(footer 的真实
  层级/兄弟关系只能从这里读)。结构一旦钉死,这段 dump 就该撤掉(临时 dump 不成永久债)。

## 纪律(与 capture_page_scene / probe_quote_* 一致)

- **全程拟人化** ``SyncHumanActions``;注入的 JS 只做**只读求值**,不点不设值不 scrollIntoView。
- **绝不点删除按钮、绝不提交**;本脚本从头到尾一次 ``click`` 都没有。
- 起浏览器前查 ``browser_jobs`` / ``publish_jobs`` 在飞任务(``account_locks`` 是进程内锁,
  拦不住 account_worker 子进程;跨进程串行全靠 supervisor,本脚本在那之外)。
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
from app.browser import note_editing_images as nei  # noqa: E402
from app.browser.sync_client import SyncClient  # noqa: E402
from app.browser.sync_human_actions import SyncHumanActions  # noqa: E402
from app.services.cookie_check import load_account_cookies  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
OUT_DIR = ROOT / "data" / "scene_captures" / "img_row2_occlusion"
SHOT_DIR = ROOT / "data" / "debug_screenshots"

# 只对这三张取样:1=第一行首(对照)、6=第一行末(边界内)、7=第二行首(疑似被盖)。
# 不逐张全量 hover —— 每次 hover 都是一次真号交互,取样够证明边界就停。
_SAMPLE_ORDINALS = (1, 6, 7)
_HTML_DUMP_CHARS = 6000
_TOKEN_RE = re.compile(r"(xsec_token=)[^&\"'\s]+")


def _scrub(value):
    """递归抹掉 xsec_token(会过期的凭据,不该进仓库)。"""
    if isinstance(value, str):
        return _TOKEN_RE.sub(r"\1<scrubbed>", value)
    if isinstance(value, list):
        return [_scrub(v) for v in value]
    if isinstance(value, dict):
        return {k: _scrub(v) for k, v in value.items()}
    return value


# ─────────────────────────── 只读 JS 仪表 ───────────────────────────

# 几何全景:viewport + 图片区 + 全部图卡 + 所有 footer 形态的元素。
_GEOM_JS = r"""
() => {
    const rect = (e) => { const r = e.getBoundingClientRect();
        return {x: +r.x.toFixed(1), y: +r.y.toFixed(1),
                w: +r.width.toFixed(1), h: +r.height.toFixed(1)}; };
    const style = (e) => { const s = getComputedStyle(e);
        return {position: s.position, zIndex: s.zIndex, pointerEvents: s.pointerEvents,
                overflow: s.overflow, display: s.display, opacity: s.opacity,
                background: (s.backgroundColor || '').slice(0, 40)}; };
    const txt = (e) => (e.innerText || '').replace(/\s+/g, ' ').trim();

    const out = {
        viewport: {iw: innerWidth, ih: innerHeight, sx: scrollX, sy: scrollY,
                   dpr: devicePixelRatio, ow: outerWidth, oh: outerHeight},
    };
    const area = document.querySelector('.img-upload-area');
    out.area = area ? {rect: rect(area), style: style(area), text: txt(area).slice(0, 200)} : null;
    out.containers = [...document.querySelectorAll('.img-upload-area .img-container')]
        .map(c => ({text: txt(c).slice(0, 20), rect: rect(c), style: style(c)}));
    // 生产报错点名的那个 class,单独收口。**上下边缘单列**:判"交集落点逃不逃得掉"
    // 全靠 bottom 这个数,让它自己躺在输出里,不要留给读的人现算(现算就会算错)。
    out.img_list_footer = [...document.querySelectorAll('.img-list-footer')]
        .map(f => { const r = rect(f); return {
                    cls: (f.getAttribute('class') || ''), rect: r,
                    top: r.y, bottom: +(r.y + r.h).toFixed(1),
                    left: r.x, right: +(r.x + r.w).toFixed(1),
                    style: style(f), text: txt(f).slice(0, 80),
                    parent_cls: f.parentElement ? (f.parentElement.getAttribute('class') || '') : null,
                    inside_area: area ? area.contains(f) : null,
                    inside_container: !!(f.closest && f.closest('.img-container'))}; });
    // 折叠/展开一族的近亲(footer 只是其中一个形态,别只认名字)
    out.footer_like = area ? [...area.querySelectorAll(
        "[class*='footer'],[class*='expand'],[class*='fold'],[class*='collapse'],[class*='more']")]
        .map(e => ({tag: e.tagName, cls: (e.getAttribute('class') || '').slice(0, 90),
                    rect: rect(e), style: style(e), text: txt(e).slice(0, 60)})) : [];
    // 「展开所有图片」控件:**按文案找**,不靠 class 猜(全仓零选择器零夹具,真修法要点它)。
    // 只取最内层命中——祖先容器的 innerText 也含「展开」,取到祖先就等于又回到"点容器中点"。
    out.expander = area ? [...area.querySelectorAll('*')]
        .filter(e => txt(e).includes('展开')
                  && ![...e.children].some(ch => txt(ch).includes('展开')))
        .map(e => { const r = rect(e); const s = getComputedStyle(e); return {
                    tag: e.tagName, cls: (e.getAttribute('class') || ''),
                    text: txt(e).slice(0, 40), rect: r,
                    center: [+(r.x + r.w / 2).toFixed(1), +(r.y + r.h / 2).toFixed(1)],
                    cursor: s.cursor, pointerEvents: s.pointerEvents, zIndex: s.zIndex,
                    parent_cls: e.parentElement ? (e.parentElement.getAttribute('class') || '') : null,
                    // 点它之前得知道点得到点不到:落点上最顶层是不是它自己
                    top_at_center: (() => {
                        const t = document.elementFromPoint(r.x + r.w / 2, r.y + r.h / 2);
                        return t ? {tag: t.tagName,
                                    cls: (t.getAttribute('class') || '').slice(0, 60),
                                    is_self_or_descendant: e.contains(t)} : null;
                    })()}; }) : [];
    return out;
}
"""

# 落点扫描:在「按钮 ∩ 卡片」这块交集里撒点,逐点问 elementFromPoint 落在谁身上。
# 单看交集中心不够 —— 中心被盖不代表整块都被盖。这一遍直接回答那个决定性问题:
# **这个删除按钮上到底还有没有任何一点是点得到的?** 一个都没有 → anchor 方案判死,
# 真修法只能是先展开图片区;有 → 连同"最低可用点"一起交出去,anchor 还能救。
_ANCHOR_SWEEP_JS = r"""
([ix, iy, iw, ih, ordinal]) => {
    const out = [];
    // 边缘内缩 1.5px 取样,避免正好压在边界上被舍入判到隔壁
    const pad = 1.5;
    const xs = [ix + pad, ix + iw / 2, ix + iw - pad];
    const ys = [iy + pad, iy + ih / 2, iy + ih - pad];
    for (const y of ys) {
        for (const x of xs) {
            const el = document.elementFromPoint(x, y);
            if (!el) { out.push({x: +x.toFixed(1), y: +y.toFixed(1), el: null}); continue; }
            const card = el.closest ? el.closest('.img-container') : null;
            const onBtn = !!(el.closest && el.closest('.close-btn'));
            const cardText = card ? (card.innerText || '').trim().split(/\s+/)[0] : null;
            out.push({
                x: +x.toFixed(1), y: +y.toFixed(1),
                tag: el.tagName, cls: (el.getAttribute('class') || '').slice(0, 70),
                on_close_btn: onBtn, card_text: cardText,
                // 生产的判据原样复刻:落在 close-btn 上 **且** 归属卡片序号对得上
                would_pass_production_check: onBtn && cardText === String(ordinal),
            });
        }
    }
    return out;
}
"""

# 堆叠链:该点上**整条**绘制顺序(顶→底)。这是"谁盖住了谁"的直接证据。
_STACK_JS = r"""
([x, y]) => {
    const els = document.elementsFromPoint(x, y) || [];
    return els.slice(0, 12).map((el, i) => {
        const s = getComputedStyle(el);
        const r = el.getBoundingClientRect();
        const card = el.closest ? el.closest('.img-container') : null;
        return {
            depth: i,
            tag: el.tagName,
            cls: (el.getAttribute ? (el.getAttribute('class') || '') : '').slice(0, 90),
            zIndex: s.zIndex, position: s.position, pointerEvents: s.pointerEvents,
            rect: {x: +r.x.toFixed(1), y: +r.y.toFixed(1),
                   w: +r.width.toFixed(1), h: +r.height.toFixed(1)},
            on_close_btn: !!(el.closest && el.closest('.close-btn')),
            card_text: card ? (card.innerText || '').trim().slice(0, 10) : null,
        };
    });
}
"""

# 指定序号那张卡的 close-btn 现状(hover 之后调):矩形 + 落点 + 与卡片矩形的关系。
_BTN_JS = r"""
(ordinal) => {
    const cards = [...document.querySelectorAll('.img-upload-area .img-container')];
    const card = cards.find(c => ((c.innerText || '').trim().split(/\s+/)[0]) === String(ordinal));
    if (!card) return {found: false, reason: 'card_not_found'};
    const btn = card.querySelector('.close-btn');
    if (!btn) return {found: false, reason: 'close_btn_not_in_card'};
    const cr = card.getBoundingClientRect(), br = btn.getBoundingClientRect();
    const s = getComputedStyle(btn);
    const cx = br.x + br.width / 2, cy = br.y + br.height / 2;
    // 生产落点(按钮几何中心)与"交集落点"(按钮 ∩ 卡片 的中心)并排给出 ——
    // 后者正是建议的修法,这里先把它的坐标量出来备查。
    const ix = Math.max(br.x, cr.x), iy = Math.max(br.y, cr.y);
    const ax = Math.min(br.x + br.width, cr.x + cr.width);
    const ay = Math.min(br.y + br.height, cr.y + cr.height);
    return {
        found: true,
        card_rect: {x: +cr.x.toFixed(1), y: +cr.y.toFixed(1),
                    w: +cr.width.toFixed(1), h: +cr.height.toFixed(1)},
        btn_rect: {x: +br.x.toFixed(1), y: +br.y.toFixed(1),
                   w: +br.width.toFixed(1), h: +br.height.toFixed(1)},
        btn_cls: (btn.getAttribute('class') || ''),
        btn_style: {position: s.position, zIndex: s.zIndex,
                    pointerEvents: s.pointerEvents, display: s.display,
                    opacity: s.opacity, visibility: s.visibility},
        prod_point: [+cx.toFixed(1), +cy.toFixed(1)],
        intersect_rect: (ax > ix && ay > iy)
            ? {x: +ix.toFixed(1), y: +iy.toFixed(1),
               w: +(ax - ix).toFixed(1), h: +(ay - iy).toFixed(1)}
            : null,
        intersect_point: (ax > ix && ay > iy)
            ? [+((ix + ax) / 2).toFixed(1), +((iy + ay) / 2).toFixed(1)] : null,
    };
}
"""

_AREA_HTML_JS = r"""
() => {
    const area = document.querySelector('.img-upload-area');
    return area ? area.outerHTML : '';
}
"""


def probe(account_id: int, note_id: str, cookies) -> dict:
    """开更新页 → 逐张取样量几何与堆叠链 → 复现生产 verdict。**全程零点击**。"""
    snapshot: dict = {
        "account_id": account_id,
        "note_id": note_id,
        "captured_at": datetime.now(timezone.utc).isoformat(),
        "note": "真号只读采集(悬停+测量,零点击);xsec_token 已抹除。"
                "证的是「第二行删除按钮被 .img-list-footer 遮挡」。",
        "samples": {},
    }

    client = SyncClient(account_id, cookies)
    try:
        start = client.start()
        if not start.get("success"):
            raise RuntimeError(f"浏览器启动失败: {start.get('error')}")
        page = client.page
        human = SyncHumanActions(page)

        nc.open_update_page(page, account_id, note_id)
        human.wait(1.2, 2.0, context="更新页停留")

        snapshot["geometry_before_hover"] = page.evaluate(_GEOM_JS)
        snapshot["image_count"] = nei.count_images(page)
        snapshot["ordinals"] = nei._ordinals(page)

        page.screenshot(path=str(SHOT_DIR / f"row2_probe_a{account_id}_01_loaded.png"))

        # 逐张取样。**顺序有讲究**:每张都先把鼠标挪开图片区,再跑生产同路径的
        # ``_locate_close_button``(它内部自己滚动 + hover + 测量 + 命中检测,**零点击**),
        # 最后趁鼠标还停在该卡上、close-btn 正显形,直接量矩形与堆叠链。
        #
        # 为什么必须先挪开鼠标:``_pick_card`` 认卡用的是**全等** ``_safe_text(c) == str(n)``,
        # 而 hover 态容器文案会变成「7\n编辑」(平台事实,ea4d12d 的 commit message 就是为它
        # 写的)。ea4d12d 把首 token 比对补给了 ``_ordinals`` 和 ``_verify_close_hit``,
        # **漏了 ``_pick_card``** —— 上一张的 hover 残留会让下一次认卡直接 image_ordinal_not_found。
        # 探针要是照"先 hover 再 locate"的顺序跑,就会撞上这个漏网之鱼,拿回来的是
        # image_ordinal_not_found 而不是要复现的 close_point_mismatch,白白浪费一次开页窗口。
        neutral = page.query_selector("input[placeholder*='标题']")
        verdicts: dict = {}
        for ordinal in _SAMPLE_ORDINALS:
            sample: dict = {}
            if neutral is not None:
                human.hover(neutral, reason="把鼠标挪开图片区(清掉上一张的 hover 态文案)")
                human.wait(0.3, 0.6, context="等 hover 态退掉")

            located = nei._locate_close_button(page, human, ordinal)
            verdicts[str(ordinal)] = {
                "status": located.get("status"),
                "point": located.get("point"),
                "reason": located.get("reason"),
            }

            # 此刻鼠标就停在第 ordinal 张上(_locate_close_button 内部 hover 过),
            # close-btn 已显形,直接量。定位失败时照量 —— 量不到本身就是证据。
            btn = page.evaluate(_BTN_JS, ordinal)
            sample["btn"] = btn
            if btn.get("found"):
                sample["stack_at_prod_point"] = page.evaluate(_STACK_JS, btn["prod_point"])
                ir = btn.get("intersect_rect")
                if btn.get("intersect_point"):
                    sample["stack_at_intersect_point"] = page.evaluate(
                        _STACK_JS, btn["intersect_point"])
                if ir:
                    sweep = page.evaluate(
                        _ANCHOR_SWEEP_JS,
                        [ir["x"], ir["y"], ir["w"], ir["h"], ordinal],
                    )
                    sample["anchor_sweep"] = sweep
                    # 直接把结论算好交出去:有没有点得到的点、最低的那个在哪。
                    # (最低 = y 最大,越靠下越可能逃出顶上那条折叠带)
                    usable = [p for p in sweep if p.get("would_pass_production_check")]
                    sample["anchor_verdict"] = {
                        "usable_points": len(usable),
                        "total_sampled": len(sweep),
                        "lowest_usable": (max(usable, key=lambda p: p["y"])
                                          if usable else None),
                        "conclusion": ("anchor 可救:交集内存在过生产复核的落点"
                                       if usable else
                                       "anchor 救不了:交集内**无一点**能过生产复核"),
                    }
            snapshot["samples"][str(ordinal)] = sample
            page.screenshot(
                path=str(SHOT_DIR / f"row2_probe_a{account_id}_02_hover{ordinal}.png"))

        snapshot["production_verdicts"] = verdicts

        snapshot["geometry_after_hover"] = page.evaluate(_GEOM_JS)
        # 结构未知 → 留 HTML(带硬上限)。结构钉死后这段应当撤掉。
        snapshot["area_outer_html"] = (page.evaluate(_AREA_HTML_JS) or "")[:_HTML_DUMP_CHARS]
        snapshot["area_html_truncated_at"] = _HTML_DUMP_CHARS
        page.screenshot(path=str(SHOT_DIR / f"row2_probe_a{account_id}_03_final.png"))
    finally:
        try:
            client.stop()
        except Exception:  # noqa: BLE001 — 收尾失败不该盖掉已采到的证据
            pass
    return _scrub(snapshot)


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


async def main() -> None:
    if len(sys.argv) < 3:
        print(__doc__)
        sys.exit(2)
    account_id, note_id = int(sys.argv[1]), sys.argv[2]

    cookies = await load_account_cookies(account_id)
    if not cookies:
        print(f"账号 {account_id} 无可用 cookie")
        sys.exit(1)

    # 跨进程撞车门禁:account_locks 是**进程内**单例,拦不住 account_worker 子进程。
    # 唯一共享真相是 browser_jobs 台账(2026-08-05 两起 + 08-10 一起互杀事故的教训)。
    if "--force" not in sys.argv:
        blockers = _inflight_jobs(account_id)
        if blockers:
            print(
                f"账号 {account_id} 有在飞浏览器任务,取证会与其互杀会话,拒绝启动:\n  "
                + "\n  ".join(f"{j_id[:8]} {kind} ({status})" for j_id, kind, status in blockers)
                + "\n等它们终态后再跑;确认无风险可加 --force 覆盖。"
            )
            sys.exit(3)

    async with account_locks.get(account_id):
        async with browser_slot():
            snapshot = await asyncio.to_thread(probe, account_id, note_id, cookies)

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out = OUT_DIR / f"row2_occlusion_a{account_id}_{stamp}.json"
    out.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8")

    geo = snapshot.get("geometry_after_hover") or snapshot.get("geometry_before_hover") or {}
    vp = geo.get("viewport") or {}
    print(f"已写 {out}")
    print(f"  viewport {vp.get('iw')}×{vp.get('ih')} / 图数 {snapshot.get('image_count')}"
          f" / 序号 {snapshot.get('ordinals')}")

    # ① footer 上下边缘 —— 判死交集落点全靠这个数
    print("  ① .img-list-footer:")
    footers = geo.get("img_list_footer") or []
    if not footers:
        print("     命中 0 个(与生产报错矛盾,需看 area_outer_html 与 footer_like)")
    for f in footers:
        print(f"     y {f.get('top')}..{f.get('bottom')} / x {f.get('left')}..{f.get('right')}"
              f" / z={f.get('style', {}).get('zIndex')}"
              f" pe={f.get('style', {}).get('pointerEvents')}"
              f" 文案={f.get('text')!r}")

    # ② 交集落点上到底是谁 + 整块交集扫描的结论
    print("  ② 落点复核:")
    for ordinal, sample in (snapshot.get("samples") or {}).items():
        av = sample.get("anchor_verdict")
        top = (sample.get("stack_at_intersect_point") or [{}])[0]
        if av:
            print(f"     第 {ordinal} 张 交集顶层={top.get('cls') or top.get('tag')!r}"
                  f" | 可用点 {av['usable_points']}/{av['total_sampled']}"
                  f" | 最低可用 {(av.get('lowest_usable') or {}).get('y')}"
                  f" | {av['conclusion']}")

    # ③ 展开控件 —— 真修法要点它,全仓零选择器,这是最值钱的一条
    print("  ③ 「展开」控件:")
    for e in (geo.get("expander") or []) or [{}]:
        if not e:
            print("     未命中(该笔记可能未进折叠态,或文案不含「展开」)")
            break
        print(f"     <{e.get('tag')} class={e.get('cls')!r}> 文案={e.get('text')!r}")
        print(f"     rect={e.get('rect')} center={e.get('center')}"
              f" cursor={e.get('cursor')} pe={e.get('pointerEvents')}")
        print(f"     中心落点归属={e.get('top_at_center')}")

    print("  生产同路径 verdict:")
    for ordinal, v in (snapshot.get("production_verdicts") or {}).items():
        print(f"     第 {ordinal} 张 → {v.get('status')} {v.get('point') or ''}"
              f" {(v.get('reason') or '')[:90]}")


asyncio.run(main())
