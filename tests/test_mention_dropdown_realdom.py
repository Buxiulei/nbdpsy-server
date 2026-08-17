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
