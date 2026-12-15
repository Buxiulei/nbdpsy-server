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
- ``mention_not_anchored``:点是点中了,正文里那个 @ **却没成为锚点**,只是一串文字。
  与上面三个的分界线在于:前三个是"没点成",这一个是"点成了但没生效"。处置同样是
  可重试,且**重试前不必换名字**——名字是对的,坏的是这一次的落地(见下节)。

## 「点中了」不等于「@ 上了」——正文回读判据

2026-08-17 job348 真号实证:同一篇笔记里 ``@人文薯`` 是 ``<a data-user-id=…>`` 真锚点,
``@心理薯`` 只是 ``<span>  @心理薯</span>`` **纯文本**——不通知任何人、零流量,只是四个字。
而回执两个都报 applied,因为旧判据是"点选了下拉项就算成功"。**回执、正文文字、人眼三处
都显示成功,只有 DOM 知道它是死的**。

故判据升级成一条合成的:``applied ⟺ 该 @ 在正文里是锚点元素 且 其 user_id 被记下``,
缺一不算。只判"是不是链接"仍答不了"@ 的是谁"(同名山寨号也是链接);userid 落库后
``mentions_applied`` 才第一次是**可核对的事实**,而不是"我们相信它成功了"的记录。

判据的形态**刻意写得不挑结构**:详情页那份取证(``<a data-user-id>``)不能照搬到编辑态
——编辑器是 tiptap/ProseMirror,mention 多半是个自定义 node,id 挂在哪个属性、哪一层
**没有取证**。照未取证的结构建模正是本仓刚把 @ 整个改死过一次的原因(见 CHANGELOG 0.24.9)。
所以 ``select_mention_anchor`` 用**一组候选属性 + 从文字所在元素向上找**的方式认:任一命中
即算锚点并取出 id;一个都取不到就判 ``mention_not_anchored`` **并把当场 outerHTML 带进
回执**——下次一看就知道编辑态真实结构长什么样,不必再开真号。

唯一的硬闸是**防假阳性**:id 只认来自"基本上只装着这个 @"的元素(自身文本落在
``name`` 长度 + ``ANCHOR_TEXT_SLACK`` 的窗口内)。编辑器给每个段落发 ``data-id`` 是常见
做法,若允许从段落身上借 id,一个纯文本死 @ 会被判成 applied——那就是本次要修的病换个
位置复发。

本模块产出的这四个码带 ``mention_`` 前缀,与话题那族分开:语义近似但**处置不同**
(话题失败换个词就行,@ 失败可能压根没有那个号),同名共用会把两种处置糊成一种。

⚠️ 但**别把"@ 的码一律带前缀"当成契约**:``mentions_failed`` 里还会出现调用方
(``step6b_add_mentions``)自己产的码,其中 ``content_box_not_found`` /
``content_box_focus_failed`` **故意与话题路径逐字同名** —— 那两件事在两条路径上原因、
取证、处置完全一样,同一件事不该有两个码。全集见 ``MENTION_FAILURE_REASONS``,
manifest 按它逐条核对(测试守住)。
"""

import json
import re
from typing import Any, Dict, List, Optional

from app.browser.dropdown_row import resolve_option
from app.browser.topic_dropdown import (
    MAX_ITEMS_PER_LAYER,
    MAX_LAYERS,
    is_anchored_to_editor,
    is_mirror_layer,
)

# 单条候选文案长于它就不是一行用户(下拉行 = 昵称 [+ 小红书号]),与话题同阈值
MAX_MENTION_TEXT = 50

# ``mentions_failed[].reason`` 的**全集**(自由文本的 ``exception: …`` 除外),分两族:
# 前面是 @ 独有的,带 ``mention_`` 前缀;后 2 个**与话题路径同码同处置**,故意不加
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
    "mention_not_anchored",
    "mention_body_limit_exceeded",
    "mention_editor_length_unknown",
    "mention_input_mismatch",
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
(name, keep) => {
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
            const official = officialOf(row);
            items.push({
                text: t,
                x: r.x + r.width / 2,
                y: r.y + r.height / 2,
                official,
                ...(keep && {row_index: keep(el, row, t, () => officialOf(row) === official)}),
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
    # 与正文回读**同一把尺子**:行文案(JS 已折过空白)与目标昵称都过 normalize_mention_text。
    # 这不是顺手优化 —— 它是"判据两边尺度不对等"这个缺陷在本模块的**第二个发生位置**,
    # 且是**上游**那个:这里判失败,正文回读那一层根本不会被走到。只修下游等于没修。
    # 症状还特别误导:带空格的昵称会报 ``mention_no_exact_match``(语义"平台没这个号"),
    # 把人引向"改名字",而号明明就在下拉里。
    target = normalize_mention_text(name)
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
            if 0 < len(normalize_mention_text(item.get("text") or "")) <= MAX_MENTION_TEXT
            and row_nickname(normalize_mention_text(item.get("text", ""))) == target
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
                **({"row_index": best["row_index"]} if "row_index" in best else {}),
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


def resolve_mention_option(page, name, editor_rect=None):
    return resolve_option(page, COLLECT_MENTION_LAYERS_JS, select_mention_option, name, editor_rect)


# =============================================================================
# 正文回读:这个 @ 到底成没成锚点(判据见模块 docstring「点中了不等于 @ 上了」)
# =============================================================================

# 候选元素自身文本比 ``@昵称`` 长出多少还算"只装着这个 @"。留 4 个字符的余量是给
# chip 自带的装饰字符(话题 chip 的实测形态是 ``#心理科普[话题]#``,@ 的未取证),
# 再宽就会把整段正文的容器放进来,防假阳性那道闸就失效了。
ANCHOR_TEXT_SLACK = 4

# 可能装着 user id 的属性,按可信度排序。**一个都不敢当成契约**:编辑态结构没取证,
# 这里列的是各家富文本编辑器 mention 实现里常见的那几种写法,任一命中即取。
# 取不到不是"就当成功",而是判 not_anchored 并留证——宁可漏报也不谎报。
MENTION_ID_ATTRS = (
    "data-user-id", "data-userid", "data-user_id",
    "data-mention-user-id", "data-mention-id",
    "data-id", "data-uid", "userid",
)
# 把 user id 装在 **JSON 串属性**里的写法(tiptap 自定义 mention node 的实测形态)。
# job 349(2026-08-19,咪问首发)回执取证:`<a class="tiptap-at" data-user='{"userId":
# "5f859da0…","nickname":"人文薯"}' contenteditable="false">@人文薯</a>` —— 三个真锚点
# 全因上面的属性名单一个都对不上而被判 mention_not_anchored(假阴性;平台侧 atUserList
# 三个 userId 与锚点逐字一致,实证 @ 端到端是通的)。留证机制(anchor_html 带回执)正是
# 为这一刻设计的:按取证补一路 JSON 解析,不另猜结构。
MENTION_JSON_ATTRS = ("data-user", "data-mention-user")
_MENTION_JSON_ID_KEYS = ("userId", "user_id", "userid")
# 从链接里兜 id 的最后一路:小红书主页链接形如 /user/profile/<24位id>?xsec_token=…
MENTION_HREF_ATTRS = ("href", "data-href", "xlink:href")
_PROFILE_HREF_RE = re.compile(r"/user/profile/([0-9a-zA-Z_-]{6,})")

# 回执里带多长的当场 outerHTML(足够看清标签名与属性,又不至于把整段正文塞进 result_json)
MAX_ANCHOR_HTML = 400

# 正文回读 JS:**只枚举,不判断**。锚在正文框元素上(而不是 document)——右侧手机预览
# 面板会镜像正文,它那份里的 @ 是另一套渲染,拿它当地面真值就等于回读了个影子。
#
# 枚举的是"文本贴着这个 @ 的元素"及其**祖先链**(到正文框为止):id 可能挂在文字所在的
# 元素上,也可能挂在外面那层 mention node 上,哪一层没有取证,所以两种都交给 Python 判。
COLLECT_MENTION_ANCHORS_JS = r"""
(el, name) => {
    if (!el.isConnected) throw new Error('正文编辑器已脱离页面');
    // 归一**两边都做**:目标昵称也过同一个 norm。只归一 DOM 那侧、拿未归一的目标去比,
    // 两边就不在同一尺度上 —— 本仓 2026-08-17 刚因此让带多话题的正文回写全部报假失败
    // (归一了回读值、拿原始请求值比前缀)。这里的对称性由 Python 侧再做一遍兜底。
    const norm = (s) => (s || '')
        .replace(/[\u200B-\u200D\u2060\uFEFF]/g, '')  // 零宽字符:编辑器爱插,肉眼看不见
        .replace(/\s+/g, ' ')                         // 含 &nbsp; / 全角空格,JS \s 都吃
        .trim();
    const attrsOf = (n) => {
        const o = {};
        // JSON 属性(与 Python 侧 MENTION_JSON_ATTRS 同步)给大上限:平台控制的 JSON,
        // 键序与字段集都不是契约,往里加个带签名的 avatar URL 就能超线;截半截 JSON 会让
        // Python 侧 json.loads 失败 → 真锚点又被判回 not_anchored(job 349 同型假阴性)。
        // 其余属性 400 足够看清结构。
        for (const a of (n.attributes || [])) {
            const cap = (a.name === 'data-user' || a.name === 'data-mention-user') ? 2000 : 400;
            o[a.name] = String(a.value).slice(0, cap);
        }
        return o;
    };
    const want = norm(name);
    const WINDOW = want.length + 1 + SLACK;   // '@' + 昵称 + 余量
    const nodes = [];
    // 新增的 @ 位于末尾，不能让前面同名的旧锚点挤占全部名额。
    const prefix = document.createRange();
    prefix.selectNodeContents(el);
    for (const n of Array.from(el.querySelectorAll('*')).reverse()) {
        const t = norm(n.textContent);
        if (!t || t.indexOf(want) < 0 || t.length > WINDOW) continue;
        const chain = [];
        let p = n;
        while (p && p !== el && chain.length < 4) {
            prefix.setEndBefore(p);
            chain.push({
                tag: p.tagName,
                start: prefix.toString().length,
                text: norm(p.textContent).slice(0, 80),
                attrs: attrsOf(p),
                html: (p.outerHTML || '').slice(0, HTML_CAP),
            });
            p = p.parentElement;
        }
        nodes.unshift({text: t, chain: chain});
        if (nodes.length >= 12) break;
    }
    return {nodes, text: el.textContent};
}
""".replace("SLACK", str(ANCHOR_TEXT_SLACK)).replace("HTML_CAP", str(MAX_ANCHOR_HTML))


# 零宽字符:富文本编辑器插得最多的一类"看不见的字",与 JS 侧 norm 里那一条同一份名单
_ZERO_WIDTH_RE = re.compile("[\u200B-\u200D\u2060\uFEFF]")


def normalize_mention_text(text: str) -> str:
    """把一段文本归一到**可比对的尺度**:去零宽字符、各类空白折成一个半角空格、去首尾。

    ``str.split()`` 按 Unicode 空白切,``\\xa0``(&nbsp;)与 ``\\u3000``(全角空格)都在内,
    与 JS 侧 ``norm`` 逐条对应。

    **两边都要过它**——这才是这个函数存在的理由。归一了回读值、却拿未归一的请求值去比,
    两边就不在同一尺度上:2026-08-17 job af544c73 正是这么让带多话题的正文回写全部报了
    假失败(请求 932 / 实写 926,差值恰好等于话题数−1)。@ 这边同样的坑就在眼前:
    tiptap 完全可能把昵称里的空格渲染成 ``&nbsp;``、或在 mention 实体两侧插零宽字符,
    而"请求的昵称"是调用方原样传来的字符串,两者**天然不同源**。

    ## 敢把它加进已经跑通的选行判据,靠的是恒等性而不是"测了没坏"

    本变换**只减不增**,且对下面这一类字符串是**恒等变换**(输出逐字等于输入):

        不含零宽字符,且空白只以**单个半角空格**出现在词与词之间(无首尾空白、
        无连续空白、无 ``&nbsp;`` / 全角空格 / 制表换行)

    证明:``_ZERO_WIDTH_RE.sub`` 在无零宽字符时是恒等;``" ".join(s.split())`` 对该类
    字符串按定义原样重建。**生产在用的三个昵称「人文薯」「心理薯」「薯队长」不含任何空白,
    平凡地落在这一类里** —— 所以它们走的选行路径逐字不变,这是可证明的,不是测出来的
    (测试只是把这条证明钉住:见 tests/test_mention_dropdown_realdom.py 里拿实物夹具
    对比新旧两把尺子输出严格相等的那条)。
    """
    return " ".join(_ZERO_WIDTH_RE.sub("", text or "").split())


def _identity_of(attrs: Dict[str, Any], target: str) -> Optional[tuple]:
    """从一个元素的属性表里取 ``(user_id, 取自哪个属性)``;取不到返回 None。"""
    # JSON 属性路排最前:它是唯一有编辑态生产取证的形态(job 349),MENTION_ID_ATTRS
    # 则全是无取证的猜测名 —— 若真锚点元素同时挂着 tiptap 内部 data-id 与 data-user,
    # 让猜测遮蔽取证会把 ProseMirror 的 node id 记成 user_id(applied=true 但身份是错的,
    # window 闸拦不住:它就是那个真锚点元素)。
    for key in MENTION_JSON_ATTRS:
        raw = str(attrs.get(key) or "").strip()
        if not raw.startswith("{"):
            continue
        try:
            data = json.loads(raw)
        except ValueError:
            continue  # 截断/损坏的 JSON:取不出就走下一路,宁可漏报也不谎报
        if not isinstance(data, dict):
            continue
        # 可见文字与平台记录的昵称冲突时，同一元素上的其他属性也不能作证。
        if "nickname" in data and normalize_mention_text(str(data["nickname"])) != target:
            return None
        for id_key in _MENTION_JSON_ID_KEYS:
            value = data.get(id_key)
            if type(value) is int:
                value = str(value)
            # 只认字符串:嵌套 dict/list/bool 被 str() 强转成 repr 串照样落库,是
            # 「宁可漏报也不谎报」的反面,还会截断本可能救回正确 id 的 href 兜底路
            if isinstance(value, str) and value.strip():
                return value.strip(), f"{key}.{id_key}"
    for key in MENTION_ID_ATTRS:
        # 普通富文本节点的 data-id 常常只是编辑器内部编号。
        if (key == "data-id" and "mention" not in str(attrs.get("class", "")).split()
                and attrs.get("data-type") != "mention"):
            continue
        value = str(attrs.get(key) or "").strip()
        if value:
            return value, key
    for key in MENTION_HREF_ATTRS:
        hit = _PROFILE_HREF_RE.search(str(attrs.get(key) or ""))
        if hit:
            return hit.group(1), key
    return None


def select_mention_anchor(payload: Optional[Dict[str, Any]], name: str) -> Dict[str, Any]:
    """判"正文里这个 @ 成锚点了没有":成了就把 ``user_id`` 交出来,没成就留证。

    成功 ``{"success": True, "user_id", "via", "tag", "anchor_html"}``;
    失败 ``{"success": False, "reason": "mention_not_anchored", "anchor_html",
    "anchor_nodes"}`` —— ``anchor_nodes`` 区分两种失败:0 = 正文里连这段文字都没有
    (@ 整个没落进去),≥1 = 文字在、但一层都没有 id(那就是 job348 里的死 @)。
    """
    # **两边同一把尺子**:请求来的昵称与 DOM 回读的文本都过 ``normalize_mention_text``。
    # 只归一一边是本仓当天刚咬过人的形状(正文回写按未归一的请求值比归一后的回读值,
    # 带多话题的笔记全部报假失败),而 tiptap 把昵称里的空格渲染成 ``&nbsp;`` 或在
    # mention 两侧插零宽字符都是现实可能 —— 那时"@ 明明挂上了却报 not_anchored"。
    target = normalize_mention_text(name)
    nodes = list((payload or {}).get("nodes") or [])
    window = len(target) + 1 + ANCHOR_TEXT_SLACK
    # JS 那侧已按同一条窗口筛过一遍;这里再筛一次是因为**判据归 Python**:
    # 采集脚本换个写法也不能改变"什么算数",测试钉的是这一份。
    scanned = [(n, normalize_mention_text(str(n.get("text") or ""))) for n in nodes]
    hits = [
        n for n, text in scanned
        if target and target in text and len(text) <= window
    ]
    # **有逐字相等的就只看它**:同一篇正文里可能同时 @ 了「人文薯」和「人文薯官方」,
    # 后者的文案也含前者、也在窗口内 —— 撞上它就会把**另一个号**的 userid 记成本次 @ 的
    # 身份,回执从"记错名字"退化成"记错人",比不记还糟。放宽到"含"只是为了容忍 chip 可能
    # 自带的装饰字符(话题 chip 实测是 ``#心理科普[话题]#``),那是**没有精确候选时**的
    # 退路,不是与精确候选并列的选项。
    # 逐字相等蕴含"含"且长度必在窗口内,所以直接从 scanned 取,不必再过 hits 一遍
    exact = [n for n, text in scanned if target and text in (target, f"@{target}")]
    hits = exact or hits

    # 一个候选都没入选、但确实枚举到了节点:证据取第一个枚举到的,别让回执显得"什么都没看见"
    outermost_html = ""
    if not hits and nodes:
        outermost_html = str(((nodes[0].get("chain") or [{}])[0]).get("html") or "")
    for node in hits:
        for level in node.get("chain") or []:
            # 这一层的文本同样过归一 —— 防假阳性那道闸比的是"它是不是只装着这个 @",
            # 尺度不对等会让带 &nbsp; 的层被误判成"装了别的东西"而跳过,反过来又
            # 可能让某个长文本层通过。两边同一把尺子,闸才是它自称的那道闸。
            text = normalize_mention_text(str(level.get("text") or ""))
            if not outermost_html:
                outermost_html = str(level.get("html") or "")
            # 防假阳性:id 只认来自"基本上只装着这个 @"的元素。段落/正文容器身上的
            # data-id 借来一用,死 @ 就会被判成 applied —— 那正是本次要修的病。
            if target not in text or len(text) > window:
                continue
            identity = _identity_of(level.get("attrs") or {}, target)
            if identity:
                user_id, via = identity
                return {
                    "success": True,
                    "user_id": user_id,
                    "via": via,
                    "tag": str(level.get("tag") or ""),
                    "anchor_html": str(level.get("html") or "")[:MAX_ANCHOR_HTML],
                }
            # 这一层没有 id 就换上一层继续找:mention node 常把 id 挂在外层容器上
            outermost_html = str(level.get("html") or "") or outermost_html

    return {
        "success": False,
        "reason": "mention_not_anchored",
        "anchor_nodes": len(hits),
        "anchor_html": outermost_html[:MAX_ANCHOR_HTML],
    }


# =============================================================================
# 联想面板还开着没有(连续 @ 之间的节拍,DEBT #28)
# =============================================================================

# 探测 JS:只枚举 tippy 弹层的**渲染状态**,开没开在 Python 里判。
# 为什么不复用上面那份浮层采集:那份的"有可点行"判据在页面上有其它常驻浮层时会一直为真
# (job348 就采到过图序号角标 ``img-idx``),拿它当"面板关掉了没有"会**恒等不到**。
# 这里认的是 tiptap 弹层本身(实物取证:``div#tippy-N``,见 mention_dropdown_tippy 夹具)。
MENTION_PANEL_PROBE_JS = r"""
() => {
    const clsOf = (n) => {
        const c = n && n.className;
        if (!c) return '';
        return typeof c === 'string' ? c : (c.baseVal || '');
    };
    // **只枚举弹层的根**(``div[data-tippy-root]#tippy-N``),不枚举里面的
    // ``.tippy-box`` / ``.tippy-content``:tippy 关闭时改的是根上的 visibility,而
    // **getComputedStyle 在这个 chromium 上不把祖先的 visibility:hidden 反映到后代**
    // (真 DOM 测试实测:根 hidden 时 .tippy-box 仍报 visible)。把内层也当候选,
    // 面板就永远"关不掉",每个 @ 白等一个超时——判"看得见"只能判**真正挂着那条属性的
    // 那个元素**。
    const panels = [];
    for (const el of document.querySelectorAll('[data-tippy-root], [id^="tippy-"]')) {
        const cs = window.getComputedStyle(el);
        const r = el.getBoundingClientRect();
        panels.push({
            id: String(el.id || '').slice(0, 40),
            cls: String(clsOf(el)).slice(0, 60),
            display: cs.display,
            visibility: cs.visibility,
            opacity: cs.opacity,
            w: r.width,
            h: r.height,
            text_len: (el.innerText || '').trim().length,
        });
        if (panels.length >= 20) break;
    }
    return {panels: panels};
}
"""


def mention_panel_open(payload: Optional[Dict[str, Any]]) -> bool:
    """联想面板还开着吗 —— 只要有**一个**看得见、还装着字的 tippy 层就算开着。

    判"看得见"取四条并列的关闭形态(display / visibility / 透明度 / 缩成 0),
    tippy 关闭走哪一条没取证,所以四条都认;内容清空(``text_len==0``)也算关掉了 ——
    面板留个空壳挡不住下一次联想,而空壳恒真会让调用方每次都白等一个超时。
    """
    for panel in (payload or {}).get("panels") or []:
        if panel.get("display") == "none" or panel.get("visibility") == "hidden":
            continue
        try:
            opacity = float(panel.get("opacity", 1) or 0)
        except (TypeError, ValueError):
            opacity = 1.0
        if opacity <= 0.01:
            continue
        if float(panel.get("w") or 0) < 10 or float(panel.get("h") or 0) < 10:
            continue
        if int(panel.get("text_len") or 0) <= 0:
            continue
        return True
    return False
