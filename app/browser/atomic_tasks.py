"""小红书发布笔记原子任务模块(step1-7)。

移植自旧仓 ``backend/app/services/xhs_publish_atomic_tasks.py``,忠实保留全部
发布历史坑(§6.4)。相对旧仓的收敛:

- logger:旧仓 ``app.core.logger`` → 本仓统一 ``loguru``。
- 拟人化层:``app.services.smart_browser.sync_human_actions`` → ``app.browser.sync_human_actions``。
- ``_find_element_with_retry`` 删除 SmartLocator lazy-import 兜底分支 —— 新仓无
  SmartLocator,所有 CSS 选择器失败即直接返回 None(降级为直接失败)。
- 删 orchestrator 专用的模块级 async 函数(add_mention_in_note / add_topic_tag /
  check_risk_control)与 RISK_* 常量。
- @ 提及(旧仓 step5b / ``_insert_one_mention``)移植时先删掉了,2026-08-16 按**新形态**
  建回来:不再走旧仓那套 ``#showMentionEl`` 按钮 + ``#mentionList`` 硬选择器,而是与
  话题同构 —— JS 只枚举浮层、判据全在 ``mention_dropdown.py`` 里(见 ``step6b_add_mentions``)。
- step5 标题按 ``text_formatter.get_display_length`` **硬截断** ≤20(旧仓靠 LLM 缩减,
  新仓无 AI);正文剥 `#` 串 + 安全截断 900;话题去重截断 ≤10 抽成纯函数便于单测。

发布坑详见各 step docstring 与 task-3.3-report.md 逐条对照。
"""
import re
import time
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Any, Optional, List
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import Page, ElementHandle
from loguru import logger

from app.core.config import settings
from app.browser.text_formatter import get_display_length, truncate_by_display
from app.browser.selector_registry import get_default_registry
from app.browser.topic_dropdown import COLLECT_LAYERS_JS, select_topic_option
from app.browser.mention_dropdown import (
    COLLECT_MENTION_ANCHORS_JS,
    COLLECT_MENTION_LAYERS_JS,
    MENTION_PANEL_PROBE_JS,
    mention_panel_open,
    select_mention_anchor,
    select_mention_option,
)
from app.browser.self_heal import SelfHealLocator
from app.browser.visible_upload import choose_files
from app.publish.policy import XHS_VIDEO_EXTENSIONS

# ── 小红书发布硬约束常量 ──
XHS_MAX_TITLE_DISPLAY = 20   # 标题显示长度上限(get_display_length 度量)
XHS_MAX_BODY_LENGTH = 900    # 正文安全上限(正文+标签共 1000,标签另占约 60)
# 正文+标签的**平台硬天花板**。与上面 900 的关系:900 是我们**自己发新笔记**时留出标签
# 余量的安全线(标签另占约 60,发布链路照旧按 900 截断,不受本常量影响);1000 才是平台
# 真正的收口线。两者必须分开,是因为**编辑既存笔记**时会撞见平台允许、我们的安全线拒收的
# 笔记 —— 2026-08-09 内容运营取证:号8 笔记 6a6b3c4c 线上正文 937 字、号1 6a6a0136 925 字,
# 平台上活得好好的,而 REST 的 max_length=900 让这几篇**任何**写回都进不来(连"把 ¥800
# 改成 ¥600"这种缩短正文的改动都被拒),调价动作被整个卡死。编辑期改用本常量放行,
# "不许比原来更长"由 ``apply_content_edit`` 的 max(900, L0) 判据兜住。
XHS_ABS_BODY_LIMIT = 1000
XHS_MAX_TOPICS = 10          # 单篇话题数上限(超过弹「最多添加10个话题」拦发布)

# 结尾 "#话题" 串正则(含其间空白/换行/全角空格),供 strip_trailing_hashtags 单一来源剥离
_TRAILING_HASHTAGS_RE = re.compile(r'(?:[\s　]*#[^#\s　]+)+[\s　]*$')


# =============================================================================
# 纯函数区(不依赖浏览器,可脱离真页面单测)
# =============================================================================

def strip_trailing_hashtags(content: str) -> str:
    """剥掉正文末尾的 ``#话题`` 串(话题单一来源原则)。

    正文里的 ``#话题`` 若由 step5 打字会被小红书自动转 topic chip,step6 又用下拉
    再加一遍同样的 tags → 双份 topic + 前缀误匹配 → 超过 10 个被「最多添加10个话题」
    拦截发布(实测 RCA 2026-05-18)。解法:step5 只填纯正文,把结尾话题串全部剥掉,
    话题统一交给 step6 受控插入。
    """
    if not content:
        return content
    return _TRAILING_HASHTAGS_RE.sub('', content).rstrip()


def truncate_title(title: str) -> str:
    """标题按小红书显示长度**硬截断**到 ≤20(用 ``text_formatter``,不切半个 emoji)。

    旧仓靠 LLM 缩减标题,新仓无 AI,超长直接硬截断(见 task-3.3 §6.4 坑#5)。
    """
    if not title:
        return title
    if get_display_length(title) <= XHS_MAX_TITLE_DISPLAY:
        return title
    return truncate_by_display(title, XHS_MAX_TITLE_DISPLAY)


def truncate_body(content: str) -> str:
    """正文安全截断到 900 字(标签另占约 60 字)。"""
    if content and len(content) > XHS_MAX_BODY_LENGTH:
        return content[:XHS_MAX_BODY_LENGTH]
    return content


def dedupe_topics(tags: Optional[List[str]]) -> List[str]:
    """话题去重 + 截断到 ≤10(小红书单篇最多 10 个话题,实测 RCA 2026-05-18)。

    去重键为 ``lstrip('#').strip()``,保留首次出现的原始写法;超过 10 个截断。
    """
    seen = set()
    dedup: List[str] = []
    for t in (tags or []):
        key = (t or "").lstrip("#").strip()
        if key and key not in seen:
            seen.add(key)
            dedup.append(t)
    if len(dedup) > XHS_MAX_TOPICS:
        logger.warning(f"话题 {len(dedup)} 个超过小红书上限 {XHS_MAX_TOPICS},截断")
    return dedup[:XHS_MAX_TOPICS]


# 话题失败取证:回读正文框末尾多少字(够看清刚打进去的 #tag 就行)
TOPIC_EDITOR_TAIL_CHARS = 40


def read_editor_tail(content_el, limit: int = TOPIC_EDITOR_TAIL_CHARS) -> str:
    """回读正文框当前内容的**末尾**几个字;读不到返回空串(取证绝不制造新异常)。

    话题失败时它是关键分水岭:末尾是 ``#心理科普`` 说明字真打进去了(那就是词本身
    不存在或下拉没刷新),末尾还是正文说明**输入压根没落到编辑器里**。
    """
    try:
        text = " ".join((content_el.inner_text() or "").split())
    except Exception:  # noqa: BLE001
        return ""
    return text[-limit:]


def topic_failure_detail(tag_name: str, option_pos: Optional[Dict[str, Any]],
                         editor_tail: str) -> Dict[str, Any]:
    """把话题失败的**当场证据**打包成 topics_failed 的一条。

    2026-08-07 视频 e2e 6/6 全 ``no_exact_match``,而同期图文 171/181 成功 —— 回执里只有
    一个 reason 字符串,判不出到底是"浮层里是默认推荐话题(说明搜索没触发)"还是"这些词
    平台真的没有"。所以把浮层实际枚举到的候选文案、候选条数、浮层容器 class 和正文框
    回读一并交出去,下一次真跑一眼即可定性 —— 这四个字段当场就把真因指了出来
    (抓到的是右侧预览面板的 ``base-info``),故一个不删,再补两个:浮层总层数、被判据
    拒掉的层 class(定位失败时要看的正是"我们把什么当成了下拉、又拒了什么")。
    """
    detail: Dict[str, Any] = {
        "tag": tag_name,
        "reason": (option_pos or {}).get("reason", "error") if option_pos else "error",
        "editor_tail": editor_tail,
    }
    if option_pos:
        detail["candidates"] = list(option_pos.get("candidates") or [])[:10]
        detail["item_count"] = option_pos.get("item_count", 0)
        detail["layer_class"] = str(option_pos.get("layer_class") or "")[:80]
        detail["layers_seen"] = option_pos.get("layers_seen", 0)
        detail["rejected_classes"] = list(option_pos.get("rejected_classes") or [])[:5]
        # 被拒但**带话题选项**的层:锚定判据拒错时真凶就在这里(rejected_classes 只有类名、
        # 看不出哪层有内容)。白名单式取键,不显式列出就到不了回执。**临时诊断字段**。
        detail["rejected_with_items"] = list(option_pos.get("rejected_with_items") or [])[:3]
        # 光标矩形:浮层挂在光标上,它是"浮层该出现在哪"的地面真值。None = 页面没取到。
        detail["caret_rect"] = option_pos.get("caret_rect")
    return detail


# ── @ 提及(正文末尾 @ 官方运营号蹭流量) ──


def mention_text(name: str) -> str:
    """一个 @ 打进正文的**整段文本**(含前导空格)。

    前导空格不是排版洁癖:上一个 @ 插完后光标紧贴着刚生成的 mention 实体,直接再打
    ``@`` 会黏在实体尾巴上,联想不一定触发。回删也按这一整段的长度算,故收在一处。
    """
    return f" @{(name or '').lstrip('@').strip()}"


def plan_mentions(mentions: Optional[List[str]], body_len: int,
                  limit: int = XHS_ABS_BODY_LIMIT) -> tuple[List[str], List[Dict[str, Any]]]:
    """把请求的 @ 列表归一 + 过长度闸,返回 ``(该打的, 被闸掉的明细)``。

    归一:剥前导 ``@``、去空白、去重去空(调用方写 ``@人文薯`` 或重复给同一个号都收)。

    长度闸:@ 的文本**计入正文长度**,正文+话题+@ 拼装后不得超平台硬天花板
    ``XHS_ABS_BODY_LIMIT``。超了就跳过这个 @ 并记 ``mention_body_limit_exceeded`` ——
    **蹭流量让位于发布成功**:超限会被平台拦下,为一个 @ 废掉一篇图都传完的笔记不划算。
    逐个而非整批裁决:装得下几个是几个,不为最后一个装不下就把前面的也扔了。
    """
    accepted: List[str] = []
    skipped: List[Dict[str, Any]] = []
    seen = set()
    projected = body_len
    for raw in (mentions or []):
        name = str(raw or "").lstrip("@").strip()
        if not name or name in seen:
            continue
        seen.add(name)
        cost = len(mention_text(name))
        if projected + cost > limit:
            skipped.append({
                "mention": name,
                "reason": "mention_body_limit_exceeded",
                "projected_length": projected + cost,
                "limit": limit,
            })
            continue
        projected += cost
        accepted.append(name)
    return accepted, skipped


def mention_failure_detail(name: str, option_pos: Optional[Dict[str, Any]],
                           editor_tail: str) -> Dict[str, Any]:
    """把一个 @ 失败的**当场证据**打包成 mentions_failed 的一条(与话题同口径)。

    只丢一句 reason 的回执在话题上已经吃过一次亏(2026-08-07 视频 6/6 全败却判不出
    是抓错容器还是词不存在),@ 不重蹈:浮层实际枚举到的候选昵称、条数、容器 class、
    层数、被拒层 class,加上正文框末尾回读,一并交出去。
    """
    detail: Dict[str, Any] = {
        "mention": name,
        "reason": (option_pos or {}).get("reason", "error") if option_pos else "error",
        "editor_tail": editor_tail,
    }
    if option_pos:
        detail["candidates"] = list(option_pos.get("candidates") or [])[:10]
        detail["item_count"] = option_pos.get("item_count", 0)
        detail["layer_class"] = str(option_pos.get("layer_class") or "")[:80]
        detail["layers_seen"] = option_pos.get("layers_seen", 0)
        detail["rejected_classes"] = list(option_pos.get("rejected_classes") or [])[:5]
    return detail


# 点完下拉项后,正文里那个 @ 多久之内该长成锚点。给的是**轮询上限**而不是固定等待:
# 插入是同步的 DOM 改动,常态一次就读到;留 2s 是不让一次渲染抖动把一个真锚点误判成死 @
# —— not_anchored 现在是会写进回执的判决,假阴性和假阳性一样贵。
MENTION_ANCHOR_TIMEOUT = 2.0
# 敲下一个 @ 之前,等上一个联想面板真正消失的上限(DEBT #28)。超时照旧往下走:
# @ 绝不阻断发布,等不到就等不到,最差退回本次修复之前的行为。
MENTION_PANEL_CLOSE_TIMEOUT = 3.0


def residual_typed_len(editor_tail: str, typed: str) -> int:
    """正文尾巴上还挂着多少个刚敲进去的字符 —— 取 ``typed`` 中被正文尾部命中的最长前缀长度。

    异常清场要回删,但**不能按 typed 全长盲删**:``type_text`` 半途抛错时只落了一部分
    (拟人化是逐字敲的),盲删 5 下会把正文本身啃掉 4 个字,而正文比一个 @ 值钱得多。
    按前缀量:全落了返回全长,落了一半返回一半,一个没落返回 0(那就一下都不删)。
    """
    if not typed or not editor_tail:
        return 0
    for n in range(len(typed), 0, -1):
        if editor_tail.endswith(typed[:n]):
            return n
    return 0


def read_editor_length(content_el) -> Optional[int]:
    """回读正文框当前内容的**字符数**;读不到返回 None(与"读到 0"严格区分)。

    长度闸拿它当地面真值而不是拿"入参正文长度"去推算:正文经过截断、话题插成了 chip、
    平台自己还可能补空行 —— 推算值是代理,框里现在有多少字才是性质本身。读不到时调用方
    选择**不 @**(见 step6b):宁可少蹭一次流量,也不拿一篇传完图的笔记去赌超限。
    """
    try:
        return len(content_el.inner_text() or "")
    except Exception:  # noqa: BLE001
        return None


# ── 视频笔记:上传/转码判据的文本标志 ──
# 进度类(在 = 这一刻绝对没传完)。**只放真号夹具里逐字见过的两个**:cover 区上传中显示
# 「视频文件.mp4 上传中 N% 当前速度 …」。故意不猜「转码中/处理中」之类没见过的文案 ——
# 猜错方向是致命的:页面上若有个无关的常驻「处理中」,每一条视频都会被判成永远没传完、
# 干等到超时。而漏掉一个真实进度文案代价很小:它落到 unknown,unknown 本来就不放行。
VIDEO_PROGRESS_MARKERS = ("上传中", "当前速度")
# 完成类:夹具实测 cover-container 从「视频文件.mp4 上传中 N% 当前速度」变成
# 「真实文件名 + 检测为高清视频…」,同时页面出现「重新上传」入口。
VIDEO_DONE_MARKERS = ("检测为高清视频", "重新上传")


def classify_video_upload_state(
    cover_text: str,
    page_text: str,
    original_switch_enabled: Optional[bool] = None,
) -> str:
    """判定视频上传/转码处于哪一态:``uploading`` / ``ready`` / ``unknown``(纯函数)。

    **绝不能用图文那套 ``_check_edit_page_loaded``(标题框存在即就绪)**:真号采集实证,
    视频页的标题 input 在上传进度还是 0% 时就已经挂进 DOM(存在但不可交互),照搬即
    100% 假阳性 —— step5 会往一个还没转码完的编辑器里打字,失败还查不出原因。

    判据优先级(顺序即语义):
    1. 进度文案在 → ``uploading``。这是**最强否定信号**,压过一切完成文案:页面正在
       切换时两种文案会短暂同时存在,宁可多等一轮也不能在半态上放行。
    2. 完成文案在 → ``ready``。
    3. 「原创声明」开关已从禁用变为可点 **且 cover 区已有内容** → ``ready``。辅助判据:
       夹具实测上传未完成时该开关是 ``pointer-events:none``,平台改文案的概率远高于改这个
       交互约束,留它兜底避免文案一变整条链路就干等到超时。**必须叠加 cover 区非空**:
       光凭开关可点没法区分"传完了"和"压根还没开始传"(空白发布页上开关若恰好可点,
       就会在视频还没进去时判就绪),cover 区有内容 = 页面上确实挂着一个视频。
    4. 其余 → ``unknown``。**读不到 ≠ 好了**,不放行。
    """
    blob = f"{cover_text or ''}\n{page_text or ''}"
    if any(m in blob for m in VIDEO_PROGRESS_MARKERS):
        return "uploading"
    if any(m in blob for m in VIDEO_DONE_MARKERS):
        return "ready"
    if original_switch_enabled and (cover_text or "").strip():
        return "ready"
    return "unknown"


def go_publish_enabled(button_state: dict) -> bool:
    """播客「去发布」按钮到底能不能点(纯函数,吃 ``_audio_probe`` 读出来的一颗按钮)。

    禁用态形态已取证(2026-08-08,账号9):解禁时 ``disabled`` 属性消失、class 里**不含**
    任何 disabled 字样(即平台只用 attribute,不挂 disabled 类)。三路判据仍取**与**:
    ``disabled`` 属性、``aria-disabled``、class 里的 disabled 类,**全都表明不禁用**才算可点
    —— 多读两路的成本是零,而平台哪天改成挂 class 时这里不会漏判。

    为什么取"与"而不是"或":读不懂的形态一律当禁用。点一颗禁用按钮永远不会成功,
    只会换来一句"发布超时"(图文那边 2026-08-02 真号事故就是这么来的);而多等一轮
    的代价只是超时报错,那个报错还带着当场取证,反而能推进排查。
    """
    if not button_state:
        return False
    if button_state.get("disabled"):
        return False
    if str(button_state.get("aria") or "").lower() == "true":
        return False
    cls = str(button_state.get("cls") or "").lower()
    if "disabled" in cls:
        return False
    return True


# 内部别名:step3a 里按逐颗按钮判定用(纯函数已导出,单测直接打 go_publish_enabled)
_go_publish_enabled = go_publish_enabled


def _find_button_by_text(page, texts) -> Optional[ElementHandle]:
    """按文案精确匹配找一颗 ``<button>``;找不到返回 None。

    限定 ``<button>`` 标签是有原因的:播客合集创建页上,「创建」按钮的外层包裹 div
    的 innerText 也是「创建」,按纯文本找会抓到那个点不动的容器(真号取证实录)。
    """
    wanted = {(t or "").replace("　", " ").strip() for t in texts}
    try:
        for el in page.query_selector_all("button"):
            try:
                if (el.inner_text() or "").replace("　", " ").strip() in wanted:
                    return el
            except Exception:  # noqa: BLE001 — 单个元素读失败只跳过它
                continue
    except Exception:  # noqa: BLE001
        return None
    return None


def _prune_old_screenshots(root: str, keep_days: int) -> int:
    """删掉超期的调试截图,返回删了几个;**绝不抛异常**。

    为什么需要:截图目录只增不减 —— 2026-08-02 实测已经 1633 个文件 / 469MB。
    这不是"以后再说"的问题:磁盘满了会把发布、补量、同步一起拖垮。

    **故意不新起一个调度器**:发布本来就低频,每次发布前顺手扫一次目录足够了,
    比多养一个后台任务简单得多(且截图只在发布路径产生,清理跟着它走天然对齐)。

    ``keep_days <= 0`` 视为不清理(留给需要长期取证的排查期)。
    清理失败只告警:它是卫生工作,绝不能让一次删不掉的文件把发布搞崩。
    """
    if keep_days <= 0:
        return 0
    try:
        cutoff = time.time() - keep_days * 86400
        removed = 0
        for path in Path(root).glob("*.png"):
            try:
                if path.stat().st_mtime < cutoff:
                    path.unlink()
                    removed += 1
            except OSError:
                continue  # 单个文件删不掉就跳过,不影响其余
        if removed:
            logger.info(f"[atomic_tasks] 清理超期调试截图 {removed} 个(保留 {keep_days} 天)")
        return removed
    except Exception as exc:  # noqa: BLE001 — 卫生工作绝不阻断发布
        logger.warning(f"[atomic_tasks] 清理调试截图异常(忽略): {exc}")
        return 0


class XHSPublishAtomicTasks:
    """小红书发布笔记的原子任务集合(sync Playwright)。

    所有与页面的交互通过 ``SyncHumanActions`` 收口,注入贝塞尔鼠标轨迹、逐字打字、
    随机延迟等拟人化行为,避免被小红书反自动化检测。
    """

    def __init__(self, page: Page, enable_debug: Optional[bool] = None,
                 screenshot_dir: Optional[str] = None, job_tag: Optional[str] = None):
        """初始化原子任务执行器。

        Args:
            page: Playwright Page 对象
            enable_debug: 是否截图。None 跟随全局总开关 DEBUG_SCREENSHOTS_ENABLED;
                即使显式 True 也被全局开关 AND 压制(防绕过撑满磁盘)。
            screenshot_dir: 截图目录;None → DATA_DIR/debug_screenshots
            job_tag: 发布任务 id。给了就写进截图文件名,让失败现场能按 job 取回
                (见 ``_take_screenshot``);不给则文件名与本参数上线前逐字节一致。
        """
        from app.core.config import settings
        self.page = page
        global_on = settings.DEBUG_SCREENSHOTS_ENABLED
        self.enable_debug = global_on if enable_debug is None else (enable_debug and global_on)
        self.screenshot_dir = screenshot_dir or str(Path(settings.DATA_DIR) / "debug_screenshots")
        self.current_step = 0
        # 只收 [0-9A-Za-z_-]:文件名要用它,放行别的字符等于把路径拼接权交给调用方
        self.job_tag = re.sub(r"[^0-9A-Za-z_-]", "", str(job_tag)) if job_tag else ""
        if self.enable_debug:
            _prune_old_screenshots(
                self.screenshot_dir, settings.DEBUG_SCREENSHOT_RETENTION_DAYS
            )

        # 拟人化操作层(所有页面交互必须经过此层)
        from app.browser.sync_human_actions import SyncHumanActions
        self.human = SyncHumanActions(page, profile="casual")

        # 选择器自愈:learned 前置缓存 + LLM 兜底定位(默认关,SELFHEAL_ENABLED 才生效)。
        # 用进程级单例复用同一 registry + 同一把锁,消除并发发布跨实例写同一 JSON 的竞争。
        self._registry = get_default_registry()
        self._locator = SelfHealLocator()

    def _take_screenshot(self, name: str) -> str:
        """保存截图(仅在调试模式下),返回路径或空串。

        文件名带 ``job{id}_`` 前缀(有 job_tag 时):截图一直在存,但此前**没有任何东西
        把它和某次发布关联起来**,于是运营拿不到失败现场,只能对着一句「发布超时(30秒)」
        换变量试错。带上前缀后按前缀 glob 就能取回该次发布的全部现场,
        **不需要为此加数据库列**。
        """
        if not self.enable_debug:
            return ""
        os.makedirs(self.screenshot_dir, exist_ok=True)
        timestamp = int(time.time())
        prefix = f"job{self.job_tag}_" if self.job_tag else ""
        screenshot_path = (
            f"{self.screenshot_dir}/{prefix}publish_"
            f"{self.current_step:02d}_{name}_{timestamp}.png"
        )
        try:
            self.page.screenshot(path=screenshot_path)
            logger.info(f"📸 截图已保存: {screenshot_path}")
            return screenshot_path
        except Exception as e:
            logger.error(f"截图失败: {e}")
            return ""

    def _wait_for_stable_url(self, timeout: int = 5) -> str:
        """等待 URL 稳定(连续 3 次不变)。"""
        last_url = self.page.url
        stable_count = 0
        max_checks = timeout * 2  # 每 0.5 秒检查一次

        for _ in range(max_checks):
            self.human.wait(0.3, 0.6, context="查找元素间隔")
            current_url = self.page.url
            if current_url == last_url:
                stable_count += 1
                if stable_count >= 3:
                    return current_url
            else:
                stable_count = 0
                last_url = current_url
        return last_url

    def _find_element_with_retry(
        self,
        selectors: List[str],
        timeout: int = 10,
        must_be_visible: bool = True,
        intent_key: Optional[str] = None,
        intent_desc: Optional[str] = None,
    ) -> Optional[ElementHandle]:
        """用多个选择器查找元素,支持重试。

        新仓删除了旧仓的 SmartLocator lazy-import 兜底 —— 所有 CSS 选择器在
        ``timeout`` 内均未命中即降级失败。若传 ``intent_key``,叠加选择器自愈:
        - learned 前置:``SELFHEAL_ENABLED`` 开时把 registry 已学到的选择器插到候选
          最前(去重);默认关时整段不触发,与硬编码分支逐字节一致(与下面 LLM 兜底
          同一开关口径,避免"学过再关开关仍前置"的非等价)。
        - LLM 兜底:硬编码选择器全失效 + ``SELFHEAL_ENABLED`` + ``LLM_API_KEY`` 时,
          调 SelfHealLocator 快照定位并 learn。默认关时整条不触发。
        """
        # learned 前置:已学到的选择器插到候选最前,去重保序。仅在自愈开关开时生效,
        # 与下面 LLM 兜底同口径 —— 关闭后即使 registry 有 learned 也不前置,严格字节等价。
        if intent_key and settings.SELFHEAL_ENABLED:
            try:
                learned = self._registry.get(intent_key)
            except Exception:
                learned = []
            if learned:
                selectors = learned + [s for s in selectors if s not in learned]

        start_time = time.time()

        while time.time() - start_time < timeout:
            for selector in selectors:
                try:
                    element = self.page.wait_for_selector(
                        selector,
                        timeout=1000,
                        state="visible" if must_be_visible else "attached"
                    )
                    if element:
                        logger.info(f"✓ 找到元素: {selector}")
                        return element
                except Exception:
                    # 退回 query_selector_all 再试一次
                    try:
                        elements = self.page.query_selector_all(selector)
                        for elem in elements:
                            if not must_be_visible or elem.is_visible():
                                logger.info(f"✓ 找到元素: {selector}")
                                return elem
                    except Exception:
                        continue
            self.human.wait(0.3, 0.6, context="查找元素间隔")

        logger.warning(f"未找到元素,尝试了 {len(selectors)} 个选择器")

        # 自愈兜底:硬编码选择器全失效 + 开关开 + 配了 key → LLM 快照定位并 learn。
        # locate 全程 try/except 不抛;learn 失败也不打断,始终返回 handle 或 None。
        if intent_key and settings.SELFHEAL_ENABLED and settings.LLM_API_KEY:
            try:
                found = self._locator.locate(self.page, intent_key, intent_desc or intent_key)
            except Exception as exc:
                logger.warning(f"[self_heal] 定位兜底异常:{exc}")
                found = None
            if found:
                handle, sel = found
                if sel:
                    try:
                        self._registry.learn(
                            intent_key, sel, intent_desc or intent_key,
                            datetime.now(timezone.utc).isoformat(),
                        )
                    except Exception as exc:
                        logger.warning(f"[self_heal] 学习选择器失败:{exc}")
                logger.info(f"✓ 自愈定位成功: intent={intent_key} selector={sel}")
                return handle

        return None

    # ==================== 步骤1: 打开发布页面 ====================

    def _fast_open_publish_page(self) -> bool:
        """Fast-path:直连 creator 发布页,上传区就绪即成功;否则 False 交慢路径兜底。

        提速依据(2026-07-25):start() 已在 explore 验证登录,且 cookie 双域注入
        (normalize_cookies_for_injection 含 .xiaohongshu.com + creator 子域)已让
        creator 子域带登录态,故绝大多数情况可直接 goto 发布页秒进——**跳过慢路径的
        explore 重导航 + 8×2s 弹窗串行探测 + 开新窗口 + SSO 认证轮询(合计 ~25s)**。
        判据用 ``input[type='file']``(发布页必有、登录页必无,比宽泛 upload 类可靠):
        就绪即登录态生效;落到 /login 或 8s 内上传区未现 → 回退慢路径(cookie 未覆盖
        creator / 需 SSO / 风控),最坏退化到原状,不会更糟。
        """
        try:
            self.page.goto(
                "https://creator.xiaohongshu.com/publish/publish?source=official",
                wait_until="domcontentloaded", timeout=30000,
            )
        except Exception as e:
            logger.info(f"[fast-path] goto 发布页异常,回退慢路径: {e}")
            return False
        # 换页后复位虚拟光标(与慢路径切窗口后一致),避免沿用 explore 页坐标画错贝塞尔轨迹
        self.human.last_mouse_pos = None
        # 条件等待「发布页真可交互」再返回:判据 = file input 存在 **且「上传图文」tab 已渲染**。
        # 只看 input 存在会进得太快(页面 tab 栏未 hydrate)→ 把等待转嫁给 step2 的 tab 查找循环
        # 空转(实测 fast-path 后 step2 达 19.8s vs 慢路径 2s)。等 tab 就绪再走,step2 第一轮即命中。
        deadline = time.monotonic() + 12.0
        while time.monotonic() < deadline:
            url = (self.page.url or "").lower()
            if "login" in url:
                logger.info("[fast-path] 落到登录页,回退慢路径")
                return False
            try:
                ready = self.page.evaluate(r"""() => {
                    if (!document.querySelector("input[type='file']")) return false;
                    return Array.from(document.querySelectorAll('span,div,a,li')).some(el => {
                        if (el.textContent.trim() !== '上传图文') return false;
                        const r = el.getBoundingClientRect();
                        return r.width > 0 && r.height > 0;
                    });
                }""")
                if ready:
                    self.human.wait(0.3, 0.7, context="发布页就绪")  # 真人看一眼页面的自然短停顿
                    logger.info("✓ [fast-path] 直达发布页,上传区+图文tab 就绪(跳过慢链路)")
                    return True
            except Exception:
                pass
            time.sleep(0.3)
        logger.info("[fast-path] 12s 内发布页未就绪,回退慢路径")
        return False

    def step1_open_publish_page(self) -> Dict[str, Any]:
        """步骤1: 打开发布页面。

        策略:**先走 fast-path 直连 creator 发布页**(双域 cookie 带登录态,~3-5s 秒进);
        失败才回退慢路径——访问主站探索页,点击右上角「发布笔记」link 进入创作中心(会打开
        新窗口并触发 SSO 自动认证);SSO 失败时回主站再走一次 SSO 入口,仍失败则
        返回 ``need_manual_login=True``(独立信号,见 §6.4 坑#6)。
        """
        self.current_step = 1
        logger.info("=" * 60)
        logger.info("步骤1: 打开发布页面")
        logger.info("=" * 60)

        try:
            # 1.0 Fast-path:直连发布页(双域 cookie 已带登录态),成功即跳过整条慢链路
            if self._fast_open_publish_page():
                self._take_screenshot("02_fast_publish_page")
                return {"success": True, "url": self.page.url}
            logger.info("fast-path 未命中,回退传统慢路径(explore→点发布→SSO)...")

            # 1.1 访问主站探索页,验证登录状态
            logger.info("1.1 访问小红书探索页,验证登录状态...")
            self.human.navigate("https://www.xiaohongshu.com/explore")
            self.page.wait_for_selector("body", timeout=5000, state="visible")
            self._take_screenshot("01_explore_page")

            main_url = self.page.url
            if "login" in main_url.lower():
                return {
                    "success": False,
                    "error": "主站未登录,Cookie可能已失效",
                    "screenshot": self._take_screenshot("01_main_not_logged_in"),
                }
            logger.info("✓ 主站已登录")

            # 1.2 关闭可能的弹窗
            logger.info("1.2 检查并关闭可能的弹窗...")
            try:
                close_button_selectors = [
                    '.reds-mask',
                    '[aria-label="关闭"]',
                    '[aria-label="Close"]',
                    '.close-button',
                    '.modal-close',
                    'button:has-text("关闭")',
                    'button:has-text("取消")',
                    'svg[class*="close"]',
                ]
                for selector in close_button_selectors:
                    try:
                        close_btn = self.page.wait_for_selector(selector, timeout=2000, state="visible")
                        if close_btn:
                            logger.info(f"找到弹窗,点击关闭: {selector}")
                            self.human.click(close_btn, reason=f"关闭弹窗 {selector}")
                            self.human.wait(0.5, 1.0, context="弹窗关闭后")
                            break
                    except Exception:
                        continue
            except Exception:
                logger.info("没有发现弹窗,继续...")

            # 1.3 查找并点击「发布」按钮
            # explore 页右上角本身就有「发布笔记」link(指向 creator.xiaohongshu.com/publish/publish),
            # 直接点它保留 SSO 跳转新窗口创作中心。禁跳 /user/profile/me(触发风控强制扫码)。
            logger.info("1.3 查找并点击'发布'按钮...")
            publish_button_selectors = [
                'a:has-text("发布笔记")',
                'a:has-text("发布")',
                'a[href*="creator.xiaohongshu.com"]',
                'a[href*="/publish"]',
                'button:has-text("发布笔记")',
                'button:has-text("发布")',
                '.publish-button',
                '[data-v-*]:has-text("发布")',
                'svg[class*="publish"]',
                '[aria-label*="发布"]',
                '[class*="publish-btn"]',
                '[class*="create-btn"]',
            ]

            publish_button = None
            for selector in publish_button_selectors:
                try:
                    publish_button = self.page.wait_for_selector(selector, timeout=3000, state="visible")
                    if publish_button:
                        logger.info(f"✓ 找到发布按钮: {selector}")
                        break
                except Exception:
                    continue

            if not publish_button:
                logger.warning("未找到发布按钮,尝试直接访问创作中心...")
                self.page.goto("https://creator.xiaohongshu.com/publish/publish", wait_until="domcontentloaded", timeout=60000)
            else:
                logger.info("点击发布按钮(会打开新窗口)...")
                context = self.page.context
                with context.expect_page() as new_page_info:
                    try:
                        self.human.click(publish_button, reason="主站发布按钮")
                    except Exception as e:
                        logger.warning(f"拟人化点击失败: {e}")
                        logger.info("尝试再次点击...")
                        self.human.click(publish_button, reason="降级-主站发布")

                new_page = new_page_info.value
                logger.info("✓ 检测到新窗口打开")
                new_page.wait_for_load_state("domcontentloaded", timeout=60000)

                # 切换到新页面(同步更新拟人化操作层的 page 引用)
                self.page = new_page
                self.human.page = new_page
                # 换窗后复位虚拟光标:置 None 让下一次移动从新页的合理起点起步,
                # 避免沿用旧窗坐标做贝塞尔起点画错轨迹
                self.human.last_mouse_pos = None
                logger.info("✓ 已切换到新窗口")

                # 等待页面稳定并监控 URL 变化
                # 流程:初始URL(/publish/publish) -> 登录页(/login) -> 自动认证(10-15秒) -> 发布页
                logger.info("等待页面加载和自动认证完成...")
                try:
                    logger.info("等待URL稳定在发布页...")
                    self.page.wait_for_url("**/publish/publish**", timeout=30000)
                    logger.info("✓ URL已匹配发布页模式")
                    self.page.wait_for_load_state("domcontentloaded", timeout=10000)

                    final_url = self.page.url
                    logger.info(f"最终URL: {final_url}")

                    if "login" in final_url.lower():
                        logger.warning("⚠️ 页面重定向到登录页,等待自动认证...")
                        for i in range(15):
                            self.human.wait(0.8, 1.5, context="SSO等待")
                            current_url = self.page.url
                            if "login" not in current_url.lower():
                                logger.info(f"✓ 自动认证完成,当前URL: {current_url}")
                                final_url = current_url
                                break
                            if (i + 1) % 5 == 0:
                                logger.info(f"等待自动认证... ({i+1}/15秒)")
                        else:
                            logger.error("❌ 等待15秒后仍未完成自动认证")
                except Exception as e:
                    logger.warning(f"等待URL时出错: {e}")
                    final_url = self.page.url
                    logger.info(f"当前URL: {final_url}")

            self._take_screenshot("02_after_click_publish")

            # 1.3 验证是否进入创作中心发布页面
            logger.info("1.3 验证是否进入创作中心发布页面...")
            final_url = self.page.url

            # 1.3.1 检查页面内容是否为登录表单(creator 域 SSO 失败时 URL 不变但显示登录页)
            self.human.wait(2.0, 4.0, context="页面渲染")
            is_login_page = False
            try:
                login_form = self.page.query_selector('input[placeholder*="手机号"], input[type="tel"], button:has-text("登录"), .login-container, [class*="login-form"]')
                if login_form:
                    is_login_page = True
                    logger.warning("⚠️ 检测到页面为登录表单(URL 未变但实际是登录页)")
            except Exception:
                pass

            # 1.4 检查是否成功进入创作中心
            if "login" in final_url.lower() or is_login_page:
                logger.warning("⚠️ 创作中心未登录,尝试通过主站 SSO 自动认证...")
                try:
                    self.page.goto("https://www.xiaohongshu.com/explore", wait_until="domcontentloaded", timeout=30000)
                    self.human.wait(1.5, 3.0, context="SSO导航")
                    self.page.goto("https://creator.xiaohongshu.com/creator/home", wait_until="domcontentloaded", timeout=60000)
                    self.human.wait(4.0, 6.0, context="SSO认证")

                    sso_url = self.page.url
                    logger.info(f"SSO 重试后 URL: {sso_url}")
                    self._take_screenshot("02_sso_retry")

                    sso_login_form = self.page.query_selector('input[placeholder*="手机号"], input[type="tel"], button:has-text("登录")')
                    if sso_login_form or "login" in sso_url.lower():
                        logger.error("❌ SSO 自动认证失败,创作中心需要手动登录")
                        return {
                            "success": False,
                            "error": "创作中心未登录,请使用远程浏览器手动登录一次",
                            "screenshot": self._take_screenshot("02_creator_not_logged_in"),
                            "need_manual_login": True,
                        }

                    logger.info("✓ SSO 认证成功,跳转到发布页...")
                    self.page.goto("https://creator.xiaohongshu.com/publish/publish?source=official", wait_until="domcontentloaded", timeout=30000)
                    self.human.wait(2.0, 4.0, context="发布页加载")
                    final_url = self.page.url
                except Exception as sso_err:
                    logger.error(f"SSO 重试失败: {sso_err}")
                    return {
                        "success": False,
                        "error": "创作中心未登录,请使用远程浏览器手动登录一次",
                        "screenshot": self._take_screenshot("02_creator_not_logged_in"),
                        "need_manual_login": True,
                    }

            # 1.5 验证是否成功打开发布页面
            if "creator.xiaohongshu.com" in final_url and ("publish" in final_url or self._check_upload_area_exists()):
                logger.info("✓ 成功进入创作中心发布页面")
                return {"success": True, "url": final_url}
            else:
                logger.warning(f"未能确认是否进入发布页面,当前URL: {final_url}")
                logger.info("尝试直接访问发布页面...")
                self.page.goto("https://creator.xiaohongshu.com/publish/publish", wait_until="domcontentloaded", timeout=30000)
                self.human.wait(2.0, 4.0, context="页面加载")

                final_url = self._wait_for_stable_url(timeout=5)
                self._take_screenshot("03_direct_access")

                if "login" in final_url.lower():
                    return {
                        "success": False,
                        "error": "无法访问创作中心发布页面",
                        "screenshot": self._take_screenshot("03_access_failed"),
                        "need_manual_login": True,
                    }

                if "publish" in final_url or self._check_upload_area_exists():
                    logger.info("✓ 直接访问成功")
                    return {"success": True, "url": final_url}
                else:
                    return {
                        "success": False,
                        "error": "未能打开发布页面",
                        "url": final_url,
                        "screenshot": self._take_screenshot("03_failed_to_open"),
                    }

        except Exception as e:
            logger.error(f"打开发布页面失败: {e}")
            return {
                "success": False,
                "error": str(e),
                "screenshot": self._take_screenshot("02_exception"),
            }

    def _check_upload_area_exists(self) -> bool:
        """检查上传区域是否存在。"""
        upload_selectors = [
            "input[type='file']",
            ".upload-wrapper",
            ".upload-area",
            "[class*='upload']",
        ]
        for selector in upload_selectors:
            try:
                if self.page.query_selector_all(selector):
                    return True
            except Exception:
                continue
        return False

    # ==================== 步骤2: 上传图片 ====================

    _UPLOAD_ERROR = ':text("上传失败"):visible, :text("转码失败"):visible, .upload-error:visible'

    def step2_upload_images(self, image_paths: List[str]) -> Dict[str, Any]:
        """切换至图文上传区，确认本次所有图片都在编辑器中加载成功。"""
        self.current_step = 2
        if not image_paths:
            return {"success": False, "error": "没有可上传的图片"}

        try:
            if self.page.url.startswith("https://creator.xiaohongshu.com/login"):
                try:
                    self.page.wait_for_url(
                        re.compile(r"^https://creator\.xiaohongshu\.com/publish/"),
                        wait_until="domcontentloaded", timeout=30000,
                    )
                except Exception:
                    return {
                        "success": False, "need_manual_login": True,
                        "error": "创作中心未登录，请使用远程浏览器手动登录一次。",
                        "screenshot": self._take_screenshot("02_01_auto_login_timeout"),
                    }

            self._take_screenshot("03_before_upload")
            if not self._ensure_image_mode():
                return {
                    "success": False,
                    "error": "未确认进入空白的图文上传区，已停止上传",
                    "screenshot": self._take_screenshot("03_02_not_image_mode"),
                }

            # 切换后重新确认目标，只接受该控件的可见入口打开的文件选择器。
            upload = self._image_upload_input()
            if not upload or (len(image_paths) > 1 and upload.get_attribute("multiple") is None):
                return {
                    "success": False,
                    "error": "未找到可接收本次图片的上传控件",
                    "screenshot": self._take_screenshot("03_02_no_file_input"),
                }
            choose_files(self.page, self.human, upload, image_paths)

            # 页面还有头像、推荐图等 CDN 图片。只计算图片编辑区已解码的预览。
            for _ in range(15):
                if not self.page.url.startswith("https://creator.xiaohongshu.com/publish/"):
                    return {"success": False, "error": "上传图片后已离开创作中心发布页"}
                if self.page.query_selector(self._UPLOAD_ERROR):
                    return {"success": False, "error": "创作中心提示图片上传失败"}
                ready = self.page.evaluate("""expected => {
                    const cards = [...document.querySelectorAll('.img-list .img-container')];
                    return cards.length === expected && cards.every(card => {
                        const img = card.querySelector('img.img.preview');
                        return img && img.complete && img.naturalWidth > 0;
                    });
                }""", len(image_paths))
                if ready:
                    self._take_screenshot("04_after_upload")
                    return {"success": True, "uploaded_count": len(image_paths)}
                self.human.wait(0.8, 1.4, context="等待图文预览加载")

            return {
                "success": False,
                "error": f"未确认编辑器已完整加载本次 {len(image_paths)} 张图片",
                "screenshot": self._take_screenshot("04_upload_not_rendered"),
            }
        except Exception as e:
            logger.error(f"上传图片失败: {e}")
            return {
                "success": False,
                "error": str(e),
                "screenshot": self._take_screenshot("04_exception"),
            }

    # ==================== 步骤3: 等待上传处理 ====================

    def step3_wait_for_upload_processing(self, max_wait: int = 30) -> Dict[str, Any]:
        """步骤3: 等待上传处理完成(编辑界面出现 / 继续编辑按钮出现)。"""
        self.current_step = 3
        logger.info("=" * 60)
        logger.info("步骤3: 等待上传处理完成")
        logger.info("=" * 60)

        try:
            # 新版 file_chooser 上传后编辑器即时加载 —— 先快速检测，命中直接成功。
            # 关键:小红书会在编辑器打开几十秒后自动存草稿 + 重置回视频 tab，慢速
            # _find_element_with_retry(自愈 LLM)期间会错过窗口(实测 step2 结束时
            # 编辑器在、step3 慢检时已重置)。故这里抢先快速判定。
            if self._check_edit_page_loaded():
                logger.info("✓ 编辑器已即时加载(file_chooser 上传后),直接进入编辑")
                self._take_screenshot("05_editor_ready_fast")
                return {"success": True, "edit_page_loaded": True}

            logger.info("3.1 等待编辑界面加载...")
            edit_indicators = [
                "input[placeholder*='标题']",
                "input[placeholder*='填写标题']",
                "//button[contains(text(), '继续编辑')]",
                "div[contenteditable='true']",
            ]
            self._find_element_with_retry(
                edit_indicators, timeout=10,
                intent_key="editor_ready", intent_desc="编辑器就绪的指示元素",
            )
            self._take_screenshot("05_after_initial_wait")

            logger.info("3.2 检查页面状态...")
            url_current = self.page.url
            logger.info(f"当前URL: {url_current}")

            if "publish" not in url_current:
                return {
                    "success": False,
                    "error": f"页面已自动返回: {url_current}",
                    "screenshot": self._take_screenshot("05_auto_returned"),
                }

            if self._check_edit_page_loaded():
                logger.info("✓ 已自动进入编辑界面")
                self._take_screenshot("06_edit_page_loaded")
                return {"success": True, "edit_page_loaded": True}

            logger.info("3.3 查找'继续编辑'按钮...")
            continue_button = self._find_continue_edit_button()
            if continue_button:
                logger.info("✓ 找到'继续编辑'按钮")
                return {"success": True, "edit_page_loaded": False, "continue_button_found": True}

            logger.info("3.4 等待编辑界面或继续编辑按钮出现...")
            waited = 5
            while waited < max_wait:
                self.human.wait(1.5, 2.5, context="上传处理")
                waited += 2

                current_url = self.page.url
                if "publish" not in current_url:
                    return {
                        "success": False,
                        "error": f"等待过程中页面跳转: {current_url}",
                        "screenshot": self._take_screenshot("06_url_changed_during_wait"),
                    }

                if self._check_edit_page_loaded():
                    logger.info(f"✓ 编辑界面已加载(等待了{waited}秒)")
                    self._take_screenshot("06_edit_page_loaded")
                    return {"success": True, "edit_page_loaded": True, "wait_time": waited}

                continue_button = self._find_continue_edit_button()
                if continue_button:
                    logger.info(f"✓ 找到'继续编辑'按钮(等待了{waited}秒)")
                    return {"success": True, "edit_page_loaded": False, "continue_button_found": True, "wait_time": waited}

                if waited % 10 == 0:
                    logger.info(f"仍在等待... ({waited}/{max_wait}秒)")
                    self._take_screenshot(f"06_waiting_{waited}s")

            # 页面重置后无法证明草稿归属，超时即停止，避免改写已有笔记。
            return {
                "success": False,
                "error": f"等待超时({max_wait}秒),未找到编辑界面或继续编辑按钮",
                "screenshot": self._take_screenshot("06_timeout"),
            }

        except Exception as e:
            logger.error(f"等待上传处理失败: {e}")
            return {
                "success": False,
                "error": str(e),
                "screenshot": self._take_screenshot("06_exception"),
            }

    def _check_edit_page_loaded(self) -> bool:
        """视频页也可能保留隐藏标题框或搜索框，只认当前可见的笔记标题。"""
        return self.page.query_selector(
            ':is(input[placeholder*="标题"], textarea[placeholder*="标题"], input.title-input)'
            ':visible:not([type=search], [role=searchbox], [placeholder*="搜索"], '
            '[data-placeholder*="搜索"], [aria-hidden=true] *, [role=search] *)'
        ) is not None

    def _image_upload_input(self) -> Optional[ElementHandle]:
        """只接受上传区唯一的图片通道，不把视频、附件或已有草稿当成新图文。"""
        if not self.page.url.startswith("https://creator.xiaohongshu.com/publish/publish"):
            return None
        if self._check_edit_page_loaded() or self.page.query_selector(".img-list .img-container"):
            return None

        # 新版切换后旧的「上传视频」仍可能带 active，图片扩展名才是可靠判据。
        # file 本身通常隐藏，应判断其所在面板是否可见，而非要求 input 可见。
        inputs = self.page.query_selector_all(
            '.drag-over:visible input[type=file]:enabled, '
            'input.upload-input[type=file]:enabled:not(.drag-over *)'
        )
        candidates = []
        for field in inputs:
            if not field.evaluate("""el => {
                const panel = el.parentElement;
                return !panel.closest('[aria-hidden=true], [inert]')
                    && panel.checkVisibility({checkOpacity: true, checkVisibilityCSS: true});
            }"""):
                continue
            accept = (field.get_attribute("accept") or "").strip()
            if accept:
                if all(re.fullmatch(r"image/[\w.+*-]+|\.(?:jpe?g|png|webp|gif|bmp|heic|avif)", t.strip(), re.I)
                       for t in accept.split(",")):
                    candidates.append(field)
            else:
                # 旧版没有 accept，仅在确有图文专属文案时使用。
                body = self.page.inner_text("body")
                if "拖拽视频到此" not in body and (
                    "写文字生成图片" in body or "文字配图" in body or "上传图片" in body
                    or ("图片格式" in body and "图片分辨率" in body)
                ):
                    candidates.append(field)
        return candidates[0] if len(candidates) == 1 else None

    def _image_mode_ready(self) -> bool:
        """已存在可用的图片上传控件才算切换成功。"""
        return self._image_upload_input() is not None

    def _click_image_text_tab(self) -> bool:
        """只点唯一命中的页签。需要滚轮时，滚动后重新核实唯一性和原节点。"""
        tabs = self.page.locator(':text-is("上传图文"):visible')
        probe = """el => {
            const tab = el.closest('.creator-tab, [role=tab], button, a, li') || el;
            if ((tab === el && !el.matches('.creator-tab, [role=tab], button, a, li, span'))
                || el.closest(':disabled,.disabled,[aria-hidden=true],[aria-disabled=true],[inert]')
                || !el.checkVisibility({checkOpacity:true, checkVisibilityCSS:true})) return null;
            const r = el.getBoundingClientRect();
            const x = r.x + r.width / 2, y = r.y + r.height / 2;
            if (x < 0 || x >= innerWidth) return null;
            if (y < 0 || y >= innerHeight) return 'scroll';
            const hit = document.elementFromPoint(x, y);
            return (hit === tab || el.contains(hit)) ? [x,y] : null;
        }"""
        scrolled = None
        for _ in range(2):
            hits, outside = [], []
            for tab in tabs.element_handles():
                point = tab.evaluate(probe)
                if point == "scroll":
                    outside.append(tab)
                elif point:
                    hits.append((tab, point))
            # 竖向屏外的同名入口仍可能是真页签，滚动前后都必须只有一个候选。
            if len(hits) + len(outside) != 1:
                return False
            if hits:
                tab, point = hits[0]
                if scrolled and not tab.evaluate("(el, old) => el === old", scrolled):
                    return False
                self.human.click(tuple(point), reason="上传图文")
                return True
            if scrolled:
                return False
            scrolled = outside[0]
            try:
                self.human.scroll_to_element(scrolled)
            except RuntimeError:
                return False
        return False

    def _ensure_image_mode(self, tries: int = 4) -> bool:
        """等待异步切换完成，不通过重载 URL 离开正在编辑的笔记。"""
        for _ in range(tries):
            if not self.page.url.startswith("https://creator.xiaohongshu.com/publish/publish"):
                return False
            if self._image_mode_ready():
                return True
            if self._check_edit_page_loaded() or self.page.query_selector(".img-list .img-container"):
                return False
            if self._click_image_text_tab():
                self.page.wait_for_timeout(200)
            if self._image_mode_ready():
                return True
            self.human.wait(1.2, 2.0, context="等图文模式渲染")
        return self._image_mode_ready()

    def _find_continue_edit_button(self) -> Optional[ElementHandle]:
        """查找'继续编辑'按钮。"""
        continue_selectors = [
            "//button[contains(text(), '继续编辑')]",
            "//span[contains(text(), '继续编辑')]",
            "//div[contains(text(), '继续编辑')]",
            "//a[contains(text(), '继续编辑')]",
            "button:has-text('继续编辑')",
            "span:has-text('继续编辑')",
            ".btn:has-text('继续编辑')",
        ]
        for selector in continue_selectors:
            try:
                if selector.startswith("//"):
                    elements = self.page.query_selector_all(f"xpath={selector}")
                else:
                    elements = self.page.query_selector_all(selector)
                for elem in elements:
                    try:
                        if elem.is_visible() and "继续编辑" in elem.inner_text():
                            return elem
                    except Exception:
                        continue
            except Exception:
                continue
        return None

    # ============ 视频笔记分支(step2v/step3v,替代图文的 step2/3/4) ============
    #
    # 与图文分支的差别只有"媒体怎么进去"这一段:
    # - 免切 tab —— 创作中心发布页默认落地就是「上传视频」(真号采集实证),
    #   图文那个坐标点 tab 的整段在这里一行都不需要;
    # - 上传完成要等平台**转码**,判据完全不同(见 classify_video_upload_state);
    # - 没有「继续编辑」那一步(视频传完直接就在编辑器里),故无 step4v。
    # 往后的 step5/6/组件/原创声明/step7 与图文共用同一套。

    def step2v_upload_video(self, video_path: str) -> Dict[str, Any]:
        """从默认视频页点击上传，文件选择器确认后由 step3v 继续核对上传和转码。"""
        self.current_step = 2
        logger.info("=" * 60)
        logger.info(f"步骤2v: 上传视频 {video_path}")
        logger.info("=" * 60)

        try:
            self._take_screenshot("03_before_video_upload")
            extension = Path(video_path).suffix.lower()
            if extension not in XHS_VIDEO_EXTENSIONS:
                return {"success": False, "error": "不支持的视频文件格式"}
            # 图文与视频上传控件可以共存，按本次文件扩展名或视频 MIME 查找。
            upload_input = self._find_element_with_retry(
                [f"input[type='file'][accept*='{extension}' i]", "input[type='file'][accept*='video/' i]"],
                timeout=15, must_be_visible=False,
                intent_key="upload_video_input", intent_desc="隐藏的视频文件 input",
            )
            if not upload_input:
                return {
                    "success": False,
                    "error": "未找到视频上传 input 元素",
                    "screenshot": self._take_screenshot("03_no_video_file_input"),
                }
            accept = (upload_input.get_attribute("accept") or "").lower()
            tokens = {token.strip() for token in accept.split(",")}
            if extension not in tokens and not any(token.startswith("video/") for token in tokens):
                return {"success": False, "error": "无法确认视频上传 input，已停止上传"}
            choose_files(self.page, self.human, upload_input, [video_path])
            if self.page.query_selector(self._UPLOAD_ERROR):
                return {"success": False, "error": "创作中心提示视频上传失败或转码失败",
                        "observed": self._video_upload_probe(),
                        "screenshot": self._take_screenshot("04_video_upload_failed")}
            logger.info("✓ 已选择视频，交 step3v 等上传和转码")
            return {"success": True, "video_path": video_path}
        except Exception as e:
            logger.error(f"上传视频失败: {e}")
            return {
                "success": False,
                "error": str(e),
                "screenshot": self._take_screenshot("04_video_upload_exception"),
            }

    # 视频页三路判据的一次性读取:cover 区文本 / 页面文本 /「原创声明」开关是否已可点。
    # 开关那一路读 pointer-events 而不是 class:夹具实测禁用态是 pointer-events:none,
    # 而这套组件库的 class 并不随状态翻转(见 note_components.apply_original_declaration)。
    _VIDEO_PROBE_JS = r"""() => {
        const cover = document.querySelector('.cover-container');
        const sw = document.querySelector('.original-wrapper .d-switch');
        let enabled = null;
        if (sw) {
            const cs = window.getComputedStyle(sw);
            enabled = cs.pointerEvents !== 'none' && cs.display !== 'none';
        }
        return {
            cover_text: cover ? (cover.innerText || '').trim() : '',
            page_text: (document.body.innerText || '').slice(0, 4000),
            original_switch_enabled: enabled,
        };
    }"""

    def _video_upload_probe(self) -> Dict[str, Any]:
        """读一次视频上传判据的三路信号;读不到就给空值(空 ≠ 就绪,交判据函数裁决)。"""
        try:
            probe = self.page.evaluate(self._VIDEO_PROBE_JS)
        except Exception as exc:  # noqa: BLE001 — 读判据失败只当"这轮没读到"
            logger.info(f"[step3v] 读取判据异常(当作未就绪): {exc}")
            probe = None
        if not isinstance(probe, dict):
            return {"cover_text": "", "page_text": "", "original_switch_enabled": None}
        return probe

    # 连续多少轮判定 ready 才收口。视频页在"传完 → 转码 → 渲染完成态"之间会闪半态,
    # 单轮命中就放行会让 step5 打进一个还没稳的编辑器。
    _VIDEO_READY_CONFIRM_POLLS = 2

    def step3v_wait_for_video_processing(
        self, max_wait: Optional[int] = None, video_path: Optional[str] = None
    ) -> Dict[str, Any]:
        """步骤3v: 等视频上传 + 平台转码完成(判据见 ``classify_video_upload_state``)。

        ``max_wait`` 缺省**按 video_path 的文件体积伸缩**(``policy.media_timeout_s``,
        与账号子进程硬超时共用同一公式):用户会传 15-30 分钟的 GB 级视频,固定超时在
        这个量级上必错 —— 给小了大文件永远发不出去。读不到大小就退回基数。

        失败一律带**当场取证**(最后一次读到的三路判据原文)。这条路径的失败若只丢一句
        「超时」,运营除了换变量试错什么也做不了 —— 图文那边为此吃过整整一轮排查。
        """
        self.current_step = 3
        if max_wait is not None:
            timeout = max_wait
        else:
            from app.publish.policy import media_file_size, media_timeout_s

            timeout = media_timeout_s(
                media_file_size(video_path),
                base_s=settings.VIDEO_UPLOAD_TIMEOUT_BASE_S,
                per_100mb_s=settings.VIDEO_UPLOAD_TIMEOUT_PER_100MB_S,
                cap_s=settings.VIDEO_UPLOAD_TIMEOUT_CAP_S,
            )
        logger.info("=" * 60)
        logger.info(f"步骤3v: 等待视频上传+转码(上限 {timeout}s)")
        logger.info("=" * 60)

        deadline = time.monotonic() + timeout
        ready_streak = 0
        probe: Dict[str, Any] = {
            "cover_text": "", "page_text": "", "original_switch_enabled": None
        }
        state = "unknown"
        last_log = 0.0
        started = time.monotonic()
        while time.monotonic() < deadline:
            probe = self._video_upload_probe()
            if self.page.query_selector(self._UPLOAD_ERROR):
                return {"success": False, "error": "创作中心提示视频上传失败或转码失败",
                        "observed": probe, "screenshot": self._take_screenshot("05_video_failed")}
            state = classify_video_upload_state(
                probe.get("cover_text", ""),
                probe.get("page_text", ""),
                probe.get("original_switch_enabled"),
            )
            if state == "ready":
                ready_streak += 1
                if ready_streak >= self._VIDEO_READY_CONFIRM_POLLS:
                    waited = time.monotonic() - started
                    logger.info(f"✓ 视频上传+转码完成(等待 {waited:.0f}s)")
                    self._take_screenshot("05_video_ready")
                    return {
                        "success": True,
                        "state": "ready",
                        "edit_page_loaded": True,
                        "wait_time": round(waited, 1),
                        "observed": probe,
                    }
            else:
                ready_streak = 0
            elapsed = time.monotonic() - started
            if elapsed - last_log >= 15:
                last_log = elapsed
                logger.info(
                    f"…视频处理中({elapsed:.0f}/{timeout}s) state={state} "
                    f"cover={probe.get('cover_text', '')[:80]!r}"
                )
                self._take_screenshot(f"05_video_waiting_{int(elapsed)}s")
            time.sleep(1.0)

        logger.error(f"❌ 视频上传+转码超时({timeout}s),最后判定 state={state}")
        return {
            "success": False,
            "error": (
                f"视频上传/转码超时({timeout}s),最后判定 {state};"
                f"cover 区文案={probe.get('cover_text', '')[:200]!r}"
            ),
            "state": state,
            "observed": probe,
            "screenshot": self._take_screenshot("06_video_timeout"),
        }

    # ============ 播客分支(step2a/step3a,替代图文的 step2/3/4) ============
    #
    # 取证状态(2026-08-08 真号取证,账号9,账号「米之木木」,
    # data/scene_captures/podcast_selectors/):**弹窗内部已取证**。
    # - 弹窗容器 ``.audio-upload-modal``(完整链
    #   ``.d-modal.d-modal-centered.d-modal-no-footer.creator-modal-style.audio-upload-modal``);
    # - 弹窗里**两个** file input **class 完全相同**(都是 ``input.upload-input``),
    #   **唯一的区分特征是 accept**:音频 ``.mp3,.wav,.aac,.flac,.m4a``、
    #   封面 ``.jpg,.jpeg,.png,.webp``。没有第二个可用特征——别再找别的了;
    # - 「去发布」解禁判据:音频卡出现绿勾「上传成功」+ 封面缩略图渲染完成,两者约 2 秒内
    #   同时达成,按钮 ``disabled`` 属性消失、class 里**不含**任何 disabled 字样。
    #   ⚠️ 该轮用 10 分 15 秒 / 2.35MB 的音频测,解禁几乎即时,**未观测到视频那种
    #   "转码等待"阶段**;接近 2 小时上限的长音频有没有额外等待**没验证过**。
    #
    # 发播客 tab 首屏的 ``input[type=file]`` 数量实测为 **0** —— 与视频 tab(首屏就有
    # 一个隐藏 input)完全不同:input 是点开弹窗后才挂上去的,所以必须先开弹窗。
    #
    # 这两步仍写成 **fail-loud**:定位不到就带当场取证报错,**绝不静默假装做过**。
    # 媒体步失败 = 整条发布任务失败(与视频的 step2v/step3v 同级),交状态机排重试。

    # 其他 tab 可能保留同类文件控件。只允许给当前打开的音频弹窗选文件。
    _AUDIO_MODAL = ".audio-upload-modal"
    _AUDIO_FILE_INPUT_SELECTORS = [
        f"{_AUDIO_MODAL}:visible input[type='file'][accept*='.mp3']",
        f"{_AUDIO_MODAL}:visible input[type='file'][accept*='audio/']",
    ]
    # 音频封面 file input:同一个 class,靠图片 accept 与音频那个分开。
    # 万一区分不出来(候选就是刚才那个音频 input)就**不传封面**,
    # 绝不把封面灌进音频位——那会把已传好的音频顶掉。
    _AUDIO_COVER_INPUT_SELECTORS = [
        f"{_AUDIO_MODAL}:visible input[type='file'][accept*='.jpg']",
        f"{_AUDIO_MODAL}:visible input[type='file'][accept*='image/']",
    ]
    # 「去发布」按钮:实拍确认未传音频时禁用、传完即翻转,故它是上传完成的主判据。
    # 精确文本匹配已取证够用(``_GO_PUBLISH_TEXTS``),按钮无稳定 class 可挂。
    _GO_PUBLISH_TEXTS = ("去发布",)

    def step2a_upload_audio(
        self, audio_path: str, cover_path: Optional[str] = None
    ) -> Dict[str, Any]:
        """步骤2a: 打开「上传音频」弹窗，分别从可见入口选择音频和指定封面。

        点按钮前先尽力关引导浮层:实测「播客合集上线啦」的 popover 正压在这颗按钮上。
        **关不掉是常态**(08-08 取证四招全无效),所以真正走通的不是关、是**绕** ——
        浮层没关掉时改点按钮右侧那条没被压住的暴露缝穿透它(``upload_audio_click_point``);
        缝算不出来(尺寸/形态变了)才退回直接点按钮元素。

        未指定封面时沿用平台默认值，指定了却无法选择或上传时停止发布。
        """
        from app.browser import podcast as podcast_page

        self.current_step = 2
        logger.info("=" * 60)
        logger.info(f"步骤2a: 上传播客音频 {audio_path}")
        logger.info("=" * 60)

        try:
            if not podcast_page.ensure_podcast_tab(self.page, self.human):
                return {
                    "success": False,
                    "error": (
                        "切不到「发播客」tab,当前激活的是 "
                        f"{podcast_page.active_tab_text(self.page)!r}"
                    ),
                    "screenshot": self._take_screenshot("03_podcast_tab_failed"),
                }
            tooltip = podcast_page.dismiss_guide_tooltip(self.page, self.human)
            self._take_screenshot("03_before_audio_upload")

            button = self.page.query_selector(podcast_page.UPLOAD_AUDIO_BUTTON)
            if button is None:
                return {
                    "success": False,
                    "error": f"未找到「上传音频」按钮({podcast_page.UPLOAD_AUDIO_BUTTON})",
                    "observed": self._audio_probe(),
                    "screenshot": self._take_screenshot("03_no_upload_audio_button"),
                }
            # 浮层关不掉是**常态**(08-08 取证四招全无效):此时改点按钮右侧那条没被
            # 压住的暴露缝,穿透浮层点中按钮。缝算不出来(尺寸变了 / 形态变了)就退回
            # 直接点按钮元素 —— 没观测过的遮挡形态下瞎点坐标比点在浮层上更糟。
            sliver = (
                podcast_page.upload_audio_click_point(self.page)
                if tooltip.get("present_after") else None
            )
            if sliver is not None:
                logger.info(f"引导浮层没关掉,改点按钮右侧暴露缝 {sliver}")
                self.human.click(sliver, reason="穿透引导浮层点「上传音频」")
            else:
                self.human.click(button, reason="打开上传音频弹窗")
            self.human.wait(1.0, 1.8, context="等上传音频弹窗渲染")

            upload_input = self._find_element_with_retry(
                self._AUDIO_FILE_INPUT_SELECTORS,
                timeout=15, must_be_visible=False,
                intent_key="upload_audio_input", intent_desc="上传音频弹窗内的音频 file input",
            )
            if upload_input is None or not upload_input.evaluate(
                "(el, modal) => !!el.closest(modal) && /\\.mp3|audio\\//i.test(el.accept)", self._AUDIO_MODAL
            ):
                return {
                    "success": False,
                    "error": (
                        "上传音频弹窗里没找到音频 file input(accept 含 .mp3 的那个);"
                        f"引导浮层处理结果 {tooltip}"
                    ),
                    "observed": self._audio_probe(),
                    "screenshot": self._take_screenshot("03_no_audio_file_input"),
                }
            choose_files(self.page, self.human, upload_input, [audio_path])
            if self.page.query_selector(self._UPLOAD_ERROR):
                return {"success": False, "error": "创作中心提示音频上传失败",
                        "observed": self._audio_probe(),
                        "screenshot": self._take_screenshot("04_audio_upload_failed")}
            logger.info("✓ 已选择音频，交 step3a 等上传完成")

            cover_applied = self._set_audio_cover(cover_path, upload_input)
            if cover_applied["status"] == "error":
                return {"success": False, "error": f"音频封面上传失败：{cover_applied['reason']}",
                        "audio_cover": cover_applied, "tooltip": tooltip,
                        "observed": self._audio_probe(),
                        "screenshot": self._take_screenshot("04_audio_cover_failed")}
            return {"success": True, "audio_path": audio_path,
                    "audio_cover": cover_applied, "tooltip": tooltip}
        except Exception as e:
            logger.error(f"上传音频失败: {e}")
            return {
                "success": False,
                "error": str(e),
                "screenshot": self._take_screenshot("04_audio_upload_exception"),
            }

    def _set_audio_cover(self, cover_path: Optional[str], audio_input) -> Dict[str, Any]:
        """给播客设置指定的音频封面，选错入口或上传失败时返回错误。

        ``audio_input`` 传进来只为一件事:**排除它** —— 弹窗里两个 file input 的 class
        完全一样(``input.upload-input``),全靠 accept 分辨;若按图片 accept 找到的恰好
        就是刚才那个音频 input,说明这一刻区分不出来,此时**宁可不设封面也绝不把封面灌进
        音频位**(那会把已传好的音频顶掉)。
        """
        if not cover_path:
            return {"status": "skipped", "reason": "no_cover_requested"}
        cover_input = None
        for selector in self._AUDIO_COVER_INPUT_SELECTORS:
            try:
                candidate = self.page.query_selector(selector)
            except Exception:  # noqa: BLE001
                candidate = None
            if candidate is None:
                continue
            try:
                if audio_input is not None and candidate.evaluate(
                    "(el, other) => el === other", audio_input
                ):
                    continue
            except Exception:  # noqa: BLE001 — 比不出来就当它可能是同一个,跳过
                continue
            cover_input = candidate
            break
        if cover_input is None:
            logger.warning("[step2a] 未找到独立于音频的封面上传入口，停止发布")
            return {"status": "error", "reason": "audio_cover_input_not_found"}
        try:
            choose_files(self.page, self.human, cover_input, [cover_path])
            if self.page.query_selector(self._UPLOAD_ERROR):
                raise RuntimeError("创作中心提示音频封面上传失败")
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[step2a] 音频封面上传失败: {exc}")
            return {"status": "error", "reason": f"audio_cover_set_input_failed: {exc}"}
        return {"status": "done", "cover_path": cover_path}

    def _audio_probe(self) -> Dict[str, Any]:
        """读一次播客上传现场的证据(失败时随 error 交出去,别只丢一句"没找到")。"""
        js = r"""() => {
            const inputs = Array.from(document.querySelectorAll("input[type='file']"))
                .map(el => ({cls: el.className || '', accept: el.getAttribute('accept') || ''}));
            const btn = Array.from(document.querySelectorAll('button'))
                .filter(b => (b.innerText || '').trim() === '去发布')
                .map(b => ({cls: b.className || '',
                            disabled: b.hasAttribute('disabled'),
                            aria: b.getAttribute('aria-disabled')}));
            return {
                file_inputs: inputs,
                go_publish: btn,
                audio_modal_present: !!document.querySelector('%s'),
                page_text: (document.body.innerText || '').slice(0, 1500),
            };
        }""" % self._AUDIO_MODAL
        try:
            got = self.page.evaluate(js)
        except Exception as exc:  # noqa: BLE001 — 取证本身绝不制造新异常
            return {"probe_error": str(exc)}
        return got if isinstance(got, dict) else {}

    def step3a_wait_for_audio_upload(
        self, max_wait: Optional[int] = None, audio_path: Optional[str] = None
    ) -> Dict[str, Any]:
        """步骤3a: 等音频上传完成 —— 判据 = 「去发布」按钮从禁用翻转成可点,然后点它。

        ``max_wait`` 缺省**按 audio_path 的文件体积伸缩**(``policy.media_timeout_s``,
        与视频 step3v 及账号子进程硬超时共用同一公式,配置项也沿用 ``VIDEO_UPLOAD_TIMEOUT_*``
        —— 公式只看字节数,与"视频"这个字面无关,不为改个名去动 .env + manifest + worker 三处)。

        为什么以「去发布」的禁用态为主判据:实拍确认未传音频时它是禁用的,所以它翻转
        就是"平台认为音频到位了"的最直接信号。禁用态形态**已取证**(08-08,账号9:解禁时
        ``disabled`` 属性消失、class 不含任何 disabled 字样),判据收在纯函数
        ``go_publish_enabled`` 里;那里仍把 ``disabled`` 属性 / ``aria-disabled`` / class 含
        disabled 三路都读、**全都不表示禁用**才算可点(取"与"而不是"或":多读两路成本为零,
        平台哪天改成挂 class 也不漏判;读不懂的形态一律当禁用,宁可等到超时也不点一颗可能
        禁用的按钮 —— 图文那边 2026-08-02 就栽在点禁用按钮换来一句"发布超时")。

        失败一律带**当场取证**(最后一次读到的 file input / 按钮属性 / 页面文本)。
        """
        self.current_step = 3
        if max_wait is not None:
            timeout = max_wait
        else:
            from app.publish.policy import media_file_size, media_timeout_s

            timeout = media_timeout_s(
                media_file_size(audio_path),
                base_s=settings.VIDEO_UPLOAD_TIMEOUT_BASE_S,
                per_100mb_s=settings.VIDEO_UPLOAD_TIMEOUT_PER_100MB_S,
                cap_s=settings.VIDEO_UPLOAD_TIMEOUT_CAP_S,
            )
        logger.info("=" * 60)
        logger.info(f"步骤3a: 等音频上传完成(上限 {timeout}s)")
        logger.info("=" * 60)

        deadline = time.monotonic() + timeout
        started = time.monotonic()
        last_log = 0.0
        observed: Dict[str, Any] = {}
        while time.monotonic() < deadline:
            observed = self._audio_probe()
            if self.page.query_selector(self._UPLOAD_ERROR):
                return {"success": False, "error": "创作中心提示音频或封面上传失败",
                        "observed": observed, "screenshot": self._take_screenshot("05_audio_failed")}
            buttons = observed.get("go_publish") or []
            ready = next((b for b in buttons if _go_publish_enabled(b)), None)
            if ready is not None:
                waited = time.monotonic() - started
                logger.info(f"✓ 音频上传完成,「去发布」已可点(等待 {waited:.0f}s)")
                self._take_screenshot("05_audio_ready")
                target = _find_button_by_text(self.page, self._GO_PUBLISH_TEXTS)
                if target is None:
                    return {"success": False,
                            "error": "「去发布」读到可点但取元素时没了(页面正在重渲染?)",
                            "observed": observed,
                            "screenshot": self._take_screenshot("06_go_publish_vanished")}
                self.human.click(target, reason="去发布")
                self.human.wait(1.5, 2.5, context="等发布表单渲染")
                return {"success": True, "wait_time": round(waited, 1),
                        "edit_page_loaded": True, "observed": observed}
            elapsed = time.monotonic() - started
            if elapsed - last_log >= 15:
                last_log = elapsed
                logger.info(
                    f"…音频上传中({elapsed:.0f}/{timeout}s) 「去发布」按钮 {buttons}"
                )
                self._take_screenshot(f"05_audio_waiting_{int(elapsed)}s")
            time.sleep(1.0)

        logger.error(f"❌ 音频上传超时({timeout}s)")
        return {
            "success": False,
            "error": (
                f"音频上传超时({timeout}s):「去发布」按钮始终未翻转成可点。"
                f"当场取证 file_inputs={observed.get('file_inputs')} "
                f"go_publish={observed.get('go_publish')}"
            ),
            "observed": observed,
            "screenshot": self._take_screenshot("06_audio_timeout"),
        }

    def ensure_editor_interactable(self, tries: int = 5) -> bool:
        """确认标题输入框**真的可交互**(在视口内、且中心点没被别的东西盖住)才放行。

        视频页的编辑区不像图文那样传完即定型:封面卡「智能推荐封面生成中」是独立异步
        任务,期间上方区域高度会变,标题框的 rect 一路漂移;而 step5 是按**坐标**做拟人
        点击的(不持 ElementHandle,规避 React 重渲染脱离),坐标一旦落在遮挡物上,
        打出去的字就进不了标题框,还不会报错。故这里用 ``elementFromPoint`` 反查中心点
        命中的到底是不是这个输入框 —— rect 本身在这个页面上不可信。
        """
        selector = ":is(input[placeholder*='标题'],textarea[placeholder*='标题'],input.title-input)"
        for attempt in range(1, tries + 1):
            try:
                field = self.page.query_selector(selector + self._EDITABLE, strict=True)
                if field:
                    self.human.scroll_to_element(field)
                    if field.evaluate("""el => {
                        const r = el.getBoundingClientRect();
                        const hit = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2);
                        return r.top >= 0 && r.bottom <= innerHeight && el.contains(hit);
                    }"""):
                        return True
            except Exception as exc:  # 重新定位重渲染或临时被浮层遮挡的输入框
                logger.info(f"[编辑区可交互校验] 第 {attempt}/{tries} 次: {exc}")
            self.human.wait(0.8, 1.5, context="等编辑区稳定")
        return False

    def wait_for_submit_enabled(self, timeout: int = 120) -> Dict[str, Any]:
        """等 ``<xhs-publish-btn>`` 的禁用和加载状态均解除才放行点发布。

        视频页刚进编辑器时该属性是 ``"true"``(真号夹具实测);它**何时**翻转没有实测
        结论(可能等封面生成、可能等标题非空)。所以这里不猜条件、只等结果,超时就带
        当场的属性快照报错 —— 点一个禁用按钮永远不可能发布成功,只会换来一句"发布超时"
        (图文那边 2026-08-02 真号事故就是这么来的)。

        host 不存在同样判 **not ready**:那是页面状态异常,不是"可以点了"。
        """
        js = r"""() => {
            const h = document.querySelector('xhs-publish-btn');
            if (!h) return {found: false};
            return {
                found: true,
                submit_disabled: h.getAttribute('submit-disabled'),
                submit_loading: h.getAttribute('submit-loading'),
            };
        }"""
        deadline = time.monotonic() + timeout
        st: Dict[str, Any] = {"found": False}
        while time.monotonic() < deadline:
            try:
                got = self.page.evaluate(js)
            except Exception:  # noqa: BLE001
                got = None
            if isinstance(got, dict):
                st = got
                if (st.get("found") and str(st.get("submit_disabled")).lower() != "true"
                        and str(st.get("submit_loading")).lower() != "true"):
                    return {"ready": True, "observed": st}
            time.sleep(1.0)
        logger.warning(f"[step7 前置] 发布按钮 {timeout}s 内未就绪,当场取证: {st}")
        return {"ready": False, "observed": st}

    # ==================== 步骤4: 进入编辑界面 ====================

    def step4_enter_edit_page(self, continue_button: Optional[ElementHandle] = None) -> Dict[str, Any]:
        """步骤4: 点击'继续编辑'进入编辑界面。"""
        self.current_step = 4
        logger.info("=" * 60)
        logger.info("步骤4: 进入编辑界面")
        logger.info("=" * 60)

        try:
            if self._check_edit_page_loaded():
                logger.info("✓ 已在编辑界面,无需操作")
                return {"success": True, "already_in_edit_page": True}

            if not continue_button:
                logger.info("4.1 查找'继续编辑'按钮...")
                continue_button = self._find_continue_edit_button()

            if not continue_button:
                return {
                    "success": False,
                    "error": "未找到'继续编辑'按钮",
                    "screenshot": self._take_screenshot("07_no_continue_button"),
                }

            logger.info("4.2 点击'继续编辑'按钮...")
            url_before_click = self.page.url
            self._take_screenshot("07_before_click_continue")
            self.human.click(continue_button, reason="继续编辑按钮")
            self.page.wait_for_load_state("domcontentloaded", timeout=10000)
            self._take_screenshot("08_after_click_continue")

            logger.info("4.3 等待编辑界面加载...")
            max_wait = 20
            waited = 0
            while waited < max_wait:
                current_url = self.page.url
                if current_url != url_before_click and "publish" not in current_url:
                    return {
                        "success": False,
                        "error": f"点击后页面跳转: {current_url}",
                        "screenshot": self._take_screenshot("08_url_changed"),
                    }

                if self._check_edit_page_loaded():
                    logger.info(f"✓ 编辑界面已加载(等待了{waited}秒)")
                    self._take_screenshot("08_edit_page_loaded")
                    return {"success": True, "wait_time": waited}

                self.human.wait(1.5, 2.5, context="编辑页加载")
                waited += 2
                if waited % 6 == 0:
                    logger.info(f"仍在等待... ({waited}/{max_wait}秒)")
                    self._take_screenshot(f"08_waiting_{waited}s")

            return {
                "success": False,
                "error": f"等待编辑界面超时({max_wait}秒)",
                "screenshot": self._take_screenshot("08_timeout"),
            }

        except Exception as e:
            logger.error(f"进入编辑界面失败: {e}")
            return {
                "success": False,
                "error": str(e),
                "screenshot": self._take_screenshot("08_exception"),
            }

    # ==================== 步骤5: 填写标题和内容 ====================

    # 输入正文、添加话题和 @ 提及必须命中同一个可编辑区域。
    _EDITABLE = (
        ":visible:not([disabled]):not([readonly]):not([type=search]):not([role=searchbox])"
        ":not([placeholder*='搜索']):not([data-placeholder*='搜索'])"
    )
    _CONTENT_SELECTORS = [
        "div.tiptap.ProseMirror[contenteditable='true']",
        "div[contenteditable='true'][data-placeholder*='正文']",
        "div[contenteditable='true'][placeholder*='正文']",
        "div[contenteditable='true'][placeholder*='内容']",
        "textarea[placeholder*='正文']",
        "textarea[placeholder*='内容']",
        "div.c-input[contenteditable='true']",
        "div[contenteditable='true']",
    ]

    def _type_into_robust(
        self,
        selectors: List[str],
        value: str,
        *,
        intent_key: Optional[str] = None,
        intent_desc: Optional[str] = None,
        tries: int = 3,
    ) -> tuple:
        """滚回目标框并验焦点，重渲染后按同一选择器复查实际写入值。"""
        from app.browser.sync_human_actions import sanitize_typing_text

        expected = sanitize_typing_text(value)
        label = intent_desc or intent_key or "输入框"
        last_err = f"未找到{label}"
        for attempt in range(tries):
            if attempt:
                self.human.wait(0.5, 1.0, context="填入重试")
            try:
                for selector in selectors:
                    field = self.page.locator(selector + self._EDITABLE)
                    matches = field.count()
                    if matches > 1:
                        return False, f"存在多个可用的{label}，已停止输入"
                    if matches == 1:
                        break
                else:
                    last_err = f"未找到唯一可用的{label}"
                    continue

                # 坐标点击前由动作层滚动到可见区域并复查落点，防止焦点落入遮挡物。
                self.human.click(field.element_handle(timeout=1000), reason=f"聚焦{label}")
                self.human.wait(0.2, 0.5, context="聚焦后停顿")
                # 聚焦会触发重渲染。Locator 重新定位当前节点，禁止向别的框发送清空和输入键。
                current = field.evaluate(
                    "el => el === document.activeElement ? (el.value ?? el.innerText) : null",
                    timeout=1000,
                )
                if current is None:
                    last_err = f"{label}未获取焦点"
                    continue
                self.human.type_text(None, expected, click_first=False, clear_first=bool(current))
                actual = field.evaluate("el => el.value ?? el.innerText", timeout=1000)
                # Tiptap 的段落边界可能多出换行，行内空格可能渲染为不换行空格。
                if actual.split() == expected.split():
                    logger.info(f"[{intent_key}] 已核对{label}({len(expected)}字)")
                    return True, None
                last_err = f"{label}回读不符，预期 {len(expected)} 字，实际 {len(actual)} 字"
            except Exception as e:
                last_err = str(e)
        return False, last_err

    def step5_fill_content(self, title: str, content: str) -> Dict[str, Any]:
        """步骤5: 填写标题和内容。

        §6.4 坑#4/#5:
        - 正文剥结尾 ``#话题`` 串(单一来源,交 step6 受控插入)
        - 标题按 get_display_length 硬截断 ≤20(新仓无 AI 缩减)
        - 正文安全截断 900
        """
        self.current_step = 5
        logger.info("=" * 60)
        logger.info("步骤5: 填写标题和内容")
        logger.info("=" * 60)

        # 正文:剥结尾话题串(单一来源)
        _before = content
        content = strip_trailing_hashtags(content)
        if content != _before:
            _stripped = _before[len(content):].strip()
            logger.info(f"5.0 已剥离正文末尾话题串(交由 step6 统一插入): {_stripped[:120]}")

        # 正文安全截断
        if len(content) > XHS_MAX_BODY_LENGTH:
            logger.warning(f"正文 {len(content)} 字超过安全上限 {XHS_MAX_BODY_LENGTH} 字,截断(标签另占约 60 字)")
            content = truncate_body(content)

        # 标题硬截断 ≤20
        _title_before = title
        title = truncate_title(title)
        if title != _title_before:
            logger.warning(f"标题显示长度超 {XHS_MAX_TITLE_DISPLAY},硬截断: '{_title_before}' -> '{title}'")

        try:
            title_selectors = [
                "input[placeholder*='标题']",
                "textarea[placeholder*='标题']",
                "input.title-input",
            ]
            logger.info(f"5.1 填写标题: {title} ({len(title)}字符)")
            ok, err = self._type_into_robust(
                title_selectors, title,
                intent_key="title_input", intent_desc="笔记标题输入框",
            )
            if not ok:
                return {
                    "success": False,
                    "error": f"填写标题失败: {err}",
                    "screenshot": self._take_screenshot("09_title_fill_failed"),
                }
            self._take_screenshot("09_title_filled")
            logger.info(f"✓ 标题已填写 ({len(title)}字符)")

            logger.info(f"5.2 填写内容({len(content)}字符)...")
            ok, err = self._type_into_robust(
                self._CONTENT_SELECTORS, content,
                intent_key="content_input", intent_desc="笔记正文输入框",
            )
            if not ok:
                return {
                    "success": False,
                    "error": f"填写内容失败: {err}",
                    "screenshot": self._take_screenshot("10_content_fill_failed"),
                }
            self._take_screenshot("10_content_filled")
            logger.info("✓ 内容已填写")

            return {
                "success": True,
                "title_length": len(title),
                "content_length": len(content),
            }

        except Exception as e:
            logger.error(f"填写内容失败: {e}")
            return {
                "success": False,
                "error": str(e),
                "screenshot": self._take_screenshot("10_exception"),
            }

    # ==================== 步骤6: 设置发布选项(话题) ====================

    def _find_content_box(self):
        """沿用步骤 5 的正文优先级，同级控件不唯一时拒绝猜测。"""
        for sel in self._CONTENT_SELECTORS:
            el = self.page.query_selector(sel + self._EDITABLE, strict=True)
            if el is not None:
                return el
        return None

    def _focus_content_box(self, content_el, reason: str) -> bool:
        """**先滚进视口再点,点完必须验焦点**;最多两轮,成功返回 True。

        2026-08-03 文字版事故:超长竖图把正文框顶出视口,拿 getBoundingClientRect 的中心
        直接点,落在页面顶栏(实测 y=72,对照正常轮播 y=788),点击根本没进正文框,光标
        不在,``#话题`` 打进虚空,6 个话题全报 no_floating_layer —— 而日志看起来只是
        "没匹配上"。标签是核心分发渠道,静默全丢等于白发。@ 提及同一个框同一个坑,故共用。
        """
        focused = False
        for focus_try in (1, 2):
            try:
                self.human.click(content_el, reason=reason)
            except RuntimeError as exc:
                logger.warning(f"正文框不可点击(第 {focus_try} 次): {exc}")
                continue
            focused = self.page.evaluate("el => el === document.activeElement", content_el)
            if focused:
                break
            logger.warning(
                f"聚焦正文框后焦点不在编辑区(第 {focus_try} 次),重滚动重点"
            )
        return focused

    def step6_set_publish_options(
        self,
        tags: Optional[List[str]] = None,
        location: Optional[str] = None,
    ) -> Dict[str, Any]:
        """步骤6: 添加话题标签(可选)。

        §6.4 坑#4:去重截断 ≤10 + 下拉精确/完整前缀匹配 + 失败回删。
        """
        self.current_step = 6
        logger.info("=" * 60)
        logger.info("步骤6: 设置发布选项")
        logger.info("=" * 60)

        try:
            options_set = []
            # 逐话题记账:调用方要拿它回显给运营(参数被静默丢弃时当场可见,不用等
            # 笔记发出去人工读正文才发现 —— 2026-08-03 运营为此白删了一篇笔记)
            topics_applied: List[str] = []
            # 失败条目带当场证据(候选文案 / 条数 / 浮层 class / 正文框回读),故值不止 str
            topics_failed: List[Dict[str, Any]] = []

            if tags and len(tags) > 0:
                # 去重 + 截断 ≤10(纯函数)
                tags = dedupe_topics(tags)
                # 走主仓(薯营家)实证过的下拉精选流:逐个输入 #tag → 等下拉 → JS 只读定位
                # 精确匹配项坐标 → 拟人真实鼠标点击选中 → 生成**真话题实体**(蓝色可点击 chip),
                # 纯文本 #tag 只是文字不参与话题分发。无精确匹配则 Escape+回删,绝不留残缺文本
                # (残缺话题会撑爆 10 个上限拦发布,RCA 2026-05-18)。
                # 历史注:旧版曾因"逐个等下拉要几十秒、编辑器驻留窗口撑不住"降级成纯文本——
                # 那个慢主因是 camoufox humanize 与贝塞尔双重拟人化叠乘(单击 24s),已根治
                # (单击 1.3s),现在每个话题全流程 ~5-7s,窗口内绰绰有余,故恢复下拉精选流。
                logger.info(f"6.1 下拉精选流添加话题: {tags}")
                try:
                    # 找框 + **先滚进视口再点、点完验焦点**(2026-08-03 文字版事故的两层修,
                    # 详见 _focus_content_box);两个 helper 与 step6b 的 @ 提及共用。
                    content_el = self._find_content_box()
                    if content_el is None:
                        logger.warning("未找到正文框,跳过话题(不阻断发布)")
                        topics_failed = [
                            {"tag": str(t), "reason": "content_box_not_found"} for t in tags
                        ]
                    else:
                        focused = self._focus_content_box(content_el, reason="聚焦正文框(添加话题)")
                        if not focused:
                            logger.warning("正文框聚焦失败,跳过话题(不阻断发布,但如实记账)")
                            topics_failed = [
                                {"tag": str(t), "reason": "content_box_focus_failed"}
                                for t in tags
                            ]
                            raise RuntimeError("content_box_focus_failed")
                        self.human.press_key("Control+End", reason="光标移到正文末尾")
                        self.human.press_key("Enter", reason="话题另起一行")
                        added = 0
                        # Tiptap 输入时是 suggestion，选中后才会在本编辑器中生成带 id 的话题链接。
                        tiptap = content_el.evaluate("el => el.matches('.tiptap.ProseMirror')")
                        count_links = """(el, name) => Array.from(
                            el.querySelectorAll('a.tiptap-topic[data-topic][contenteditable=false]')
                        ).filter(a => {
                            try {
                                const data = JSON.parse(a.dataset.topic);
                                return data.id && data.name.replace(/^#/, '') === name;
                            } catch { return false; }
                        }).length"""

                        for tag_idx, tag in enumerate(tags):
                            tag_name = str(tag).lstrip("#").strip()
                            tag_text = f"#{tag_name}"
                            before = read_editor_tail(content_el)
                            previous = content_el.evaluate(count_links, tag_name) if tiptap else 0
                            self.human.type_text(None, tag_text, click_first=False)
                            logger.info(f"   [{tag_idx+1}/{len(tags)}] 输入话题: {tag_text}")

                            # 下拉内容异步返回，第一帧可能只剩图片工具栏的「编辑」。
                            for tick in range(7):
                                delay = (1.4, 1.8) if not tick else (0.6, 0.9)
                                self.human.wait(*delay, context="等待话题下拉")
                                menu = self.page.query_selector("#creator-editor-topic-container:visible")
                                if menu:
                                    labels = menu.eval_on_selector_all(
                                        ".item > .name", "els => els.map(el => el.innerText.trim())"
                                    )
                                    option_pos = {
                                        "success": False,
                                        "reason": "no_exact_match" if labels else "topic_dropdown_not_shown",
                                        "candidates": labels[:10], "item_count": len(labels),
                                        "layer_class": "creator-editor-topic-container",
                                    }
                                    if tag_text in labels:
                                        # 候选可能在枚举后被替换，按名称重新取，不能沿用旧行号。
                                        target = menu.evaluate_handle("""(el, tag) =>
                                            Array.from(el.querySelectorAll('.item > .name'))
                                                .find(node => node.innerText.trim() === tag)
                                        """, tag_text).as_element()
                                        if not target:
                                            continue
                                        try:
                                            self.human.scroll_to_element(target)
                                        except RuntimeError:
                                            option_pos["reason"] = "topic_option_obscured"
                                            continue
                                        point = target.evaluate("""(el, tag) => {
                                            const r = el.getBoundingClientRect();
                                            const x = r.left + r.width/2, y = r.top + r.height/2;
                                            return el.innerText.trim() === tag &&
                                                el.parentElement?.contains(document.elementFromPoint(x,y)) ? {x,y} : null;
                                        }""", tag_text)
                                        if point:
                                            option_pos.update(point, success=True, matched=tag_text)
                                        else:
                                            option_pos["reason"] = "topic_option_obscured"
                                else:
                                    # 旧版视频/播客页面继续按编辑器所在列排除预览镜像。
                                    option_pos = select_topic_option(
                                        self.page.evaluate(COLLECT_LAYERS_JS, tag_name),
                                        tag_name, editor_rect=content_el.bounding_box(),
                                    )
                                    if option_pos.get("success") and not re.fullmatch(
                                        r"#?\s*" + re.escape(tag_name)
                                        + r"(?:\s+[\d,.]+[千万亿]?\s*(?:次|人)?(?:浏览|参与|阅读|观看|讨论)(?:讨论)?)?",
                                        option_pos["matched"],
                                    ):
                                        option_pos.update(success=False, reason="no_exact_match")
                                if option_pos.get("success"):
                                    break

                            if option_pos.get("success"):
                                try:
                                    self.human.click((option_pos["x"], option_pos["y"]),
                                                     reason=f"点击话题选项: {tag_text}")
                                except RuntimeError:
                                    option_pos.update(success=False, reason="topic_option_obscured")
                                if tiptap and option_pos["success"]:
                                    for _ in range(5):
                                        if content_el.evaluate(count_links, tag_name) > previous:
                                            break
                                        self.human.wait(0.2, 0.4, context="确认话题链接")
                                    else:
                                        option_pos.update(success=False, reason="topic_link_not_created")
                            if option_pos.get("success"):
                                added += 1
                                topics_applied.append(tag_name)
                            else:
                                # 没定位到选项:回删刚输入的 #tag,绝不留残缺文本。
                                # 回删**之前**先取证(回删后正文框就看不出打进去过什么了)。
                                detail = topic_failure_detail(
                                    tag_name, option_pos, read_editor_tail(content_el)
                                )
                                # 「没找到下拉」「下拉没弹」和「下拉里没这词」是两种处置,日志
                                # 也别糊在一起:前两个是我们的定位/采集失灵(要改代码),只有
                                # 后者是词本身不存在(换词)。与 @ 侧同一条分级线(2026-08-17)。
                                _fail_log = (
                                    logger.info
                                    if detail["reason"] == "no_exact_match"
                                    else logger.warning
                                )
                                _fail_log(
                                    f"   话题未选中({detail['reason']}),回删该话题不插入"
                                    f" | 浮层候选 {detail.get('candidates')}"
                                    f" | 浮层 {detail.get('layer_class')}"
                                    f" 共 {detail.get('layers_seen')} 层"
                                    f",被拒 {detail.get('rejected_classes')}"
                                    f" | 正文框末尾「{detail['editor_tail']}」"
                                )
                                topics_failed.append(detail)
                                try:
                                    self.page.keyboard.press("Escape")
                                    for _ in range(len(tag_text)):
                                        tail = read_editor_tail(content_el)
                                        if tail == before or not residual_typed_len(tail, tag_text):
                                            break
                                        if not self.page.evaluate("el => el === document.activeElement", content_el):
                                            break
                                        self.human.press_key("Backspace", reason="撤回未选中的话题")
                                except Exception as _be:
                                    logger.info(f"   回删话题异常: {_be}")
                            self.human.wait(0.8, 1.5, context="话题处理")
                        logger.info(f"✓ 话题添加完成: {added}/{len(tags)} 个精选实体")
                        options_set.append("tags")
                except Exception as e:  # noqa: BLE001
                    logger.warning(f"下拉精选流添加话题失败({e}),跳过话题不阻断发布")
                    # 聚焦失败的话题在抛错前已记账;别的异常把还没处理的话题补记上
                    done = {t for t in topics_applied} | {f["tag"] for f in topics_failed}
                    for t in tags:
                        name = str(t).lstrip("#").strip()
                        if name not in done:
                            topics_failed.append({"tag": name, "reason": f"exception: {e}"[:80]})

            if location:
                logger.info(f"6.2 设置地点: {location}")
                logger.info("地点设置功能待实现")
                options_set.append("location")

            self._take_screenshot("11_options_set")
            return {
                "success": True,
                "options_set": options_set,
                "topics_applied": topics_applied,
                "topics_failed": topics_failed,
            }

        except Exception as e:
            logger.error(f"设置发布选项失败: {e}")
            return {
                "success": False,
                "error": str(e),
                "screenshot": self._take_screenshot("11_exception"),
            }

    # ==================== 步骤6b: 正文末尾 @ 账号 ====================

    def _cleanup_inflight_mention(self, content_el, typed: str) -> None:
        """异常清场:关掉联想浮层 + 回删**正文里实际残留**的那截 @ 文本。

        为什么不是"记账就够了":异常若发生在 ``type_text`` 之后、选中/回删之前
        (``evaluate`` 抛错 / ``click`` 超时 / ``bounding_box`` 打到 detached handle),
        正文尾巴上就留着一串裸文本「 @名字」,随 step7 一起发出去 —— 正好违背本步自己
        声明的「绝不留裸文本」,而且浮层还开着,step7 点发布时可能被它盖住。

        回删长度按 ``residual_typed_len`` 从正文回读现算,不按 typed 全长盲删(理由见那)。
        全程 best-effort:清场本身再抛异常也只记一行日志 —— 它是补救,不该反过来变成新故障。
        """
        if not typed:
            return
        try:
            self.page.keyboard.press("Escape")
        except Exception as exc:  # noqa: BLE001
            logger.info(f"   清场 Escape 异常(忽略): {exc}")
        n = residual_typed_len(read_editor_tail(content_el), typed) if content_el else 0
        if not n:
            logger.info("   清场:正文尾巴没有残留的 @ 文本,不回删")
            return
        try:
            for _ in range(n):
                self.page.keyboard.press("Backspace")
            logger.info(f"   清场:回删正文尾部残留的 @ 文本 {n} 字")
        except Exception as exc:  # noqa: BLE001
            logger.info(f"   清场回删异常(忽略): {exc}")

    def _read_mention_anchor(self, content_el, name: str,
                             timeout: float = MENTION_ANCHOR_TIMEOUT) -> Dict[str, Any]:
        """回读正文:这个 @ 成锚点了没有(判据见 ``mention_dropdown.select_mention_anchor``)。

        **注入的 JS 只读**(枚举元素与属性,不设值不点击)。锚在正文框元素上而不是
        document:右侧手机预览面板镜像着正文,拿它当地面真值等于回读了个影子。

        轮询到读出锚点或超时为止 —— 一次没读到就判死 @ 会把渲染抖动记成判决;
        读不动(evaluate 抛错)则如实返回失败,取证里带上异常原文。
        """
        deadline = time.monotonic() + timeout
        anchor: Dict[str, Any] = {
            "success": False, "reason": "mention_not_anchored",
            "anchor_nodes": 0, "anchor_html": "",
        }
        while True:
            try:
                anchor = select_mention_anchor(
                    content_el.evaluate(COLLECT_MENTION_ANCHORS_JS, name), name
                )
            except Exception as exc:  # noqa: BLE001 — 回读失败只是判不出,绝不阻断发布
                anchor = {
                    "success": False, "reason": "mention_not_anchored",
                    "anchor_nodes": 0, "anchor_html": f"回读异常: {exc}"[:200],
                }
                # 句柄可能在编辑器重渲染时掉了(detached)。**这种失败会成串**:一个掉了
                # 后面每个都判死 @,回执会报 0 个 applied 而笔记里其实 @ 全在 —— 少报和
                # 多报一样毁实验。故重新找一次正文框,拿新句柄接着轮询。
                fresh = self._find_content_box()
                if fresh is not None:
                    content_el = fresh
            if anchor.get("success") or time.monotonic() >= deadline:
                return anchor
            self.human.wait(0.3, 0.5, context="等 @ 插入正文")

    def _wait_mention_panel_closed(
            self, timeout: float = MENTION_PANEL_CLOSE_TIMEOUT) -> bool:
        """等上一个 @ 的联想面板真正消失;等到了返回 True,超时返回 False(照旧往下走)。

        DEBT #28(job348 实证):前两个 @ 成功、第三个报 ``mention_dropdown_not_shown``,
        当场采到的层是图序号角标 —— 那一刻面板真的不在。疑前一次面板关闭还没走完就敲了
        下一个。**回读性质本身**(面板还在不在)而不是加长固定 sleep:sleep 多久都是猜,
        而且慢的时候照样不够、快的时候纯粹白等。
        """
        deadline = time.monotonic() + timeout
        while True:
            try:
                still_open = mention_panel_open(self.page.evaluate(MENTION_PANEL_PROBE_JS))
            except Exception as exc:  # noqa: BLE001
                logger.info(f"   联想面板探测异常(忽略,照旧往下走): {exc}")
                return True
            if not still_open:
                return True
            if time.monotonic() >= deadline:
                logger.warning(
                    f"   上一个 @ 的联想面板 {timeout:.0f}s 内没关掉,照旧敲下一个"
                    f"(下一个若报 dropdown_not_shown,真因多半在这)"
                )
                return False
            self.human.wait(0.25, 0.45, context="等 @ 联想面板关闭")

    def step6b_add_mentions(self, mentions: Optional[List[str]] = None) -> Dict[str, Any]:
        """步骤6b: 在正文末尾 @ 指定账号(默认三薯,蹭小红书官方运营号流量)。

        排在 step6(话题)之后、三组件与 step7 之前:打的是同一个正文框、同一个光标位置
        (``Control+End`` 移到末尾),而三组件那几步会把焦点带去别处,必须让在前面。

        与话题**同语义**的三条:
        - 逐个 @ 独立成败,**单个失败既不阻断其余、也不阻断发布**(整步恒 success=True);
        - 选不中就 Escape + 回删整段 ``@名字``,绝不在正文里留一串裸文本;
        - 回删**之前**先取证(回删完正文框就看不出打进去过什么了)。

        **applied 的判据不是"点了下拉项"**,而是:该 @ 在正文 DOM 里成了锚点元素 **且**
        它的 user_id 被记下,缺一不算(2026-08-17 job348:点选成功的两个 @ 里只有一个是
        真锚点,另一个是纯文本,回执却两个都报成功)。故每点完一个就回读一次正文
        (``_read_mention_anchor``),``mentions_applied`` 的每条是
        ``{"name", "user_id", "official"}`` 而不是一个昵称字符串 —— 有了 user_id 它才是
        **可核对的事实**:平台存在与官方号逐字同名的山寨号,只记昵称答不了"@ 的是谁"。

        回读判失败(``mention_not_anchored``)时**不回删**:mention 是 atomic node,盲删
        会连正文一起啃掉,而回读判据在编辑态是"多形态兼容"的猜测,假阴性必须是**便宜的**。

        长度闸见 ``plan_mentions``:@ 计入正文长度,拼装后超平台硬天花板就跳过并记原因。
        """
        self.current_step = 6
        logger.info("=" * 60)
        logger.info("步骤6b: 正文末尾 @ 账号")
        logger.info("=" * 60)

        mentions_applied: List[Dict[str, Any]] = []
        mentions_failed: List[Dict[str, Any]] = []
        # 先归一出干净的名字表:显式空(或全是空串)= 这篇不 @,干净地什么都不做,
        # 连正文框都不去找 —— 不 @ 的笔记不该为这个功能多担一次点击的风控敞口。
        names = [
            n for n in dict.fromkeys(
                str(m or "").lstrip("@").strip() for m in (mentions or [])
            ) if n
        ]
        if not names:
            return {"success": True, "mentions_applied": [], "mentions_failed": []}

        def _fail_rest(reason: str, pending: List[str]) -> None:
            mentions_failed.extend({"mention": n, "reason": reason} for n in pending)

        # 在 try 之外先立住:异常清场要用它们,而异常可能发生在赋值之前
        content_el = None
        in_flight = ""   # 刚敲进正文、还没被选中或回删的那一段(异常清场按它回删)

        try:
            content_el = self._find_content_box()
            if content_el is None:
                logger.warning("未找到正文框,跳过 @ 提及(不阻断发布)")
                _fail_rest("content_box_not_found", names)
                return {"success": True, "mentions_applied": [],
                        "mentions_failed": mentions_failed}

            body_len = read_editor_length(content_el)
            if body_len is None:
                # 量不到正文有多长就过不了长度闸。宁可不 @:超限会被平台拦下,
                # 拿一篇图都传完的笔记去赌,换来的最多是一次蹭流量。
                logger.warning("正文框回读失败,量不到长度,跳过 @ 提及(不阻断发布)")
                _fail_rest("mention_editor_length_unknown", names)
                return {"success": True, "mentions_applied": [],
                        "mentions_failed": mentions_failed}

            accepted, skipped = plan_mentions(names, body_len)
            mentions_failed.extend(skipped)
            if skipped:
                logger.warning(
                    f"正文已 {body_len} 字,装不下 {[s['mention'] for s in skipped]},"
                    f"跳过这几个 @(发布成功优先于蹭流量)"
                )
            if not accepted:
                return {"success": True, "mentions_applied": [],
                        "mentions_failed": mentions_failed}

            if not self._focus_content_box(content_el, reason="聚焦正文框(@ 提及)"):
                logger.warning("正文框聚焦失败,跳过 @ 提及(不阻断发布,但如实记账)")
                _fail_rest("content_box_focus_failed", accepted)
                return {"success": True, "mentions_applied": [],
                        "mentions_failed": mentions_failed}

            self.human.press_key("Control+End", reason="光标移到正文末尾(@ 提及)")
            logger.info(f"6b.1 下拉精选流 @ 账号: {accepted}")
            for idx, name in enumerate(accepted):
                typed = mention_text(name)
                # 先登记再敲:type_text 自己半途抛错时,已落地的那半截也得能被清掉
                in_flight = typed
                self.human.type_text(None, typed, click_first=False)
                logger.info(f"   [{idx+1}/{len(accepted)}] 输入 @: {typed.strip()}")
                self.human.wait(1.5, 2.5, context="等待 @ 下拉")

                # JS 只**枚举**浮层,挑哪一项全在 Python 里判(见 mention_dropdown.py):
                # 锚定编辑器挡掉右侧预览面板的镜像层,昵称精确相等挡掉山寨号。
                option_pos = select_mention_option(
                    self.page.evaluate(COLLECT_MENTION_LAYERS_JS, name),
                    name,
                    editor_rect=content_el.bounding_box(),
                )

                if option_pos and option_pos.get("success"):
                    matched = option_pos.get("matched", "")
                    self.human.click(
                        (option_pos["x"], option_pos["y"]),
                        reason=f"点击 @ 选项: {matched[:20]}",
                    )
                    logger.info(
                        f"   ✓ @ 下拉点击成功: '{matched}'"
                        f"{'(带官方认证标记)' if option_pos.get('official') else ''}"
                    )
                    # **点中了不等于 @ 上了**:回读正文,确认它真成了带 userid 的锚点。
                    # job348 实证过「点选成功、正文里只是一串纯文本」——死 @ 不通知任何人、
                    # 零流量,记成 applied 会让 @ 的效果实验无论正负都是错的。
                    anchor = self._read_mention_anchor(content_el, name)
                    if anchor.get("success"):
                        mentions_applied.append({
                            "name": name,
                            "user_id": anchor.get("user_id", ""),
                            "official": bool(option_pos.get("official")),
                        })
                        logger.info(
                            f"   ✓ 正文回读确认成锚点: user_id={anchor.get('user_id')}"
                            f" (取自 {anchor.get('via')} / <{anchor.get('tag', '').lower()}>)"
                        )
                    else:
                        # **不回删**:检出为假阴性时,mention 是 atomic node,一下 Backspace
                        # 删掉一整块、剩下的键接着啃正文 —— 正文比一个 @ 值钱得多。
                        # 死 @ 留在正文里读起来与真 @ 一样,与本次修复前的产出逐字相同。
                        mentions_failed.append({
                            "mention": name,
                            "reason": "mention_not_anchored",
                            "editor_tail": read_editor_tail(content_el),
                            "anchor_nodes": anchor.get("anchor_nodes", 0),
                            "anchor_html": anchor.get("anchor_html", ""),
                        })
                        logger.warning(
                            f"   @ 点中了却没成锚点(mention_not_anchored):正文里只是文字,"
                            f"不通知任何人 | 命中节点 {anchor.get('anchor_nodes')} 个"
                            f" | 当场结构「{str(anchor.get('anchor_html'))[:120]}」"
                        )
                else:
                    detail = mention_failure_detail(
                        name, option_pos, read_editor_tail(content_el)
                    )
                    # 「没找到下拉」「下拉没弹」都是**我们这侧**的问题(判据/采集失灵,要改
                    # 代码),只有「没这个号」才是名字本身不存在(换名字)。分级按这条线走。
                    #
                    # 2026-08-17 的教训:``mention_dropdown_not_shown`` 原本记 info,而
                    # job346 三个 @ 全败正是败在它上面(真因是我们自己的 rowOf 把行折没了),
                    # 生产日志里连一句 warning 都没有,只能靠翻 result_json 才看得见。
                    _fail_log = (
                        logger.info
                        if detail["reason"] == "mention_no_exact_match"
                        else logger.warning
                    )
                    _fail_log(
                        f"   @ 未选中({detail['reason']}),回删该 @ 不插入"
                        f" | 浮层候选 {detail.get('candidates')}"
                        f" | 浮层 {detail.get('layer_class')}"
                        f" 共 {detail.get('layers_seen')} 层"
                        f",被拒 {detail.get('rejected_classes')}"
                        f" | 正文框末尾「{detail['editor_tail']}」"
                    )
                    mentions_failed.append(detail)
                    try:
                        self.page.keyboard.press("Escape")
                        for _ in range(len(typed)):
                            self.page.keyboard.press("Backspace")
                    except Exception as _be:  # noqa: BLE001
                        logger.info(f"   回删 @ 异常: {_be}")
                # 这一个已经有归宿(选中了 / 回删了),不再算在飞
                in_flight = ""
                self.human.wait(0.8, 1.5, context="@ 处理")
                # 敲下一个 @ 之前先确认上一个面板真关了(DEBT #28)。最后一个也等:
                # 面板留到 step7 会盖住发布按钮 —— 本仓被浮层挡住发布按钮吃过亏。
                self._wait_mention_panel_closed()
            logger.info(f"✓ @ 提及完成: {len(mentions_applied)}/{len(accepted)} 个")
            return {"success": True, "mentions_applied": mentions_applied,
                    "mentions_failed": mentions_failed}

        except Exception as e:  # noqa: BLE001 — @ 提及绝不阻断发布
            logger.warning(f"@ 提及失败({e}),清场后跳过不阻断发布")
            # 只记账不清场是不够的:在飞的那截裸文本会随 step7 一起发出去,浮层还可能
            # 盖住发布按钮。清自己的场 —— 话题侧的同病属存量,本分支不动。
            self._cleanup_inflight_mention(content_el, in_flight)
            done = ({m["name"] for m in mentions_applied}
                    | {f["mention"] for f in mentions_failed})
            _fail_rest(f"exception: {e}"[:80], [n for n in names if n not in done])
            return {"success": True, "mentions_applied": mentions_applied,
                    "mentions_failed": mentions_failed}

    # ==================== 步骤7: 点击发布并等待 ====================

    def _scan_blocking_notice(self) -> Optional[str]:
        """扫可见 toast/dialog,返回阻断性提示文案(封禁/违规/失败/频繁等);无则 None。

        RCA 2026-07-25(账号1封禁):点发布后 0.2s 即弹 d-new-toast
        「因违反社区规范禁止发笔记」,~7.8s 消失。旧逻辑 12s 轮询跑完才在 14s 抓 forensic,
        toast 早没了 → 扑空 → 干等 30s 超时报「未检测到成功标志」。故抽成方法级,供 step7
        点发布后密集轮询(一现即捕捉)与超时兜底(收口前再扫一次)共用。"""
        try:
            return self.page.evaluate(r"""() => {
                const sel = '[class*=toast],[class*=Toast],[role=dialog],[role=alert],[role=status],'
                  + '[class*=dialog],[class*=Dialog],[class*=modal],'
                  + '[class*=Modal],[class*=message],[class*=Message],'
                  + '[class*=notice],[class*=Notice],[class*=alert],.error-message,'
                  + '[class*=error-tip],[class*=fail-tip],.el-message--error,.notification-error';
                const KW = /违反社区规范|禁止发笔记|账号异常|违规|封禁|已被封|限制发布|无法发布|发布失败|操作(过于)?频繁|请稍后重试|审核不通过|未通过|风险|需要验证|拦截|最多添加|请上传图片|请填写标题|内容不能为空|正文最多支持/;
                for (const el of document.querySelectorAll(sel)) {
                    if (!el.getClientRects().length || getComputedStyle(el).visibility === 'hidden'
                        || el.closest('[contenteditable],aside,nav') || el.querySelector('[contenteditable]')) continue;
                    const t = (el.innerText || '').trim();
                    if (t && t.length < 120 && KW.test(t)) return t;
                }
                return null;
            }""")
        except Exception:
            return None

    @staticmethod
    def _notice_is_ban(notice: str) -> bool:
        """判定阻断文案是否为账号级封禁/限制(vs 临时频繁/网络类),据此置 account_restricted。"""
        return any(k in notice for k in (
            "违反社区规范", "禁止发笔记", "账号异常", "封禁", "已被封", "限制发布", "违规"))

    def _locate_publish_target(self):
        """只定位，不提交。优先精确按钮，闭合组件内只接受唯一的红色按钮区域。"""
        host = self.page.locator("xhs-publish-btn:visible")
        count = host.count()
        if count > 1:
            return None
        enabled = """el => (
            el.isConnected && !el.matches('[disabled],.disabled,[aria-disabled=true i],[submit-disabled=true i],'
                + '[submit-loading=true i],[is-publish=false i]') &&
            (!el.hasAttribute('submit-text') || el.getAttribute('submit-text').trim() === '发布')
        )"""
        component = host.element_handle(timeout=1000) if count else None
        if component and not component.evaluate(enabled):
            return None

        buttons = (host if count else self.page).get_by_role("button", name="发布", exact=True)
        if buttons.count():
            if buttons.count() != 1 or not buttons.is_enabled() or buttons.evaluate(
                "el => el.classList.contains('disabled')"
            ):
                return None
            button = buttons.element_handle(timeout=1000)
            self.human.scroll_to_element(button)
            if (buttons.count() != 1 or not buttons.evaluate("(el, old) => el === old", button)
                    or not button.is_enabled() or not button.evaluate(enabled)
                    or (component and not component.evaluate(enabled))):
                return None
            return button

        if not component or not component.evaluate("el => !el.shadowRoot && !el.childElementCount"):
            return None

        # 创作平台在同一个闭合组件里放了「暂存离开」和「发布」。局部截图按 CSS 像素
        # 取色，排除红色小字、分离的多个按钮和被浮层遮挡的落点，绝不按比例猜坐标。
        from io import BytesIO

        import numpy as np
        from PIL import Image

        self.human.scroll_to_element(component)
        box = component.bounding_box()
        if not box or not component.evaluate("""el => {
            const r = el.getBoundingClientRect();
            return r.left >= 0 && r.top >= 0 && r.right <= innerWidth && r.bottom <= innerHeight;
        }"""):
            return None
        # 元素截图会自行滚动，改截当前视口内的组件区域并复核位置及禁用态。
        png = self.page.screenshot(clip=box, scale="css", timeout=3000)
        pixels = np.asarray(Image.open(BytesIO(png)).convert("RGB"))
        r, g, b = pixels.astype(np.int16).transpose(2, 0, 1)
        red = (r > 180) & (g < 120) & (b < 140) & (r - g > 90) & (r - b > 60)
        xs = np.flatnonzero(red.sum(axis=0) >= 10)
        ys = np.flatnonzero(red.sum(axis=1) >= 20)
        if (len(xs) < 44 or len(ys) < 22 or np.any(np.diff(xs) > 1) or np.any(np.diff(ys) > 1)
                or red[np.ix_(ys, xs)].mean() < 0.5):
            return None
        if component.bounding_box() != box or not component.evaluate(enabled) or host.count() != 1:
            return None
        point = (float(box["x"] + xs.mean()), float(box["y"] + ys.mean()))
        if component.evaluate("(el, [x,y]) => document.elementFromPoint(x,y) === el", point):
            return point
        return None

    def step7_click_publish_and_wait(self, max_wait: int = 30) -> Dict[str, Any]:
        """只提交一次。按主框架导航、可见回执判定，未知结果交人工核对。"""
        self.current_step = 7
        page = self.page
        success_url = None
        submitted = False
        login = page.locator(".sso-login-wrapper:visible, button.beer-login-btn:visible")

        # 只处理本次点击后由主框架发起的提交，排除同页上先前请求的迟到回执。
        publish_request = None
        receipt_id = None

        def on_request(request):
            nonlocal publish_request
            if (publish_request is None and request.method == "POST"
                    and request.url.split("?", 1)[0] == "https://edith.xiaohongshu.com/web_api/sns/v2/note"
                    and request.frame == page.main_frame):
                publish_request = request

        def on_response(response):
            nonlocal receipt_id
            if response.request != publish_request:
                return
            try:
                if response.status != 200:
                    return
                body = response.json()
                note_id = body.get("data", {}).get("id")
                if (body.get("success") is True and type(body.get("result")) is int and body["result"] == 0
                        and isinstance(note_id, str) and re.fullmatch("[a-fA-F0-9]{24}", note_id)):
                    receipt_id = note_id
            except Exception as exc:
                logger.debug(f"发布回执不可读，继续核对页面：{type(exc).__name__}")

        def on_navigation(frame):
            # 成功页几秒后自动返回，必须在点击前开始监听并保留首个成功 URL。
            nonlocal success_url
            if frame != page.main_frame or success_url:
                return
            url = urlsplit(frame.url)
            success_page = (url.hostname == "creator.xiaohongshu.com"
                            and url.path.rstrip("/") in ("/publish/success", "/notePublish/success"))
            if success_page or self._extract_note_id_from_url(frame.url):
                success_url = frame.url

        try:
            current = urlsplit(page.url)
            if "login" in current.path.lower() or login.count():
                return {"success": False, "need_manual_login": True, "error": "发布前需要重新登录"}
            if current.hostname != "creator.xiaohongshu.com" or current.path.rstrip("/") != "/publish/publish":
                return {"success": False, "error": "已离开创作平台发布页，未提交"}

            self.human.press_key("Escape", reason="收起话题或提及浮层")
            self._take_screenshot("12_before_publish")
            if page.locator("xhs-publish-btn:visible:is([submit-disabled=true i],[submit-loading=true i])").count():
                gate = self.wait_for_submit_enabled(timeout=max_wait)
                if not gate["ready"]:
                    return {"success": False, "error": f"发布按钮未就绪，未点击：{gate['observed']}"}

            target = self._locate_publish_target()
            if not target:
                return {"success": False, "error": "未找到唯一可用的发布按钮",
                        "screenshot": self._take_screenshot("12_no_publish_button")}
            if self._check_success_message():
                return {"success": False, "submission_uncertain": True, "error": "已存在成功提示，请人工核对发布状态"}

            page.on("framenavigated", on_navigation)
            page.on("request", on_request)
            page.on("response", on_response)
            submitted = True
            self.human.click(target, random_offset=False, reason="确认发布")
            deadline = time.monotonic() + max_wait
            while not success_url and not receipt_id:
                notice = self._scan_blocking_notice()
                needs_login = "login" in urlsplit(page.url).path.lower() or login.count()
                confirmed = self._check_success_message()
                if success_url or receipt_id:
                    break
                if needs_login:
                    return {"success": False, "error": "提交后需要重新登录，请先人工核对发布状态",
                            "need_manual_login": True, "submission_uncertain": True}
                if notice:
                    if re.search("网络错误|网络异常|超时|Network Error", notice, re.I):
                        return {"success": False, "submission_uncertain": True,
                                "error": f"提交结果未确认，请人工核对：{notice}"}
                    return {"success": False, "error": f"发布被小红书阻断:{notice}",
                            "account_restricted": self._notice_is_ban(notice),
                            "screenshot": self._take_screenshot("13_blocked_notice")}
                if confirmed:
                    success_url = page.url
                    break
                if time.monotonic() >= deadline:
                    break
                page.wait_for_timeout(100)
            if success_url and not receipt_id:
                # 页面可能比回执先跳转。短暂派发网络事件，不能因为等 ID 丢掉已确认的成功。
                grace = time.monotonic() + 0.5
                while not receipt_id and not page.is_closed() and time.monotonic() < grace:
                    page.wait_for_timeout(50)
        except Exception as exc:
            if not success_url and not receipt_id:
                logger.error(f"发布失败: {exc}")
                return {"success": False, "submission_uncertain": submitted,
                        "error": f"提交结果未确认，请人工核对：{exc}" if submitted else str(exc),
                        "screenshot": self._take_screenshot("16_exception")}
        finally:
            if submitted:
                page.remove_listener("request", on_request)
                page.remove_listener("response", on_response)
                page.remove_listener("framenavigated", on_navigation)

        if success_url or receipt_id:
            self._take_screenshot("16_publish_success")
            if receipt_id:
                return {"success": True, "note_url": f"https://www.xiaohongshu.com/explore/{receipt_id}",
                        "note_id": receipt_id}
            return {"success": True, "note_url": success_url,
                    "note_id": self._extract_note_id_from_url(success_url) or ""}
        return {"success": False, "submission_uncertain": True, "current_url": page.url,
                "error": "提交结果未确认，请在笔记管理中人工核对，避免重复发布",
                "screenshot": self._take_screenshot("16_timeout")}

    def _check_success_message(self) -> bool:
        """只认可见的结果提示，排除编辑器正文和侧栏文案。"""
        messages = self.page.locator(
            ":is([role=status],[role=alert],[role=dialog],[class*=toast i],"
            "[class*=message i],[class*=success i]):visible"
            ":not([contenteditable],[contenteditable] *,:has([contenteditable]),aside,aside *,nav,nav *)"
        )
        return messages.filter(has_text=re.compile(r"^\s*(?:发布成功|笔记已发布|发布完成)[！!]?\s*$")).count() > 0

    def _extract_note_id_from_url(self, url: str) -> Optional[str]:
        """仅接受小红书详情路径或发布成功页显式返回的笔记 ID。"""
        parsed = urlsplit(url)
        if parsed.hostname == "www.xiaohongshu.com":
            match = re.fullmatch(r"/(?:explore|discovery/item)/([a-f0-9]{24})/?", parsed.path)
            return match.group(1) if match else None
        if (parsed.hostname == "creator.xiaohongshu.com"
                and parsed.path.rstrip("/") in ("/publish/success", "/notePublish/success")):
            params = parse_qs(parsed.query)
            for name in ("noteId", "note_id"):
                value = params.get(name, [""])[0]
                if re.fullmatch("[a-f0-9]{24}", value):
                    return value
        return None
