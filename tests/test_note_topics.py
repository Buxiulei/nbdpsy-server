"""已发布笔记补挂话题(追加语义)单测:纯逻辑差集 + 浏览器补话题步骤。

需求 docs `2026-08-08 server需求-已发布笔记补挂话题`。分工:

- ``plan_topic_appends`` / ``normalize_topic_names``:纯逻辑,钉死"追加去重截断"这三条
  语义(验收表的追加/上限两项);
- ``append_topics``:浏览器步骤,钉死"逐个独立成败、失败回删不留残缺、不连坐其余话题"
  (验收表的失败可诊断),用一个只支持这条流程的轻量假页面驱动,一个真浏览器动作都不发生。

判据全部来自需求验收表,断言有牙(既断值也断"不该发生的没发生":回删按了、别的话题没受
连坐、真话题实体真挂上)。
"""

import pytest

from app.browser import note_editing as ne


# ==================== 纯逻辑:追加去重截断 ====================


def test_normalize_strips_hash_dedups_preserves_order():
    """去 # / 去空白 / 丢空串 / 按首次出现去重(保序)。"""
    got = ne.normalize_topic_names(["#心理科普", " 心理科普 ", "创伤", "#创伤", "", "  "])
    assert got == ["心理科普", "创伤"]


def test_plan_appends_diff_keeps_existing_and_only_adds_missing():
    """验收「追加语义」:已有 1 个,补 4 个(其中 0 个重复)→ to_add=4,原话题保留。

    job278 场景:已上「过度寻求保证」1 个,按追加补齐其余 4 个,结果应是 5 个。
    """
    plan = ne.plan_topic_appends(
        existing=["过度寻求保证"],
        requested=["投射性认同", "焦虑型依恋", "亲密关系", "心理科普"],
    )
    assert plan["existing"] == ["过度寻求保证"]
    assert plan["to_add"] == ["投射性认同", "焦虑型依恋", "亲密关系", "心理科普"]
    assert plan["truncated"] == []
    assert plan["already"] == []
    # 补完后的总数 = 现有 + 补 = 5(原 1 个保留)
    assert len(plan["existing"]) + len(plan["to_add"]) == 5


def test_plan_appends_drops_topics_already_present():
    """请求里与现有重复的进 already、不进 to_add(不重复挂,追加语义的核心)。"""
    plan = ne.plan_topic_appends(
        existing=["复杂性创伤", "CPTSD"],
        requested=["#复杂性创伤", "创伤应激", "CPTSD"],
    )
    assert plan["to_add"] == ["创伤应激"]
    assert set(plan["already"]) == {"复杂性创伤", "CPTSD"}
    assert plan["truncated"] == []


def test_plan_appends_truncates_over_ten_total():
    """验收「上限截断」:现有 + 新增 > 10 → 截断,truncated 如实说明留了哪些。"""
    existing = [f"旧{i}" for i in range(8)]  # 已占 8 个
    requested = ["新A", "新B", "新C", "新D"]   # 只剩 2 个名额
    plan = ne.plan_topic_appends(existing=existing, requested=requested)
    assert plan["to_add"] == ["新A", "新B"]         # 先来的补上
    assert plan["truncated"] == ["新C", "新D"]       # 靠后的截掉
    assert len(plan["existing"]) + len(plan["to_add"]) == 10


def test_plan_appends_all_present_is_noop():
    """请求的全都已挂 → to_add 空、already 全量(编排层据此零点击零提交)。"""
    plan = ne.plan_topic_appends(existing=["a", "b"], requested=["a", "#b"])
    assert plan["to_add"] == []
    assert plan["truncated"] == []
    assert set(plan["already"]) == {"a", "b"}


def test_plan_appends_existing_already_full_truncates_all():
    """现有已满 10 个 → 一个都补不下,全进 truncated。"""
    existing = [f"旧{i}" for i in range(10)]
    plan = ne.plan_topic_appends(existing=existing, requested=["新A", "新B"])
    assert plan["to_add"] == []
    assert plan["truncated"] == ["新A", "新B"]


# ---------- 正文长度闸(话题字数计入正文,超 1000 平台静默剪尾巴) ----------


def _over(plan):
    """``over_limit`` 是带证据的明细(与 ``plan_mentions`` 的 skipped 同形),取名字看语义。"""
    return [d["tag"] for d in plan["over_limit"]]


def test_topic_entity_text_is_the_entity_not_the_typed_text():
    """长度成本按**实体**(``#名字[话题]#``)算,不是按打字文本(``#名字``)算。

    点选之后编辑器把 ``#名字`` 变成实体 ``#名字[话题]#``,平台计长认的是实体这一版。
    按打字文本算会低估 6 个字符/话题,正好在 1000 字边界上把尾巴送给平台静默剪掉。
    """
    assert ne.topic_entity_text("失眠") == " #失眠[话题]#"
    assert ne.topic_entity_text("#失眠") == " #失眠[话题]#"   # 带不带 # 都收
    assert len(ne.topic_entity_text("失眠")) == len("失眠") + 7


def test_plan_appends_body_limit_skips_topics_that_do_not_fit():
    """正文已顶到天花板附近 → 装不下的话题进 over_limit,**不静默挂上去让平台剪**。"""
    body_len = ne.XHS_ABS_BODY_LIMIT - 12          # 只剩 12 字余量
    plan = ne.plan_topic_appends(
        existing=[], requested=["失眠"], body_len=body_len,
    )
    # " #失眠[话题]#" = 9 字,装得下
    assert plan["to_add"] == ["失眠"]
    assert plan["over_limit"] == []

    plan = ne.plan_topic_appends(
        existing=[], requested=["复杂性创伤后应激障碍"], body_len=body_len,
    )
    # " #复杂性创伤后应激障碍[话题]#" = 17 字,装不下
    assert plan["to_add"] == []
    assert _over(plan) == ["复杂性创伤后应激障碍"]
    # 证据带回:投影长度与上限(照抄 mention_body_limit_exceeded 的口径)
    assert plan["over_limit"][0]["projected_length"] == body_len + 17
    assert plan["over_limit"][0]["limit"] == ne.XHS_ABS_BODY_LIMIT


def test_plan_appends_body_limit_is_per_topic_not_whole_batch():
    """逐个而非整批裁决:装得下几个是几个,不为最后一个装不下就把前面的也扔了。

    与 ``plan_mentions`` 同款语义(@ 那条链已实证过这个口径)。
    """
    # 余量 20 字:" #A[话题]#"=8 → 装得下两个(16),第三个超
    plan = ne.plan_topic_appends(
        existing=[], requested=["A", "B", "C"],
        body_len=ne.XHS_ABS_BODY_LIMIT - 20,
    )
    assert plan["to_add"] == ["A", "B"]
    assert _over(plan) == ["C"]


def test_plan_appends_body_limit_counts_topics_cumulatively():
    """闸算的是**累计投影长度**,不是每个话题各自与余量比。"""
    plan = ne.plan_topic_appends(
        existing=[], requested=["A", "B", "C", "D", "E"],
        body_len=ne.XHS_ABS_BODY_LIMIT - 8,       # 只够一个 8 字实体
    )
    assert plan["to_add"] == ["A"]
    assert _over(plan) == ["B", "C", "D", "E"]


def test_plan_appends_body_limit_and_cap_are_independent_gates():
    """数量闸(>10)与字数闸(>1000)各管各的:超数量的进 truncated,超字数的进 over_limit。"""
    existing = [f"旧{i}" for i in range(8)]        # 数量只剩 2 个名额
    plan = ne.plan_topic_appends(
        existing=existing, requested=["A", "B", "C", "D"],
        body_len=ne.XHS_ABS_BODY_LIMIT - 8,       # 字数只够 1 个
    )
    assert plan["to_add"] == ["A"]                # 数量+字数双闸后只剩 1 个
    assert _over(plan) == ["B"]                   # 名额内但字数装不下
    assert plan["truncated"] == ["C", "D"]        # 压根没名额


def test_plan_appends_without_body_len_keeps_count_only_semantics():
    """不传 ``body_len`` 时行为与加闸之前完全一致(既有纯补话题调用方不受影响)。"""
    plan = ne.plan_topic_appends(existing=["旧"], requested=["新A", "新B"])
    assert plan["to_add"] == ["新A", "新B"]
    assert plan["over_limit"] == []


# ==================== 浏览器步骤:补话题(逐个独立成败) ====================


class _Human:
    """假拟人层:记录 click/type/press/hover/scroll,点击直接触发落点回调(下拉命中时用)。

    ``hover`` 与 ``click`` 都把**鼠标位置**交给页面(``move_mouse_to``):图片区的 hover
    遮罩显不显形只取决于鼠标在哪,不模鼠标位置就测不出"移开鼠标让遮罩消失"这条修法。
    """

    def __init__(self, page):
        self.page = page
        self.clicks = []
        self.hovers = []
        self.typed = []
        self.keys = []
        self.scrolls = []
        self.waits = []          # [(min_s, max_s, context)] —— 轮询节奏是否走拟人层的证据

    def wait(self, min_s=None, max_s=None, *, context="", **_kw):
        # 签名对齐 SyncHumanActions.wait(min_s, max_s, *, context)
        self.waits.append((min_s, max_s, context))

    def scroll(self, direction="down", *_a, **_kw):
        self.scrolls.append(direction)
        self.page.scroll_by(direction)

    def hover(self, target, *, reason="", **_kw):
        self.hovers.append((reason, target))
        if isinstance(target, tuple):
            self.page.move_mouse_to(target)

    def click(self, target, *, reason="", **_kw):
        self.clicks.append((reason, target))
        # 话题下拉命中时 target 是坐标 (x, y):让页面按坐标兑现"点选了哪个话题"
        if isinstance(target, tuple):
            self.page.move_mouse_to(target)
            self.page.click_topic_at(target)

    def type_text(self, _target, text, **_kw):
        self.typed.append(text)
        self.page.type_into_body(text)

    def press_key(self, key, *, reason="", **_kw):
        self.keys.append(key)


class _Keyboard:
    def __init__(self, page):
        self.page = page

    def press(self, key):
        self.page.press(key)


class _TopicPage:
    """只为补话题流程服务的假页面:正文框有内容、话题下拉可命中/不命中可配。

    话题实体以 ``#名字[话题]#`` 记进 ``self.body``(与真页面 innerText 同形态,
    ``extract_topics`` 能读)。下拉命中集 ``self.available`` 控制哪些词能点选成功。

    ``RECT`` 是正文框几何(子类可整体换一套,如 ``_BottomBarPage``),**下拉浮层的坐标一律
    从它推**:真页面的联想浮层挂在正文框的光标上、必然与正文栏同列,``is_anchored_to_editor``
    正是照这条判的。写死一套浮层坐标的话,子类一换正文框位置浮层就被几何锚拒掉。
    """

    RECT = {"x": 10.0, "y": 200.0, "w": 300.0, "h": 120.0, "ih": 900.0}
    # 标题框几何(在正文框上方、与图片区不重叠):中性停靠位就是它
    TITLE_RECT = {"x": 10.0, "y": 80.0, "w": 300.0, "h": 40.0, "ih": 900.0}
    VIEWPORT_W = 1440.0
    # 光标矩形(采集 JS 从 getSelection().getRangeAt(0) 读):落在正文框内
    CARET = {"x": 120, "y": 230}

    def __init__(self, *, body="原有正文", available=None, focus_ok=True):
        self.body = body
        self.available = set(available if available is not None else [])
        self.focus_ok = focus_ok
        self.keyboard = _Keyboard(self)
        self._pending = ""       # 刚打进去、还没转成实体的 #话题(已剥掉分隔)
        self._dropdown_suppressed = False  # 本次输入 # 粘连了前一个话题实体 → 浮层不弹
        self.backspaces = 0
        self.escapes = 0
        self.forensics_points = []   # 取证 JS 收到的落点参数(每次失败取证一条)
        self.clicked_points = []     # 真点下去的坐标(拒绝盲点 = 这个列表是空的)
        self.mouse = None            # 鼠标当前位置(遮罩显不显形只看它)
        self.scrolls = []

    # ---- 鼠标/滚动(默认页面不关心,遮罩与视口子类才用得上) ----

    def move_mouse_to(self, point):
        self.mouse = tuple(point)

    def scroll_by(self, direction):
        self.scrolls.append(direction)

    def masks(self):
        """当前显形的悬停遮罩矩形。基类没有遮罩(默认干净页面)。"""
        return []

    def point_probe(self, point):
        """落点反查(真页面走 ``elementFromPoint``,假件按同一套几何回放)。

        基类只按"落点在不在正文框矩形里"回答 —— 页面上没有别的浮层压着。
        """
        if point is None:
            return {"point_element_chain": None, "point_inside_editor": None}
        x, y = point
        r = self.RECT
        if r["x"] <= x <= r["x"] + r["w"] and r["y"] <= y <= r["y"] + r["h"]:
            return {"point_element_chain": "p < div.tiptap.ProseMirror < div.editor < body",
                    "point_inside_editor": True}
        return {"point_element_chain": "div.page < body", "point_inside_editor": False}

    # ---- 被 note_editing 调用的页面接口 ----

    def _payload(self, layers):
        """采集 JS 的返回形态:层 + 光标矩形。光标挂在正文框内(真页面同理)。"""
        return {"layers": layers, "caret": self.CARET}

    def evaluate(self, js, arg=None):
        if "hover-mask" in js:               # _HOVER_MASK_JS(悬停遮罩只读探测)
            rects = self.masks()
            return {"visible": len(rects), "rects": rects,
                    "iw": self.VIEWPORT_W, "ih": self.RECT["ih"]}
        if "primary_matched" in js:          # _FOCUS_FORENSICS_JS(落点复核 / 失败取证)
            self.forensics_points.append(arg)
            return {"primary_matched": True, "contenteditable_count": 1,
                    "primary_rect": {k: self.RECT[k] for k in ("x", "y", "w", "h")},
                    "viewport_h": self.RECT["ih"], "active_tag": "body",
                    # 落点反查按几何算(不是写死 False):落点复核这条修法的牙全在这里 ——
                    # 假件若一律回 False,"命中编辑器才点"永远走不通,测试就成了橡皮图章
                    **self.point_probe(arg)}
        if "activeElement" in js:            # _BODY_FOCUS_JS
            return self.focus_ok
        if "getComputedStyle" in js:         # COLLECT_LAYERS_JS:回放话题下拉浮层
            tag = arg
            if self._dropdown_suppressed:    # # 粘连前一个话题实体:编辑器没弹联想浮层
                return self._payload([])
            if tag in self.available:
                # 一层"像下拉"的浮层,含精确匹配那一行;坐标挂在正文框那一列(几何锚放行)、
                # 纵向贴着框内上方(正文框可能探出视口,挂框底会把浮层放到视口外去)
                lx = self.RECT["x"] + 10.0
                ly = self.RECT["y"] + 40.0
                return self._payload([{
                    "cls": "topic-dropdown",
                    "rect": {"x": lx, "y": ly, "width": 200.0, "height": 120.0},
                    "has_tag": True,
                    "items": [
                        {"text": f"#{tag}", "x": lx + 40.0, "y": ly + 20.0},
                        {"text": f"#{tag}的近似词", "x": lx + 40.0, "y": ly + 50.0},
                    ],
                }])
            return self._payload([])         # 没这个词 → 空浮层 → topic_dropdown_not_shown
        if "getBoundingClientRect" in js and "sels" in js:  # _BOX_JS(_locate)
            # 按选择器分派:标题框与正文框不是同一块几何(中性停靠位要取标题框)
            rect = self.TITLE_RECT if "标题" in arg[0] else self.RECT
            return {**rect, "sel": arg[0]}
        if "contenteditable" in js:          # 正文只读(read_body_value)
            return self.body
        return None

    def press(self, key):
        if key == "Escape":
            self.escapes += 1
            self._pending = ""               # 关下拉,刚打的 #话题 待回删
        elif key == "Backspace":
            self.backspaces += 1

    # ---- 测试辅助:回放"打字"与"点选下拉" ----

    def type_into_body(self, text):
        # 「# 粘在前一个话题实体(chip)边界上就不弹浮层」是**已被真号复验推翻**的旧假设
        # (加空格后 tail 变 `[话题]# #失眠`、浮层照样不弹,RCA 2026-08-09)。这里保留它
        # **只作探针**:代码若不打分隔空格,下面追加场景的测试会红——即它现在的唯一职责是
        # 给「分隔空格这条卫生措施还在」装牙,不再声称这是生产真因。
        body_ends_with_chip = self.body.rstrip().endswith("[话题]#")
        has_separator = text[:1] in (" ", "\n", "\t")
        self._dropdown_suppressed = body_ends_with_chip and not has_separator
        self._pending = text.strip()         # 剥掉分隔,只留 #话题,未选中不算实体

    def click_topic_at(self, xy):
        # 一次坐标点击的总入口(聚焦正文框 / 点选下拉都走它):先记账,再兑现点选语义
        self.clicked_points.append(tuple(xy))
        # 点选下拉命中项:把待定的 #话题 转成正文里的真话题实体
        name = self._pending.lstrip("#").strip()
        if name:
            self.body = f"{self.body} #{name}[话题]#"
        self._pending = ""


class _LateDropdownPage(_TopicPage):
    """话题联想浮层**晚到**的假页面(RCA 2026-08-09 真因候选 a 的忠实回放)。

    真号实证:同一个词在第 2 位补得上、在第 5 位补不上 —— 位置败不是词败,说明浮层不是
    不来,是来得比那次定长等待(1.5~2.5s 单次快照)晚。这里把"晚"参数化:打完一个词之后
    头 ``late_ticks`` 次采集看到的是**空页面**(与生产回执 ``layers=[]`` 同形),之后浮层
    才挂上、内容与 ``_TopicPage`` 命中时完全一致。``late_ticks=None`` = 浮层永远不来
    (轮询把预算等满、超时那条路径)。

    计数每打一个新词归零 —— 逐个话题各等各的,不能让上一个词的等待白送给下一个。
    """

    def __init__(self, *, late_ticks, **kw):
        super().__init__(**kw)
        self.late_ticks = late_ticks
        self.collect_calls = 0        # 当前这个词已被采集过几次

    def type_into_body(self, text):
        super().type_into_body(text)
        self.collect_calls = 0

    def evaluate(self, js, arg=None):
        # 判别条件与父类同款(按 JS 正文识别 COLLECT_LAYERS_JS),不靠外部传进来的键名 ——
        # 真页面只认得 JS,替身也只该认 JS
        if "getComputedStyle" in js:
            self.collect_calls += 1
            if self.late_ticks is None or self.collect_calls <= self.late_ticks:
                return self._payload([])  # 浮层还没挂上(或永远不挂)
        return super().evaluate(js, arg)


class _OutOfColumnLayerPage(_TopicPage):
    """浮层**带着话题选项、却落在正文栏之外**的假页面(真因候选 b 的回放)。

    正文栏是 ``RECT`` 的 [10, 310],这一层挂在 x=900 —— 与栏零相交,判据拒它、reason 是
    ``topic_dropdown_not_found``。它存在的意义是给轮询时间线的 ``with_items`` 装牙:
    "浮层压根不来"(恒 0)与"来了被拒"(非 0)必须在回执里分得开,否则真因还是猜。
    """

    def evaluate(self, js, arg=None):
        if "getComputedStyle" in js:
            tag = arg
            return self._payload([{
                "cls": "topic-dropdown",
                "rect": {"x": 900.0, "y": 240.0, "width": 250.0, "height": 120.0},
                "has_tag": True,
                "items": [
                    {"text": f"#{tag}", "x": 940.0, "y": 260.0},
                    {"text": f"#{tag} 1.2万次浏览", "x": 940.0, "y": 290.0},
                ],
            }])
        return super().evaluate(js, arg)


def _run(page):
    human = _Human(page)
    # to_add 由编排层算好;这里直接喂差集,测步骤本身
    return human, page


def test_append_topics_all_hit_become_real_entities():
    """全部命中:逐个点选成真实体,body 里出现 #x[话题]#,回读得到全部。"""
    page = _TopicPage(available={"投射性认同", "焦虑型依恋"})
    human, page = _run(page)
    out = ne.append_topics(page, human, ["投射性认同", "焦虑型依恋"])
    assert out["status"] == "done"
    assert out["in_editor_added"] == ["投射性认同", "焦虑型依恋"]
    assert out["failed"] == []
    assert set(ne.extract_topics(page.body)) == {"投射性认同", "焦虑型依恋"}
    # 一次回删都没发生(全命中)
    assert page.backspaces == 0 and page.escapes == 0


def test_append_topics_one_miss_does_not_collateral_others():
    """验收「失败可诊断+不连坐」:中间一个平台没有 → 它进 failed 且被回删,其余照样挂上。"""
    page = _TopicPage(available={"投射性认同", "亲密关系"})  # 「查无此词」不在集里
    human, page = _run(page)
    out = ne.append_topics(page, human, ["投射性认同", "查无此词", "亲密关系"])
    assert out["status"] == "partially_applied"
    assert out["in_editor_added"] == ["投射性认同", "亲密关系"]   # 不连坐
    assert [f["tag"] for f in out["failed"]] == ["查无此词"]
    # 失败那条带当场证据(reason 来自正向判据):空浮层 = 浮层没弹,别换词(缺陷3)
    assert out["failed"][0]["reason"] == "topic_dropdown_not_shown"
    # 失败的词被 Escape + 逐键回删,绝不留残缺文本(残缺话题会撑爆 10 上限);
    # 回删长度**含开头分隔空格**(缺陷1:` #查无此词`,只删 #tag 会留空格残留)
    assert page.escapes == 1
    assert page.backspaces == len(" #查无此词")
    # body 里只有成功的两个实体,失败的词没落进正文
    assert set(ne.extract_topics(page.body)) == {"投射性认同", "亲密关系"}


def test_append_topics_focus_failed_marks_all_without_typing():
    """聚焦不上正文框 → 全体失败、一个字都不打(正文原样未动,可整体重试)。

    缺陷2:content_box_focus_failed 不再是黑箱,每条失败带聚焦取证(选择器是否命中/
    页面有几个 contenteditable/是否滚进过视口),下一次号6播客复现一眼可定性。
    """
    page = _TopicPage(available={"任意"}, focus_ok=False)
    human, page = _run(page)
    out = ne.append_topics(page, human, ["任意", "另一个"])
    assert out["status"] == "error"
    assert out["in_editor_added"] == []
    assert {f["tag"] for f in out["failed"]} == {"任意", "另一个"}
    assert all(f["reason"] == "content_box_focus_failed" for f in out["failed"])
    assert human.typed == []                 # 一个字都没打
    assert ne.extract_topics(page.body) == []
    # 每条失败都带上聚焦取证(缺陷2 的可诊断化):区分"选择器没命中"vs"命中但焦点没进"
    for f in out["failed"]:
        assert f["primary_matched"] is True
        assert f["contenteditable_count"] == 1
        assert f["scrolled_into_view"] is True
        assert "primary_rect" in f and "viewport_h" in f


# ============ 聚焦落点:底部固定操作栏吞点击(RCA 2026-08-09 号6播客几何) ============


class _BottomBarPage(_TopicPage):
    """底部固定操作栏吞点击的假页面,几何照抄号6播客 note 6a75fa99 的失败取证。

    真号三次复现的当场数据:正文框 ``{x:442, y:592, w:632, h:260}``、``viewport_h=794``、
    选择器命中且滚进过视口,焦点仍留在 body。框底 852 探出视口,矩形死中心落点 (758, 722)
    离视口底只剩 72px —— 编辑更新页底部那条固定操作栏(更新/取消)压在最下面,落在它上面的
    点击进不了正文框。

    ``bar_h`` = 那条栏的高度。**真值没量过**(取证只给了"落点离底 72px 且被吞"),所以测试
    按合理区间扫一遍,不挑一个数字碰运气:``bar_h`` 只要 ≥72 旧死中心就必被吞,而新落点
    ``0.33`` 带内偏上离视口底 135px,``bar_h`` 到 130 仍安全。

    ``_Human.click`` 把每一次坐标点击都转给页面的 ``click_topic_at``,所以这里覆写它当
    「一次点击落到 (x, y)」的总入口:先按几何判焦点落不落,再交回父类原来的话题点选语义。
    """

    RECT = {"x": 442.0, "y": 592.0, "w": 632.0, "h": 260.0, "ih": 794.0}

    def __init__(self, *, bar_h, **kw):
        # 焦点起始不在编辑器:落不落进去完全由点击几何决定
        super().__init__(focus_ok=False, **kw)
        self.bar_h = bar_h

    # ---- 几何判据:被点击与被取证共用一套,假件不能自说自话 ----

    def _swallowed(self, y):
        """落点是否压在底部固定操作栏上(视口底 bar_h 以内)。"""
        return y >= self.RECT["ih"] - self.bar_h

    def _in_editor(self, x, y):
        r = self.RECT
        return r["x"] <= x <= r["x"] + r["w"] and r["y"] <= y <= r["y"] + r["h"]

    def point_probe(self, pt):
        """落点反查(真页面走 elementFromPoint,这里按同一套几何回放)。"""
        if pt is None:
            return {"point_element_chain": None, "point_inside_editor": None}
        x, y = pt
        if self._swallowed(y):
            return {"point_element_chain": "div.footer-actions < div.edit-footer < body",
                    "point_inside_editor": False}
        if self._in_editor(x, y):
            return {"point_element_chain": "p < div.tiptap.ProseMirror < div.editor < body",
                    "point_inside_editor": True}
        return {"point_element_chain": "div.page < body", "point_inside_editor": False}

    def click_topic_at(self, xy):
        x, y = xy
        if self._in_editor(x, y) and not self._swallowed(y):
            self.focus_ok = True                             # 点进正文框可见区 → 焦点落进去
        super().click_topic_at(xy)


@pytest.mark.parametrize("bar_h", [72, 80, 100, 110, 130])
def test_focus_click_lands_above_bottom_action_bar(bar_h, monkeypatch):
    """核心修复:正文框探出视口时,聚焦点击落在可见区带内偏上,避开底部固定操作栏。

    同一几何先用**旧的死中心策略**跑一遍作对照(monkeypatch 把候选点收成"只有矩形死
    中心"一个):它必须失败,否则这个假件没牙、后半段是橡皮图章。断言全是行为级的(补没
    补上话题),不断言坐标数字 —— 换个百分比只要点得进编辑器就该照样绿。

    对照组打的桩从 ``_focus_click_point`` 挪到了 ``_focus_click_candidates``(2026-08-18
    落点复核上线):落点不再是"一个点定生死",只钉住首选点已经拦不住新的换点重试,
    对照组必须把整条候选序列收成旧那一个点才还原得出旧行为。
    """
    old_page = _BottomBarPage(bar_h=bar_h, available={"失眠"})
    monkeypatch.setattr(ne, "_focus_click_candidates", lambda box: [ne._click_point(box)])
    out_old = ne.append_topics(old_page, _Human(old_page), ["失眠"])
    assert out_old["status"] == "error", "死中心落点被底栏吞掉,这条几何下旧策略必须失败"
    assert all(f["reason"] == "content_box_focus_failed" for f in out_old["failed"])
    assert ne.extract_topics(old_page.body) == []

    monkeypatch.undo()
    page = _BottomBarPage(bar_h=bar_h, available={"失眠"})
    out = ne.append_topics(page, _Human(page), ["失眠"])
    assert out["status"] == "done"
    assert out["in_editor_added"] == ["失眠"]
    assert out["failed"] == []
    assert set(ne.extract_topics(page.body)) == {"失眠"}


def test_focus_failure_forensics_carries_candidate_chains_without_blind_click(monkeypatch):
    """落点全被底栏吞掉时:**一次都不点**,回执把每个候选点身上是谁摊开。

    改动前这条测的是"取证落点 = 最后一次真点下去的坐标";落点复核上线后语义变了 ——
    复核判定落点不在编辑器上就**不点**(拒绝盲点),所以"最后一次真点"根本不存在。
    新的牙口在两处:①一次点击都没发生;②回执里每个候选都带着自己的反查链,拿到回执就
    知道被谁挡住了,不必再猜。
    """
    page = _BottomBarPage(bar_h=100, available={"失眠"})
    monkeypatch.setattr(ne, "_focus_click_candidates", lambda box: [ne._click_point(box)])

    out = ne.append_topics(page, _Human(page), ["失眠"])

    assert out["status"] == "error"
    detail = out["failed"][0]
    assert detail["reason"] == "content_box_focus_failed"
    assert page.clicked_points == []                     # 复核不过 → 拒绝盲点
    cands = detail["focus_candidates"]
    assert cands, "回执必须带候选点复核明细,否则失败还是黑箱"
    assert all(c["inside"] is False for c in cands)
    assert all("footer-actions" in (c["chain"] or "") for c in cands)
    assert all(len(c["chain"] or "") <= 300 for c in cands)   # 守临时取证的长度上限
    # 两个矩形都在回执里:正文框自己的几何 + 视口高(不然拿到报错也判不出是谁的几何变了)
    assert detail["primary_rect"] == {k: _BottomBarPage.RECT[k] for k in ("x", "y", "w", "h")}
    assert detail["viewport_h"] == _BottomBarPage.RECT["ih"]


# ============ 缺陷 A:图片区 hover 遮罩接管正文框落点(生产实证 2026-08-16/17) ============


class _HoverMaskPage(_TopicPage):
    """图片区 hover 遮罩盖住正文框落点的假页面(生产回执几何的忠实回放)。

    生产失败回执:``point_element_chain = "div.mask hover-mask < div.img-container < … <
    div.img-preview-area"``、``active_tag="body"``、``scrolled_into_view=true``。成因是
    **上一步操作结束时鼠标停在图片区**,该区 hover 遮罩显形并盖住正文框落点;鼠标移开
    遮罩才消(单独传 topics 无前置动作、鼠标不在图片区,故 100% 成功)。

    ``IMG_AREA`` 与 ``MASK`` **是两块几何,不是一块**:前者是遮罩的**触发区**(鼠标停在
    图片区上遮罩才显形),后者是显形后**盖住的范围**,它比触发区大、一直盖到正文框上。
    两者若合成一块,这个假件就自相矛盾:点正文框等于又把鼠标放回触发区,遮罩立刻回来,
    任何修法都赢不了 —— 而生产里"单独传 topics 100% 成功"证明落点本身不在触发区上,
    问题只出在**上一步把鼠标留在了图片区**。

    遮罩盖的是**整个正文框**而不是上半截:盖半截的话往下换一个落点就绕过去了,这个假件
    也就管不住"先把鼠标移开"这条修法 —— 生产里图片区占满上半屏、正文框被推到 y=-173,
    可见区确实是整片被接管的。

    ``sticky=True`` 时鼠标移开遮罩也不消(遮罩探测回读的牙:代码不许"做完动作就当消失")。
    """

    # 版面自上而下:标题框 80..120(中性停靠位)/ 图片区 150..190(触发区)/
    # 正文框 200..320;遮罩显形后从 150 一直盖到 400,把正文框整片接管。
    IMG_AREA = {"x": 0.0, "y": 150.0, "w": 400.0, "h": 40.0}
    MASK = {"x": 0.0, "y": 150.0, "w": 400.0, "h": 250.0}

    def __init__(self, *, sticky=False, **kw):
        super().__init__(**kw)
        self.sticky = sticky
        # 起始鼠标停在图片区(= 遮罩显形),这正是"同传 content+topics"那 24% 的处境
        self.mouse = (200.0, 170.0)

    @staticmethod
    def _in(rect, point):
        x, y = point
        return (rect["x"] <= x <= rect["x"] + rect["w"]
                and rect["y"] <= y <= rect["y"] + rect["h"])

    def mask_shown(self):
        if self.sticky:
            return True
        return self.mouse is not None and self._in(self.IMG_AREA, self.mouse)

    def masks(self):
        return [dict(self.MASK)] if self.mask_shown() else []

    def point_probe(self, pt):
        if pt is None:
            return {"point_element_chain": None, "point_inside_editor": None}
        if self.mask_shown() and self._in(self.MASK, pt):
            # 遮罩在最上层:落点打在它身上,进不了编辑器
            return {"point_element_chain":
                    "div.mask hover-mask < div.img-container < div.img-list < div.img-preview-area",
                    "point_inside_editor": False}
        return super().point_probe(pt)

    def click_topic_at(self, xy):
        if super().point_probe(xy)["point_inside_editor"] and not (
            self.mask_shown() and self._in(self.MASK, xy)
        ):
            self.focus_ok = True
        super().click_topic_at(xy)


def test_hover_mask_blocks_every_candidate_when_mouse_left_on_image_area():
    """缺陷回放(把"挪鼠标"这一步停掉):遮罩盖满正文框,每个候选点复核全不过,整步判败。

    **这条测的是遮罩对「落点复核」的污染**,机制要说清:复核是在鼠标还停在图片区那一刻
    读页面的,自己的鼠标撑起来的遮罩会把一个本来好好的落点读成"被别人占着"。不先挪开
    鼠标,复核越严反而越会把好点全否掉 —— 两件事必须配套上线,所以这里用 monkeypatch 把
    停靠那一步掐掉作对照,而不是只断言"调过 hover 没有"(那种断言是橡皮图章)。
    """
    page = _HoverMaskPage(available={"失眠"}, focus_ok=False)
    human = _Human(page)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(ne, "_park_mouse_off_masks", lambda *_a, **_kw: {})
        out = ne.append_topics(page, human, ["失眠"])

    assert out["status"] == "error"
    detail = out["failed"][0]
    assert detail["reason"] == "content_box_focus_failed"
    assert page.clicked_points == []                    # 复核不过 → 一次都不点
    assert all("hover-mask" in (c["chain"] or "") for c in detail["focus_candidates"])
    assert ne.extract_topics(page.body) == []


def test_parking_mouse_clears_hover_mask_then_topic_gets_attached():
    """核心修复 A:点正文框之前先把鼠标挪到中性位置,遮罩消失,话题照常补上。

    起始态就是生产那 24%:鼠标停在图片区、遮罩盖住正文框。断言是行为级的(话题补上了),
    外加两条过程约束:真发生过一次拟人 hover、且停靠点本身不在遮罩上(停到遮罩上等于
    没挪);末尾回读遮罩确实没了 —— 判据只认回读,不认"动作做过了"。
    """
    page = _HoverMaskPage(available={"失眠"}, focus_ok=False)
    human = _Human(page)

    out = ne.append_topics(page, human, ["失眠"])

    assert out["status"] == "done"
    assert out["in_editor_added"] == ["失眠"]
    assert set(ne.extract_topics(page.body)) == {"失眠"}
    assert human.hovers, "必须先把鼠标拟人挪到中性位置(不是直接点正文框)"
    parked = human.hovers[0][1]
    assert not _HoverMaskPage._in(_HoverMaskPage.MASK, parked), "停靠点不能落在遮罩上"
    assert page.masks() == [], "回读必须确认遮罩真的消失了"


def test_sticky_hover_mask_fails_loud_without_blind_click():
    """遮罩挪不掉时:拒绝盲点,回执把遮罩数与反查链一并带回(不是黑箱失败)。

    "移开鼠标"是修法不是保证 —— 遮罩若因别的原因不消,代码不许"做完动作就当消失"接着
    盲点。判据只认回读:遮罩还在 + 落点复核不过 → 判败,并把证据带回。
    """
    page = _HoverMaskPage(available={"失眠"}, focus_ok=False, sticky=True)
    human = _Human(page)

    out = ne.append_topics(page, human, ["失眠"])

    assert out["status"] == "error"
    detail = out["failed"][0]
    assert detail["reason"] == "content_box_focus_failed"
    assert page.clicked_points == []                    # 复核不过 → 一次都不点
    assert human.typed == []                            # 更不会往虚空里打字
    assert detail["hover_masks_before"] == 1
    assert detail["hover_masks_after"] == 1             # 挪了鼠标遮罩仍在,如实上报
    assert any("hover-mask" in (c["chain"] or "") for c in detail["focus_candidates"])
    assert detail["hover_mask_rects"] == [dict(_HoverMaskPage.MASK)]


def test_hover_mask_probe_unreadable_is_reported_not_assumed_clean():
    """遮罩探测读不出 → 回执写"不知道"(None + probe_error),**不默认"没有遮罩"**。"""

    class _BlindProbePage(_TopicPage):
        def evaluate(self, js, arg=None):
            if "hover-mask" in js:
                raise RuntimeError("probe blew up")
            return super().evaluate(js, arg)

    page = _BlindProbePage(available={"失眠"}, focus_ok=False)

    out = ne.append_topics(page, _Human(page), ["失眠"])

    detail = out["failed"][0]
    assert detail["reason"] == "content_box_focus_failed"
    assert detail["hover_masks_before"] is None         # 不知道就是不知道,不是 0
    assert detail["hover_mask_probe_error"]


def test_unreadable_point_probe_refuses_to_click():
    """落点复核读不出 → 当作"复核不过"拒点(数据缺失不给结论,更不盲点)。"""

    class _BlindPointPage(_TopicPage):
        def point_probe(self, pt):
            return {"point_element_chain": None, "point_inside_editor": None}

    page = _BlindPointPage(available={"失眠"})

    out = ne.append_topics(page, _Human(page), ["失眠"])

    assert out["status"] == "error"
    assert out["failed"][0]["reason"] == "content_box_focus_failed"
    assert page.clicked_points == []
    assert all(c["inside"] is None for c in out["failed"][0]["focus_candidates"])


# ============ 缺陷 B:正文框被挤出视口(号6 794 / 号2 882 矮视口,生产实证) ============


class _OffscreenEditorPage(_TopicPage):
    """正文框被顶出视口上方、可见区还压在图片预览面板底下的假页面。

    几何照抄生产回执:``primary_rect={x:442, y:-173, w:632, h:490}``、``viewport_h=794``
    —— 正文框上沿在视口外 173px,``scrolled_into_view`` 却是 true(旧判据只看"死中心点
    在不在视口内":中心 y=72 确实在视口里,所以一次都没滚,这正是"做了动作就当动作生效"
    的反面教材:动作压根没做,判据还给了绿灯)。

    图片预览面板是**跟着视口的**(视口顶起 400px 那条带),正文框可见的 0..317 整片压在
    它底下 → 换点绕不开,必须真滚一格把正文框拉下来。一次拟人滚动把页面内容下移
    ``SCROLL_STEP``。
    """

    RECT = {"x": 442.0, "y": -173.0, "w": 632.0, "h": 490.0, "ih": 794.0}
    TITLE_RECT = {"x": 442.0, "y": -260.0, "w": 632.0, "h": 40.0, "ih": 794.0}
    PANEL_BOTTOM = 400.0
    SCROLL_STEP = 300.0

    def __init__(self, **kw):
        super().__init__(**kw)
        self.offset = 0.0
        self.focus_ok = False

    def rect(self):
        return {**self.RECT, "y": self.RECT["y"] + self.offset}

    def scroll_by(self, direction):
        super().scroll_by(direction)
        # 向上滚 = 页面内容往下移(被顶出上方的元素回到视口里)
        self.offset += self.SCROLL_STEP if direction == "up" else -self.SCROLL_STEP

    def evaluate(self, js, arg=None):
        if "getBoundingClientRect" in js and "sels" in js:
            base = self.TITLE_RECT if "标题" in arg[0] else self.RECT
            return {**base, "y": base["y"] + self.offset, "sel": arg[0]}
        if "primary_matched" in js:
            got = super().evaluate(js, arg)
            r = self.rect()
            got["primary_rect"] = {k: r[k] for k in ("x", "y", "w", "h")}
            return got
        return super().evaluate(js, arg)

    def point_probe(self, pt):
        if pt is None:
            return {"point_element_chain": None, "point_inside_editor": None}
        x, y = pt
        if y < 0 or y > self.RECT["ih"]:                      # 视口外:elementFromPoint 返回 null
            return {"point_element_chain": None, "point_inside_editor": False}
        if y <= self.PANEL_BOTTOM:                            # 压在跟随视口的图片预览面板底下
            return {"point_element_chain":
                    "div.img-container < div.img-list < div.img-preview-area",
                    "point_inside_editor": False}
        r = self.rect()
        if r["x"] <= x <= r["x"] + r["w"] and r["y"] <= y <= r["y"] + r["h"]:
            return {"point_element_chain": "p < div.tiptap.ProseMirror < div.editor < body",
                    "point_inside_editor": True}
        return {"point_element_chain": "div.page < body", "point_inside_editor": False}

    def click_topic_at(self, xy):
        if self.point_probe(xy)["point_inside_editor"]:
            self.focus_ok = True
        super().click_topic_at(xy)


def test_content_box_out_of_viewport_scrolls_again_then_hits_editor():
    """核心修复 B:落点复核不过时**再滚一格 + 换点**重试,而不是直接判败。

    这条几何下"滚了就当好了"必输:旧判据(死中心在视口内)让代码一次都不滚,而可见区
    整片压在图片面板底下 —— 换点也绕不开,唯一出路是真把正文框拉进视口。
    """
    page = _OffscreenEditorPage(available={"失眠"})
    human = _Human(page)

    out = ne.append_topics(page, human, ["失眠"])

    assert out["status"] == "done"
    assert set(ne.extract_topics(page.body)) == {"失眠"}
    assert "up" in human.scrolls, "正文框被顶到视口上方,必须向上滚把它拉回来"
    # 真点下去的那一下确实落在编辑器里(不是碰巧成功)
    assert page.clicked_points and page.point_probe(
        page.clicked_points[0])["point_inside_editor"] is True


def test_focus_forensics_leaves_point_fields_empty_when_never_clicked(monkeypatch):
    """一次都没点成(正文框定位不到)→ 落点两字段留空,不编造一个坐标去反查。"""
    page = _TopicPage(available={"失眠"})
    monkeypatch.setattr(ne, "_locate", lambda *_a, **_kw: None)      # 全程定位不到正文框

    out = ne.append_topics(page, _Human(page), ["失眠"])

    assert out["status"] == "error"
    detail = out["failed"][0]
    assert detail["reason"] == "content_box_focus_failed"
    assert detail["scrolled_into_view"] is False
    assert detail["point_element_chain"] is None
    assert detail["point_inside_editor"] is None
    assert page.forensics_points == [None]


# ==================== 缺陷1:追加场景(# 粘连话题实体)专项 ====================


def test_fake_models_glued_hash_suppresses_dropdown():
    """夹具自检:本假页面在 # 粘连 chip 时抑制浮层、带空格分隔时弹出。注意这是**夹具的
    探针行为**,不是生产事实——「## 粘连是根因」已被真号复验推翻(空格修复上线后照样败,
    真因=浮层时序/锚定)。留着它只为给下面的分隔符测试装牙:没有它那些测试是橡皮图章。"""
    from app.browser.topic_dropdown import COLLECT_LAYERS_JS

    page = _TopicPage(body="正文 #复杂性创伤[话题]#", available={"失眠"})
    # 无分隔(旧代码 f"#{tag}"):夹具约定抑制浮层(探针行为,非生产根因)
    page.type_into_body("#失眠")
    assert page.evaluate(COLLECT_LAYERS_JS, "失眠")["layers"] == []
    # 有分隔(新代码 f" #{tag}"):浮层弹出、含精确匹配
    page.type_into_body(" #失眠")
    assert page.evaluate(COLLECT_LAYERS_JS, "失眠")["layers"], "补空格分隔就该弹浮层"


def test_append_after_existing_chip_selects_with_separator():
    """追加场景卫生措施:正文末尾是已有话题实体时,append_topics 打头部空格分隔,浮层
    弹出、能选中成实体;原有话题实体无损。空格分隔是**保留的卫生措施不是根因修复**
    (真因=浮层时序,见条件轮询测试);此处只钉住"代码确实打了分隔"不回退。"""
    page = _TopicPage(body="原有正文 #复杂性创伤[话题]#", available={"失眠"})
    human, page = _run(page)
    out = ne.append_topics(page, human, ["失眠"])
    assert out["status"] == "done"
    assert out["in_editor_added"] == ["失眠"]
    assert out["failed"] == []
    assert set(ne.extract_topics(page.body)) == {"复杂性创伤", "失眠"}
    assert human.typed == [" #失眠"]         # 每个话题输入前先打分隔空格


def test_append_after_chip_failure_backspaces_include_separator():
    """追加场景里某词平台没有 → 回删把开头分隔空格一起删净,不留残缺(残缺撑爆 10 上限)。"""
    page = _TopicPage(body="原有正文 #复杂性创伤[话题]#", available=set())
    human, page = _run(page)
    out = ne.append_topics(page, human, ["查无此词"])
    assert out["status"] == "error"
    assert [f["tag"] for f in out["failed"]] == ["查无此词"]
    assert out["failed"][0]["reason"] == "topic_dropdown_not_shown"
    assert page.escapes == 1
    assert page.backspaces == len(" #查无此词")   # 含开头分隔空格,删干净


# ==================== 浮层晚到:条件轮询(RCA 2026-08-09 复验) ====================


def test_append_topics_polls_until_late_dropdown_appears():
    """核心修复:浮层第 3 次采集才挂上,照样补得上 —— 定长单次快照会停在第 1 次就判败。

    牙口在 ``collect_calls == 3``:把轮询改回"等一次看一眼",这条必红(第 1 次看到的是
    空页面,词会被误判成浮层没弹并回删)。
    """
    page = _LateDropdownPage(late_ticks=2, available={"失眠"})
    human, page = _run(page)

    out = ne.append_topics(page, human, ["失眠"])

    assert out["status"] == "done"
    assert out["in_editor_added"] == ["失眠"]
    assert out["failed"] == []
    assert page.collect_calls == 3, "没轮到第 3 tick(单次快照会停在第 1 次)"
    assert set(ne.extract_topics(page.body)) == {"失眠"}
    # 命中即收手:没有多余的空转 tick,也没有多余的回删
    assert page.escapes == 0 and page.backspaces == 0


def test_append_topics_poll_waits_go_through_human_layer():
    """每 tick 的等待一律走拟人层(裸 sleep 是风控特征,本仓禁),且首 tick 等得更久。"""
    page = _LateDropdownPage(late_ticks=2, available={"失眠"})
    human, page = _run(page)

    ne.append_topics(page, human, ["失眠"])

    dropdown_waits = [w for w in human.waits if w[2] == "等待话题下拉"]
    assert len(dropdown_waits) == 3, "轮询的每一 tick 都该经 human.wait 拟人停顿"
    assert dropdown_waits[0][:2] == (1.4, 1.8)                      # 首 tick 从容一点
    assert all(w[:2] == (0.8, 1.2) for w in dropdown_waits[1:])      # 之后短间隔快速复查


def test_append_topics_records_poll_timeline_when_dropdown_never_shows():
    """浮层始终不来 → 失败回执带完整轮询时间线(多 tick),reason 是"浮层没弹"不是"没这词"。

    时间线是真因两候选之间的取证:全程 layers_seen=0 = 浮层真没挂;若哪天回执里
    layers_seen 稳定非 0 而 reason 恒为 not_found,那就是几何锚拒错了(候选 b)。
    """
    page = _LateDropdownPage(late_ticks=None, available={"失眠"})  # 词是有的,只是浮层不弹
    human, page = _run(page)

    out = ne.append_topics(page, human, ["失眠"])

    assert out["status"] == "error"
    detail = out["failed"][0]
    assert detail["reason"] == "topic_dropdown_not_shown"
    timeline = detail["poll_timeline"]
    assert len(timeline) > 1, "只看一眼就放弃 = 轮询没生效"
    assert len(timeline) <= 8, "轮询要有上限,不能无限等下去"
    assert [t["tick"] for t in timeline] == list(range(1, len(timeline) + 1))
    assert all(t["reason"] == "topic_dropdown_not_shown" for t in timeline)
    assert all(t["layers_seen"] == 0 for t in timeline)
    elapsed = [t["elapsed_s"] for t in timeline]
    assert all(isinstance(e, float) for e in elapsed)
    assert elapsed == sorted(elapsed), "elapsed_s 从打完字起算,必须单调不减"
    # 轮询不改回删语义:失败照样 Escape + 连分隔空格删净
    assert page.escapes == 1 and page.backspaces == len(" #失眠")
    assert ne.extract_topics(page.body) == []


def test_poll_timeline_with_items_splits_never_came_from_came_and_rejected():
    """时间线的 ``with_items``:本 tick 页面上有几层带话题选项(不分收下还是拒掉)。

    它是"浮层没来"与"浮层来了被判据拒掉"之间唯一的分水岭 —— 两者的 reason 可以一样、
    ``layers_seen`` 也可能都非 0(页面上常年浮着一堆无关的 absolute 层),只有"带选项的
    层数"能定性。两条断言互为对照,少一条都是假绿。
    """
    # 浮层压根不来:恒 0 → 真凶在"联想内容没回来"那一支
    never = _LateDropdownPage(late_ticks=None, available={"失眠"})
    human, never = _run(never)
    never_timeline = ne.append_topics(never, human, ["失眠"])["failed"][0]["poll_timeline"]
    assert never_timeline and all(t["with_items"] == 0 for t in never_timeline)

    # 浮层带着选项来了、被几何锚拒掉:恒 1 → 真凶是判据不是时序
    rejected = _OutOfColumnLayerPage(available={"失眠"})
    human, rejected = _run(rejected)
    detail = ne.append_topics(rejected, human, ["失眠"])["failed"][0]
    assert detail["reason"] == "topic_dropdown_not_found"
    timeline = detail["poll_timeline"]
    assert timeline and all(t["layers_seen"] == 1 for t in timeline)
    assert all(t["with_items"] == 1 for t in timeline), "带选项的层被拒了却没在时间线里现形"


def test_topic_failure_detail_carries_caret_rect():
    """失败回执带光标矩形:有它 + 浮层 rect + 正文栏 rect,水平错锚与垂直问题才分得开。

    白名单式取键的老坑(``topic_failure_detail`` 不显式列出的键到不了回执),所以这条钉的是
    **端到端**:假页面的采集返回 → 判据 → 回执条目,一路不掉。
    """
    page = _LateDropdownPage(late_ticks=None, available={"失眠"})
    human, page = _run(page)

    detail = ne.append_topics(page, human, ["失眠"])["failed"][0]

    assert detail["caret_rect"] == _TopicPage.CARET


def test_append_topics_poll_budget_is_per_topic_not_shared():
    """逐个话题各等各的:第一个词等满预算失败,第二个词照样有自己的完整轮询窗口。"""
    page = _LateDropdownPage(late_ticks=2, available={"亲密关系"})  # 「查无此词」不在集里
    human, page = _run(page)

    out = ne.append_topics(page, human, ["查无此词", "亲密关系"])

    assert out["status"] == "partially_applied"
    assert out["in_editor_added"] == ["亲密关系"]          # 前一个词等满预算没连坐它
    assert [f["tag"] for f in out["failed"]] == ["查无此词"]
    assert len(out["failed"][0]["poll_timeline"]) > 1


def test_append_topics_empty_to_add_is_skipped():
    """差集为空(全已挂)→ skipped、零动作(编排层据此不点发布)。"""
    page = _TopicPage()
    human, page = _run(page)
    out = ne.append_topics(page, human, [])
    assert out["status"] == "skipped"
    assert out["in_editor_added"] == [] and out["failed"] == []
    assert human.clicks == [] and human.typed == []


# ==================== 编辑内保留:apply_topic_preserve(0.24.14 / DEBT #52) ====================
#
# 语义与上面「补挂话题」**故意不同**:那边失败只是"追加没成功、正文原内容无损",故不连坐;
# 这边失败意味着"这次编辑会让笔记真丢掉本来就有的话题",与删错图同族 —— 判败就得让编排层
# 整单弃提交。所以这一组的牙全在两处:**判败时一个字都没打**,以及**判据是回读不是点选**。


class _UnreadableBodyPage(_TopicPage):
    """正文回读不出的假页面(``read_body_value`` → None)。

    存在的理由是"读不出 ≠ 没有":正文读不回来时若把它当成"正文里没有话题",保留步会算出
    一份错的差集、或干脆判「都挂上了」——这两条都会让笔记静默丢话题。
    """

    def evaluate(self, js, arg=None):
        # 判别条件按 JS 正文认(与父类同款):``innerText`` 只出现在 _BODY_READ_JS 里,
        # 而 "contenteditable" 在正文只读、几何定位两段 JS 里都有,拿它分不开
        if "innerText" in js:                              # read_body_value
            raise RuntimeError("正文框句柄脱离 DOM")
        return super().evaluate(js, arg)


def test_preserve_remounts_dropped_topics_and_confirms_by_readback():
    """正文替换冲掉的旧话题逐个挂回去 → done,且判据是**回读到实体**不是"点选返回成功"。"""
    page = _TopicPage(body="新正文", available={"失眠", "焦虑"})
    human = _Human(page)

    out = ne.apply_topic_preserve(page, human, ["失眠", "焦虑"])

    assert out["status"] == "done"
    assert out["requested"] == ["失眠", "焦虑"]
    assert out["in_editor_added"] == ["失眠", "焦虑"]
    assert out["missing"] == []
    # 真挂成了实体(回读得出),而不是留了一串字面文本
    assert set(ne.extract_topics(page.body)) == {"失眠", "焦虑"}
    # 重挂之后的正文回读带回来(编排层拿它当"活动注入了什么"的差值基线)
    assert out["body_read_back"] == page.body


def test_preserve_one_topic_lost_fails_the_whole_step():
    """有一个挂不回去 → 整步判败并点名是哪个(编排层据此弃提交,不是"少一个也算成")。"""
    page = _TopicPage(body="新正文", available={"失眠"})   # 「焦虑」下拉不命中
    human = _Human(page)

    out = ne.apply_topic_preserve(page, human, ["失眠", "焦虑"])

    assert out["status"] == "error"
    assert out["reason"].startswith("topic_preserve_not_remounted:")
    assert "焦虑" in out["reason"]
    assert out["missing"] == ["焦虑"]
    # 不连坐:挂上的那个如实记账;逐个成因由 append_topics 的明细带出
    assert out["in_editor_added"] == ["失眠"]
    assert [f["tag"] for f in out["failed"]] == ["焦虑"]


def test_preserve_over_body_limit_types_nothing_at_all():
    """正文顶到天花板、旧话题装不回去 → **一个字都不打**就判败(判据先于破坏)。"""
    page = _TopicPage(body="字" * 995, available={"失眠"})
    human = _Human(page)

    out = ne.apply_topic_preserve(page, human, ["失眠"])

    assert out["status"] == "error"
    assert out["reason"].startswith("topic_preserve_body_limit_exceeded:")
    assert human.typed == [] and human.clicks == [], "判败路径不许在正文里留任何痕迹"
    assert [d["tag"] for d in out["over_limit"]] == ["失眠"]


def test_preserve_over_topic_cap_types_nothing_at_all():
    """新正文自己写满了话题名额 → 旧实体挂不回去,同样零点击判败。"""
    page = _TopicPage(body="新正文 " + " ".join(f"#新{i}[话题]#" for i in range(10)),
                      available={"失眠"})
    human = _Human(page)

    out = ne.apply_topic_preserve(page, human, ["失眠"])

    assert out["status"] == "error"
    assert out["reason"].startswith("topic_preserve_over_cap:")
    assert out["truncated"] == ["失眠"]
    assert human.typed == [] and human.clicks == []


def test_preserve_topic_already_in_body_is_not_remounted_twice():
    """保留话题已经在正文里(中段标记没被剥)→ 不重复挂,零点击,仍判 done。"""
    page = _TopicPage(body="新正文 #失眠[话题]# 还有后文", available={"失眠"})
    human = _Human(page)

    out = ne.apply_topic_preserve(page, human, ["失眠"])

    assert out["status"] == "done"
    assert out["in_editor_added"] == []
    assert human.typed == [], "已经在正文里的话题不该再打一遍"


def test_preserve_empty_list_is_skipped_with_zero_actions():
    """没有要保留的话题 → skipped,连正文都不读(旧行为兼容的那条路)。"""
    page = _TopicPage(body="新正文")
    human = _Human(page)

    out = ne.apply_topic_preserve(page, human, [])

    assert out["status"] == "skipped"
    assert human.typed == [] and human.clicks == []


def test_preserve_unreadable_body_says_unknown_not_absent():
    """正文读不出 → 判败,且理由写明是**读不出**不是"正文里没有"(读不出≠观测到没有)。"""
    page = _UnreadableBodyPage(body="新正文", available={"失眠"})
    human = _Human(page)

    out = ne.apply_topic_preserve(page, human, ["失眠"])

    assert out["status"] == "error"
    assert out["reason"].startswith("topic_preserve_body_unreadable:")
    assert "读不出不等于" in out["reason"]
    # "不知道"用 None 表达,不用空列表冒充"确认没有"
    assert out["missing"] is None
    assert human.typed == []


def test_preserve_dedups_and_keeps_old_entities_first():
    """旧实体在前、尾部剥下来的在后,重复的只挂一次(去重保序)。"""
    page = _TopicPage(body="新正文", available={"失眠", "焦虑", "热线"})
    human = _Human(page)

    out = ne.apply_topic_preserve(page, human, ["失眠", "焦虑", "#失眠", "热线"])

    assert out["requested"] == ["失眠", "焦虑", "热线"]
    assert out["in_editor_added"] == ["失眠", "焦虑", "热线"]
    assert out["status"] == "done"


# ---------- 「编辑不许变长」在保留步的精确恢复(0.24.14 收紧,lead 裁决) ----------
#
# 0.23.2 文档化的不变量:编辑只许把笔记改短、不许改长。正文步的闸量的是**剥完尾部标记的
# 正文**,重挂回去的实体不在它账里 —— 不在保留步补这一判,最终正文就能比上限长出"被保留
# 话题的总字数"。L0 本来就含着这些实体的字数,所以放回去**恰好**装得下:判据是精确的,
# 不是保守估计,下面三条钉的就是"精确"这两个字。


def test_preserve_exactly_at_no_growth_limit_passes():
    """剥后正文 + 保留实体投影**恰好等于** max(900, L0) → 放行(精确,不留保守余量)。

    这是最要紧的一条:判据要是保守一格,存量长笔记的旧话题就永远挂不回去,
    而"挂不回去"= 整单弃提交 = 这篇笔记从此改不动了。
    """
    # " #失眠[话题]#" = 9 字(名字 2 + 7)
    body = "字" * 951
    page = _TopicPage(body=body, available={"失眠"})
    human = _Human(page)

    out = ne.apply_topic_preserve(page, human, ["失眠"], effective_limit=960)

    assert out["status"] == "done", out.get("reason")
    assert out["in_editor_added"] == ["失眠"]


def test_preserve_one_char_over_no_growth_limit_is_rejected():
    """超出 max(900, L0) **一个字**就拒,且点名撞的是「不变长」上限而不是平台硬顶。"""
    body = "字" * 952                      # 952 + 9 = 961 > 960
    page = _TopicPage(body=body, available={"失眠"})
    human = _Human(page)

    out = ne.apply_topic_preserve(page, human, ["失眠"], effective_limit=960)

    assert out["status"] == "error"
    assert out["reason"].startswith("topic_preserve_body_limit_exceeded:")
    # 两支处置不同,回执必须分得开(撞不变长 = 新正文再改短;撞平台硬顶 = 老口径)
    assert "不变长" in out["reason"]
    assert "平台硬天花板" not in out["reason"]
    assert out["over_limit"][0]["limit"] == 960
    assert out["over_limit"][0]["projected_length"] == 961
    assert human.typed == [] and human.clicks == [], "判败路径一个字都不许打"


def test_preserve_short_note_limit_floors_at_900():
    """L0 < 900 时闸按 900 走(下界不塌):短笔记的旧话题照样挂得回去。"""
    # L0 只有 20 字的短笔记 → effective_limit = max(900, 20) = 900
    body = "字" * 300
    page = _TopicPage(body=body, available={"失眠"})
    human = _Human(page)

    out = ne.apply_topic_preserve(page, human, ["失眠"], effective_limit=900)

    assert out["status"] == "done", out.get("reason")
    assert out["in_editor_added"] == ["失眠"]

    # 同一条闸在 900 边界上照样有牙:892 + 9 = 901 > 900
    page2 = _TopicPage(body="字" * 892, available={"失眠"})
    out2 = ne.apply_topic_preserve(page2, _Human(page2), ["失眠"], effective_limit=900)
    assert out2["status"] == "error"
    assert "不变长" in out2["reason"]


def test_preserve_platform_hard_cap_still_binds_above_the_note_limit():
    """存量超长笔记(L0 > 1000)→ 闸口回落平台硬顶,文案走老口径不提"不变长"。"""
    page = _TopicPage(body="字" * 995, available={"失眠"})
    human = _Human(page)

    # 这篇的不变长上限 1200 比平台硬顶 1000 还松 → 闸口该取小者 1000
    out = ne.apply_topic_preserve(page, human, ["失眠"], effective_limit=1200)

    assert out["status"] == "error"
    assert out["reason"].startswith("topic_preserve_body_limit_exceeded:")
    assert "平台硬天花板" in out["reason"] and "不变长" not in out["reason"]
    assert out["over_limit"][0]["limit"] == ne.XHS_ABS_BODY_LIMIT


def test_preserve_without_limit_only_checks_platform_cap():
    """不给 effective_limit(老调用方直接调本函数)→ 只判平台硬顶,行为不变。"""
    page = _TopicPage(body="字" * 500, available={"失眠"})
    human = _Human(page)

    out = ne.apply_topic_preserve(page, human, ["失眠"])

    # 500 字远超 max(900,…) 之外的任何"不变长"想象,但没给尺子就不判它
    assert out["status"] == "done"
