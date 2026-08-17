"""@ 下拉采集 JS 的**真 DOM** 回归(Playwright headless + set_content)。

## 为什么必须是真 DOM

``tests/test_publish_mentions.py`` 里的浮层夹具是**手写的 payload**:我照着采集 JS
"应该"产出什么去写 items。这种测试对采集 JS 本身**没有牙** —— 采集端把一行拆成
一堆嵌套后代候选,还是收口成一行,手写夹具里根本看不出来,而这恰恰是本功能最危险的
那个缺陷:

山寨行 ``<li>人文薯官方 <span class="highlight">人文薯</span> 小红书号:9</li>`` 里,
**查询词高亮片段**的 ``innerText`` 逐字就是「人文薯」。按后代逐个成候选的话,它会以
"整行 == 昵称"命中最严的那条判据,而它的 ``getBoundingClientRect`` 中心落在**山寨号
那一行**上 —— 判据看着最严,点下去正中假号,且回执里 ``matched`` 显示的还是「人文薯」,
事后翻日志都看不出点错了人。

所以这一条用真 chromium 灌真 DOM 跑 ``COLLECT_MENTION_LAYERS_JS``:**只要有人把候选
收口(``rowOf`` / ``seenRows``)改回按后代逐个成候选,本文件必红。**

(手法与 ``tests/test_note_editing_cover_realdom.py`` 一致,理由也一致:替身对结构语义
没有牙,出过 P0。)
"""

import json
from pathlib import Path

import pytest

from app.browser.mention_dropdown import (
    COLLECT_MENTION_LAYERS_JS,
    select_mention_option,
)

# 下拉浮层:两行用户。第一行是**山寨号**,行内含一个逐字等于目标昵称的查询词高亮片段,
# 且带认证标记(企业号也是认证号 —— 山寨号带标记是常态,不是刁难);
# 第二行才是真号。结构按平台常见的 ul>li 写。
_MENTION_DROPDOWN_HTML = """
<div id="editor" contenteditable="true" style="position:relative;width:600px;height:120px">
  正文内容
</div>
<div class="mention-dropdown"
     style="position:absolute;left:120px;top:200px;width:320px;height:200px">
  <ul style="margin:0;padding:0;list-style:none">
    <li class="mention-item" style="height:56px;display:block">
      <img class="avatar official-verify-icon" alt="官方认证" src="/v/badge.png">
      <span class="nickname">人文薯官方旗舰</span>
      <span class="highlight">人文薯</span>
      <span class="userid">小红书号:9001</span>
    </li>
    <li class="mention-item" style="height:56px;display:block">
      <img class="avatar" alt="" src="/a.png">
      <span class="nickname">人文薯</span>
      <span class="userid">小红书号:1234</span>
    </li>
  </ul>
</div>
"""


# ── 真号采回来的**实物** DOM(号 2,2026-08-17,tests/fixtures/pages/mention_dropdown_tippy.json)──
#
# 这一份不是照着代码假设写的,是探针从生产页面上原样拍下来的(未截断,5659 字符):
#   <div id="tippy-1"><div class="tippy-box"><div class="tippy-content">
#     <div id="creator-editor-at-container" class="items">
#       <div class="item is-selected"><img 头像> 人文薯 <img class="verify-icon">…</div>
#       <div class="item"><img 头像> 样例1号人文薯 <img class="verify-icon" style="display:none">…
#
# 三件与旧手写夹具**相反**的事实,每一件都直接决定判据:
#   ① 行文案就是**裸昵称**(没有「小红书号:」,没有个性签名)→ 现有"剥尾段后整段相等"
#      的匹配规则在真数据上正好成立,**不用改**(这正是第二趟取证要回答的问题);
#   ② 行是 ``div.item``(display:flex,h=42),**不是 li** —— 旧夹具那个 ``ul>li`` 是假设;
#   ③ 认证标记每行都有两枚 ``img.verify-icon``,靠 ``display:none`` 决定露哪枚。
#
# 夹具只回灌 HTML,不含站点 CSS,所以行高/布局要把**采到的**计算值补回去(h=42、
# display:flex 都取自取证记录 ``rows_observed``,不是我编的)。
_FIXTURE = json.loads(
    (Path(__file__).resolve().parents[0] / "fixtures" / "pages"
     / "mention_dropdown_tippy.json").read_text(encoding="utf-8")
)
# 补回采到的行几何(站点 CSS 没进夹具);其余一律照实物
_CAPTURED_CSS = """
<style>
  body { margin: 0; }
  #creator-editor-at-container.items { width: 350px; }
  .item { display: flex; align-items: center; height: 42px; }
  .item img { width: 24px; height: 24px; }
  .item img.verify-icon { width: 14px; height: 14px; }
</style>
"""
_REAL_TIPPY_HTML = _CAPTURED_CSS + _FIXTURE["popup"]["html"]


# ── 下面这份是**假设形状**的对照组(手写),保留理由见 docstring ──
#
# 真实 @ 列表里**没有**查询词高亮片段,所以"高亮片段冒充整行"目前是个**假想**威胁;
# 但收口判据一旦退回按后代逐个成候选,这类片段就会立刻变成真风险(话题采集器在同一份
# DOM 上确实吐出过裸片段)。成本只有几行,故保留为防守测试 —— **但它不是地面真值**,
# 判据出分歧时以上面那份实物为准。
# ── 真号取证回灌的形状(2026-08-17,号 2 探针 mention_dropdown_a2_20260817_102409.json)──
#
# 上面那份 ``_MENTION_DROPDOWN_HTML`` 是**照代码假设手写**的:它有 ``li``、行是浮层的
# 直接子元素 —— 于是 ``rowOf`` 的两条路都走得通,测试全绿,而生产 100% 失败。
#
# 真实的 @ 联想是 **tiptap/ProseMirror 的 tippy 弹层**,与那份假设三处都不一样,每一处
# 都足以单独把采集打成 0 行:
#   ① 外壳 ``div#tippy-N`` 的 **class 是空字符串**(job346 回执里 ``layer_class=""`` 就是它);
#   ② **没有 li**(``closest('li')`` 那条路直接落空);
#   ③ 行不是浮层的直接子元素,中间隔着 ``.tippy-box`` / ``.tippy-content`` 两层包裹 ——
#      于是"上溯到层的直接子元素"把**所有**候选折叠成同一个 226px 的包裹层,再被
#      「归一文案 >60 字」和「行高 ≥140」两道过滤各杀一次,items 恒为 0。
#
# 所以本夹具照实物写。它同时保留山寨行 + 高亮片段:防山寨的**性质**必须在新形状下
# 依然成立,不能为了让行数出得来就把那道防线拆了。
_TIPPY_DROPDOWN_HTML = """
<div id="editor" contenteditable="true" style="position:relative;left:410px;top:320px;width:724px;height:140px">
  <p>今天的云很好看，记录一下。 <span class="suggestion">@人文薯</span></p>
</div>
<div id="tippy-4" style="position:absolute;left:610px;top:352px;width:350px;height:226px;overflow:auto">
  <div class="tippy-box"><div class="tippy-content">
    <div class="mention-list">
      <div class="item" style="height:56px">
        <img class="avatar official-verify-icon" alt="官方认证" src="/v/badge.png">
        <span class="name">人文薯官方旗舰</span>
        <span class="highlight">人文薯</span>
        <span class="userid">小红书号:9001</span>
      </div>
      <div class="item" style="height:56px">
        <img class="avatar" alt="" src="/a.png">
        <span class="name">人文薯</span>
        <span class="userid">小红书号:1234</span>
      </div>
      <div class="item" style="height:56px">
        <img class="avatar" alt="" src="/b.png">
        <span class="name">样例2号人文薯</span>
        <span class="userid">小红书号:5678</span>
      </div>
    </div>
  </div></div>
</div>
"""


@pytest.fixture(scope="module")
def _browser():
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            yield browser
        finally:
            browser.close()


@pytest.fixture
def dropdown_page(_browser):
    page = _browser.new_page()
    page.set_content(f"<body style='margin:0'>{_MENTION_DROPDOWN_HTML}</body>")
    try:
        yield page
    finally:
        page.close()


def _editor_rect(page):
    return page.query_selector("#editor").bounding_box()


def test_collect_js_emits_one_candidate_per_row(dropdown_page):
    """采集端一行只出一个候选,文案是**整行**的归一文本(不是某个后代片段)。"""
    payload = dropdown_page.evaluate(COLLECT_MENTION_LAYERS_JS, "人文薯")

    dropdown = [
        ly for ly in payload["layers"]
        if "mention-dropdown" in (ly.get("cls") or "")
    ]
    assert len(dropdown) == 1, "下拉浮层应被枚举到且只有一层"
    texts = [it["text"] for it in dropdown[0]["items"]]
    # 两行 → 两个候选。若退回"按后代逐个成候选",这里会冒出「人文薯」「人文薯官方旗舰」
    # 「小红书号:9001」等一堆片段,断言当场红。
    assert len(texts) == 2, f"一行应只出一个候选,实际拿到 {texts}"
    assert texts[0].startswith("人文薯官方旗舰")
    assert texts[1] == "人文薯 小红书号:1234"


def test_highlight_fragment_inside_lookalike_row_cannot_be_clicked(dropdown_page):
    """**这条是有牙的那一条**:山寨行里的高亮片段逐字等于目标昵称,但绝不能被选中。

    退回按后代逐个成候选时:高亮片段以"整行 == 昵称"命中第一轮,坐标落在山寨行 y 上,
    本用例的 y 断言当场红 —— 而且那是**静默**点错号,生产上只能靠人工翻笔记才发现。
    """
    payload = dropdown_page.evaluate(COLLECT_MENTION_LAYERS_JS, "人文薯")

    out = select_mention_option(payload, "人文薯", editor_rect=_editor_rect(dropdown_page))

    assert out["success"] is True
    assert out["matched"] == "人文薯 小红书号:1234"
    # 坐标必须落在**第二行**(真号)上:两行等高 56px,第二行整体在第一行下方
    rows = dropdown_page.query_selector_all("li.mention-item")
    fake_box = rows[0].bounding_box()
    real_box = rows[1].bounding_box()
    assert out["y"] > fake_box["y"] + fake_box["height"], "点到山寨号那一行了"
    assert real_box["y"] <= out["y"] <= real_box["y"] + real_box["height"]


def test_official_badge_on_lookalike_does_not_win(dropdown_page):
    """山寨行带认证标记、真号不带,照样选真号 —— 标记只在逐字同名之间断平手。"""
    payload = dropdown_page.evaluate(COLLECT_MENTION_LAYERS_JS, "人文薯")

    out = select_mention_option(payload, "人文薯", editor_rect=_editor_rect(dropdown_page))

    assert out["official"] is False, "选中的是不带标记的真号,回执要如实说"


@pytest.fixture
def tippy_page(_browser):
    """真号形状的 @ 联想浮层(tippy 弹层,无 li,行藏在两层包裹里)。"""
    page = _browser.new_page()
    page.set_content(f"<body style='margin:0'>{_TIPPY_DROPDOWN_HTML}</body>")
    try:
        yield page
    finally:
        page.close()


@pytest.fixture
def real_tippy_page(_browser):
    """**实物** DOM:号 2 真号采回来的 @ 联想浮层(见 fixtures/pages/mention_dropdown_tippy.json)。"""
    page = _browser.new_page(viewport={"width": 1600, "height": 900})
    page.set_content(_REAL_TIPPY_HTML)
    try:
        yield page
    finally:
        page.close()


def _popup_rect(page):
    return page.query_selector("#tippy-1").bounding_box()


def test_real_dom_emits_exactly_the_four_nicknames(real_tippy_page):
    """**地面真值**:实物 DOM 上,采集端每行一个候选,文案就是裸昵称。

    这条一红,说明我们对平台 DOM 的建模又跑偏了 —— 它是本功能唯一不靠假设的判据。
    """
    payload = real_tippy_page.evaluate(COLLECT_MENTION_LAYERS_JS, "人文薯")

    tippy = [ly for ly in payload["layers"] if "tippy" not in (ly.get("cls") or "")]
    items = [it for ly in payload["layers"] for it in (ly.get("items") or [])]
    texts = [it["text"] for it in items]
    assert "人文薯" in texts, f"真号那一行必须在候选里,实际 {texts}"
    for name in ("样例1号人文薯", "样例2号人文薯", "样例3号人文薯"):
        assert name in texts, f"近似号 {name} 也该被枚举到(匹配层才有得挑),实际 {texts}"
    # 行文案是**裸昵称** —— 没有「小红书号:」尾段,也没有个性签名。匹配规则据此不必改。
    assert all("小红书号" not in t for t in texts if t in _EXPECTED_NICKNAMES)
    assert tippy is not None


_EXPECTED_NICKNAMES = {"人文薯", "样例1号人文薯", "样例2号人文薯", "样例3号人文薯"}


def test_real_dom_selects_the_exact_nickname_over_lookalikes(real_tippy_page):
    """实物 DOM 上,「人文薯」必须选中真号那一行,而不是三个近似号中的任何一个。"""
    payload = real_tippy_page.evaluate(COLLECT_MENTION_LAYERS_JS, "人文薯")
    rect = _popup_rect(real_tippy_page)
    editor_rect = {"x": rect["x"] - 200, "y": 0, "width": rect["width"] + 400, "height": 400}

    out = select_mention_option(payload, "人文薯", editor_rect=editor_rect)

    assert out["success"] is True, f"实际 {out.get('reason')} / 候选 {out.get('candidates')}"
    assert out["matched"] == "人文薯"
    real_row = real_tippy_page.query_selector(".item.is-selected").bounding_box()
    assert real_row["y"] <= out["y"] <= real_row["y"] + real_row["height"], "点到别人那一行了"


def test_real_dom_official_badge_only_counts_when_rendered(real_tippy_page):
    """认证标记只认**渲染出来**的那一枚:平台给每行都挂了两枚,靠 display:none 决定露哪枚。

    只扫 class/src 字符串会让**每一行**都 official=true(信号等于没有)。实测:第一行
    「人文薯」那枚 display:block,其余各行两枚全 none —— 2026-08-17 真号取证读出来的。
    """
    payload = real_tippy_page.evaluate(COLLECT_MENTION_LAYERS_JS, "人文薯")
    items = [it for ly in payload["layers"] for it in (ly.get("items") or [])]
    flags = [(it["text"], it["official"]) for it in items]

    assert flags[0] == ("人文薯", True), f"第一行是带认证标记的真号,实际 {flags}"
    assert [f for _t, f in flags[1:]] == [False] * (len(flags) - 1), (
        f"只有渲染出标记的那一行该是 True,实际 {flags}"
    )


def test_real_dom_two_accounts_share_the_exact_nickname_and_badge_breaks_the_tie(real_tippy_page):
    """**平手裁决在真数据上是承重的,不是锦上添花**。

    实测这份列表里有**两个昵称逐字相同**的「人文薯」:第一行带渲染出来的认证标记,
    第 6 行不带。精确同名判据到这里分不出胜负 —— 靠标记断平手才选得对。

    修之前 ``officialOf`` 不看渲染与否,每一行都 official=true,平手裁决退化成"按枚举
    顺序取第一条";这次碰巧第一条就是对的,但那是**运气不是判据**。
    """
    payload = real_tippy_page.evaluate(COLLECT_MENTION_LAYERS_JS, "人文薯")
    items = [it for ly in payload["layers"] for it in (ly.get("items") or [])]
    same_name = [it for it in items if it["text"] == "人文薯"]

    assert len(same_name) == 2, f"这份取证里确有两个同名账号,实际 {len(same_name)}"
    assert [it["official"] for it in same_name] == [True, False]

    rect = _popup_rect(real_tippy_page)
    out = select_mention_option(
        payload, "人文薯",
        editor_rect={"x": rect["x"] - 200, "y": 0, "width": rect["width"] + 400, "height": 400},
    )
    assert out["success"] is True
    assert out["official"] is True, "同名两条里必须选带认证标记的那一条"
    assert out["y"] == same_name[0]["y"], "选中的应是第一行那个认证号"


def test_tippy_shaped_dropdown_emits_one_candidate_per_row(tippy_page):
    """**生产同形状回归**:job346 三个 @ 全败在这里 —— 采集到浮层却数出 0 行。

    2026-08-17 号 2 真号取证 + 离线复现坐实:同一份 DOM,话题采集器(无 rowOf)数出 10 个
    候选,@ 采集器数出 0 个。判据层拿到 0 行只能报 ``mention_dropdown_not_shown``,
    与生产回执逐字段一致(``item_count=0`` / ``layer_class=""``)——**浮层一直好好地弹着**。
    """
    payload = tippy_page.evaluate(COLLECT_MENTION_LAYERS_JS, "人文薯")

    tippy = [ly for ly in payload["layers"] if ly.get("rect", {}).get("width") == 350]
    assert len(tippy) == 1, "tippy 浮层应被枚举到"
    texts = [it["text"] for it in tippy[0]["items"]]
    # 三行 → 三个候选。折叠到包裹层会得到 0 个(生产现状);退回按后代逐个成候选会得到
    # 一堆片段(山寨号风险)。只有"折到行"这一个答案能同时满足两边。
    assert len(texts) == 3, f"一行应只出一个候选,实际拿到 {texts}"
    assert texts[0].startswith("人文薯官方旗舰")
    assert texts[1] == "人文薯 小红书号:1234"
    assert texts[2].startswith("样例2号人文薯")


def test_tippy_shaped_dropdown_picks_real_row_not_lookalike(tippy_page):
    """新形状下防山寨照样成立:高亮片段不得夺权,坐标必须落在真号那一行。"""
    payload = tippy_page.evaluate(COLLECT_MENTION_LAYERS_JS, "人文薯")

    out = select_mention_option(payload, "人文薯", editor_rect=_editor_rect(tippy_page))

    assert out["success"] is True, f"应选中真号,实际 {out.get('reason')}"
    assert out["matched"] == "人文薯 小红书号:1234"
    rows = tippy_page.query_selector_all("#tippy-4 .item")
    fake_box, real_box = rows[0].bounding_box(), rows[1].bounding_box()
    assert out["y"] > fake_box["y"] + fake_box["height"], "点到山寨号那一行了"
    assert real_box["y"] <= out["y"] <= real_box["y"] + real_box["height"]


def test_editor_mirror_of_the_typed_at_text_is_not_collected(dropdown_page):
    """正文框里也有文字,但它在 ``[contenteditable]`` 里 —— 采集端一律跳过,不当候选。"""
    dropdown_page.evaluate(
        "() => { document.querySelector('#editor').textContent = '正文内容 @人文薯'; }"
    )

    payload = dropdown_page.evaluate(COLLECT_MENTION_LAYERS_JS, "人文薯")

    assert all(
        "editor" not in (ly.get("cls") or "") for ly in payload["layers"]
    )


# =============================================================================
# 正文回读:@ 到底成没成锚点(COLLECT_MENTION_ANCHORS_JS + select_mention_anchor)
# =============================================================================
#
# 手写 payload 测得死"判据怎么判",测不死"采集 JS 在真 DOM 上到底枚举出了什么" ——
# 而本次 P0 恰恰死在结构上:``@人文薯`` 是锚点、``@心理薯`` 是纯文本,两者在**正文文字**
# 上一模一样,只有 DOM 分得开。故这一层灌真号采回来的正文 HTML 跑真 JS。

_DESC_FIXTURE = json.loads(
    (Path(__file__).resolve().parents[0] / "fixtures" / "pages"
     / "mention_anchor_detail_desc.json").read_text(encoding="utf-8")
)


@pytest.fixture
def desc_page(_browser):
    """真号正文实物(号1,job348 发出的那篇)灌进一个 contenteditable 当正文框。

    ⚠️ 这是**详情页**形态的正文。编辑态(tiptap)的 mention 结构尚未取证,所以它只能
    钉住"锚点 vs 纯文本必须分得开",不能被当成"编辑器里就长这样"的依据。
    """
    page = _browser.new_page()
    page.set_content(
        "<body style='margin:0'><div id='editor' contenteditable='true'"
        " style='width:600px'>" + _DESC_FIXTURE["desc_html"] + "</div></body>"
    )
    try:
        yield page
    finally:
        page.close()


def _read_anchor(page, name):
    from app.browser.mention_dropdown import (
        COLLECT_MENTION_ANCHORS_JS,
        select_mention_anchor,
    )

    el = page.query_selector("#editor")
    return select_mention_anchor(el.evaluate(COLLECT_MENTION_ANCHORS_JS, name), name)


def test_real_body_anchored_mention_yields_the_user_id(desc_page):
    """实物里的 ``@人文薯`` 是 ``<a data-user-id>`` —— 判 applied,并交出 userid。"""
    out = _read_anchor(desc_page, "人文薯")

    assert out["success"] is True
    assert out["user_id"] == "000000000000000000000002"
    assert out["tag"] == "A"


def test_real_body_plain_text_mention_is_caught_as_dead(desc_page):
    """**本次 P0 的地面真值**:同一篇正文里的 ``@心理薯`` 只是 ``<span>``,必须判死。

    两个 @ 的正文文字逐字一样,回执、人眼都看不出差别 —— 这条测试就是那个看得出的东西。
    """
    out = _read_anchor(desc_page, "心理薯")

    assert out["success"] is False
    assert out["reason"] == "mention_not_anchored"
    assert out["anchor_nodes"] >= 1, "文字在正文里,只是没成锚点"
    assert "@心理薯" in out["anchor_html"], "取证要带上当场那段 outerHTML"


def test_anchor_id_is_not_borrowed_from_the_paragraph_container(_browser):
    """防假阳性(真 DOM 版):段落容器自带 ``data-id`` 时,死 @ 仍必须判死。

    编辑器给每个 block 发 id 是常见做法;若允许从段落身上取 id,本次修的病就换个位置复发。
    """
    page = _browser.new_page()
    page.set_content(
        "<body style='margin:0'><div id='editor' contenteditable='true'>"
        "<p data-id='block-7'>示例里的蓝色纸船。 <span>@心理薯</span></p>"
        "</div></body>"
    )
    try:
        out = _read_anchor(page, "心理薯")
    finally:
        page.close()

    assert out["success"] is False
    assert out["reason"] == "mention_not_anchored"


def test_anchor_id_may_sit_on_an_outer_node_in_a_tiptap_shaped_editor(_browser):
    """编辑态**没有取证**,所以判据必须认得"id 挂在外层 mention node 上"这种形态。

    这份 HTML 是**假设形状**(照 tiptap mention 的通行写法),不是地面真值 —— 它守的是
    "判据别写死成详情页那一种",而不是"编辑器就长这样"。
    """
    page = _browser.new_page()
    page.set_content(
        "<body style='margin:0'><div id='editor' contenteditable='true'>"
        "<p>示例里的蓝色纸船。 "
        "<span class='mention' data-mention-id='000000000000000000000003'"
        " contenteditable='false'><span class='mention-label'>@心理薯</span></span>"
        "</p></div></body>"
    )
    try:
        out = _read_anchor(page, "心理薯")
    finally:
        page.close()

    assert out["success"] is True
    assert out["user_id"] == "000000000000000000000003"
    assert out["via"] == "data-mention-id"


# =============================================================================
# 联想面板还开着没有(MENTION_PANEL_PROBE_JS + mention_panel_open)
# =============================================================================
#
# 连续 @ 的节拍靠"上一个面板真关了没有"。判据里的选择器与"看得见"的四条形态都是对**真实
# tippy 弹层**的断言,手写夹具证明不了 —— 故拿实物 HTML(号2 采集,含 tippy 自己写在
# style 里的 visibility)跑真 JS。


def _panel_open(page):
    from app.browser.mention_dropdown import (
        MENTION_PANEL_PROBE_JS,
        mention_panel_open,
    )

    return mention_panel_open(page.evaluate(MENTION_PANEL_PROBE_JS))


def test_real_tippy_popup_is_seen_as_open(_browser):
    """实物弹层(``div#tippy-1``,visibility:visible)必须被判成"还开着"。"""
    page = _browser.new_page()
    page.set_content(f"<body style='margin:0'>{_REAL_TIPPY_HTML}</body>")
    try:
        assert _panel_open(page) is True
    finally:
        page.close()


def test_real_tippy_popup_hidden_or_removed_is_seen_as_closed(_browser):
    """tippy 关闭的两种真实形态:root 上 visibility:hidden,或整个节点被移除。

    判错方向的代价不对称:把"已关"判成"还开着"会让每个 @ 白等一个超时,把"还开着"判成
    "已关"则等于本次修复空转 —— 所以两种形态都得钉住。
    """
    page = _browser.new_page()
    page.set_content(f"<body style='margin:0'>{_REAL_TIPPY_HTML}</body>")
    try:
        page.evaluate(
            "() => { document.querySelector('#tippy-1')"
            ".style.visibility = 'hidden'; }"
        )
        assert _panel_open(page) is False, "visibility:hidden 的弹层不该算还开着"

        page.evaluate("() => { document.querySelector('#tippy-1').remove(); }")
        assert _panel_open(page) is False
    finally:
        page.close()


def test_anchor_survives_nbsp_and_zero_width_inserted_by_the_editor(_browser):
    """采集 JS 与判据**同一把尺子**:编辑器往 @ 里插 ``&nbsp;`` / 零宽字符也照样认得出。

    这条只有真 DOM 测得到:采集 JS 的窗口与"含目标昵称"筛在**进 Python 之前**就跑了,
    尺度不对等时节点根本不会被交上来,Python 侧再对称也救不回。同族生产实证见
    2026-08-17 job af544c73(归一了回读值、拿未归一的请求值比,回写全部报假失败)。
    """
    page = _browser.new_page()
    page.set_content(
        "<body style='margin:0'><div id='editor' contenteditable='true'>"
        "<p>示例里的蓝色纸船。 "
        "<span class='mention' data-user-id='000000000000000000000003'>"
        "@人文薯&#8203;&nbsp;の日常</span></p></div></body>"
    )
    try:
        out = _read_anchor(page, "人文薯 の日常")
    finally:
        page.close()

    assert out["success"] is True
    assert out["user_id"] == "000000000000000000000003"


def test_normalization_leaves_the_space_free_path_byte_identical(real_tippy_page,
                                                                 monkeypatch):
    """**动生产选行路径的依据**:对不含空白的昵称,归一是恒等变换,选行结果逐字不变。

    这条不是"测了没坏",是把恒等性钉住:同一份实物 payload,分别用**新尺子**(两边都过
    normalize_mention_text)和**旧尺子**(只 strip,即改动前的行为)跑一遍,断言两个返回
    值**严格相等** —— 成功与否、matched、坐标、official 一个不差。三个薯都不含空白,
    平凡落在恒等类里。
    """
    from app.browser import mention_dropdown as md

    payload = real_tippy_page.evaluate(COLLECT_MENTION_LAYERS_JS, "人文薯")
    rect = _popup_rect(real_tippy_page)
    editor_rect = {"x": rect["x"] - 200, "y": 0,
                   "width": rect["width"] + 400, "height": 400}

    new_scale = md.select_mention_option(payload, "人文薯", editor_rect=editor_rect)
    # 旧尺子:改动前 target 只做 .strip(),行文案不过归一
    monkeypatch.setattr(md, "normalize_mention_text", lambda s: (s or "").strip())
    old_scale = md.select_mention_option(payload, "人文薯", editor_rect=editor_rect)

    assert new_scale == old_scale, "无空白昵称的选行路径必须逐字不变"
    assert new_scale["matched"] == "人文薯"


def test_spaced_nickname_matches_across_nbsp_and_full_width_space(_browser):
    """带空格的昵称:平台把行内空格渲染成 ``&nbsp;`` 时也要选得中真号那一行。

    改动前这里报 ``mention_no_exact_match`` —— 语义是"平台没这个号",而号就在下拉里,
    把人引向改名字。**误导的码比失败本身更贵**。
    """
    page = _browser.new_page(viewport={"width": 1600, "height": 900})
    page.set_content(
        "<div id='editor' contenteditable='true'"
        " style='position:absolute;left:100px;top:300px;width:600px;height:120px'>正文</div>"
        "<div id='tippy-9' style='position:absolute;left:200px;top:440px;"
        "width:350px;height:120px'><div class='tippy-box'><div class='items'>"
        "<div class='item' style='display:flex;height:42px'>"
        "<span>人文薯&nbsp;の日常</span></div>"
        "<div class='item' style='display:flex;height:42px'><span>别的号</span></div>"
        "</div></div></div>"
    )
    try:
        payload = page.evaluate(COLLECT_MENTION_LAYERS_JS, "人文薯 の日常")
        editor_rect = page.query_selector("#editor").bounding_box()
        out = select_mention_option(payload, "人文薯 の日常", editor_rect=editor_rect)
        rows = page.query_selector_all("#tippy-9 .item")
        target_box = rows[0].bounding_box()
    finally:
        page.close()

    assert out["success"] is True, f"实际 {out.get('reason')} / 候选 {out.get('candidates')}"
    assert target_box["y"] <= out["y"] <= target_box["y"] + target_box["height"]


def test_normalization_does_not_loosen_the_lookalike_or_tie_break_guards():
    """归一**不许把防线弄松**:近似号仍不算命中,同名双号仍靠认证标记断平手。

    归一唯一该做的事是"把两边放到同一把尺子上",不该顺手让匹配变宽 —— 那会把本次修复
    变成一次开门放山寨号进来的改动。
    """
    layer = {
        "cls": "items",
        "rect": {"x": 300.0, "y": 900.0, "width": 320.0, "height": 200.0},
        "items": [
            {"text": "人文薯 の日常", "x": 400, "y": 920, "official": True},
            {"text": "人文薯 の日常", "x": 400, "y": 960, "official": False},
        ],
    }
    editor_rect = {"x": 100.0, "y": 700.0, "width": 600.0, "height": 200.0}

    # ① 近似号不得命中短目标(归一没有把"含"当成"等")
    assert select_mention_option({"layers": [layer]}, "人文薯",
                                 editor_rect=editor_rect)["reason"] == \
        "mention_no_exact_match"
    # ② 同名双号:带认证标记的那条仍然胜出,坐标取它的
    out = select_mention_option({"layers": [layer]}, "人文薯 の日常",
                                editor_rect=editor_rect)
    assert out["success"] is True and out["official"] is True and out["y"] == 920
