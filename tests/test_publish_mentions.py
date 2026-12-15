"""发布笔记 @ 账号(mentions):判据 / 编排 / REST 落库 三层测试。

分层与话题(#tag)一一对应,因为机制同构:
- 判据层 ``app/browser/mention_dropdown.py``:JS 只枚举浮层,挑哪一项全在 Python 里判,
  所以手写 payload 就能测死"锚定编辑器""昵称逐字相等""官方标记只断平手"。
  (对照 tests/test_topic_dropdown.py 之于 topic_dropdown.py。)
- 编排层 ``step6b_add_mentions``:守接线 —— 采集 JS → 判据 → 取证 → 回删/清场,以及
  "单个 @ 失败不阻断其余、也不阻断发布"。替身沿用 tests/test_publish_logic.py 的
  ``_TopicPage`` / ``_TopicHuman`` 手法。
- 回读层 ``select_mention_anchor``:**点中了不等于 @ 上了** —— 正文里那个 @ 到底成没成
  锚点、userid 取到没有。判据同样是纯 Python(JS 只枚举元素与祖先链),手写 payload 就能
  测死;真 DOM 那一层归 ``tests/test_mention_dropdown_realdom.py``,那里灌的是真号采回来的
  正文实物(同一篇里一个 @ 是锚点、一个是纯文本,正是本判据的地面真值)。
- 契约层:manifest 必须把 mentions_failed 的**全部** reason 说清楚(漏一个码 = 调用方
  漏一种处置),回执结构变更同样是契约变更。
- REST 层:默认三薯注入 / 显式覆盖 / 显式空关闭 三种入参各自落库成什么。

**手写 payload 测不到采集 JS 本身**(它对 DOM 结构没有牙),那一层归
``tests/test_mention_dropdown_realdom.py`` —— 真 chromium 灌真 DOM,守的是"候选必须
收口成行":山寨行内的查询词高亮片段逐字等于目标昵称,按后代逐个成候选就会点中假号。

为什么"官方标记优先"只是**平手裁决**而不是准入门槛:@ 错山寨号既白蹭又丢人,但"哪个
class 表示红V"在真号 DOM 上**尚未取证**(本功能不做真号验证,上线后由运营首发验证)。
所以决定性判据是**昵称逐字相等**,官方标记只在"两条候选昵称一模一样"时才拿来断平手 ——
猜错了也退化回"按出现顺序取第一条",不会比没有它更糟。反过来说,**平手裁决绝不能发生在
名字不同的候选之间**:山寨企业号往往真的带认证标记,那样排序会主动把假号排到第一。
"""

import json
from unittest.mock import Mock

import app.core.db as db_module
from app.browser.atomic_tasks import (
    XHS_ABS_BODY_LIMIT,
    mention_text,
    plan_mentions,
)
from app.browser.mention_dropdown import select_mention_option
from app.core.config import Settings
from app.models import PublishJob
from app.services import operator_service
from tests.rest_helpers import bearer, make_operator, rest_client, seed_account

_COOKIES = [{"name": "a1", "value": "x", "domain": ".xiaohongshu.com"}]


# =============================================================================
# 一、判据层:select_mention_option
# =============================================================================

# 替身正文框 bounding_box 是 x=100 w=600(与 test_publish_logic 的 _TopicEl 一致),
# 下拉夹具就摆在这一列里;预览面板夹具摆在 x=1200 那一列(与正文栏零相交)。
def _mention_layer(items, x=300.0, y=920.0, cls="mention-container"):
    """造一层 @ 下拉浮层;items 每项 ``(文案, 是否带官方标记)``。"""
    return {
        "cls": cls,
        "rect": {"x": x, "y": y, "width": 320.0, "height": 200.0},
        "items": [
            {"text": t, "x": x + 100, "y": y + 20 + 40 * i, "official": bool(off)}
            for i, (t, off) in enumerate(items)
        ],
    }


_EDITOR_RECT = {"x": 100.0, "y": 700.0, "width": 600.0, "height": 200.0}


def test_mention_exact_name_wins_over_lookalike():
    """精确名匹配:「人文薯」绝不能被「人文薯官方」「人文薯er」这类山寨昵称截胡。"""
    layer = _mention_layer([("人文薯官方", False), ("人文薯er", False), ("人文薯", False)])

    out = select_mention_option({"layers": [layer]}, "人文薯", editor_rect=_EDITOR_RECT)

    assert out["success"] is True
    assert out["matched"] == "人文薯"


def test_mention_prefix_only_is_not_a_match():
    """没有精确同名项时**宁可不 @** —— 前缀/包含匹配一律不算命中(@ 错号比不 @ 更糟)。"""
    layer = _mention_layer([("人文薯官方", True), ("人文薯的小号", False)])

    out = select_mention_option({"layers": [layer]}, "人文薯", editor_rect=_EDITOR_RECT)

    assert out["success"] is False
    assert out["reason"] == "mention_no_exact_match"
    assert out["candidates"] == ["人文薯官方", "人文薯的小号"]


def test_mention_official_badge_breaks_the_tie():
    """同名两条(平台确有重名):带官方认证标记的那条胜出,坐标取它的。"""
    layer = _mention_layer([("心理薯", False), ("心理薯", True)])

    out = select_mention_option({"layers": [layer]}, "心理薯", editor_rect=_EDITOR_RECT)

    assert out["success"] is True
    assert out["official"] is True
    # 第二条(带标记)的 y = 920 + 20 + 40 = 980,证明选的不是先出现的那条
    assert out["y"] == 980.0


def test_mention_strips_xhs_id_suffix_before_comparing():
    """整行带「小红书号:…」尾段时,剥掉尾段后剩余整段精确相等才算命中。"""
    layer = _mention_layer([("薯队长 小红书号:12345", True), ("薯队长助手 小红书号:9", False)])

    out = select_mention_option({"layers": [layer]}, "薯队长", editor_rect=_EDITOR_RECT)

    assert out["success"] is True
    assert out["matched"] == "薯队长 小红书号:12345"


def test_mention_multiword_nickname_is_not_truncated_to_first_segment():
    """反向:昵称**本身带空格**时必须能匹配上。

    取首段那套判据在这里恒空 —— 「A B」的首段只有「A」,两轮全落空,回执报
    ``mention_no_exact_match``,反过来误导调用方"平台没这个号",而号明明就在下拉里。
    """
    layer = _mention_layer([("人文薯 の日常 小红书号:7", False), ("别的号", False)])

    out = select_mention_option(
        {"layers": [layer]}, "人文薯 の日常", editor_rect=_EDITOR_RECT
    )

    assert out["success"] is True
    assert out["matched"] == "人文薯 の日常 小红书号:7"


def test_mention_multiword_lookalike_does_not_capture_short_target():
    """正向:目标「人文薯」绝不能命中「人文薯 の日常」——取首段那套判据恰好会中招。"""
    layer = _mention_layer([("人文薯 の日常 小红书号:7", True)])

    out = select_mention_option({"layers": [layer]}, "人文薯", editor_rect=_EDITOR_RECT)

    assert out["success"] is False
    assert out["reason"] == "mention_no_exact_match"


def test_mention_official_badge_never_promotes_a_lookalike_across_rows():
    """官方标记只在**逐字同名**的候选之间断平手,绝不把带标记的山寨号抬到真号前面。

    山寨企业号往往**真的**带认证标记(企业号也是认证号),若排序发生在"名字不同"的
    候选之间,这条裁决就比没有它更糟 —— 它会主动把假号排到第一。
    """
    layer = _mention_layer([("人文薯官方旗舰 小红书号:1", True), ("人文薯", False)])

    out = select_mention_option({"layers": [layer]}, "人文薯", editor_rect=_EDITOR_RECT)

    assert out["success"] is True
    assert out["matched"] == "人文薯"      # 带认证标记的山寨号根本不该进候选
    assert out["official"] is False


def test_mention_dropdown_anchored_to_editor_rejects_preview_panel():
    """右侧手机预览面板会镜像正文(含刚打进去的 @名字),与正文栏水平零相交 → 必须拒。

    这正是话题判据 2026-08-07 栽过的坑,@ 走同一条采集链路,同一个坑照样在。
    """
    preview = _mention_layer([("人文薯", True)], x=1200.0, cls="base-info")

    out = select_mention_option({"layers": [preview]}, "人文薯", editor_rect=_EDITOR_RECT)

    assert out["success"] is False
    assert out["reason"] == "mention_dropdown_not_found"
    assert "base-info" in out["rejected_classes"]


def test_mention_dropdown_not_shown_when_no_layer_or_empty_shell():
    """浮层没弹 / 弹了个 0 选项的空壳,都是**时序问题**,与"平台没这个号"必须分开记。"""
    assert select_mention_option({"layers": []}, "人文薯",
                                 editor_rect=_EDITOR_RECT)["reason"] == \
        "mention_dropdown_not_shown"

    shell = _mention_layer([])
    out = select_mention_option({"layers": [shell]}, "人文薯", editor_rect=_EDITOR_RECT)
    assert out["reason"] == "mention_dropdown_not_shown"
    assert out["item_count"] == 0


# =============================================================================
# 一之二、判据层:select_mention_anchor(正文回读——「@ 到底成没成锚点」)
# =============================================================================
#
# 为什么这一层必须存在:点中了下拉项**不等于**正文里长出了一个锚点。2026-08-17 job348
# 真号实证,同一篇笔记里 `@人文薯` 是 `<a data-user-id>`、`@心理薯` 只是 `<span>  @心理薯
# </span>` 纯文本 —— 回执、正文文字、肉眼三处全显示成功,只有 DOM 知道后者是死的。
#
# 而**编辑态**的 DOM 结构没有取证(详情页那份不能照搬:tiptap 里多半是 mention node,
# 不一定是 a 标签)。所以判据写成「多形态兼容 + 取不到就留证」:候选属性任一命中即算锚点
# 并取出 id,一个都取不到就判 failed 并把当场 outerHTML 带进回执 —— 下次一看就知道真实
# 结构长什么样,不必再开真号。


def _anchor_node(text, chain):
    """造一条正文回读候选:``chain`` 是「自己 → 祖先」的属性链,每项 ``(tag, text, attrs)``。"""
    return {
        "text": text,
        "chain": [
            {"tag": tag, "text": t, "attrs": dict(attrs),
             "html": f"<{tag.lower()} …>{t}</{tag.lower()}>"}
            for tag, t, attrs in chain
        ],
    }


def test_anchor_detail_page_form_is_recognized():
    """详情页那种形态:``<a data-user-id=…>`` —— 是锚点,且 id 落库。"""
    from app.browser.mention_dropdown import select_mention_anchor

    payload = {"nodes": [_anchor_node("@人文薯", [
        ("A", "@人文薯", {"class": "note-content-user",
                          "href": "/user/profile/000000000000000000000002?xsec_token=x",
                          "data-user-id": "000000000000000000000002"}),
    ])]}

    out = select_mention_anchor(payload, "人文薯")

    assert out["success"] is True
    assert out["user_id"] == "000000000000000000000002"
    assert out["via"] == "data-user-id"


def test_anchor_tiptap_node_id_may_sit_on_an_ancestor():
    """编辑态**没有取证**:id 可能挂在外层 mention node 上,内层只是个裸文本 span。

    所以判据要从"文字所在的那个元素"一路往上认,任一层命中即算 —— 只认自己那一层
    等于赌一种没见过的结构。
    """
    from app.browser.mention_dropdown import select_mention_anchor

    payload = {"nodes": [_anchor_node("@人文薯", [
        ("SPAN", "@人文薯", {}),
        ("SPAN", "@人文薯", {"class": "mention", "data-id": "5f859da0000000000100"}),
    ])]}

    out = select_mention_anchor(payload, "人文薯")

    assert out["success"] is True
    assert out["user_id"] == "5f859da0000000000100"
    assert out["via"] == "data-id"


def test_anchor_href_only_form_yields_the_user_id():
    """只有 href 没有 data 属性时,从 ``/user/profile/<id>`` 里取 id —— 仍是可核对的事实。"""
    from app.browser.mention_dropdown import select_mention_anchor

    payload = {"nodes": [_anchor_node("@心理薯", [
        ("A", "@心理薯", {"href": "/user/profile/000000000000000000000003?xsec_source=pc"}),
    ])]}

    out = select_mention_anchor(payload, "心理薯")

    assert out["success"] is True
    assert out["user_id"] == "000000000000000000000003"
    assert out["via"] == "href"


def test_anchor_tiptap_data_user_json_form_is_recognized():
    """编辑态**实锚点**形态(job 349,2026-08-19 咪问首发,回执 anchor_html 逐字取证):

    ``<a class="tiptap-at" data-user='{"userId":"5f859da0…","nickname":"人文薯"}'
    contenteditable="false">@人文薯</a>`` —— id 装在 data-user 的 **JSON 串**里,
    旧属性名单一个都对不上,三个真锚点全被判 mention_not_anchored(假阴性),而平台侧
    atUserList 三个 userId 与锚点逐字一致。假阴性与假阳性一样贵:运营看到"失败"就会去
    重编辑补 @,那是拿一次真号会话去改一篇本来好的笔记。
    """
    from app.browser.mention_dropdown import select_mention_anchor

    payload = {"nodes": [_anchor_node("@人文薯", [
        ("A", "@人文薯", {"class": "tiptap-at", "contenteditable": "false",
                          "data-user": '{"userId":"000000000000000000000002",'
                                       '"nickname":"人文薯"}'}),
        ("P", "…正文段落 @人文薯 @心理薯 @薯队长", {"data-id": "paragraph-77"}),
    ])]}

    out = select_mention_anchor(payload, "人文薯")

    assert out["success"] is True
    assert out["user_id"] == "000000000000000000000002"
    assert out["via"] == "data-user.userId", "id 必须来自 JSON 属性,不是段落的 data-id"


def test_anchor_json_non_string_id_is_not_borrowed():
    """data-user 的 JSON 合法但 userId 不是字符串(嵌套 dict/list/bool)→ 不借用。

    str() 强转会把 repr 垃圾串当 user_id 落库标 applied —— 「宁可漏报也不谎报」的反面,
    且回执与平台 atUserList 永不相等,「记录」降级成「记错人」。
    """
    from app.browser.mention_dropdown import select_mention_anchor

    payload = {"nodes": [_anchor_node("@人文薯", [
        ("A", "@人文薯", {"class": "tiptap-at",
                          "data-user": '{"userId": {"id": "000000000000000000000002"}}'}),
    ])]}

    out = select_mention_anchor(payload, "人文薯")

    assert out["success"] is False
    assert out["reason"] == "mention_not_anchored"


def test_anchor_evidenced_json_route_beats_guessed_data_id():
    """同一锚点元素上 data-user(有 job 349 取证)与 data-id(无取证的猜测名,tiptap 常挂
    内部 node id)并存 → id 取自 JSON 路。

    让猜测遮蔽取证,user_id 会被记成 ProseMirror 的内部 node id:applied=true 但身份是
    错的,window 闸拦不住(它就是那个真锚点元素)。
    """
    from app.browser.mention_dropdown import select_mention_anchor

    payload = {"nodes": [_anchor_node("@人文薯", [
        ("A", "@人文薯", {"class": "tiptap-at", "data-id": "node-77",
                          "data-user": '{"userId":"000000000000000000000002"}'}),
    ])]}

    out = select_mention_anchor(payload, "人文薯")

    assert out["success"] is True
    assert out["user_id"] == "000000000000000000000002"
    assert out["via"] == "data-user.userId"


def test_anchor_truncated_data_user_json_stays_not_anchored():
    """data-user 的 JSON 被截断/损坏 → 解析失败就**走下一路**,取不出仍判 not_anchored。

    宁可漏报也不谎报:半截 JSON 里抠子串出来当 userid,就是把"记录"降级回"猜测"。
    """
    from app.browser.mention_dropdown import select_mention_anchor

    payload = {"nodes": [_anchor_node("@人文薯", [
        ("A", "@人文薯", {"class": "tiptap-at",
                          "data-user": '{"userId":"5f859da000000'}),
    ])]}

    out = select_mention_anchor(payload, "人文薯")

    assert out["success"] is False
    assert out["reason"] == "mention_not_anchored"
    assert out["anchor_nodes"] == 1


def test_plain_text_mention_is_not_anchored_and_leaves_evidence():
    """job348 的那半篇:打了字、也点了下拉,正文里却只是一个 ``<span>``。

    判 failed,并把当场 outerHTML 交出去 —— 这既是"死 @"的证据,也是下次认结构的样本。
    """
    from app.browser.mention_dropdown import select_mention_anchor

    payload = {"nodes": [_anchor_node("@心理薯", [
        ("SPAN", "@心理薯", {"data-v-6726628e": ""}),
    ])]}

    out = select_mention_anchor(payload, "心理薯")

    assert out["success"] is False
    assert out["reason"] == "mention_not_anchored"
    assert "@心理薯" in out["anchor_html"]
    assert out["anchor_nodes"] == 1


def test_anchor_absent_entirely_is_reported_with_zero_nodes():
    """正文里连这段文字都找不到(被吃了/根本没落进去):同样不算 applied,但取证要能区分。"""
    from app.browser.mention_dropdown import select_mention_anchor

    out = select_mention_anchor({"nodes": []}, "心理薯")

    assert out["success"] is False
    assert out["reason"] == "mention_not_anchored"
    assert out["anchor_nodes"] == 0
    assert out["anchor_html"] == ""


def test_anchor_prefers_the_exact_name_over_a_longer_lookalike_in_the_same_body():
    """同一篇正文里既 @ 了「人文薯」又 @ 了「人文薯官方」:两个 @ 的 userid 不能串。

    后者的文案也含「人文薯」、长度也在窗口内,按枚举顺序先撞上它就会把**另一个号**的
    userid 记成本次 @ 的身份 —— 回执从"记错名字"退化成"记错人",比不记还糟。
    """
    from app.browser.mention_dropdown import select_mention_anchor

    payload = {"nodes": [
        _anchor_node("@人文薯官方", [
            ("SPAN", "@人文薯官方", {"data-user-id": "fake-0001"})]),
        _anchor_node("@人文薯", [
            ("SPAN", "@人文薯", {"data-user-id": "000000000000000000000002"})]),
    ]}

    out = select_mention_anchor(payload, "人文薯")

    assert out["success"] is True
    assert out["user_id"] == "000000000000000000000002"


def test_anchor_compares_both_sides_on_the_same_scale():
    """**判据两边必须同一把尺子**:DOM 侧归一了、请求侧没归一,就会报一片假失败。

    2026-08-17 job af544c73 是同族的生产实证(正文回写按未归一的请求值比归一后的回读值,
    带多话题的笔记全部报假失败,差值恰好等于话题数−1)。@ 这边同样的坑现成摆着:
    tiptap 完全可能把昵称里的空格渲染成 ``&nbsp;``、在 mention 两侧插零宽字符,而
    "请求的昵称"是调用方原样传来的字符串 —— **两者天然不同源**。
    """
    from app.browser.mention_dropdown import select_mention_anchor

    # ① DOM 侧带 &nbsp;(\xa0)与零宽字符,请求侧是普通半角空格
    payload = {"nodes": [_anchor_node("@人文薯\u200B の日常", [
        ("SPAN", "@人文薯\u200B\xa0の日常", {"data-user-id": "5f85"})])]}
    out = select_mention_anchor(payload, "人文薯 の日常")
    assert out["success"] is True and out["user_id"] == "5f85"

    # ② 反向:请求侧带全角空格/零宽(调用方从别处粘来的),DOM 侧干净
    payload = {"nodes": [_anchor_node("@人文薯 の日常", [
        ("SPAN", "@人文薯 の日常", {"data-user-id": "5f85"})])]}
    out = select_mention_anchor(payload, "人文薯\u3000の日常\u200B")
    assert out["success"] is True and out["user_id"] == "5f85"


def test_anchor_never_borrows_an_id_from_a_long_text_container():
    """**防假阳性的那道闸**:id 必须来自"只装着这个 @"的元素。

    正文段落本身可能带 ``data-id``(编辑器给每个 block 发 id 是常见做法)。若允许从它
    身上取 id,一个纯文本的死 @ 会被判成 applied —— 那正是本次要修的病换了个位置复发。
    """
    from app.browser.mention_dropdown import select_mention_anchor

    payload = {"nodes": [_anchor_node("@心理薯", [
        ("SPAN", "@心理薯", {}),
        ("P", "示例里的蓝色纸船。 @人文薯 @心理薯", {"data-id": "block-7"}),
    ])]}

    out = select_mention_anchor(payload, "心理薯")

    assert out["success"] is False
    assert out["reason"] == "mention_not_anchored"


# =============================================================================
# 一之三、判据层:mention_panel_open(连续 @ 之间等上一个联想面板真正关掉)
# =============================================================================
#
# DEBT #28:job348 里前两个 @ 成功、第三个报 ``mention_dropdown_not_shown``,采到的层
# class 是 ``img-idx``(图序号角标)—— 说明那一刻 tippy 面板真的不在。疑前一次面板关闭
# 未完就敲了下一个。修法是**回读性质本身**(面板还在不在),不是加一个更长的固定 sleep。


def _panel(**kw):
    base = {"id": "tippy-1", "cls": "", "display": "block", "visibility": "visible",
            "opacity": "1", "w": 350.0, "h": 226.0, "text_len": 18}
    base.update(kw)
    return base


def test_panel_open_when_a_visible_tippy_carries_candidates():
    from app.browser.mention_dropdown import mention_panel_open

    assert mention_panel_open({"panels": [_panel()]}) is True


def test_panel_closed_for_hidden_empty_or_absent_layers():
    """tippy 关闭有好几种形态(display:none / 透明 / 缩成 0 / 内容清空),都算关掉了。"""
    from app.browser.mention_dropdown import mention_panel_open

    assert mention_panel_open({"panels": []}) is False
    assert mention_panel_open({"panels": [_panel(display="none")]}) is False
    assert mention_panel_open({"panels": [_panel(visibility="hidden")]}) is False
    assert mention_panel_open({"panels": [_panel(opacity="0")]}) is False
    assert mention_panel_open({"panels": [_panel(w=0.0, h=0.0)]}) is False
    assert mention_panel_open({"panels": [_panel(text_len=0)]}) is False
    assert mention_panel_open(None) is False


# =============================================================================
# 二、纯函数:plan_mentions(长度闸)
# =============================================================================


def test_plan_mentions_keeps_all_three_shu_within_limit():
    """默认三薯约 15 字符,正文在安全线内时一个都不该被闸掉。"""
    accepted, skipped = plan_mentions(["人文薯", "心理薯", "薯队长"], body_len=900)

    assert accepted == ["人文薯", "心理薯", "薯队长"]
    assert skipped == []


def test_plan_mentions_skips_when_body_would_exceed_abs_limit():
    """正文+话题已顶到平台硬天花板附近:装不下的 @ 跳过并记原因,**发布成功优先于蹭流量**。"""
    # 每个 @ 花 len(" @名字") = 4;从 995 起只塞得下第一个(995+4=999 ≤ 1000)
    accepted, skipped = plan_mentions(["人文薯", "心理薯", "薯队长"], body_len=995)

    assert accepted == ["人文薯"]
    assert [s["mention"] for s in skipped] == ["心理薯", "薯队长"]
    assert all(s["reason"] == "mention_body_limit_exceeded" for s in skipped)
    assert skipped[0]["limit"] == XHS_ABS_BODY_LIMIT


def test_plan_mentions_normalizes_at_sign_and_dedupes():
    """调用方写 ``@人文薯`` 或重复给同一个号,都归一成一次干净的 @。"""
    accepted, skipped = plan_mentions(["@人文薯", "人文薯", "  ", None], body_len=0)

    assert accepted == ["人文薯"]
    assert skipped == []
    assert mention_text("人文薯") == " @人文薯"


# =============================================================================
# 三、编排层:step6b_add_mentions(接线 + 回删 + 单个失败不阻断其余)
# =============================================================================


def _anchored(name):
    """默认回读结果:这个 @ 真成了带 userid 的锚点(替身里的"一切正常")。"""
    return {"nodes": [_anchor_node(f"@{name}", [
        ("SPAN", f"@{name}", {"class": "mention", "data-user-id": f"uid-{name}"}),
    ])]}


def _plain_text(name):
    """job348 的死 @:正文里只是一个纯文本 span。"""
    return {"nodes": [_anchor_node(f"@{name}", [("SPAN", f"@{name}", {})])]}


class _MentionEl:
    """正文框替身:inner_text 回读当前内容,bounding_box 给个正常视口内的框。"""

    def __init__(self, page):
        self._page = page

    def inner_text(self):
        return self._page.body

    def bounding_box(self):
        return dict(_EDITOR_RECT)

    def evaluate_handle(self, js, arg):
        return Mock()

    def evaluate(self, js, arg=None):
        """正文回读只走元素级 evaluate(锚在编辑器上,右侧预览面板的镜像根本进不来)。"""
        from app.browser.editor_input import EDITOR_END_JS

        if js == EDITOR_END_JS:
            return {"text": self._page.body, "plain": self._page.body}
        assert "chain" in js, f"意料外的正文框 evaluate: {js[:60]}"
        self._page.calls.append(("anchor", arg))
        result = self._page.anchors(arg)
        result["text"] = self._page.body
        prefix = self._page.body.removesuffix("@" + arg)
        for node in result["nodes"]:
            for level in node["chain"]:
                level.setdefault("start", len(prefix.encode("utf-16-le")) // 2)
        return result


class _MentionPage:
    def __init__(self, collect, anchors=None, panels=None):
        self._collect = collect
        self.anchors = anchors or _anchored
        # 面板探测的应答序列:每次探测弹一个,**最后一个粘住**(默认恒「已关闭」)
        self._panels = list(panels or [])
        self.body = "正文内容"
        self.keys = []
        self.calls = []          # 按序记录 (类型, 参数),用来钉住时序
        self.content_el = _MentionEl(self)
        self.keyboard = self

    def query_selector(self, sel, *, strict=False):
        return self.content_el if "contenteditable" in sel or "正文" in sel else None

    def evaluate(self, js, arg=None):
        if "activeElement" in js:
            return True          # 焦点验证:替身里一律认为聚焦成功
        # 采集 JS 的注释里也写着 tippy,故按返回结构的键名分派(它只在探测 JS 里出现)
        if "panels" in js:
            open_now = (self._panels.pop(0) if len(self._panels) > 1
                        else (self._panels[0] if self._panels else False))
            self.calls.append(("panel", open_now))
            return {"panels": [_panel()] if open_now else []}
        raise AssertionError(f"意料外的页面 evaluate: {js[:50]}")

    def evaluate_handle(self, js, arg):
        self.calls.append(("collect", arg))
        result = self._collect(arg)
        for layer in result["layers"]:
            for i, item in enumerate(layer["items"]):
                item["row_index"] = i
        handle = Mock()
        handle.evaluate.return_value = result
        return handle

    def press(self, key):
        self.keys.append(key)
        if key == "Backspace":
            self.body = self.body[:-1]


class _MentionHuman:
    def __init__(self, page):
        self.page = page
        self.clicks = []
        self.typed = []

    def scroll_to_element(self, _el):
        return None

    def click(self, target, reason="", **_k):
        self.clicks.append((target, reason))
        return None

    def press_key(self, _key, **_k):
        return None

    def type_text(self, _el, text, **_k):
        self.typed.append(text)
        self.page.calls.append(("type", text))
        self.page.body += text   # 打进去的字要能被正文框回读看到

    def wait(self, *_a, **_k):
        return None


def _run_step6b(collect, mentions, body="正文内容", anchors=None, panels=None):
    from app.browser.atomic_tasks import XHSPublishAtomicTasks

    page = _MentionPage(collect, anchors=anchors, panels=panels)
    page.body = body
    tasks = XHSPublishAtomicTasks.__new__(XHSPublishAtomicTasks)
    tasks.page = page
    tasks.human = _MentionHuman(page)
    tasks.current_step = 0
    tasks.enable_debug = False
    tasks.job_tag = ""
    tasks.screenshot_dir = "/tmp"
    return tasks.step6b_add_mentions(mentions), page, tasks.human


def test_step6b_applies_all_default_mentions():
    """三薯全命中:逐个拟人点击,全部进 mentions_applied,**每条带 userid**。

    只记昵称的回执答不了"@ 的到底是谁"(平台有逐字同名的山寨号),userid 落库后
    ``mentions_applied`` 才第一次是可核对的事实。
    """
    def _collect(name):
        return {"layers": [_mention_layer([(name, True), ("别的号", False)])]}

    out, _page, human = _run_step6b(_collect, ["人文薯", "心理薯", "薯队长"])

    assert out["success"] is True
    assert out["mentions_applied"] == [
        {"name": "人文薯", "user_id": "uid-人文薯", "official": True},
        {"name": "心理薯", "user_id": "uid-心理薯", "official": True},
        {"name": "薯队长", "user_id": "uid-薯队长", "official": True},
    ]
    assert out["mentions_failed"] == []
    assert len([c for c in human.clicks if "@ 选项" in c[1]]) == 3
    assert human.typed[-1] == " @薯队长"


def test_step6b_single_failure_blocks_neither_publish_nor_the_others():
    """单个 @ 失败只记账:其余照 @,整步照旧 success=True(绝不阻断发布)。"""
    def _collect(name):
        if name == "心理薯":
            return {"layers": [_mention_layer([("心理薯官方", False)])]}
        return {"layers": [_mention_layer([(name, True)])]}

    out, _page, _human = _run_step6b(_collect, ["人文薯", "心理薯", "薯队长"])

    assert out["success"] is True
    assert [m["name"] for m in out["mentions_applied"]] == ["人文薯", "薯队长"]
    assert [f["mention"] for f in out["mentions_failed"]] == ["心理薯"]
    assert out["mentions_failed"][0]["reason"] == "mention_no_exact_match"


def test_step6b_clicked_but_dead_mention_is_not_applied():
    """**本次 P0**:点中了下拉项,正文里却只长出纯文本 —— 不算 applied,报 not_anchored。

    job348 的实况:回执说 @ 上了「人文薯」「心理薯」,DOM 里只有前者是 ``<a data-user-id>``。
    死 @ 不通知任何人、零流量,当成成功会让 @ 的效果实验无论正负都是错的。
    """
    def _collect(name):
        return {"layers": [_mention_layer([(name, True)])]}

    out, _page, human = _run_step6b(
        _collect, ["人文薯", "心理薯", "薯队长"],
        anchors=lambda n: _plain_text(n) if n == "心理薯" else _anchored(n),
    )

    assert out["success"] is True
    assert [m["name"] for m in out["mentions_applied"]] == ["人文薯", "薯队长"]
    dead = [f for f in out["mentions_failed"] if f["mention"] == "心理薯"]
    assert dead and dead[0]["reason"] == "mention_not_anchored"
    # 取证:当场 outerHTML 进回执 —— 编辑态结构没取证过,下次一看就知道它长什么样
    assert "@心理薯" in dead[0]["anchor_html"]
    # 确认是本次粘贴的纯文本，可以逐键撤回，前后已生效的 @ 不受影响。
    assert _page.body == "正文内容 @人文薯 @薯队长"
    # 后面那个照常 @,整步照常 success
    assert len([c for c in human.clicks if "@ 选项" in c[1]]) == 3


def test_read_mention_anchor_requires_a_new_exact_entity_with_user_id():
    from app.browser.atomic_tasks import XHSPublishAtomicTasks

    tasks = XHSPublishAtomicTasks.__new__(XHSPublishAtomicTasks)
    before = "🙂正文 @演示"
    editor = Mock()
    old = _anchored("演示")["nodes"][0]
    old["chain"][0]["start"] = 5
    start = len((before + " ").encode("utf-16-le")) // 2

    def read(attrs, text="@演示", tag="A"):
        new = _anchor_node(text, [(tag, text, attrs)])
        new["chain"][0]["start"] = start
        editor.evaluate.return_value = {"nodes": [old, new], "text": before + " " + text}
        return tasks._read_mention_anchor(editor, "演示", timeout=0, before=before)

    assert not read({})["success"]
    assert not read({"data-user-id": ""})["success"]
    assert not read({"data-id": "unrelated"}, tag="SPAN")["success"]
    assert not read({"data-user": '{"nickname":"别的号","userId":"other"}'})["success"]
    assert not read({"data-user": '{"userId":true}'})["success"]
    assert not read({"data-user-id": "other"}, "@演示官方")["success"]
    assert read({"data-user-id": "new"})["user_id"] == "new"


def test_cleanup_stops_on_unverified_text_and_after_losing_focus():
    from app.browser.editor_input import cleanup_editor_suffix

    page = Mock()
    editor = Mock()
    added = {"text": "正文 @演示", "plain": " @演示"}
    for state in [None, {**added, "plain": ""}, {**added, "text": "正文已改 @演示"}]:
        editor.evaluate.return_value = state
        assert not cleanup_editor_suffix(page, editor, "正文", " @演示")
    page.keyboard.press.assert_not_called()
    # 第一键后同一编辑器已失焦，不能继续按剩余三键。
    editor.evaluate.side_effect = [added, added, None]
    assert not cleanup_editor_suffix(page, editor, "正文", " @演示")
    assert [c.args[0] for c in page.keyboard.press.call_args_list] == ["Escape", "Backspace"]


def test_step6b_waits_for_the_panel_to_close_before_typing_the_next_at():
    """DEBT #28:两次 @ 之间等上一个联想面板**真正消失**再敲,而不是固定 sleep。

    job348 第三个 @ 报 dropdown_not_shown、采到的层是图序号角标 —— 面板那一刻真不在,
    疑前一次关闭未完就敲了下一个。
    """
    def _collect(name):
        return {"layers": [_mention_layer([(name, True)])]}

    # 第一次探测:面板还开着;第二次:关掉了。第二个 @ 必须等到"关掉了"之后才开敲。
    out, page, _human = _run_step6b(
        _collect, ["人文薯", "心理薯"], panels=[True, False],
    )

    assert out["success"] is True
    kinds = [c for c in page.calls if c[0] in ("type", "panel")]
    assert kinds[0] == ("type", " @人文薯")
    assert kinds[1] == ("panel", True), "第一个 @ 处理完要先探面板"
    assert kinds[2] == ("panel", False), "面板还开着就得接着等,不能直接敲下一个"
    assert kinds[3] == ("type", " @心理薯")


def test_wait_mention_panel_closed_gives_up_after_timeout():
    """面板一直不消失(或探测判据失灵)也**只等到超时就放行** —— @ 绝不阻断发布。"""
    from app.browser.atomic_tasks import XHSPublishAtomicTasks

    page = _MentionPage(lambda _n: {"layers": []}, panels=[True])   # 面板永远开着
    tasks = XHSPublishAtomicTasks.__new__(XHSPublishAtomicTasks)
    tasks.page = page
    tasks.human = _MentionHuman(page)

    assert tasks._wait_mention_panel_closed(timeout=0.05) is False


def test_step6b_rolls_back_the_typed_text_and_takes_evidence_first():
    """选不中就回删整段 ``@名字``,绝不在正文里留一串裸文本;取证发生在回删**之前**。"""
    def _collect(_name):
        return {"layers": [_mention_layer([("查无此号", False)])]}

    out, page, _human = _run_step6b(_collect, ["人文薯"])

    detail = out["mentions_failed"][0]
    assert "@人文薯" in detail["editor_tail"], detail["editor_tail"]
    assert page.keys[0] == "Escape"
    # 回删按打进去的整段长度(" @人文薯" = 5 键)
    assert page.keys.count("Backspace") == len(" @人文薯")


def test_step6b_skips_mentions_when_body_near_abs_limit():
    """正文已逼近平台硬天花板:整步跳过 @ 并记 body_limit_exceeded,一次字都不打。"""
    out, _page, human = _run_step6b(
        lambda _n: {"layers": []}, ["人文薯", "心理薯"], body="正" * 1000
    )

    assert out["success"] is True
    assert out["mentions_applied"] == []
    assert [f["reason"] for f in out["mentions_failed"]] == \
        ["mention_body_limit_exceeded", "mention_body_limit_exceeded"]
    assert human.typed == [], "被闸掉就一个字都不该打进正文"


def test_residual_typed_len_measures_what_actually_landed():
    """回删长度按正文实际残留量算:全落算全长,落一半算一半,一个没落算 0。"""
    from app.browser.atomic_tasks import residual_typed_len

    assert residual_typed_len("正文内容 @人文薯", " @人文薯") == 5
    assert residual_typed_len("正文内容 @人文", " @人文薯") == 4   # 逐字敲到一半抛错
    assert residual_typed_len("正文内容", " @人文薯") == 0        # 一个字都没落
    assert residual_typed_len("", " @人文薯") == 0


def test_step6b_exception_midflight_cleans_up_the_bare_text():
    """**在飞时抛异常必须清场**:关浮层 + 回删已敲进去的裸文本,绝不让它随发布带出去。

    异常点选在"敲完字、还没选中/回删"之间(采集 evaluate 抛错就是真实形态:click 超时、
    bounding_box 打到 detached handle 同理)。只记账不清场的话,正文尾巴上挂着
    「 @人文薯」跟着 step7 发出去,正好违背本步自己声明的「绝不留裸文本」。
    """
    def _collect(_name):
        raise RuntimeError("evaluate 挂了")

    out, page, human = _run_step6b(_collect, ["人文薯", "心理薯"])

    # 不阻断发布,两个都如实记账
    assert out["success"] is True
    assert out["mentions_applied"] == []
    assert [f["mention"] for f in out["mentions_failed"]] == ["人文薯", "心理薯"]
    assert out["mentions_failed"][0]["reason"].startswith("exception:")
    # 清场:先 Escape 关浮层,再按实际残留长度回删(" @人文薯" = 5 键)
    assert human.typed == [" @人文薯"], "只敲了第一个就抛了"
    assert page.keys[0] == "Escape", "浮层没关,step7 点发布可能被它盖住"
    assert page.keys.count("Backspace") == len(" @人文薯")


def test_step6b_exception_before_typing_deletes_nothing():
    """异常发生在**敲字之前**(比如找框那一步炸了):一下 Backspace 都不许按。

    盲删会啃掉正文本身 —— 正文比一个 @ 值钱得多。
    """
    from app.browser.atomic_tasks import XHSPublishAtomicTasks

    page = _MentionPage(lambda _n: {"layers": []})
    tasks = XHSPublishAtomicTasks.__new__(XHSPublishAtomicTasks)
    tasks.page = page
    tasks.human = _MentionHuman(page)
    tasks.current_step = 0
    tasks.enable_debug = False
    tasks.job_tag = ""
    tasks.screenshot_dir = "/tmp"
    monkey = type(page).query_selector
    type(page).query_selector = lambda self, sel: (_ for _ in ()).throw(
        RuntimeError("页面没了")
    )
    try:
        out = tasks.step6b_add_mentions(["人文薯"])
    finally:
        type(page).query_selector = monkey

    assert out["success"] is True
    assert out["mentions_failed"][0]["reason"].startswith("exception:")
    assert page.keys == [], "没敲过字就不该按任何键"


def test_step6b_empty_mentions_is_a_clean_noop():
    """显式空:不找正文框、不打字、不点击,干干净净什么都不做。"""
    out, _page, human = _run_step6b(lambda _n: {"layers": []}, [])

    assert out == {"success": True, "mentions_applied": [], "mentions_failed": []}
    assert human.clicks == [] and human.typed == []


# =============================================================================
# 四、契约:manifest 必须把 mentions_failed 的**全部** reason 说清楚
# =============================================================================


def test_manifest_documents_every_mention_failure_reason():
    """manifest 是接口的一部分:调用方按它写分支,漏一个码就漏一种处置。

    上一版宣称"码一律 mention_ 前缀"却只列了 4 个 —— 复用话题族的
    ``content_box_not_found`` / ``content_box_focus_failed``(逐字同名、无前缀)和
    ``exception: …`` 兜底全没提,那句"一律带前缀"本身还是错的。
    """
    from app.browser.mention_dropdown import MENTION_FAILURE_REASONS
    from app.http.publish_rest import MANIFEST_ENTRIES

    status_entry = next(
        e for e in MANIFEST_ENTRIES
        if e["method"] == "GET" and e["path"] == "/api/publish-jobs/{job_id}"
    )
    doc = status_entry["returns"] + status_entry["notes"]

    missing = [r for r in MENTION_FAILURE_REASONS if r not in doc]
    assert not missing, f"manifest 漏了这些 reason: {missing}"
    assert "exception:" in doc, "自由文本兜底也要说"


def test_manifest_declares_the_structured_mentions_applied():
    """回执结构变更是**契约变更**:manifest 必须说清 applied 现在是带身份的对象数组。

    调用方按 manifest 写渲染,把 ``[{name,user_id}]`` 当字符串数组渲染只会显示 ``[object
    Object]``;更要紧的是**语义**变了 —— applied 从"我们相信它成功了"变成"正文里真有这个
    锚点、id 在此",不说清楚就没人知道可以拿它去核对。
    """
    from app.http.publish_rest import MANIFEST_ENTRIES

    status_entry = next(
        e for e in MANIFEST_ENTRIES
        if e["method"] == "GET" and e["path"] == "/api/publish-jobs/{job_id}"
    )
    doc = status_entry["returns"] + status_entry["notes"]

    assert "user_id" in doc, "applied 里的 userid 必须在 manifest 里声明"
    assert "mention_not_anchored" in doc


def test_manifest_declares_the_mentions_request_field():
    """建任务端点必须声明 mentions 及其三态语义(省略 / 显式列表 / 显式空)。"""
    from app.http.publish_rest import MANIFEST_ENTRIES

    create = next(
        e for e in MANIFEST_ENTRIES
        if e["method"] == "POST" and e["path"] == "/api/publish-jobs"
    )
    assert "mentions" in create["params"]
    for shu in ("人文薯", "心理薯", "薯队长"):
        assert shu in create["params"]["mentions"]


# =============================================================================
# 五、接线:publish_note 调 step6b、publish_once 把结果抬进 applied 回显
# =============================================================================


def test_publish_note_runs_step6b_right_after_topics(monkeypatch):
    """@ 必须紧跟话题跑(同一个正文框、光标接着走),且结果原样带回。

    顺序不是洁癖:三组件那几步会把焦点带去别处,@ 排到它们后面就打不进正文了。
    """
    from app.browser import sync_client as sc

    order: list[str] = []

    class _FakeAtomic:
        def __init__(self, page, job_tag=None):
            self.page = page

        def step1_open_publish_page(self):
            return {"success": True}

        def step2_upload_images(self, _paths):
            return {"success": True, "uploaded_count": 1}

        def step3_wait_for_upload_processing(self, max_wait=30):
            return {"success": True, "edit_page_loaded": True}

        def step5_fill_content(self, _t, _c):
            return {"success": True}

        def step6_set_publish_options(self, tags=None):
            order.append("topics")
            return {"success": True, "topics_applied": ["心理科普"], "topics_failed": []}

        def step6b_add_mentions(self, mentions=None):
            order.append("mentions")
            return {"success": True,
                    "mentions_applied": [{"name": m, "user_id": f"uid-{m}",
                                          "official": True} for m in mentions],
                    "mentions_failed": []}

        def step7_click_publish_and_wait(self, max_wait=30):
            order.append("publish")
            return {"success": True, "note_url": "u1", "note_id": "n1"}

    monkeypatch.setattr(sc, "XHSPublishAtomicTasks", _FakeAtomic)
    # 原创声明是 step6.7 无条件跑的辅助步,与本用例无关,打桩掉免得碰真页面
    monkeypatch.setattr(sc, "apply_original_declaration",
                        lambda *a, **k: {"status": "skipped"})

    client = sc.SyncClient(account_id=1, cookies=[])
    out = client.publish_note(
        "标题", "正文", ["/tmp/a.png"], ["心理科普"], mentions=["人文薯", "心理薯"]
    )

    assert out["success"] is True
    assert order == ["topics", "mentions", "publish"]
    assert [m["name"] for m in out["mentions_applied"]] == ["人文薯", "心理薯"]
    assert out["mentions_applied"][0]["user_id"] == "uid-人文薯"
    assert out["mentions_failed"] == []


def test_publish_once_echoes_mentions_requested_applied_failed(monkeypatch):
    """``applied`` 回显三件套:请求了谁 / 实际 @ 上了谁 / 谁没上为什么。

    与话题同一个理由(2026-08-03 运营白删一篇笔记):参数被静默丢弃时,没有回显就只能
    等笔记发出去人工读正文才发现。
    """
    from app.browser import sync_client as sc

    class _FakeClient:
        def __init__(self, *a, **k):
            pass

        def start(self):
            return {"success": True}

        def publish_note(self, *a, **k):
            return {
                "success": True, "note_id": "n1", "note_url": "u1",
                "topics_applied": [], "topics_failed": [],
                "mentions_applied": [{"name": "人文薯", "user_id": "5f85",
                                      "official": True}],
                "mentions_failed": [
                    {"mention": "心理薯", "reason": "mention_no_exact_match"}
                ],
            }

        def stop(self):
            pass

    monkeypatch.setattr(sc, "SyncClient", _FakeClient)

    r = sc.publish_once(1, [], "标题", "正文", [], [],
                        mentions=["人文薯", "心理薯", "薯队长"])

    assert r.applied["mentions_requested"] == ["人文薯", "心理薯", "薯队长"]
    assert r.applied["mentions_applied"] == [
        {"name": "人文薯", "user_id": "5f85", "official": True}
    ]
    assert r.applied["mentions_failed"][0]["mention"] == "心理薯"


# =============================================================================
# 六、config 默认值
# =============================================================================


def test_default_mentions_parses_to_three_shu():
    """``PUBLISH_DEFAULT_MENTIONS`` 出厂即三薯;逗号解析成列表,空段丢弃。"""
    assert Settings().default_mentions == ["人文薯", "心理薯", "薯队长"]
    assert Settings(PUBLISH_DEFAULT_MENTIONS="甲, 乙 ,,").default_mentions == ["甲", "乙"]
    assert Settings(PUBLISH_DEFAULT_MENTIONS="").default_mentions == []


def test_default_mentions_accepts_full_width_comma():
    """全角「,」照样分隔:这一行填的是中文昵称,运营在中文输入法下必然踩。

    不归一的话整串糊成一个假昵称,三个 @ 一个不落全失败,且回执只报
    mention_no_exact_match —— 看不出根因其实在配置里。
    """
    assert Settings(
        PUBLISH_DEFAULT_MENTIONS="人文薯，心理薯，薯队长"
    ).default_mentions == ["人文薯", "心理薯", "薯队长"]
    # 全半角混用也收
    assert Settings(
        PUBLISH_DEFAULT_MENTIONS="人文薯，心理薯,薯队长"
    ).default_mentions == ["人文薯", "心理薯", "薯队长"]


# =============================================================================
# 七、REST:mentions 三态(默认 / 覆盖 / 关闭)落库成什么
# =============================================================================


class _FakeScheduler:
    def __init__(self) -> None:
        self.submitted: list[int] = []

    def submit(self, job_id: int) -> None:
        self.submitted.append(job_id)


async def _seed_operator(account_id: int, key: str) -> int:
    op_id = await make_operator(key)
    async with db_module.async_session() as s:
        await operator_service.grant_access(s, op_id, account_id, op_id)
    return op_id


async def _create_job(c, acc, op_key, **extra) -> int:
    body = {
        "account_id": acc, "title": "T", "content": "C",
        "images": ["https://cdn/a.png"], "topics": [],
    }
    body.update(extra)
    r = await c.post("/api/publish-jobs", json=body, headers=bearer(op_key))
    assert r.status_code == 202, r.text
    return r.json()["job_id"]


async def _mentions_of(job_id: int) -> list:
    async with db_module.async_session() as s:
        job = await s.get(PublishJob, job_id)
        return json.loads(job.mentions_json or "[]")


async def test_rest_mentions_omitted_falls_back_to_default_three_shu(tmp_path, monkeypatch):
    """不传 mentions = 用默认三薯(老板直令:所有笔记默认蹭官方号流量)。

    默认在**建 job 这一刻**定死落库(与 quoted_note_id 同纪律):事后翻 job 行就知道
    当时 @ 了谁,不必去猜那一刻的配置长什么样。
    """
    from app.publish import runtime as runtime_mod

    async with rest_client(tmp_path, monkeypatch) as c:
        runtime_mod.set_active_scheduler(_FakeScheduler())
        acc = await seed_account("号A", "uA", _COOKIES)
        op_key = "op-mentions-default"
        await _seed_operator(acc, op_key)

        job_id = await _create_job(c, acc, op_key)

        assert await _mentions_of(job_id) == ["人文薯", "心理薯", "薯队长"]


async def test_rest_mentions_explicit_list_overrides_default(tmp_path, monkeypatch):
    """显式给了就以调用方为准,默认三薯一个都不掺。"""
    from app.publish import runtime as runtime_mod

    async with rest_client(tmp_path, monkeypatch) as c:
        runtime_mod.set_active_scheduler(_FakeScheduler())
        acc = await seed_account("号B", "uB", _COOKIES)
        op_key = "op-mentions-override"
        await _seed_operator(acc, op_key)

        job_id = await _create_job(c, acc, op_key, mentions=["情感薯"])

        assert await _mentions_of(job_id) == ["情感薯"]


async def test_rest_mentions_explicit_empty_disables_mentions(tmp_path, monkeypatch):
    """显式 ``[]`` = 这篇不 @ 任何人。与"省略"必须是两种语义,不能都当默认。"""
    from app.publish import runtime as runtime_mod

    async with rest_client(tmp_path, monkeypatch) as c:
        runtime_mod.set_active_scheduler(_FakeScheduler())
        acc = await seed_account("号C", "uC", _COOKIES)
        op_key = "op-mentions-off"
        await _seed_operator(acc, op_key)

        job_id = await _create_job(c, acc, op_key, mentions=[])

        assert await _mentions_of(job_id) == []
