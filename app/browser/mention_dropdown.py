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
(调用方那侧的处置是回删整段、照常发布)。

比对的**对象是行容器的完整归一文本**,不是任意后代节点的文本 —— 这条是被审出来的血:
采集若按 ``querySelectorAll('div,li,a,span,p')`` 把每个嵌套后代独立成候选,山寨行内的
**查询词高亮片段** ``<span>人文薯</span>`` 会以"整行文案 == 昵称"命中,而它的中心坐标
落在**山寨号那一行**上 —— 判据看着最严,点下去正中假号。故采集端先把候选收口成"行"
(见 ``rowOf``),一行只出一个候选、坐标取整行中心。

真号取证(2026-08-17)的结论是:**行文案就是裸昵称** —— ``<div class="item">头像 人文薯
认证图标</div>``,既没有「小红书号:」尾段,也没有个性签名。所以下面这条剥尾段的规则在
当前平台形态上是**空转的安全网**(留着:另一种列表形态若带尾段,它照样对);真正在起作用
的是"整行归一文案逐字相等"。

比对的**规则是"剥掉『小红书号:…』尾段后剩余整段 == 昵称"**,而不是"首段 == 昵称"。
首段截断在两个方向上都是错的:正向,目标「人文薯」会命中「人文薯 の日常 小红书号:x」
(首段恰好相等 = 换个写法的前缀匹配);反向,昵称**本身带空格**(「A B」)时首段永远只有
「A」,两轮全空,恒报 ``mention_no_exact_match`` 还反过来误导调用方"平台没这个号"。
剥尾段则两个方向都对:前者剩「人文薯 の日常」≠「人文薯」,后者剩「A B」== 「A B」。

**② 官方认证标记只做平手裁决,绝不做准入门槛 —— 但它在真数据上是承重的。**
2026-08-17 号 2 取证:搜「人文薯」的联想列表里有**两个昵称逐字相同**的账号,第一行带
认证标记、第 6 行不带。判据①到这里分不出胜负,**靠标记断平手才选得对**,它不是锦上添花。

标记的真实形态也一并取证到了:每行都挂着**两枚** ``img.verify-icon``,靠
``style="display:none"`` 决定露哪一枚 —— 所以判"有没有认证"必须看**渲染与否**
(见 ``officialOf`` 里的 ``rendered``);只扫 class/alt/src 字符串会让每一行都
``official=true``,信号等于没有,平手裁决退化成"按枚举顺序取第一条"(那次碰巧对,是运气)。

仍然**只做平手裁决**:准入门槛永远是①的逐字相等。标记判错最多让两条同名候选里挑错一条,
不会把流量送给一个不同名的山寨号。

## fail-loud

reason 三态与话题一一对应,理由也一样 —— "没弹出来"和"没这个号"是两种完全不同的处置:

- ``mention_dropdown_not_shown``:浮层压根没弹,或弹了个 0 选项的空壳(外壳先挂、内容
  异步填)。这是**时序/输入问题**,不是"平台没这个号";
- ``mention_dropdown_not_found``:有浮层但没一个通过锚定判据 —— 我们没找到真下拉
  (多半又抓到了右侧预览面板的镜像容器);
- ``mention_no_exact_match``:浮层弹了、里面有选项、就是没有同名的那个号。只有这一个
  才是"这个号 @ 不到",调用方据此换名字才有意义。

本模块产出的这三个码带 ``mention_`` 前缀,与话题那族分开:语义近似但**处置不同**
(话题失败换个词就行,@ 失败可能压根没有那个号),同名共用会把两种处置糊成一种。

⚠️ 但**别把"@ 的码一律带前缀"当成契约**:``mentions_failed`` 里还会出现调用方
(``step6b_add_mentions``)自己产的码,其中 ``content_box_not_found`` /
``content_box_focus_failed`` **故意与话题路径逐字同名** —— 那两件事在两条路径上原因、
取证、处置完全一样,同一件事不该有两个码。全集见 ``MENTION_FAILURE_REASONS``,
manifest 按它逐条核对(测试守住)。
"""

import re
from typing import Any, Dict, List, Optional

from app.browser.topic_dropdown import (
    MAX_ITEMS_PER_LAYER,
    MAX_LAYERS,
    is_anchored_to_editor,
    is_mirror_layer,
)

# 单条候选文案长于它就不是一行用户(下拉行 = 昵称 [+ 小红书号]),与话题同阈值
MAX_MENTION_TEXT = 50

# ``mentions_failed[].reason`` 的**全集**(自由文本的 ``exception: …`` 除外),分两族:
# 前 5 个是 @ 独有的,带 ``mention_`` 前缀;后 2 个**与话题路径同码同处置**,故意不加
# 前缀 —— 同一件事(正文框没找到 / 点不进去)不该有两个码,注册表里也只该有一条。
#
# 它不是给代码读的枚举(判据里照旧写字面量,读起来才直白),而是**契约的单一来源**:
# tests/test_publish_mentions.py 拿它逐条核对 manifest 有没有漏写。上一版 manifest 就
# 宣称"码一律 mention_ 前缀"却只列了 4 个,把复用话题族的那两个和 exception 兜底全漏了,
# 调用方按 manifest 写的分支处理必然漏判(审查确认项 M4)。
MENTION_FAILURE_REASONS = (
    "mention_no_exact_match",
    "mention_dropdown_not_shown",
    "mention_dropdown_not_found",
    "mention_body_limit_exceeded",
    "mention_editor_length_unknown",
    "content_box_not_found",
    "content_box_focus_failed",
)
# 取证里带回多少候选文案 / 多少个被拒层的 class(与话题同口径)
MAX_CANDIDATES = 10
MAX_REJECTED_CLASSES = 5

# 官方认证标记的线索词(小写子串命中即算)。**未经真号取证的启发式**,只用于平手裁决;
# 真号首发后应收敛成实测到的那一个。取名覆盖中英两路:平台图标常挂 class/alt/src。
OFFICIAL_HINTS = (
    "official", "verify", "verified", "certif", "authentic", "red-v",
    "官方", "认证", "企业号", "品牌号",
)

# 浮层采集 JS:**只枚举,不判断**。相对 COLLECT_LAYERS_JS 有两处增量,都是 @ 特有的:
#
# ① **候选收口成"行"**:话题那边一个候选就是一行文字,拆不拆无所谓;@ 的一行是
#    「头像 + 昵称 + 小红书号 + 可能的认证图标」的复合结构,按后代逐个成候选会让
#    **山寨行内的查询词高亮片段**(``<span>人文薯</span>``)以"整行 == 昵称"命中,
#    坐标却落在山寨号那一行 —— 判据看着最严,点下去正中假号。故先用 ``rowOf`` 把
#    候选归到行容器上,同一行只出一个候选、坐标取整行中心。
# ② **每行多带一个 ``official`` 布尔**:话题行没有认证标记这回事。
#
# 两处增量都不值得去动已在生产上跑稳的话题采集脚本(改共用脚本 = 让话题跟着 @ 一起
# 承担回归风险),故本模块另起一份。
COLLECT_MENTION_LAYERS_JS = r"""
(name) => {
    const HINTS = OFFICIAL_HINTS_JSON;
    // class 在 SVG 元素上是 SVGAnimatedString,取 baseVal 才是字符串
    const clsOf = (n) => {
        const c = n && n.className;
        if (!c) return '';
        return typeof c === 'string' ? c : (c.baseVal || '');
    };
    // 认证标记通常是昵称的**兄弟节点**而非子节点,所以扫的是整行子树。
    //
    // **只认渲染出来的那一枚**(2026-08-17 号 2 真号取证):平台给**每一行**都挂了两枚
    // ``img.verify-icon``,靠 ``style="display:none"`` 决定露哪一枚 —— 真号「人文薯」那枚
    // display:block,山寨号「样例1号人文薯」两枚全 none。原来只扫 class/alt/src 字符串,
    // 不看渲染与否,于是**每一行都返回 official=true**,这个信号等于没有。
    // 判的是"看得见的认证标记",不是"DOM 里有没有这个词"。
    const rendered = (n) => {
        const cs = window.getComputedStyle(n);
        return cs.display !== 'none' && cs.visibility !== 'hidden';
    };
    const officialOf = (row) => {
        for (const n of row.querySelectorAll('*')) {
            if (!rendered(n)) continue;
            const hay = (clsOf(n)
                + ' ' + (n.getAttribute('alt') || '')
                + ' ' + (n.getAttribute('src') || '')
                + ' ' + (n.getAttribute('href') || '')
                + ' ' + (n.getAttribute('xlink:href') || '')).toLowerCase();
            if (HINTS.some((h) => hay.includes(h))) return true;
        }
        return false;
    };
    // 候选节点 → 它所属的"行":从节点自己往上找,**第一个高度落在行区间的祖先**就是行。
    //
    // 上一版取的是"这一层的直接子元素",那是照未取证的 DOM 假设写的(以为平台下拉是
    // ul>li、行就挂在浮层底下),2026-08-17 号 2 真号取证证伪:@ 联想是 tiptap 的 tippy
    // 弹层 ``div#tippy-N``,**没有 li**,行外面还裹着 ``.tippy-box`` / ``.tippy-content``。
    // 于是每个候选都被上溯成同一个 226px 的包裹层、去重后只剩 1 个,再被下面「文案 >60 字」
    // 和「行高 ≥140」两道过滤各杀一次 —— **items 恒为 0,@ 100% 失败**(job346 三个全败,
    // 回执 item_count=0 / layer_class="")。
    //
    // 改判高度区间后,判据不再依赖"行挂在第几层"这种结构假设,只认"它有没有一行那么高":
    // - 下界 24 > 一行文字的高度(~18-21),把昵称/小红书号这类**文本片段**挡在外面 ——
    //   山寨行里的查询词高亮片段正是靠这条被提升到它所在的行上,与同行其它节点折叠成
    //   一个候选、坐标取整行中心(防山寨的性质原样保住,见本文件 docstring ①);
    // - 上界 140 与下面的行过滤同源,再高就是包裹容器不是行。
    // **取最内层**而不是最外层:最外层会一路吃到整个列表容器(2 行 112px 也在区间内),
    // 那就是换个写法的旧 bug。
    // 一个都不在区间内(行被平台压到 <24px?)才退回节点本身 —— 那时宁可多出几个片段候选,
    // 也好过再退回 0 行:精确同名判据仍在,片段最多让"选错行"重新变成可能,而 0 行是必败。
    //
    // **光有高度区间不够**:行内的 ``span`` 一旦换行,它的 rect 就有两行那么高(实测山寨行
    // 里的「小红书号:9001」被头像挤到第二行,量出 41px),照样落进区间、冒充一行 ——
    // 那正是要防的片段。故再加一条:**行是盒子,不是文本流**,``display:inline`` 的
    // 一律不算行(span/a/em 这些片段载体全在此列;真实的行是 block/flex 容器)。
    const ROW_MIN_H = 24, ROW_MAX_H = 140;
    const rowOf = (layer, node) => {
        let n = node;
        while (n && n !== layer) {
            const r = n.getBoundingClientRect();
            if (r.height >= ROW_MIN_H && r.height < ROW_MAX_H
                && window.getComputedStyle(n).display !== 'inline') return n;
            n = n.parentElement;
        }
        return node;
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
        const seenRows = new Set();
        for (const node of el.querySelectorAll('div, li, a, span, p')) {
            if (!(node.innerText || '').trim()) continue;
            const row = rowOf(el, node);
            if (seenRows.has(row)) continue;
            seenRows.add(row);
            const t = (row.innerText || '').trim().replace(/\s+/g, ' ');
            // 60 是取证的余量,匹配判据仍是 ≤50。行比话题行高(头像那一列),
            // 故高度上限从 80 放到 140;再高就不是一行了,是包裹容器。
            if (!t || t.length > 60) continue;
            const r = row.getBoundingClientRect();
            if (r.width <= 5 || r.height <= 5 || r.height >= 140) continue;
            items.push({
                text: t,
                x: r.x + r.width / 2,
                y: r.y + r.height / 2,
                official: officialOf(row),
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


# 下拉行常带的尾段:「昵称 小红书号:12345」。剥它**不是**按空格切首段 —— 首段截断在
# 两个方向都出错(正向命中「人文薯 の日常」,反向让带空格的昵称永远匹配不上),详见模块
# docstring。只剥这一种**已知**尾段:没见过的后缀宁可留着让比对失败(报"没这个号"、
# 回删、照常发布),也不瞎剥出一个更短的串去撞上别人的昵称。
_ROW_LABEL_SUFFIX_RE = re.compile(r"[\s　]*小红书号[\s　]*[:：]?[\s　]*\S*$")


def row_nickname(text: str) -> str:
    """把一行下拉文案归一成**待比对的昵称**:剥掉「小红书号:…」尾段后的剩余整段。

    昵称内部的空格原样保留(「A B」还是「A B」),这正是它比"取首段"对的地方。
    """
    return _ROW_LABEL_SUFFIX_RE.sub("", (text or "").strip()).strip()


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

    # 单轮**唯一**判据:行昵称(剥掉「小红书号:…」尾段)与目标逐字相等。没有第二档 ——
    # 前缀/包含/首段截断三种降级档都被证明会命中山寨号(详见模块 docstring)。
    # 命中多条(平台确有重名)才用官方标记断平手;标记相同按枚举顺序取第一条(sort 稳定)。
    # 平手裁决只在**已经全部逐字同名**的候选之间发生,所以标记猜错也换不来一个山寨号。
    if target:
        hits = [
            item
            for layer in accepted
            for item in (layer.get("items") or [])
            if 0 < len((item.get("text") or "").strip()) <= MAX_MENTION_TEXT
            and row_nickname(item.get("text", "")) == target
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
