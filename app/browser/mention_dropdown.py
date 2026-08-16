"""@ 提及下拉浮层的**定位判据**(纯逻辑,不碰浏览器)。

与 ``topic_dropdown.py`` 同构:JS 只负责**枚举**页面上的浮层与其中的可点行,挑哪一项
全在 Python 里判 —— 判据写在 JS 里就测不动,而"挑错一层"正是话题机制栽过的坑
(2026-08-07:视频页稳定抓成右侧手机预览面板的作者信息区)。@ 走的是同一条采集链路、
同一个页面,那个坑照样在,所以**主判据原样复用**几何锚定:
``is_anchored_to_editor`` / ``is_mirror_layer`` 直接从 topic_dropdown 导入,不复制一份 ——
判据只有一处能修,才不会话题这边修好了、@ 这边还留着老 bug。

## @ 特有的两条判据

**① 昵称精确相等,没有前缀/包含的降级档。** 话题允许"完整 tagName 开头 + 剩余不是汉字"
的第二轮(剩余是浏览量统计文案),@ 不行:``人文薯官方`` / ``人文薯er`` 这类山寨号在
小红书上遍地都是,前缀匹配等于把流量和体面一起送给假号。**没有精确同名项就宁可不 @**
(调用方那侧的处置是回删整段、照常发布)。唯一的归一化是"整行文案"与"首段文案"两轮:
下拉行常常是「昵称 小红书号:12345」,首段仍是精确相等,不是前缀。

**② 官方认证标记只做平手裁决,绝不做准入门槛。** 老板要的是别 @ 到山寨号,最强的
保证是①;而"哪个 class / 哪张图表示红V"在真号 DOM 上**尚未取证**(本功能不做真号验证)。
所以标记只在"两条候选昵称一模一样"时用来断平手 —— 猜对了白赚,猜错了退化回"按出现
顺序取第一条",不会比没有它更糟。等运营首发验证带回真实 DOM,再把 ``OFFICIAL_HINTS``
收敛成实测到的那一个线索。**这是临时启发式,不是判据地基。**

## fail-loud

reason 三态与话题一一对应,理由也一样 —— "没弹出来"和"没这个号"是两种完全不同的处置:

- ``mention_dropdown_not_shown``:浮层压根没弹,或弹了个 0 选项的空壳(外壳先挂、内容
  异步填)。这是**时序/输入问题**,不是"平台没这个号";
- ``mention_dropdown_not_found``:有浮层但没一个通过锚定判据 —— 我们没找到真下拉
  (多半又抓到了右侧预览面板的镜像容器);
- ``mention_no_exact_match``:浮层弹了、里面有选项、就是没有同名的那个号。只有这一个
  才是"这个号 @ 不到",调用方据此换名字才有意义。

三个码一律带 ``mention_`` 前缀,与话题那族(``topic_*``)分开:两族的语义近似但**处置不
同**(话题失败换个词就行,@ 失败换名字可能压根没有那个号),错误码注册表按族管理,同名
共用会把两种处置糊成一种。
"""

from typing import Any, Dict, List, Optional

from app.browser.topic_dropdown import (
    MAX_ITEMS_PER_LAYER,
    MAX_LAYERS,
    is_anchored_to_editor,
    is_mirror_layer,
)

# 单条候选文案长于它就不是一行用户(下拉行 = 昵称 [+ 小红书号]),与话题同阈值
MAX_MENTION_TEXT = 50
# 取证里带回多少候选文案 / 多少个被拒层的 class(与话题同口径)
MAX_CANDIDATES = 10
MAX_REJECTED_CLASSES = 5

# 官方认证标记的线索词(小写子串命中即算)。**未经真号取证的启发式**,只用于平手裁决;
# 真号首发后应收敛成实测到的那一个。取名覆盖中英两路:平台图标常挂 class/alt/src。
OFFICIAL_HINTS = (
    "official", "verify", "verified", "certif", "authentic", "red-v",
    "官方", "认证", "企业号", "品牌号",
)

# 浮层采集 JS:**只枚举,不判断**。相对 COLLECT_LAYERS_JS 的唯一增量是给每个可点行多带
# 一个 ``official`` 布尔 —— 话题行没有认证标记这回事,不值得为它去动已在生产上跑稳的
# 话题采集脚本(改共用脚本 = 让话题跟着 @ 一起承担回归风险)。
#
# ``official`` 怎么算:标记图标通常是昵称的**兄弟节点**而不是子节点,所以从命中行往上
# 取一层"行容器"(``closest('li')`` 兜底 ``parentElement``)再扫它的子树。同一行里的
# 每个子项都会被标成 True —— 无所谓,它只在同名平手时才被读到。
COLLECT_MENTION_LAYERS_JS = r"""
(name) => {
    const HINTS = OFFICIAL_HINTS_JSON;
    // class 在 SVG 元素上是 SVGAnimatedString,取 baseVal 才是字符串
    const clsOf = (n) => {
        const c = n && n.className;
        if (!c) return '';
        return typeof c === 'string' ? c : (c.baseVal || '');
    };
    const officialOf = (item) => {
        const row = (item.closest && item.closest('li')) || item.parentElement || item;
        let hay = clsOf(row);
        for (const n of row.querySelectorAll('*')) {
            hay += ' ' + clsOf(n)
                + ' ' + (n.getAttribute('alt') || '')
                + ' ' + (n.getAttribute('src') || '')
                + ' ' + (n.getAttribute('href') || '')
                + ' ' + (n.getAttribute('xlink:href') || '');
        }
        hay = hay.toLowerCase();
        return HINTS.some((h) => hay.includes(h));
    };
    const layers = [];
    for (const el of document.querySelectorAll('*')) {
        const style = window.getComputedStyle(el);
        const pos = style.position;
        if (pos !== 'absolute' && pos !== 'fixed') continue;
        if (style.display === 'none' || style.visibility === 'hidden') continue;
        if (el.closest('[contenteditable]')) continue;
        const rect = el.getBoundingClientRect();
        if (rect.width > 800 || rect.height > 600) continue;
        if (rect.width < 10 || rect.height < 10) continue;
        const items = [];
        for (const item of el.querySelectorAll('div, li, a, span, p')) {
            const t = (item.innerText || '').trim().replace(/\s+/g, ' ');
            if (!t || t.length > 60) continue;
            const r = item.getBoundingClientRect();
            if (r.width <= 5 || r.height <= 5 || r.height >= 80) continue;
            items.push({
                text: t,
                x: r.x + r.width / 2,
                y: r.y + r.height / 2,
                official: officialOf(item),
            });
            if (items.length >= MAX_ITEMS) break;
        }
        layers.push({
            cls: String(clsOf(el)).slice(0, 80),
            rect: {x: rect.x, y: rect.y, width: rect.width, height: rect.height},
            has_name: (el.innerText || '').includes(name),
            items: items,
        });
    }
    // 超量时先保含该昵称的、再按面积小的:截断不能把真下拉截掉
    layers.sort((a, b) => (b.has_name - a.has_name)
        || (a.rect.width * a.rect.height - b.rect.width * b.rect.height));
    return {layers: layers.slice(0, MAX_LAYERS)};
}
""".replace("MAX_ITEMS", str(MAX_ITEMS_PER_LAYER)).replace(
    "MAX_LAYERS", str(MAX_LAYERS)
).replace(
    "OFFICIAL_HINTS_JSON",
    "[" + ",".join(f'"{h}"' for h in OFFICIAL_HINTS) + "]",
)


def _name_of(text: str, whole_row: bool) -> str:
    """把一条候选文案归一成"待比对的昵称":整行,或首段(空格前那截)。"""
    t = (text or "").strip()
    return t if whole_row else t.split(" ", 1)[0].strip()


def _forensics(layer: Optional[Dict[str, Any]], layers: List[Dict[str, Any]],
               rejected: List[Dict[str, Any]]) -> Dict[str, Any]:
    """失败回执带的当场证据:枚举到的候选文案 / 条数 / 容器 class / 层数 / 被拒层 class。

    与话题的取证同口径但不共用实现:话题那份的 ``rejected_with_items`` 按"像不像话题行"
    计数,搬到 @ 这里恒为 0,带出去只会误导读回执的人。
    """
    seen: List[str] = []
    for item in (layer or {}).get("items") or []:
        t = (item.get("text") or "").strip()
        if t and t not in seen:
            seen.append(t)
        if len(seen) >= MAX_CANDIDATES:
            break
    return {
        "candidates": seen,
        "item_count": len((layer or {}).get("items") or []),
        "layer_class": str((layer or {}).get("cls") or "")[:80],
        "layers_seen": len(layers),
        "rejected_classes": [
            str(r.get("cls") or "")[:40] for r in rejected[:MAX_REJECTED_CLASSES]
        ],
    }


def select_mention_option(payload: Optional[Dict[str, Any]], name: str,
                          editor_rect: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """从采集到的浮层里定位 @ 用户那一行,定不到就**明确说定不到**。

    成功返回 ``{"success": True, "x", "y", "matched", "official"}``;失败返回
    ``success=False`` + 三选一的 reason(见模块 docstring)+ 取证字段。
    """
    target = (name or "").strip()
    layers = list((payload or {}).get("layers") or [])
    accepted, rejected = [], []
    for layer in layers:
        if is_mirror_layer(layer):
            rejected.append(layer)
            continue
        # 拿不到正文框几何时退回"这层里有可点行"这条弱判据(与话题同样的降级位置)
        ok = is_anchored_to_editor(layer, editor_rect) if editor_rect else bool(layer.get("items"))
        (accepted if ok else rejected).append(layer)

    # 两轮:整行精确相等 → 首段精确相等。**每轮内**带官方标记的优先(平手裁决);
    # 标记相同则按枚举顺序取第一条(sort 稳定)。
    if target:
        for whole_row in (True, False):
            hits = [
                item
                for layer in accepted
                for item in (layer.get("items") or [])
                if 0 < len((item.get("text") or "").strip()) <= MAX_MENTION_TEXT
                and _name_of(item.get("text", ""), whole_row) == target
            ]
            if hits:
                hits.sort(key=lambda it: 0 if it.get("official") else 1)
                best = hits[0]
                return {
                    "success": True,
                    "x": best.get("x"),
                    "y": best.get("y"),
                    "matched": (best.get("text") or "").strip(),
                    "official": bool(best.get("official")),
                }

    with_items = [ly for ly in accepted if (ly.get("items") or [])]
    if not layers:
        reason, focus = "mention_dropdown_not_shown", None
    elif not accepted:
        reason, focus = "mention_dropdown_not_found", (rejected[0] if rejected else None)
    elif not with_items:
        # 通过判据的层全是 0 选项的空壳:外壳先挂、内容异步填,内容还没到 —— 仍是"没弹"
        reason, focus = "mention_dropdown_not_shown", accepted[0]
    else:
        reason, focus = "mention_no_exact_match", with_items[0]

    out: Dict[str, Any] = {"success": False, "reason": reason}
    out.update(_forensics(focus, layers, rejected))
    return out
