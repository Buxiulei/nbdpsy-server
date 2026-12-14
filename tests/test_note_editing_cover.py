"""已发布笔记改封面(更新页「设置封面」**弹窗**链)的浏览器层 + REST 契约测试。

真号取证(账号2 视频笔记 6a1e76f9…,2026-08-08,data/scene_captures/edit_cover/)锁定的
操作面与本文件断言一一对应:

- 更新页封面区 ``.publish-page-content-cover``,缩略图 ``.cover .default.column``,
  悬停才显的浮层 ``.operator``(class 带 ``noCover`` = 当前用的是平台默认首帧);
- 入口是浮层里的 ``.operator .text``「修改封面」,**按实测矩形中心坐标点**(它与
  「遇到问题?」矩形重叠,element.click() 会撞 tooltip 覆盖区);
- 点开后是 ``.d-modal``(标题「设置封面」),默认停在「截取封面」tab —— **图片 file
  input 懒挂载在「上传封面」tab 里**,不切过去就永远报"没有 file input"(phase-1 就
  卡在这);切过去后 ``input.upload-input[type=file]`` 才存在,``.btn-confirm``「确定」
  选图前带 disabled。

覆盖:

- 幂等:已有自定义封面(``.operator`` 没有 noCover)→ ``skipped`` **零点击**;这次只请求
  改封面时**一次发布都不点**;
- 红线:全程不点「智能推荐封面」/「PK封面」/「优质封面示例」/「遇到问题?」,
  也不动标题/正文/话题/组件/可见性;
- 上传通过文件选择器完成，选择器不可用时关闭弹窗，不得直接给隐藏控件赋值。
- 弹窗必收尾:每条失败路径都要把弹窗关掉(2026-08-02 引用弹窗盖住发布按钮同型事故);
- 回读判据是**封面区真变了**(背景图指纹变化 / noCover 消失),不是"点了就成功";
- REST:``cover`` 只对视频笔记有效(图文 → 422)、扩展名 + 存在性校验、单独给它也构成
  一次有效请求、payload 带得出去、manifest 字段级不漂移。
"""

import json
from datetime import datetime
from pathlib import Path

import pytest
from sqlalchemy import func, select

import app.browser.note_components as bnc
import app.core.db as db_module
from app.models.browser_job import BrowserJob
from app.models.published_note import PublishedNote
from app.services import note_components
from tests.rest_helpers import ADMIN_KEY, bearer, rest_client, seed_account
from tests.test_note_components import (  # noqa: F401 — wired 是跨模块复用的 fixture
    Editor,
    _wire,
    wired,
)

_COOKIES = [{"name": "a1", "value": "x", "domain": ".xiaohongshu.com"}]
_NOTE = "6a1e76f90000000008025984"
# 红线控件:出现在任何一次点击 reason / 文案里就是事故
_FORBIDDEN_TEXTS = ("智能推荐封面", "PK封面", "优质封面示例", "遇到问题")


# ---------------- 测试替身:只建模封面那一块的假更新页 ----------------


class _El:
    """假元素:被测代码真用到的能力(文案 / class / 矩形 / 子查询 / 点击 / 灌文件)。"""

    def __init__(self, text="", *, cls=None, disabled=False, on_click=None,
                 children=None, on_files=None, box=None):
        self._text = text
        self._cls = cls
        self._disabled = disabled
        self.on_click = on_click
        self.on_files = on_files
        self._children = children or {}
        self._box = box or {"x": 400.0, "y": 420.0, "width": 56.0, "height": 22.0}

    def inner_text(self):
        return self._text

    def is_visible(self):
        return True

    def get_attribute(self, name):
        if name == "class":
            return self._cls
        if name == "disabled":
            return "" if self._disabled else None
        return None

    def bounding_box(self):
        return dict(self._box)

    def evaluate(self, _js):
        return "<div class='publish-page-content-cover'>假封面区</div>"

    def query_selector(self, sel):
        hits = self._children.get(sel) or []
        return hits[0] if hits else None

    def query_selector_all(self, sel):
        return list(self._children.get(sel) or [])


@pytest.fixture(autouse=True)
def _cover_chooser(monkeypatch):
    def choose_files(page, human, file_input, paths):
        assert file_input.get_attribute("class") == "upload-input"
        file_input.on_files(paths)

    monkeypatch.setattr(bnc, "choose_files", choose_files)


class _Human:
    """假拟人层:记录每一次点击/悬停(供"不该点的一次都没点"断言),并触发副作用。"""

    def __init__(self, _page=None):
        self.clicks = []
        self.hovers = []

    def wait(self, *_a, **_kw):
        pass

    def hover(self, target, *, reason="", **_kw):
        self.hovers.append(reason)

    def click(self, target, *, reason="", **_kw):
        text = target.inner_text() if hasattr(target, "inner_text") else str(target)
        self.clicks.append((reason, text))
        if hasattr(target, "on_click") and target.on_click:
            target.on_click()


class _Clock:
    """假时钟:只由假页面的 ``wait_for_timeout`` 推进,一秒都不真等。"""

    def __init__(self):
        self.now = 0.0


class _FakeTime:
    """喂给 ``bnc.time`` 的替身,让被测代码的窗口判定读假时钟。"""

    def __init__(self, clock):
        self._clock = clock

    def monotonic(self):
        return self._clock.now

    def sleep(self, seconds):
        self._clock.now += seconds


class CoverPage:
    """假更新页(只管封面):缩略图 → 浮层 → 设置封面弹窗 → 上传 tab → 确定。

    每个可配的坏行为都对应一条真实风险,不是凑数:``operator_absent``=浮层没唤出;
    ``upload_tab_absent``=平台改版删了 tab;``file_input_absent``=切了 tab 仍没挂载;
    ``confirm_never_enables``=图片没被平台接受(确定一直禁用);``modal_never_closes``=
    点了确定弹窗不走(它会盖住发布按钮);``preview_unchanged``=弹窗关了但封面没换;
    ``settle_after_s``/``never_settles``=点确定后平台先停在「封面上传中」「智能推荐封面
    生成中」的过渡态(指纹此时还没换),多少秒后才收敛 / 永远不收敛。

    过渡态那两个参数配 ``clock``(假时钟,只由 ``wait_for_timeout`` 推进)一起用:被测
    代码的窗口判定走 ``time.monotonic``,测里把 ``bnc.time`` 换成读这个时钟的替身,就能
    按真实秒数(10s 回读窗口 / 90s 收敛窗口)断言时序,而一秒都不真等。
    """

    def __init__(self, *, no_cover=True, fingerprint="cdn/frame-0",
                 section_absent=False, state_unreadable=False, thumb_absent=False,
                 operator_absent=False, modal_never_opens=False,
                 upload_tab_absent=False, file_input_absent=False,
                 confirm_never_enables=False, modal_never_closes=False,
                 preview_unchanged=False, settle_after_s=0.0, never_settles=False,
                 recommend_spins_forever=False, nocover_clears_early=False,
                 state_unreadable_after_confirm=False, entry_rect_ready_after_s=0.0,
                 platform_writes_at_s=0.0, state_ready_after_s=0.0):
        self.no_cover = no_cover
        self.fingerprint = fingerprint
        self.section_absent = section_absent
        self.state_unreadable = state_unreadable
        self.thumb_absent = thumb_absent
        self.operator_absent = operator_absent
        self.modal_never_opens = modal_never_opens
        self.upload_tab_absent = upload_tab_absent
        self.file_input_absent = file_input_absent
        self.confirm_never_enables = confirm_never_enables
        self.modal_never_closes = modal_never_closes
        self.preview_unchanged = preview_unchanged
        self.settle_after_s = settle_after_s
        self.never_settles = never_settles
        # 平台自家「智能推荐封面生成中」的转圈,与我们的上传互不相干且可能永不收敛
        # (job eb2602e7,2026-08-19 咪问首发:空转超过整个 90s 窗口)
        self.recommend_spins_forever = recommend_spins_forever
        # 「修改封面」入口的矩形要多少秒后才量得到(job f3caddce:发布后紧跟补救,
        # 入口在、矩形量出 {});0 = 一直量得到
        self.entry_rect_ready_after_s = entry_rect_ready_after_s
        # 平台在收图瞬间就先摘掉服务端态 noCover(注释自认「会不会当场摘掉没取证过」的
        # 那种可能行为):指纹还没变、图还在传,辅助信号先翻了
        self.nocover_clears_early = nocover_clears_early
        # 确认后封面区现状整窗读不出(.operator 判据取不到):「判不出」必须报「不知道」,
        # 不许谎报成「没变」
        self.state_unreadable_after_confirm = state_unreadable_after_confirm
        # 平台自家的首帧/推荐封面生成器:一个在我们编辑期间**一直在跑的第三方异步写手**。
        # 到点了往还空着的封面区填**它自己**那张图(noCover 不动 —— 平台首帧仍是平台首帧)。
        # 这正是 P0 假 done 的来源:拿分钟前那个空基线去比,它写的图会被读成"我们换上了"。
        self.platform_writes_at_s = platform_writes_at_s
        # 现状读晚挂载:T 之前封面区状态一律读不出(视频刚转码完那一刻的实况候选)
        self.state_ready_after_s = state_ready_after_s
        self._confirmed = False

        self.modal_open = False
        self.upload_tab_active = False
        self.chosen_files = []
        self.cancelled = 0
        self.clock = _Clock()
        self._settle_at = None

    # ---- 过渡态(封面上传中 / 智能推荐封面生成中)----

    def _platform_writer(self):
        """到点就把**平台自己**那张首帧填进空着的封面区(只填空,不覆盖已有指纹)。"""
        if (self.platform_writes_at_s and self.clock.now >= self.platform_writes_at_s
                and not self.fingerprint):
            self.fingerprint = "cdn/platform-frame-0"

    def _in_transition(self):
        """还停在平台过渡态吗;到点了就当场收敛(指纹换成自定义图)。"""
        if self._settle_at is None and not self.never_settles:
            return False
        if self.never_settles:
            return True
        if self.clock.now < self._settle_at:
            return True
        self._settle_at = None
        self.no_cover = False
        self.fingerprint = "cdn/custom-1"
        return False

    # ---- 点击副作用 ----

    def _open_modal(self):
        if not self.modal_never_opens:
            self.modal_open = True
            self.upload_tab_active = False

    def _switch_upload_tab(self):
        self.upload_tab_active = True

    def _choose_files(self, paths):
        self.chosen_files = list(paths)

    def _confirm(self):
        if self.confirm_never_enables or not self.chosen_files:
            return          # 禁用态的按钮点了也没用
        if self.modal_never_closes:
            return
        self.modal_open = False
        self._confirmed = True
        if self.nocover_clears_early:
            self.no_cover = False                   # 服务端态先翻,指纹按各自节奏走
        if self.preview_unchanged:
            return
        if self.never_settles:
            return                                  # 过渡态永不收敛,指纹一直是旧的
        if self.settle_after_s:
            self._settle_at = self.clock.now + self.settle_after_s
            return                                  # 先进过渡态,到点才换指纹
        self.no_cover = False
        self.fingerprint = "cdn/custom-1"

    def _cancel(self):
        self.cancelled += 1
        self.modal_open = False

    def _boom(self, label):
        raise AssertionError(f"点到了封面红线控件「{label}」——绝对禁止")

    # ---- page 接口 ----

    def wait_for_timeout(self, ms):
        self.clock.now += (ms or 0) / 1000.0

    def evaluate(self, js, _arg=None):
        if "noCover" in js:
            if self.section_absent or self.state_unreadable:
                return None
            if self.state_ready_after_s and self.clock.now < self.state_ready_after_s:
                return None
            if self.state_unreadable_after_confirm and self._confirmed:
                return None
            self._in_transition()
            self._platform_writer()
            return {"no_cover": self.no_cover, "fingerprint": self.fingerprint}
        return None

    def _modal_el(self):
        confirm = _El(
            "确定", cls="d-button btn-confirm" + ("" if self.chosen_files else " disabled"),
            disabled=not self.chosen_files or self.confirm_never_enables,
            on_click=self._confirm,
        )
        tabs = [_El("截取封面", on_click=lambda: None)]
        if not self.upload_tab_absent:
            tabs.append(_El("上传封面", on_click=self._switch_upload_tab))
        children = {
            bnc._COVER_MODAL_TAB: tabs,
            bnc._COVER_MODAL_CONFIRM: [confirm],
            bnc._COVER_MODAL_CANCEL: [_El("取消", cls="cancelBtn", on_click=self._cancel)],
            bnc._COVER_MODAL_FILE_INPUT: (
                [] if (self.file_input_absent or not self.upload_tab_active)
                else [_El("", cls="upload-input", on_files=self._choose_files)]
            ),
        }
        return _El("设置封面 截取封面 上传封面 取消 确定", children=children)

    def query_selector(self, sel):
        hits = self.query_selector_all(sel)
        return hits[0] if hits else None

    def query_selector_all(self, sel):
        if sel == bnc._COVER_SECTION:
            if self.section_absent:
                return []
            # 真号取证的区文案:静态的「智能推荐封面」一直在,过渡态才多出后面两句
            text = "设置封面 PK封面 默认截取第一帧作为封面 智能推荐封面"
            if self._in_transition():
                text += " 封面上传中 智能推荐封面生成中，请稍等"
            elif self.recommend_spins_forever:
                # 只有平台的推荐生成器在转,「封面上传中」不在场(咪问首发的实况文案形态)
                text += " 智能推荐封面生成中，请稍等 封面效果评估通过，未发现封面质量问题"
            return [_El(text)]
        if sel in bnc._COVER_THUMB_CANDIDATES:
            if self.section_absent or self.thumb_absent:
                return []
            return [_El("", box={"x": 400.0, "y": 300.0, "width": 112.0, "height": 150.0})]
        if sel == bnc._COVER_OPERATOR_TEXT:
            if self.section_absent or self.operator_absent:
                return []
            box = None
            if self.entry_rect_ready_after_s and self.clock.now < self.entry_rect_ready_after_s:
                box = {"x": 0.0, "y": 0.0, "width": 0.0, "height": 0.0}
            return [_El("修改封面", on_click=self._open_modal, box=box)]
        if sel == bnc._COVER_MODAL:
            return [self._modal_el()] if self.modal_open else []
        if sel in ("智能推荐封面", "PK封面"):
            return [_El(sel, on_click=lambda s=sel: self._boom(s))]
        return []


@pytest.fixture(autouse=True)
def _fast_cover_windows(monkeypatch):
    """替身的 ``wait_for_timeout`` 是空转,轮询窗口按真实秒走会白烧 CPU;测里压到毫秒级。

    逻辑一个字不变,只缩窗口 —— 三条超时用例(确定不解禁 / 弹窗不关 / 预览不变)本来
    要空转 50 秒。
    """
    for name in (
        "_COVER_OPERATOR_TIMEOUT_S", "_COVER_MODAL_OPEN_TIMEOUT_S",
        "_COVER_INPUT_TIMEOUT_S", "_COVER_CONFIRM_TIMEOUT_S",
        "_COVER_MODAL_CLOSE_TIMEOUT_S", "_COVER_SETTLE_TIMEOUT_S",
        "_COVER_ENTRY_SETTLE_TIMEOUT_S",
    ):
        monkeypatch.setattr(bnc, name, 0.4)


def _apply(page, *, context="update", **_kw):
    human = _Human()
    outcome = bnc.apply_cover_change(page, human, "/tmp/cover.png", context=context)
    return outcome, human


def _assert_no_forbidden_click(human):
    blob = " ".join(f"{r} {t}" for r, t in human.clicks)
    for word in _FORBIDDEN_TEXTS:
        assert word not in blob, f"点到了红线控件「{word}」:{human.clicks}"


# ---------------- 发布语境(context="publish",0.24.16)----------------
#
# 同一条弹窗链,0.24.16 起发布页也走它(发布页原来那条内联链 30 天 43/43 全 error,
# 白封面直接上线,已删)。**链路一字不差,只有开头那道现状判据的语义按语境分叉**:
# 更新页的"已是自定义封面"是幂等命中(skipped 零点击),而发布页的笔记还没发出去,
# 不可能已有自定义封面 —— 同一个读数在那里只说明判据不可信,必须 fail-loud。
#
# ⚠️ 本节全部是**离线假件**上的性质验证。发布页封面区的真实 DOM 在停发窗口取不到,
# 假件复刻的是**更新页**的取证结构;发布页与它同构只是推断(同一个 SPA、同一个
# .publish-page-content-cover 组件),首验留给恢复发布后的第一天。


def test_publish_context_happy_path_is_the_same_chain():
    """发布语境的成功路径与更新页**同一条链**:切 tab → 灌文件 → 确定 → 回读指纹。"""
    page = CoverPage()
    outcome, human = _apply(page, context="publish")

    assert outcome["status"] == "done", outcome
    assert page.chosen_files == ["/tmp/cover.png"]
    assert page.upload_tab_active is True
    assert page.modal_open is False
    assert human.hovers, "没悬停缩略图,浮层根本不会出现"
    _assert_no_forbidden_click(human)


def test_publish_context_never_skips_on_already_custom():
    """发布页读出「已是自定义封面」→ **error 弃发**,绝不是 skipped。

    这是白封面事故的正面防线:新笔记不可能已有自定义封面,这个读数只说明 noCover 判据
    在发布页不是我们以为的含义(或读到的不是那个 .operator)。判成 skipped 会让调用方
    以为封面已就位而照常发布 —— 产出的正是素脸笔记。
    """
    page = CoverPage(no_cover=False, fingerprint="cdn/frame-0")
    outcome, human = _apply(page, context="publish")

    assert outcome["status"] == "error", outcome
    assert "cover_state_unexpected_custom" in outcome["reason"]
    assert human.clicks == [], "判不出就不动手,一次点击都不该发"
    # 多种解释并列且**名单不封口**:不许把其中一种写成主叙述,也不许拿"就这两种"装穷举
    assert "三种解释" in outcome["reason"] and "名单不封口" in outcome["reason"]
    assert "瞬时读数" in outcome["reason"], "漏了「平台正在生成推荐封面」这条可自愈的解释"


def test_update_context_still_skips_on_already_custom():
    """同一读数在更新语境仍是幂等 skipped —— 语境分叉不许溢出到编辑路径。"""
    page = CoverPage(no_cover=False, fingerprint="cdn/custom-0")
    outcome, human = _apply(page, context="update")

    assert outcome["status"] == "skipped", outcome
    assert human.clicks == []


def test_publish_context_unreadable_state_names_the_publish_page():
    """发布语境读不出现状 → 仍是 cover_state_unreadable,但文案点名**发布页**。

    页面名不是装饰:两条路径的处置完全相反(更新页失败不阻断其余组件,发布页失败整单
    弃发),回执里点错页面会把排查引到另一条链上去。
    """
    page = CoverPage(state_unreadable=True)
    outcome, human = _apply(page, context="publish")

    assert outcome["status"] == "error"
    assert "cover_state_unreadable" in outcome["reason"]
    assert "发布页" in outcome["reason"] and "更新页" not in outcome["reason"]
    assert human.clicks == []


def test_publish_context_missing_section_hint_drops_the_image_note_guess():
    """发布语境下封面区不在 → 提示里**不许**再猜"这篇多半不是视频笔记"。

    本步只在视频任务上跑(调用方 sync_client 的 ``video_path and cover_path`` 闸),
    那条解释在这里是不可能事件;照抄更新页的措辞等于把排查往一个已被排除的方向指。
    """
    page = CoverPage(section_absent=True)
    outcome, _human = _apply(page, context="publish")

    assert outcome["status"] == "error"
    assert "cover_section_not_found" in outcome["reason"]
    assert "发布页" in outcome["reason"]
    assert "不是视频笔记」这条解释不适用" in outcome["reason"]


def test_unknown_context_raises_instead_of_falling_back():
    """context 写错 → **KeyError**,不许静默回落成"更新页"。

    静默回落的代价是:发布路径拿到更新页的语义(已是自定义 → skipped 放行),白封面
    原路复发,而回执一切正常。
    """
    page = CoverPage()
    with pytest.raises(KeyError):
        _apply(page, context="publlsh")


# ---------------- 发布语境的两道时序闸(0.24.16 审查批必修)----------------
#
# 这两条闸都在回答同一个问题:**平台自己也在往这块区域写东西**,而我们的判据是"变了没"。
# 一个第三方异步写手 + 一把分钟宽的尺子 = 它写的东西会被算到我们头上。


def test_old_baseline_rule_would_call_platform_frame_a_success():
    """先把这颗牙咬人的样子钉下来:**旧判据(不要求基线)会把平台首帧判成"换上了"**。

    发布页 step6.4 跑在视频刚转码完那一刻,平台自动首帧可能还没画出来 → 基线指纹是空串。
    随后 90s 收敛窗口里平台自己把首帧写进去,`'' → 首帧URL` 在旧判据下就是"变了" → done →
    step7 照点 → **白封面配全绿回执**。新判据要求"有基线才比得了"。
    """
    empty_baseline = {"no_cover": True, "fingerprint": ""}
    platform_wrote = {"no_cover": True, "fingerprint": "cdn/platform-frame-0"}

    assert bnc._cover_changed(empty_baseline, platform_wrote) is True, (
        "旧判据必须在这组读数上判 True —— 否则这条测试没在测任何东西"
    )
    assert bnc._cover_changed(
        empty_baseline, platform_wrote, require_baseline_fingerprint=True) is False
    # 有基线时照常认变化(新规则不能把正常成功一起误杀)
    assert bnc._cover_changed(
        {"no_cover": True, "fingerprint": "cdn/frame-0"},
        {"no_cover": True, "fingerprint": "cdn/custom-1"},
        require_baseline_fingerprint=True) is True


def test_publish_empty_baseline_plus_platform_first_frame_is_not_done(monkeypatch):
    """空基线 + 平台首帧在收敛窗口内落地 → **不得 done**(整条链上验一遍)。

    我们自己那张图没换上(preview_unchanged),窗口里变的只有平台写的那张。旧逻辑必绿、
    新逻辑必红 —— 这就是 P0 的复现用例。
    """
    page = CoverPage(fingerprint="", preview_unchanged=True, platform_writes_at_s=0.2)
    monkeypatch.setattr(bnc, "time", _FakeTime(page.clock))
    outcome, _human = _apply(page, context="publish")

    assert page.fingerprint == "cdn/platform-frame-0", (
        "平台写手没在窗口内落地,这条用例没复现出 P0 的现场"
    )
    assert outcome["status"] == "error", outcome
    assert outcome["reason"].startswith("cover_preview_unchanged:")


def test_publish_rereads_baseline_right_before_confirm(monkeypatch):
    """点确定**前**重读基线:比对用的是秒前那个,不是分钟前那个。

    构造:开局基线是空串;等「修改封面」矩形就位的那段时间里平台把首帧写了进去;等我们
    点确定时,真正该比的基线已经是平台那张图。回执两个基线都给 —— 只报一个的话,首验时
    分不清"平台在我们编辑期间写了首帧"还是"我们的图没上去"。
    """
    page = CoverPage(fingerprint="", preview_unchanged=True,
                     platform_writes_at_s=0.5, entry_rect_ready_after_s=1.0)
    monkeypatch.setattr(bnc, "time", _FakeTime(page.clock))
    outcome, _human = _apply(page, context="publish")

    observed = outcome["observed"]
    assert observed["fingerprint_before"] == "", "开局基线应当是空串"
    assert observed["fingerprint_settle_baseline"] == "cdn/platform-frame-0", (
        "点确定前没重读基线 —— 比对窗口还是分钟级的"
    )
    assert outcome["status"] == "error"
    assert "比对基线" in outcome["reason"]


def test_publish_normal_success_still_done_after_recompression(monkeypatch):
    """压窗之后正常成功仍然是 done(新闸不许把好单一起误杀)。"""
    page = CoverPage()
    monkeypatch.setattr(bnc, "time", _FakeTime(page.clock))
    outcome, human = _apply(page, context="publish")

    assert outcome["status"] == "done", outcome
    assert outcome["fingerprint_before"] == "cdn/frame-0"
    assert outcome["fingerprint_settle_baseline"] == "cdn/frame-0"
    assert outcome["fingerprint_after"] == "cdn/custom-1"
    _assert_no_forbidden_click(human)


def test_update_context_keeps_the_old_baseline_rule(monkeypatch):
    """更新语境**不收紧**:空基线 + 指纹变化仍判 done(这条是刻意的,不是漏改)。

    两点理由:①这条路径有连续生产绿单,而"空基线"在那里的成因不同(笔记已发布、封面
    早就画好了,读出空串是读失败而不是"还没画");②更新链在**提交之后还有一道独立回读**
    (`_cover_verified`),这里判错了那边还能兜住,而发布链没有第二道 —— 窗口一关就没了。
    要改它得先有更新页的取证,不是顺手对齐。
    """
    page = CoverPage(fingerprint="", platform_writes_at_s=0.2)
    monkeypatch.setattr(bnc, "time", _FakeTime(page.clock))
    outcome, _human = _apply(page, context="update")

    assert outcome["status"] == "done", outcome
    assert "fingerprint_settle_baseline" not in outcome, (
        "更新语境不该多出发布语境专用的回执字段"
    )


def test_publish_baseline_read_survives_late_mount(monkeypatch):
    """现状读**晚挂载**:首读 None、二读正常 → 照常往下走,不判结构问题。

    step6.4 跑在视频刚转码完那一刻,封面区/浮层/noCover 三样都可能还没挂上。一枪定生死
    的话,三次退避重试**每次都撞同一个确定性时点** —— 那是系统性 100% 全败,还要每篇烧
    4 轮真号会话。
    """
    page = CoverPage(state_ready_after_s=0.2)
    monkeypatch.setattr(bnc, "time", _FakeTime(page.clock))
    outcome, human = _apply(page, context="publish")

    assert outcome["status"] == "done", outcome
    assert page.clock.now > 0, "根本没等就成功了,这条用例没验到轮询"
    _assert_no_forbidden_click(human)


def test_publish_baseline_gives_up_only_after_the_whole_window(monkeypatch):
    """整窗都读不出才弃发,且回执点明"已反复重读"(别让人以为是一次没读到就下的结论)。"""
    page = CoverPage(state_unreadable=True)
    monkeypatch.setattr(bnc, "time", _FakeTime(page.clock))
    outcome, human = _apply(page, context="publish")

    assert outcome["status"] == "error"
    assert "cover_state_unreadable" in outcome["reason"]
    assert "反复重读" in outcome["reason"]
    assert human.clicks == []
    assert page.clock.now >= bnc._COVER_ENTRY_SETTLE_TIMEOUT_S, "窗口没用满就放弃了"


# ---------------- 幂等:已有自定义封面 → skipped 零点击 ----------------


def test_existing_custom_cover_is_skipped_with_zero_clicks():
    """``.operator`` 没有 noCover = 已经是自定义封面 → skipped,**一次点击都不发**。

    改封面是覆盖性动作,已达标还去点一遍等于白白覆盖一次(且要多付一次全量提交)。
    """
    page = CoverPage(no_cover=False, fingerprint="cdn/custom-0")
    outcome, human = _apply(page)

    assert outcome["status"] == "skipped", outcome
    assert human.clicks == []
    assert human.hovers == []
    assert page.modal_open is False


def test_cover_state_unreadable_is_fail_loud_not_optimistic():
    """读不出封面区状态 → error 且零点击:判不出现状就不敢覆盖(绝不乐观当"没封面")。"""
    page = CoverPage(state_unreadable=True)
    outcome, human = _apply(page)

    assert outcome["status"] == "error"
    assert "cover_state_unreadable" in outcome["reason"]
    assert human.clicks == []


def test_cover_section_missing_hands_back_forensics():
    """封面区不在 → error,且把当场取证(封面区 HTML)一起交出去,不是只丢一句"没找到"。"""
    page = CoverPage(section_absent=True)
    outcome, human = _apply(page)

    assert outcome["status"] == "error"
    assert "cover_section_not_found" in outcome["reason"]
    assert "cover_section_html" in (outcome.get("observed") or {})
    assert human.clicks == []


# ---------------- 正常路径:悬停 → 按坐标点入口 → 切 tab → 灌文件 → 确定 ----------------


def test_happy_path_switches_upload_tab_and_sets_input_files():
    """悬停缩略图 → 点「修改封面」→ 切「上传封面」tab → 选择文件 → 确定。"""
    page = CoverPage()
    outcome, human = _apply(page)

    assert outcome["status"] == "done", outcome
    assert page.chosen_files == ["/tmp/cover.png"]
    assert page.upload_tab_active is True, "没切「上传封面」tab —— 图片 input 是懒挂载的"
    assert page.modal_open is False
    assert outcome["fingerprint_before"] == "cdn/frame-0"
    # 入口是按矩形中心坐标点的(避开 tooltip 覆盖区),不是 element.click()
    assert any("修改封面" in reason for reason, _t in human.clicks)
    assert human.hovers, "没悬停缩略图,浮层根本不会出现"
    _assert_no_forbidden_click(human)


def test_never_clicks_the_upload_button_only_feeds_the_input(monkeypatch):
    """选择器不可用时不额外点上传按钮或直接填文件，取消并退出。"""
    def unavailable(*args):
        raise RuntimeError("文件选择器不可用")

    monkeypatch.setattr(bnc, "choose_files", unavailable)
    page = CoverPage()
    outcome, human = _apply(page)

    assert outcome["status"] == "error"
    assert "文件选择器不可用" in outcome["reason"]
    assert page.chosen_files == [] and page.cancelled == 1
    assert not page.modal_open and not page._confirmed
    assert all("上传图片" not in t for _r, t in human.clicks), human.clicks


def test_upload_tab_missing_reports_it_and_closes_modal():
    """平台把「上传封面」tab 拿掉了 → 如实报 + 关弹窗(不能留着盖住发布按钮)。"""
    page = CoverPage(upload_tab_absent=True)
    outcome, human = _apply(page)

    assert outcome["status"] == "error"
    assert "cover_upload_tab_not_found" in outcome["reason"]
    assert page.modal_open is False and page.cancelled == 1
    assert page.chosen_files == []


def test_file_input_missing_after_tab_switch_is_error():
    """切了 tab 仍没挂出 file input → error(而不是退回去点上传按钮)。"""
    page = CoverPage(file_input_absent=True)
    outcome, _human = _apply(page)

    assert outcome["status"] == "error"
    assert "cover_file_input_not_found" in outcome["reason"]
    assert page.modal_open is False


def test_confirm_never_enabled_is_error_and_modal_closed():
    """「确定」一直禁用(平台没接受这张图)→ error;弹窗必须关掉。"""
    page = CoverPage(confirm_never_enables=True)
    outcome, _human = _apply(page)

    assert outcome["status"] == "error"
    assert "cover_confirm_not_enabled" in outcome["reason"]
    assert page.modal_open is False and page.cancelled == 1


def test_modal_not_closing_after_confirm_is_error_and_forced_closed():
    """点了确定弹窗不走 → error,并强行点取消关掉(它会盖住发布按钮)。"""
    page = CoverPage(modal_never_closes=True)
    outcome, _human = _apply(page)

    assert outcome["status"] == "error"
    assert "cover_modal_not_closed" in outcome["reason"]
    assert page.modal_open is False and page.cancelled == 1


def test_preview_unchanged_after_confirm_is_error_not_silent_success():
    """弹窗关了但封面区没变 → error:判据是**封面真变了**,不是"点了就成功"。"""
    page = CoverPage(preview_unchanged=True)
    outcome, _human = _apply(page)

    assert outcome["status"] == "error"
    assert "cover_preview_unchanged" in outcome["reason"]


# ---------------- 过渡态收敛:「封面上传中」没走完之前不许判"没变" ----------------


@pytest.fixture
def _real_cover_windows(monkeypatch):
    """把收敛窗口还原成真实秒数(假时钟推进,不真等)。

    过渡态用例要断言的正是"25s 后才收敛也等得到、失败单把 90s 用满",窗口被压成 0.4s
    就什么都验不出来了。
    """
    monkeypatch.setattr(bnc, "_COVER_SETTLE_TIMEOUT_S", 90.0)


def test_transient_upload_state_is_waited_out_not_read_as_unchanged(
    monkeypatch, _real_cover_windows
):
    """确定之后平台停在「封面上传中」「智能推荐封面生成中」25s → 等它收敛,判 ``done``。

    job e21f68e3(2026-08-14)就死在这:取证里两句过渡文案都在,指纹当然还没换,10s 回读
    窗口一到就报 ``cover_preview_unchanged``——**图其实已经传上去了**,原样重跑即成功。
    """
    page = CoverPage(settle_after_s=25.0)
    monkeypatch.setattr(bnc, "time", _FakeTime(page.clock))
    outcome, human = _apply(page)

    assert outcome["status"] == "done", outcome
    assert outcome["fingerprint_after"] == "cdn/custom-1"
    assert page.clock.now >= 25.0, "没真等到过渡态收敛就下了结论"
    _assert_no_forbidden_click(human)


def test_transient_state_never_settling_reports_still_uploading(
    monkeypatch, _real_cover_windows
):
    """过渡态一直不收敛 → 报 ``cover_still_uploading`` 并交出当场文案,**不是**"没变"。

    这两个码的处置天差地别:"还在上传中"是等不及了(图多半已经上去,可原样重试),
    "封面区没变"是真没换成。把前者说成后者,等于让调用方按错误的现实做决策。
    """
    page = CoverPage(never_settles=True)
    monkeypatch.setattr(bnc, "time", _FakeTime(page.clock))
    outcome, _human = _apply(page)

    assert outcome["status"] == "error"
    assert "cover_still_uploading" in outcome["reason"]
    assert "cover_preview_unchanged" not in outcome["reason"]
    assert "封面上传中" in (outcome.get("observed") or {}).get("cover_section_text", "")
    assert page.clock.now >= 90.0, "没把整个收敛窗口用满就放弃了"


def test_recommend_generator_spinning_does_not_block_success(
    monkeypatch, _real_cover_windows
):
    """「智能推荐封面生成中」空转不误伤:我们的图已收下(指纹已变)→ 立刻 done。

    job eb2602e7(2026-08-19,咪问首发)的病灶:那句文案是**平台给它自己 3 张推荐图**的
    进度条,与我们的上传互不相干,且空转超过了整个收敛窗口 —— 旧写法把它当必须收敛的
    前置,整单误判 cover_still_uploading 且**未提交**,编辑器里换好的封面随页面关闭丢弃。
    等待的对象只能是**结果**(封面区指纹),不是别人的进度条。
    """
    page = CoverPage(recommend_spins_forever=True)
    monkeypatch.setattr(bnc, "time", _FakeTime(page.clock))
    outcome, human = _apply(page)

    assert outcome["status"] == "done", outcome
    assert outcome["fingerprint_after"] == "cdn/custom-1"
    assert page.clock.now < 30.0, "指纹早变了还在陪平台的推荐生成器空等"
    _assert_no_forbidden_click(human)


def test_recommend_spinning_with_unchanged_preview_is_preview_unchanged(
    monkeypatch, _real_cover_windows
):
    """推荐生成器在转 + 指纹真没变 → ``cover_preview_unchanged``,**不是** still_uploading。

    归因分岔只认「封面上传中」(我们这张图自己的进度)。平台自家组件在转,不能给
    "图多半已经传上去了,原样重试即可"的话术背书 —— 那会指挥运营去重跑一单真没换成的活,
    每次重跑都是一次真号会话。
    """
    page = CoverPage(preview_unchanged=True, recommend_spins_forever=True)
    monkeypatch.setattr(bnc, "time", _FakeTime(page.clock))
    outcome, _human = _apply(page)

    assert outcome["status"] == "error"
    assert "cover_preview_unchanged" in outcome["reason"]
    assert "cover_still_uploading" not in outcome["reason"]
    assert "智能推荐封面生成中" in outcome["reason"], "当场过渡文案要进归因取证"
    assert page.clock.now >= 90.0, "没把收敛窗口用满就判了没变"


def test_nocover_clearing_early_during_upload_is_not_taken_as_success(
    monkeypatch, _real_cover_windows
):
    """「封面上传中」在场时 noCover 先翻**不算成功**:等到指纹真变了才 done。

    noCover 是服务端态辅助信号,平台会不会在收图瞬间就摘掉它没取证过;旧两段式里它从未
    在上传途中被评估,合并轮询不能让它变成上传途中最快触发的成功路径 —— 否则上传在
    服务端失败的单会带着 fingerprint_after == fingerprint_before 的自相矛盾回执报 done,
    静默假阳性比假阴性更贵:成功单永远不会被重试。
    """
    page = CoverPage(nocover_clears_early=True, settle_after_s=25.0)
    monkeypatch.setattr(bnc, "time", _FakeTime(page.clock))
    outcome, _human = _apply(page)

    assert outcome["status"] == "done", outcome
    assert outcome["fingerprint_after"] == "cdn/custom-1"
    assert page.clock.now >= 25.0, "noCover 先翻就提前判成了——上传途中辅助信号不当完成态"


def test_nocover_clearing_early_with_dead_upload_is_not_done(
    monkeypatch, _real_cover_windows
):
    """noCover 先翻 + 上传实际卡死(指纹永不变)→ still_uploading,**绝不是 done**。"""
    page = CoverPage(nocover_clears_early=True, never_settles=True)
    monkeypatch.setattr(bnc, "time", _FakeTime(page.clock))
    outcome, _human = _apply(page)

    assert outcome["status"] == "error"
    assert "cover_still_uploading" in outcome["reason"]


def test_unreadable_state_after_confirm_is_unknown_not_unchanged():
    """确认后现状整窗读不出 → 报「判不出」(cover_state_unreadable_after_confirm),
    **不是**「没变」(cover_preview_unchanged)。

    把「读不到」写成「noCover 还在且指纹没动」是拿缺席当证据:那两个事实从未被观测到,
    回执却会指挥调用方按它们做决策。
    """
    page = CoverPage(state_unreadable_after_confirm=True)
    outcome, _human = _apply(page)

    assert outcome["status"] == "error"
    assert "cover_state_unreadable_after_confirm" in outcome["reason"]
    assert "cover_preview_unchanged" not in outcome["reason"]


def test_entry_rect_unmeasurable_is_polled_with_rehover_until_ready(monkeypatch):
    """入口矩形就位有窗口期(job f3caddce,2026-08-19 聊创伤):量不到不一枪判死。

    发布后紧跟补救时,「智能推荐封面生成中」期间入口元素在、矩形量出 {} —— 旧代码
    一枪定生死,把时序问题判成结构问题。窗口内带重悬停轮询,量到即走。
    """
    page = CoverPage(entry_rect_ready_after_s=8.0)
    monkeypatch.setattr(bnc, "time", _FakeTime(page.clock))
    monkeypatch.setattr(bnc, "_COVER_ENTRY_SETTLE_TIMEOUT_S", 30.0)
    outcome, human = _apply(page)

    assert outcome["status"] == "done", outcome
    assert page.clock.now >= 8.0, "没等到矩形就位就下了结论"
    assert any("重悬停" in r for r in human.hovers), "窗口内必须重悬停唤浮层再量"
    _assert_no_forbidden_click(human)


def test_entry_rect_never_ready_reports_unmeasurable_after_window(monkeypatch):
    """窗口用满仍量不到 → 报 cover_entry_rect_unmeasurable(语义不变,只是不再秒判)。"""
    page = CoverPage(entry_rect_ready_after_s=10_000.0)
    monkeypatch.setattr(bnc, "time", _FakeTime(page.clock))
    monkeypatch.setattr(bnc, "_COVER_ENTRY_SETTLE_TIMEOUT_S", 30.0)
    outcome, _human = _apply(page)

    assert outcome["status"] == "error"
    assert "cover_entry_rect_unmeasurable" in outcome["reason"]
    assert page.clock.now >= 30.0, "没把就位窗口用满就放弃了"


def test_static_recommend_cover_label_is_not_treated_as_transient():
    """静态的「智能推荐封面」区标题**不算**过渡态:否则每一单都要白等满收敛窗口。

    过渡文案是「智能推荐封面生成中」——它把区标题当前缀,子串判据必须认全的那一句。
    """
    assert bnc._cover_transient_marks(CoverPage()) == []
    assert set(bnc._cover_transient_marks(CoverPage(never_settles=True))) == {
        "封面上传中", "智能推荐封面生成中",
    }


def test_entry_missing_after_hover_is_error_with_html():
    """悬停后仍没量到「修改封面」矩形 → error + 封面区 HTML(下一次一击定位的凭据)。"""
    page = CoverPage(operator_absent=True)
    outcome, _human = _apply(page)

    assert outcome["status"] == "error"
    assert "cover_entry_not_found" in outcome["reason"]
    assert "cover_section_html" in (outcome.get("observed") or {})


def test_modal_not_opened_is_error_and_nothing_uploaded():
    """点了入口没弹窗 → error,且一个文件都没灌(不猜别的路径)。"""
    page = CoverPage(modal_never_opens=True)
    outcome, _human = _apply(page)

    assert outcome["status"] == "error"
    assert "cover_modal_not_opened" in outcome["reason"]
    assert page.chosen_files == []


# ---------------- 整条编辑链:提交决策 / 回读 / 不误伤 ----------------


def _run(editor, **kw):
    return bnc.set_note_components(editor.page, 1, "n-target", **kw)


def test_cover_only_already_custom_does_not_publish(monkeypatch, wired):
    """只请求改封面而它已经是自定义封面 → 幂等 skipped,**一次发布都不点**。

    批量清理会对上百篇已达标的笔记跑这条路,每篇白提交一次就是上百次真发布。
    """
    editor = Editor(cover_no_cover=False)
    _wire(monkeypatch, editor, wired, publish=False)

    out = _run(editor, cover_path="/tmp/cover.png")

    assert out["applied"]["cover"] is True
    assert out["submitted"] is False
    assert editor.submitted == 0
    assert out["components"]["cover"]["status"] == "skipped"


def test_cover_change_publishes_once_and_verifies_by_readback(monkeypatch, wired):
    """真换封面:走一次提交,回读靠封面区指纹变化确认生效。"""
    editor = Editor(cover_no_cover=True)
    _wire(monkeypatch, editor, wired)

    out = _run(editor, cover_path="/tmp/cover.png")

    assert out["applied"]["cover"] is True, out
    assert out["submitted"] is True
    assert editor.submitted == 1
    assert editor.cover_files == ["/tmp/cover.png"]


def test_cover_change_touches_nothing_else(monkeypatch, wired):
    """验收判据:改封面**绝不动**标题/正文/话题/组件/可见性。"""
    editor = Editor(cover_no_cover=True, collection=None, body="原有正文", title="目标笔记")
    _wire(monkeypatch, editor, wired)

    out = _run(editor, cover_path="/tmp/cover.png")

    assert out["applied"] == {"cover": True}
    assert editor.collection is None
    assert editor.body == "原有正文"
    assert editor.title == "目标笔记"
    assert editor.quote_text == "引用笔记"
    assert all(not a["linked"] for a in editor.activities)
    assert out["permission_preserved"] is True


def test_cover_not_changed_on_readback_is_false_not_true(monkeypatch, wired):
    """提交后回读封面区没变 → applied.cover=False(静默失败必须报出来)。"""
    editor = Editor(cover_no_cover=True, cover_persists_on_readback=False)
    _wire(monkeypatch, editor, wired)

    out = _run(editor, cover_path="/tmp/cover.png")

    assert out["applied"]["cover"] is False
    assert out["status"] == "failed"
    assert "note_components_all_failed" in out["error"]


def test_cover_step_failure_does_not_block_other_components(monkeypatch, wired):
    """封面步失败不阻断其余组件(与破坏性编辑步的"整单弃提交"语义刻意不同)。"""
    editor = Editor(cover_no_cover=True, cover_entry_absent=True)
    _wire(monkeypatch, editor, wired)

    out = _run(editor, cover_path="/tmp/cover.png", collection_id="c1",
               collection_name="咨询师简介")

    assert out["applied"]["cover"] is not True
    assert out["applied"]["collection"] is True
    assert out["status"] == "partially_applied"


def test_aborted_edit_marks_cover_as_not_executed(monkeypatch, wired):
    """破坏性编辑步失败弃提交时,请求过的封面要记「因前序失败未执行」,不能假装设上了。"""
    skipped = bnc._skipped_components(None, None, None, cover_path="/tmp/cover.png")
    assert skipped["cover"]["status"] == "error"
    assert "前序破坏性编辑步失败" in skipped["cover"]["reason"]


# ---------------- 回读判据分层:_cover_verified(2026-08-08 账号5 真号首验) ----------------
#
# 缺陷:封面确实换成功(App 目视确认 + 指纹从 sns-na-i2 CDN 变成 ros-preview 新图),但因为
# 这条笔记提交后 .operator 浮层读不到 → noCover_before/after 都是 None,旧判据"noCover 消失"
# 失效,却没退回"只认指纹变化",把换成功报成了 false。修法:强信号(指纹变)成立即 true,
# 辅助信号(noCover 消失)读不到时不参与、不否决强信号。


def test_cover_verified_fingerprint_changed_with_nocover_unreadable_is_true():
    """①(账号5 真号那个 case,本次核心):指纹变 + noCover 读不到(None)→ true。

    **这条断言有牙**:退回旧的"noCover 消失 *且* 指纹变化都要"逻辑,None 的 noCover 让
    "且"永不成立,本用例必红 —— 正是它守住"辅助信号缺失不否决强信号"。
    """
    assert bnc._cover_verified(
        "https://sns-na-i2.xhscdn.com/frame-0",
        "https://ros-preview.xhscdn.com/new-cover",
        None, None,
    ) is True


def test_cover_verified_fingerprint_changed_with_nocover_gone_is_true():
    """②:指纹变 + noCover true→false → true(两个强/辅信号都指向换成)。"""
    assert bnc._cover_verified("cdn/frame-0", "cdn/custom-1", True, False) is True


def test_cover_verified_nothing_changed_is_false():
    """③:指纹没变 + noCover 没变 → false(cover_not_verified,保留 fail-loud)。"""
    assert bnc._cover_verified("cdn/frame-0", "cdn/frame-0", True, True) is False
    # 全读不到(封面区都拿不到)同样是 false,不乐观当成功
    assert bnc._cover_verified(None, None, None, None) is False


def test_cover_verified_nocover_gone_without_fingerprint_change_is_true():
    """④:指纹没变但 noCover 消失 → true —— noCover 消失是平台侧「已换成自定义封面」的确认。"""
    assert bnc._cover_verified("cdn/frame-0", "cdn/frame-0", True, False) is True


def test_cover_verified_no_baseline_does_not_fire_strong_signal():
    """守边界:封面步没执行/出错时 fp_before 是 None,读到平台首帧指纹**不能**误判成换成。"""
    assert bnc._cover_verified(None, "cdn/frame-0", None, None) is False


# ---------------- REST 契约 ----------------


def _api_role(monkeypatch) -> None:
    monkeypatch.setenv("NBDPSY_ROLE", "api")


async def _seed_note(account_id: int, note_type="video", note_id: str = _NOTE) -> None:
    now = datetime(2026, 8, 1)
    async with db_module.async_session() as s:
        s.add(
            PublishedNote(
                account_id=account_id, note_id=note_id, title="旧标题",
                note_type=note_type, published_at=now, sync_status="linked",
                first_seen_at=now, last_synced_at=now,
            )
        )
        await s.commit()


async def _job_count() -> int:
    async with db_module.async_session() as s:
        return await s.scalar(select(func.count()).select_from(BrowserJob))


async def _payload_of(job_id: str) -> dict:
    async with db_module.async_session() as s:
        return json.loads((await s.get(BrowserJob, job_id)).payload)


def _cover_file(tmp_path: Path, name="cover.png") -> str:
    path = tmp_path / name
    path.write_bytes(b"\x89PNG\r\n\x1a\n")
    return str(path)


async def test_cover_alone_is_a_valid_request_on_video_note(tmp_path, monkeypatch):
    """只给 cover 也构成一次有效请求,payload 带得出去。"""
    _api_role(monkeypatch)
    async with rest_client(tmp_path, monkeypatch) as c:
        acc = await seed_account("改封面号", "uCover1", _COOKIES)
        await _seed_note(acc)
        cover = _cover_file(tmp_path)

        r = await c.post(
            f"/api/accounts/{acc}/note-components",
            json={"note_id": _NOTE, "cover": cover}, headers=bearer(ADMIN_KEY),
        )
        assert r.status_code == 202, r.text
        assert (await _payload_of(r.json()["job_id"]))["cover"] == cover


async def test_cover_on_image_note_is_422(tmp_path, monkeypatch):
    """图文笔记传 cover → 422(图文的封面就是第一张图,与发布端点同口径),且不建 job。"""
    _api_role(monkeypatch)
    async with rest_client(tmp_path, monkeypatch) as c:
        acc = await seed_account("图文号", "uCover2", _COOKIES)
        await _seed_note(acc, note_type="normal")

        r = await c.post(
            f"/api/accounts/{acc}/note-components",
            json={"note_id": _NOTE, "cover": _cover_file(tmp_path)},
            headers=bearer(ADMIN_KEY),
        )
        assert r.status_code == 422, r.text
        assert "第一张图" in r.text
        assert await _job_count() == 0


async def test_cover_on_unknown_note_type_is_422(tmp_path, monkeypatch):
    """台账 note_type 为 NULL(类型未知)→ 422:类型不可确认就不做全量覆盖提交。"""
    _api_role(monkeypatch)
    async with rest_client(tmp_path, monkeypatch) as c:
        acc = await seed_account("未知类型号", "uCover3", _COOKIES)
        await _seed_note(acc, note_type=None)

        r = await c.post(
            f"/api/accounts/{acc}/note-components",
            json={"note_id": _NOTE, "cover": _cover_file(tmp_path)},
            headers=bearer(ADMIN_KEY),
        )
        assert r.status_code == 422, r.text
        assert await _job_count() == 0


async def test_cover_unknown_note_is_404(tmp_path, monkeypatch):
    """台账里查无此 note_id → 404(认不出类型就不改封面)。"""
    _api_role(monkeypatch)
    async with rest_client(tmp_path, monkeypatch) as c:
        acc = await seed_account("无台账号", "uCover4", _COOKIES)

        r = await c.post(
            f"/api/accounts/{acc}/note-components",
            json={"note_id": _NOTE, "cover": _cover_file(tmp_path)},
            headers=bearer(ADMIN_KEY),
        )
        assert r.status_code == 404, r.text
        assert await _job_count() == 0


async def test_cover_bad_extension_is_422(tmp_path, monkeypatch):
    """扩展名不在白名单 → 422,一步都不做。"""
    _api_role(monkeypatch)
    async with rest_client(tmp_path, monkeypatch) as c:
        acc = await seed_account("坏扩展号", "uCover5", _COOKIES)
        await _seed_note(acc)

        r = await c.post(
            f"/api/accounts/{acc}/note-components",
            json={"note_id": _NOTE, "cover": _cover_file(tmp_path, "cover.gif")},
            headers=bearer(ADMIN_KEY),
        )
        assert r.status_code == 422, r.text
        assert await _job_count() == 0


async def test_cover_missing_file_is_422(tmp_path, monkeypatch):
    """文件不存在 → 422(别让它排队两分钟后才在浏览器层撞墙)。"""
    _api_role(monkeypatch)
    async with rest_client(tmp_path, monkeypatch) as c:
        acc = await seed_account("缺文件号", "uCover6", _COOKIES)
        await _seed_note(acc)

        r = await c.post(
            f"/api/accounts/{acc}/note-components",
            json={"note_id": _NOTE, "cover": str(tmp_path / "nope.png")},
            headers=bearer(ADMIN_KEY),
        )
        assert r.status_code == 422, r.text
        assert await _job_count() == 0


async def test_service_passes_cover_to_browser_layer(monkeypatch):
    """服务层把 payload 里的 cover 同名直传浏览器层(链路不能断在中间)。"""
    seen = {}

    async def fake_load(_aid):
        return _COOKIES

    def fake_apply(_aid, _cookies, _note, _components, edits=None, collection_name=None,
                   remove_collection_name=None, set_original_declaration=False,
                   cover_path=None, topics=None, quoted_note_is_own=None):
        seen["cover_path"] = cover_path
        return {"status": "done", "applied": {"cover": True}}

    monkeypatch.setattr(note_components, "load_account_cookies", fake_load)
    monkeypatch.setattr(note_components, "_apply_sync", fake_apply)

    out = await note_components.execute(1, {"note_id": "n1", "cover": "/tmp/c.png"})

    assert "error" not in out, out
    assert seen["cover_path"] == "/tmp/c.png"


def test_manifest_states_the_cover_contract():
    """manifest 必须写清改封面的四条:仅视频有效 / 幂等 skipped / 回读判据 / 未取证提醒。"""
    from app.http.note_components_rest import MANIFEST_ENTRIES

    entry = next(
        e for e in MANIFEST_ENTRIES
        if e["method"] == "POST" and e["path"].endswith("/note-components")
    )
    text = entry["params"]["cover"] + entry["notes"] + entry["errors"]
    assert "视频" in text and "图文" in text
    assert "skipped" in text and "零点击" in text
    assert "422" in entry["errors"] and "cover" in entry["errors"]


def test_polling_manifest_lists_cover_in_applied():
    """轮询端点的 returns 要列出 applied.cover,否则调用方不知道去读它。"""
    from app.http.note_components_rest import MANIFEST_ENTRIES

    entry = next(
        e for e in MANIFEST_ENTRIES
        if e["method"] == "GET" and "{job_id}" in e["path"]
    )
    assert "cover" in entry["returns"]


def test_changelog_records_the_cover_feature():
    """guide 变更记录里必须有这条(调用方是照它决定要不要改代码的)。"""
    from app.http.guide import CHANGELOG_ENTRIES

    hits = [e for e in CHANGELOG_ENTRIES if "封面" in e["title"]]
    assert hits, "CHANGELOG_ENTRIES 里没有改封面这条"
    assert any(
        "/api/accounts/{account_id}/note-components" in e["endpoints"] for e in hits
    )
