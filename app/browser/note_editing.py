"""已发布笔记编辑(标题 / 正文)的纯逻辑层 + 文本编辑的浏览器步骤。

设计 `docs/design/2026-08-03-note-editing-design.md`(3.2 判据 / 4.1 输入方式 / 4.2 顺序 /
4.4 失败语义)。

本文件两半:

- **纯函数**(下标计划、图数等式、话题提取、回读判据):零 DOM 假设,单测不需要页面;
- **文本编辑步骤**(`_type_into` / `apply_title_edit` / `apply_content_edit`,T4 补):
  HARD-GATE 的 E5(清空+逐字输入读回 100% 匹配)/ E7(未提交即恢复)已由 T2 受控写测试
  闭环(设计附录 C),故可实现。函数吃 `page` / `human` 入参、不持有状态,由 T6 在
  `set_note_components` 的 apply 阶段编排调用。

**图片增删(T5)不在本文件**,在 `note_editing_images.py` —— 分工按 worktree 并行拆的,
两边零交集,别往这边塞。

本文件仍不 import playwright:`page` / `human` 都按鸭子类型吃,单测用回放夹具 + 轻量
假页面就能覆盖。调用关系是 `note_components.set_note_components` 编排调用本文件(设计
第二节裁决的"结构性修正":单一提交路径不变,新逻辑不再堆进已 1541 行的
`note_components.py`)。**因此本文件绝不 import `note_components`** —— 那会成环。下面
`extract_topics` / `_TOPIC_PATTERN` / `_norm` 以及标题/正文的只读 JS,都是从
`note_components` 拷来的同款实现(出处见各自 docstring),拷贝的理由就是这个环,不是
没看见那边已有。两处将来要一起改。
"""

import re
import time

from loguru import logger

from app.browser.atomic_tasks import (
    XHS_ABS_BODY_LIMIT,
    XHS_MAX_BODY_LENGTH,
    XHS_MAX_TITLE_DISPLAY,
    XHS_MAX_TOPICS,
    topic_failure_detail,
)
from app.browser.sync_human_actions import sanitize_typing_text
from app.browser.text_formatter import get_display_length
from app.browser.topic_dropdown import (
    COLLECT_LAYERS_JS,
    select_topic_option,
    topic_option_count,
)

# 正文里的话题实体形如 ``#身边的心理学[话题]#``。
# 出处:``note_components._TOPIC_PATTERN``(私有名,不 import;拷贝理由见模块 docstring)。
# T1 只读采集(设计附录 B / E9)实证:正文里话题 chip 的 ``innerText`` 就是这个纯文本
# 形态,所以同一条正则既能提"提交前旧正文里有哪些话题"(``topics_dropped``),也能提
# 页面回读的正文。
_TOPIC_PATTERN = re.compile(r"#([^#\[\]]+)\[话题\]#")

# 话题 chip **之间**的空格分隔归一化正则:台账 ``content_text`` 把相邻话题存成空格分隔
# ``#A[话题]# #B[话题]#``,而编辑器注入正文时要求话题连写 ``#A[话题]##B[话题]#`` 才认得出
# chip。本正则匹配"一个 chip 收尾 ``[话题]#`` + 一段空白 + 下一个**完整** chip 的开头",用
# 零宽 lookahead(与 ``_TOPIC_PATTERN`` 同款 chip 口径:``#`` + 非 ``#[]`` 名 + ``[话题]#``)
# 锁死后面真是一个 chip —— 绝不误伤正文正常内容里的孤立 ``#`` 或空格(它们前面没有 ``[话题]#``、
# 后面也接不上一个完整 chip)。空白类含半角/全角(``[\s　]``,与 ``atomic_tasks``
# 的 ``_TRAILING_HASHTAGS_RE`` 同口径)。
_TOPIC_CHIP_SEP_PATTERN = re.compile(r"(\[话题\]#)[\s　]+(?=#[^#\[\]]+\[话题\]#)")

# 正文**尾部连排**的话题标记段(0.24.14「编辑内保留」)。chip 口径与 ``_TOPIC_PATTERN`` 一致,
# 标记之间与末尾允许半角/全角空白(与 ``_TOPIC_CHIP_SEP_PATTERN`` 同口径)。``$`` 锁死"一路
# 连排到结尾"——中间夹一个正文字符,这一段就整体不算尾部,正则在那个位置根本匹配不上,于是
# 只会命中真正贴着结尾的那一串。``re.search`` 取的是**最左**的可行起点,故整串尾部标记会被
# 一次剥净,不会只剥掉最后一个。
_TAIL_TOPICS_PATTERN = re.compile(r"(?:[\s　]*#[^#\[\]]+\[话题\]#)+[\s　]*$")


def plan_image_removal(indexes: list[int]) -> list[int]:
    """删除下标 → 实际下手顺序:去重后**降序**。

    降序是硬要求(设计 4.2③ / 4.3):删掉第 k 张之后,原来第 k+1..n 张的序号全部左移 1,
    此时再按原下标去删就删错图 —— 而误删不可逆。从大到小删,每次动的都是尚未左移的
    那一段,前面小下标的语义始终不变。

    下标合法性(1-based、1..expected_image_count、剩余原图 ≥1)由 REST 层
    ``NoteComponentsRequest._validate_note_edits`` 一律 422 拦死,这里**不重复校验也不
    夹取** —— 重复项在 REST 是 422(写重了多半是调用方算错图序),但真走到这里还是先
    去重,因为同一张删两次的后果是多删一张真图。
    """
    return sorted(set(indexes), reverse=True)


def image_count_equation(before: int, removed: int, added: int) -> int:
    """图数等式(设计 3.2):提交后**应该**剩几张 = 留底图数 - 实删数 + 追加数。

    这是 ``image_add`` / ``image_remove`` 两个 applied 键共用的同一条判据 —— 回读图数
    等于本函数的返回值才算生效。两键分别上报只是为了让调用方定位是哪半失败,判据是同一条。

    参数是**计数**不是下标:``removed`` 要传"实际删成了几张"(逐张删各自当场核验过 -1),
    不是请求里给了几个下标。计划态的预测请用 ``surviving_count``。
    """
    return before - removed + added


def surviving_count(current: int, remove: list[int], add: list[int]) -> int:
    """计划态预测:按请求意图改完之后一共该有几张图。

    与 ``image_count_equation`` 的分工:本函数吃**请求里的下标/图列表**(去重口径与
    ``plan_image_removal`` 一致,免得重复下标把预测算大),等式本身复用前者。

    注意这是**总数**(含追加)。设计 1.2 / 3.1 的"删除后剩余 ≥1"红线口径是**原图**剩余
    (``current - 实删数``),不许拿新增图凑数 —— 追加可能失败,失败后就是删光。那条校验
    在 REST 层,**别拿本函数的返回值去判它**。
    """
    return image_count_equation(current, len(plan_image_removal(remove)), len(add))


def extract_topics(body: str | None) -> list[str]:
    """从正文里提取话题实体名(``#身边的心理学[话题]#`` → ``身边的心理学``)。

    出处:``note_components.extract_topics`` 同款实现(拷贝理由见模块 docstring)。

    用途是设计 3.2 的 ``topics_dropped``:正文整体替换会把既有话题实体一并冲掉(本期
    明确不做重建,见 1.2),替换**前**用本函数把旧正文里的话题记下来如实上报。
    """
    return [m.strip() for m in _TOPIC_PATTERN.findall(body or "") if m.strip()]


def normalize_topic_separators(body: str | None) -> str:
    """把话题 chip **之间**的空格分隔统一成连写(``[话题]# #`` → ``[话题]##``)。

    纯字符串变换,零 DOM 假设,单测直接覆盖;由 ``apply_content_edit`` 在**注入前**调用。

    为什么要它(2026-08-09 内容运营实测):台账 ``published_notes.content_text`` 是**展示/
    检索用的压平文本**,相邻话题存成**空格分隔** ``#A[话题]# #B[话题]#``;而编辑器注入正文
    时要求话题 chip **连写** ``#A[话题]##B[话题]#`` 才识别成实体,调用方拿 content_text 直接
    回写会把话题**丢掉**(实测一篇丢 8 个)。归一后空格分隔与连写两种输入都不丢话题。

    只吃掉 chip **之间**那段分隔空白,别的一律不碰:正文正常内容里的 ``#``、chip 与正文之间
    的空格、末尾话题串后面的空格 —— 前面没有 ``[话题]#`` 或后面接不上一个完整 chip 的,都不
    匹配。归一只减不增长度(吞空白),故不改变"编辑不许变长"的语义。
    """
    return _TOPIC_CHIP_SEP_PATTERN.sub(r"\1", body or "")


def split_tail_topics(body: str | None) -> tuple[str, list[str]]:
    """把正文**尾部连排**的话题标记段剥出来:返回 ``(剥完的正文, 尾部话题名单)``。

    0.24.14「编辑内保留」的第一步(DEBT #52)。调用方(运营工具)拿平台现读的正文当基底
    回写,那份文本末尾就带着 ``…#A[话题]# #B[话题]#`` 一串标记;它们逐字打进编辑器只是
    **字面文本**,不是能参与分发的实体。剥出来交给话题步重挂,才是真实体。

    **只剥尾部连排的那一段**,正文中段的标记一个都不动:中段标记多半是作者行文里真写了
    这么一串(引用、举例),把它挪到末尾就是替调用方改内容。判「尾部」的口径是**这段
    标记一路连排到字符串结尾**(标记之间、以及末尾允许有半角/全角空白,与
    ``normalize_topic_separators`` 同口径),中间只要夹了一个正文字符,这一段就整体不算尾部。

    **剥完什么都不剩时不剥**(返回原串 + 空名单):``content`` 整篇只有话题标记,剥完正文
    为空,而清空整篇正文不是本端点支持的意图(``apply_content_edit`` 的
    ``content_sanitized_to_empty`` 会拒)。这种退化输入保持接线之前的行为逐字节不变 ——
    宁可让它照旧走老路,也不为一个没人要的形态造一条新语义。

    Returns:
        ``(head, names)``:``head`` 是剥掉尾部标记段之后的正文(**不 strip 其余空白**,
        只吞掉被剥那段自带的前导空白);``names`` 按**从左到右**的原始顺序给话题名
        (不带 ``#``、不带 ``[话题]#``),重复的原样保留 —— 去重保序交给
        ``normalize_topic_names``,本函数只负责"剥"这一件事。
    """
    text = body or ""
    match = _TAIL_TOPICS_PATTERN.search(text)
    if match is None:
        return text, []
    names = extract_topics(match.group(0))
    head = text[:match.start()]
    if not names or not _norm(head):
        return text, []
    return head, names


def content_prefix_ok(read_back: str | None, target: str) -> bool:
    """正文生效判据(设计 3.2):回读正文归一后**以目标正文开头**。

    不能用全等:关联活动会把话题追加到正文末尾(设计 2.7① / 4.2①,正文步排在活动步之前),
    混合请求下回读值必然比目标长出一截话题。

    空白归一后比,是因为回读经 DOM 取文本,换行/缩进与输入侧不保证逐字节一致。

    目标归一后为空(``""`` / 纯空白)一律判 False:此时 ``startswith`` 恒真,会把"什么都
    没写进去"谎报成生效 —— 这条判据宁可漏报不可谎报。REST 侧 ``content`` 有
    ``min_length=1``,正常不会走到,但判据函数不靠上游守身。
    """
    target_norm = _norm(target)
    if not target_norm:
        return False
    return _norm(read_back).startswith(target_norm)


def title_length_ok(title: str) -> bool:
    """标题显示长度是否在小红书上限内(≤ ``XHS_MAX_TITLE_DISPLAY``)。

    度量直接复用发布链路的 ``text_formatter.get_display_length``(``len`` + 可见 emoji
    序列个数),REST 层 ``_validate_note_edits`` 用的是同一个函数 —— 两边口径必须是同一
    份实现,不然入口放行的标题在浏览器层被判超长。

    编辑场景**只判不截**(``truncate_by_display`` 存在但这里刻意不用):调用方给的是精确
    意图,而这是一次全量覆盖提交,截断 = 替他改错内容。超长在 REST 就是 422。

    空串是合法的(设计 3.1:``title=""`` = 清空标题,与 ``None`` 语义不同),长度 0 通过。
    """
    return get_display_length(title) <= XHS_MAX_TITLE_DISPLAY


def describe_diff(got: str, want: str) -> str:
    """定位两串的**首个差异点**并给两侧窗口——比截断前缀有诊断力。

    为什么必须有(2026-08-03 T7 实测):mismatch 只显示两边前 60 字时,"前缀相同、
    差异在后段"的失败(残留/截断/丢尾,恰是最常见形态)显示出来两边一模一样,
    零诊断力,真号连试两次都定位不了。首差异点 + 两侧窗口 + 双方长度一眼定性:
    got 比 want 长 = 残留;短 = 丢尾;同长不同字 = 字符转换。
    """
    if got == want:
        return "两串相等(不该走到这里)"
    n = min(len(got), len(want))
    i = next((k for k in range(n) if got[k] != want[k]), n)
    lo = max(0, i - 12)
    return (
        f"首差异@{i}(读回长{len(got)}/目标长{len(want)}):"
        f"读回[...{got[lo:i + 24]!r}...] vs 目标[...{want[lo:i + 24]!r}...]"
    )


def _norm(text: str | None) -> str:
    """空白归一(换行/多空格 → 单空格),便于回读值与目标值精确比对。

    与 ``note_components._norm`` 同款(同上,不 import 是为了不成环)。
    """
    return " ".join((text or "").split())


# ==================== 文本编辑的浏览器步骤(T4) ====================
#
# 选择器一律以真号夹具 ``tests/fixtures/pages/update_editor_images.json`` 为据
# (设计附录 B / T1 只读采集),回放测试 ``tests/test_note_editing_text.py`` 钉住
# "在真实快照上唯一命中";对不上只能重采夹具,不许改夹具迁就代码。

# 标题:更新页唯一命中、可见,**现值在 value 属性**(不是 innerText)。
_TITLE_INPUT = "input[placeholder*='标题']"
# 正文:tiptap/ProseMirror 富文本(不是 textarea)。比 ``_BODY_READ_JS`` 末尾那个裸
# ``div[contenteditable='true']`` 兜底更特异 —— **写入**必须用这个特异的:写错框
# (比如将来页面多出一个 contenteditable)就是把正文打进别的地方,而这是全量覆盖提交。
_BODY_EDITOR = "div.tiptap.ProseMirror[contenteditable='true']"

# 只读取证:按候选序列取第一个可见元素的矩形 + 视口高度。
#
# **不持 ElementHandle**(照抄 ``atomic_tasks._type_into_robust`` 的第一条实测纪律):
# 小红书创作页编辑器一聚焦即 React 重渲染,先前拿到的句柄指向的节点从 DOM 脱离,此后
# 无论 ``type_text`` 还是降级 ``fill`` 都抛 ``Element is not attached to the DOM``
# (历史 job2 / account1 实测复现均死在此)。所以每次尝试都重新 evaluate 取一次坐标。
#
# ``evaluate`` 在本模块只用于**读**(取矩形 / 取文本),绝不 JS 设值、绝不合成点击、
# 绝不 scrollIntoView —— JS 直填是"AI 托管"检测的典型信号,曾致账号被判违规禁发。
_BOX_JS = r"""(sels) => {
    for (const sel of sels) {
        const el = document.querySelector(sel);
        if (!el) continue;
        const r = el.getBoundingClientRect();
        if (r.width > 0 && r.height > 0) {
            return {x: r.x, y: r.y, w: r.width, h: r.height, sel: sel,
                    ih: window.innerHeight};
        }
    }
    return null;
}"""

# 只读回标题现值。与 ``note_components.read_note_title`` 同款语义(那边用
# ``query_selector().input_value()``,这里用只读 JS 少一次句柄往返),拷贝不 import 的
# 理由见模块 docstring 的防成环条款。找不到框返回 ``null`` —— 与"框在但值是空串"是两回事,
# 前者是定位失败,后者是标题真的空(``title=""`` 清空是合法路径)。
_TITLE_VALUE_JS = r"""(sel) => {
    const el = document.querySelector(sel);
    return el ? (el.value || '') : null;
}"""

# 只读回正文现值。候选序列与 ``note_components._BODY_TEXT_JS`` 同款(同上,拷贝不
# import),只在最前面多加了写入用的特异选择器 —— 读写用同一个元素才能保证"读回的就是
# 刚写的那个框"。
_BODY_READ_JS = r"""() => {
    const sels = ["div.tiptap.ProseMirror[contenteditable='true']",
                  "div[contenteditable='true'][data-placeholder*='正文']",
                  "div[contenteditable='true'][placeholder*='正文']",
                  "textarea[placeholder*='正文']",
                  "div[contenteditable='true']"];
    for (const s of sels) {
        const el = document.querySelector(s);
        if (el) return (el.innerText || el.value || '').trim();
    }
    return null;
}"""

# 定位/输入重试上限:与 ``_type_into_robust`` 同为 3。
_TYPE_TRIES = 3
# 清空阶段一(Ctrl+A 全选删除)的**防死循环硬顶**,不是常态轮数:常态由"还在不在变短"
# 决定(见 ``_clear_field`` 的进度制)。
_CLEAR_MAX_ROUNDS = 15
# 连续几轮读回没变短就判定全选这条路推不动了,转阶段二逐键退格。
_CLEAR_STALL_ROUNDS = 2
# 阶段二逐键退格的预算**基线**:话题 ≤10 个 + 少量残字这种老场景 40 次绰绰有余;
# 长正文按残留实况加码,见 ``_backspace_budget``。
_CHIP_BACKSPACE_BUDGET = 40
# 逐键退格预算的硬顶:再长的正文也不该按到这个数,到顶仍不空 = 结构异常(如嵌套只读块),
# 那不是"再按几下"能解的,交回失败路径。
_BACKSPACE_BUDGET_MAX = 1500
# 逐键退格期间每几键读回一次:一次读回是一趟 evaluate 往返,比一次退格贵得多。老场景
# 每 4 键读一次是因为总共才 40 键;长正文按每 4 键读会多付上百次往返,放宽到 10。
_BACKSPACE_READ_EVERY = 10
# 滚动进视口的尝试上限:与 ``note_components.click_publish`` 的滚动循环同为 3。
_SCROLL_TRIES = 3


def _click_point(box: dict) -> tuple[float, float]:
    """元素矩形 → 拟人点击落点(中心点)。"""
    return box["x"] + box["w"] * 0.5, box["y"] + box["h"] * 0.5


def _point_in_viewport(box: dict) -> bool:
    """**落点**(不是整块矩形)在视口内才算够得着。

    判的是落点而非整块:正文编辑器实拍 816x839,比视口还高,"整块进视口"的判据永远不
    成立,会白滚 3 次还把目标滚跑。我们只需要保证那一下点击落在视口里 —— 落点在外面时
    ``mouse.move`` 会被夹到视口边缘,点击静默落到别处(文字版发布"丢话题"同款陷阱)。
    """
    _, cy = _click_point(box)
    return 0 <= cy <= box["ih"]


def _locate(page, selectors: list[str]) -> dict | None:
    """只读取一次目标矩形;没命中返回 None。

    ``selectors`` 必须是 CSS(JS 侧走 ``querySelector``,XPath 传进来只会静默不命中)。
    """
    return page.evaluate(_BOX_JS, selectors)


def _scroll_into_view(page, human, selectors: list[str], *, intent: str) -> dict | None:
    """动手前把目标拟人滚进视口,返回**滚完之后重新取的**矩形;定位不到返回 None。

    设计附录 B / E8 是硬要求:实拍显示开一个弹窗就能把图片区顶到 ``rect.y = -815``
    (视口外上方)。也就是说**上一步拿到的坐标在下一步已经失效**,此时照旧坐标点击,
    落点是顶栏或页面空白,动作静默失败而代码看起来一切正常 —— 文字版发布丢话题/丢活动
    就是这么来的(02b44f6)。所以每个破坏性编辑步动手前都重新定位 + 重新滚。

    用 ``human.scroll`` 拟人滚(``page.evaluate`` 只读,不用 ``scrollIntoView``);方向按
    落点在视口上方还是下方决定 —— 只会向下滚的写法遇到"被顶到上方"这种 E8 实拍情形会
    越滚越远。

    滚满 ``_SCROLL_TRIES`` 次仍够不着就返回 None(**不硬着头皮点**)。这比
    ``click_publish`` 那条"滚不动也照点、靠 ``elementFromPoint`` 复核落点"更保守一档:
    文本步没有落点复核,而视口外坐标会被夹到边缘,点空之后紧跟着的 ``Ctrl+A`` +
    ``Backspace`` 就落到别的元素上了 —— 这一步宁可报"够不着"让编排层弃提交。
    """
    box = _locate(page, selectors)
    for _ in range(_SCROLL_TRIES):
        if box is None or _point_in_viewport(box):
            break
        _, cy = _click_point(box)
        human.scroll("up" if cy < 0 else "down")
        human.wait(0.3, 0.7, context=f"滚到{intent}")
        box = _locate(page, selectors)
    if box is None:
        logger.warning(f"[note_editing] 定位不到{intent}(选择器 {selectors})")
        return None
    if not _point_in_viewport(box):
        logger.warning(
            f"[note_editing] {intent}滚 {_SCROLL_TRIES} 次仍在视口外"
            f"(落点 y={_click_point(box)[1]:.0f}, 视口高 {box['ih']}),拒绝盲点"
        )
        return None
    return box


def _backspace_budget(remaining: str) -> int:
    """按**残留实况**算逐键退格预算:基线 + 剩余字符数 + 换行数×2,封顶 ``_BACKSPACE_BUDGET_MAX``。

    换行按 2 算:tiptap 里一个换行是一个段落节点边界,删掉它往往要多吃一次退格(先删空
    段落、再合并相邻段落),按 1 算会在多段落长文上刚好差一口气。
    """
    return min(
        _CHIP_BACKSPACE_BUDGET + len(remaining) + remaining.count("\n") * 2,
        _BACKSPACE_BUDGET_MAX,
    )


def _clear_field(page, human, read_current, *, intent: str) -> tuple[bool, str]:
    """把目标框清空。返回 ``(清干净了吗, 没清干净时的诊断串)``。

    两阶段,**全程走 human 层按键**(``evaluate`` 只用来读;JS 直接设值是"AI 托管"检测的
    典型信号,红线):

    - **阶段一** ``Ctrl+A`` + ``Backspace`` 循环,**进度制**:每轮读回,只要比上轮**严格
      变短**就继续按;连续 ``_CLEAR_STALL_ROUNDS`` 轮没变短才判定这条路推不动、转阶段二。
      ``_CLEAR_MAX_ROUNDS`` 只是防死循环的硬顶。
    - **阶段二** 光标移到文末**逐键退格**(atomic 节点吃单独的 Backspace,一次删一个),
      预算按残留实况算(``_backspace_budget``),读空即止。

    为什么是进度制而不是固定轮数 —— RCA(2026-08-09 内容运营真号两跑复现):号5 笔记
    6a69d5b0 线上正文 890 字 / 69 换行,两跑同错「3 次 Ctrl+A+Backspace 后仍残留
    '黄安麟,北京大学临床心理学博士…'」。**残留是正文开头**,说明 Ctrl+A 每轮只选中了尾部
    一部分节点 —— 它一直在往前啃、只是没啃完,而不是卡住不动。旧实现两处预算都是照
    「≤10 个话题 chip + 少量残字」那个老场景定死的(固定 3 轮 + 固定 40 键),对 900 字
    多节点长文根本不够:轮数用完就报错,明明还在推进。所以轮数改成**看进度不看次数**,
    退格预算**随残留长度走**。

    清不空仍走既有失败路径(调用方 ``_type_into`` 判失败 → 编排层弃提交,笔记原样未动)
    —— 绝不在残留上输入,这条语义一个字都没动。
    """
    prev_left: str | None = None
    stalled = 0
    rounds = 0
    for rounds in range(1, _CLEAR_MAX_ROUNDS + 1):
        human.press_key("Control+a", reason=f"全选{intent}原内容")
        human.press_key("Backspace", reason=f"清空{intent}")
        human.wait(0.2, 0.5, context="清空后停顿")
        if read_current is None:
            return True, ""  # 没给读法的框(理论不该有)保持旧行为:清一次就算数
        left = read_current(page) or ""
        if not _norm(left):
            return True, ""
        if prev_left is not None and len(left) >= len(prev_left):
            stalled += 1
            if stalled >= _CLEAR_STALL_ROUNDS:
                break
        else:
            stalled = 0
        prev_left = left

    # 阶段二:逐键退格删 atomic 节点(2026-08-03 真号确诊):tiptap 的话题 chip 是 atomic
    # node,``Ctrl+A`` 选不中它们 —— 全选删除后残留一字不变('#身边的心理学[话题]#
    # #明日方舟[话题]#')就是铁证。
    budget = _backspace_budget(prev_left or "")
    human.press_key("Control+End", reason=f"光标移到{intent}末尾(清残留)")
    for i in range(budget):
        human.press_key("Backspace", reason="")
        if (i + 1) % _BACKSPACE_READ_EVERY == 0:
            human.wait(0.15, 0.35, context="退格间隔")
            if not _norm(read_current(page) or ""):
                return True, ""
    human.wait(0.2, 0.4, context="末次退格后读回")
    left = _norm(read_current(page) or "")
    if not left:
        return True, ""
    return False, (
        f"{rounds} 轮 Ctrl+A+Backspace(进度制:连续 {_CLEAR_STALL_ROUNDS} 轮无进展转退格)"
        f"+ {budget} 次逐键退格后仍残留 {left[:40]!r}"
    )


def _type_into(
    page,
    human,
    selectors: list[str],
    value: str,
    *,
    intent: str,
    clear_first: bool = True,
    read_current=None,
    focus=None,
) -> tuple[bool, str | None]:
    """拟人化把 ``value`` 打进目标框。返回 ``(ok, 最后一次错误)``。

    ``focus`` 是**可选的聚焦策略**,签名 ``() -> (ok, forensic)``。不传时按老样子点矩形
    中心(标题框:单行 input,页面上没有东西压着它,实测一直够用)。正文框传
    ``_focus_body_editor`` —— 它点之前会挪开鼠标去 hover 遮罩、复核落点身上是不是编辑器,
    复核不过就换点/再滚,拒绝盲点(2026-08-16/17 生产实证,见该函数)。**两条路共用它**,
    别在这里再写第二份聚焦逻辑。

    仿写 ``atomic_tasks._type_into_robust``,**刻意不复用它**:那个方法绑死
    ``XHSPublishFlow`` 实例(``self.page / self.human / self._take_screenshot /
    self.current_step``),而且它是真号验证过的发布主路径 —— 与红质心"故意各写一份"
    同一取舍,不为了 DRY 去动它。**两份实现的坑注释互相引用,将来要改一起改。**

    照抄它的三条实测纪律:

    1. 每次尝试**重新定位取坐标、不持 ElementHandle**(React 聚焦重渲染会让旧句柄脱离,
       见 ``_BOX_JS`` 注释);
    2. 用 ``human.click(坐标)`` 拟人聚焦(贝塞尔移动 + 悬停 + 真实按压),不用
       ``element.click()`` / ``focus()``;
    3. ``human.type_text`` 逐字键盘输入(随机延迟 / 偶尔打错退格 / 标点稍慢)。

    与它唯一的语义差别在 ``clear_first``:发布页是空框,首次不清、只在重试时清残留;
    **编辑页框里是旧内容,首次就得清**(设计 4.1)。清空动作写成独立的两次 ``press_key``
    而不是借 ``type_text(clear_first=True)``,是因为 ``value=""``(清空标题,设计 3.1 的
    合法路径)时要"只清不输",拆开两步两条路径才共用得上,也才断言得了顺序。

    E5 受控写测试(设计附录 C)实证:清空 + 逐字输入后读回 100% 匹配,中文无异常。
    """
    last_err: str | None = None
    for attempt in range(1, _TYPE_TRIES + 1):
        try:
            box = _locate(page, selectors)
            if not box:
                last_err = f"未找到{intent}输入框"
                human.wait(0.4, 0.8, context="定位输入框重试")
                continue
            if focus is not None:
                focused, focus_forensic = focus()
                if not focused:
                    # 聚焦不上 = 一个字都不打(框里还是旧内容,笔记原样未动,可整体重试)。
                    # 证据挤进 reason:本函数的调用方回执只带得动字符串(见 summarize_focus_forensic)。
                    #
                    # **当场返回,不走外层重试**:聚焦入口自己已经把预算跑满了(每次调用
                    # 最多 3 轮「挪鼠标 + 重滚 + 整串候选点复核」、真点击封顶 4 次),外层
                    # 再套 3 次就是同一套动作复读三遍 —— 换不来新信息,只把点击/滚动次数
                    # 乘到 12 次撞风控。这与补话题那支"聚焦失败即整步失败"语义一致。
                    return False, (
                        f"content_box_focus_failed: "
                        f"{summarize_focus_forensic(focus_forensic)}"
                    )
            else:
                cx, cy = _click_point(box)
                human.click((cx, cy), reason=f"聚焦{intent}")
                human.wait(0.2, 0.5, context="聚焦后停顿")
            if clear_first:
                # **清完必须读回为空再输入**(2026-08-03 真号打脸):E5 受控写只测了标题
                # (input 单行,Ctrl+A 可靠),正文没测 —— tiptap 富文本的 Ctrl+A 在多节点
                # (段落+话题 chip)下可能只选中部分,残留旧内容;此时继续输入,读回 = 新文本
                # (前缀相同)+ 旧残留(后段不同),mismatch 只显示相同前缀毫无诊断力,T7 真号
                # 连挂两次才定位到这。清空的两阶段与预算口径见 ``_clear_field``;
                # 清不空 → 本次尝试失败(**绝不在残留上输入**)。
                cleared, clear_diag = _clear_field(
                    page, human, read_current, intent=intent
                )
                if not cleared:
                    last_err = f"{intent}清空失败:{clear_diag}"
                    continue
            if value:
                human.type_text(None, value, click_first=False, clear_first=False)
            logger.info(
                f"[note_editing] {intent}拟人输入完成 selector={box['sel']} "
                f"({len(value)}字, 第{attempt}次尝试)"
            )
            return True, None
        except Exception as exc:  # noqa: BLE001 — 定位/输入的失败原因原样上报给编排层
            last_err = str(exc)
            human.wait(0.5, 1.0, context="填入重试")
    return False, last_err


def read_title_value(page) -> str | None:
    """只读回标题框现值;**定位不到返回 None**(与"标题真的是空串"区分)。"""
    try:
        return page.evaluate(_TITLE_VALUE_JS, _TITLE_INPUT)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[note_editing] 标题读取失败(当作读不到): {exc}")
        return None


def read_body_value(page) -> str | None:
    """只读回正文现值;定位不到 / 读失败返回 None。"""
    try:
        return page.evaluate(_BODY_READ_JS)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[note_editing] 正文读取失败(当作读不到): {exc}")
        return None


def apply_title_edit(page, human, new_title: str) -> dict:
    """整体替换标题:滚进视口 → 留底 → 清空重填 → 当场读回全等校验。

    Args:
        page: 已停在更新页的同步 Playwright Page。
        human: ``SyncHumanActions``(全程拟人,红线)。
        new_title: 目标标题;``""`` 合法,表示清空标题(设计 3.1,与 ``None`` 不同,
            ``None`` 是"不改",由编排层决定压根不调本函数)。

    Returns:
        ``{"status": "done"|"error", "reason"?: str, "title_before": str|None,
        "title_read_back": str|None}``。

    读回不等一律 ``error``:此时编辑器里是**残缺态**(清了一半 / 打了一半),提交出去就是
    把残缺真发布。怎么处置(设计 4.4 的弃提交)是编排层 T6 的事,本函数只如实报状态,
    不点发布、不做补救。
    """
    # 与正文/打字层同一把尺子(0.24.12 审查):下游 type_text 入口会清洗控制字符,这里若拿
    # 未清洗目标做全等,含 C0/DEL 的标题就永远 title_readback_mismatch(mismatch 串两边
    # 肉眼全同的黑箱假失败)。清洗后为空而原请求非空 = 纯控制字符垃圾输入,不当「清空标题」
    # 执行 —— 清空是合法意图,但必须显式传 ""。
    cleaned_title = sanitize_typing_text(new_title)
    if new_title and not _norm(cleaned_title):
        return {
            "status": "error",
            "reason": "title_sanitized_to_empty: 标题清洗控制字符后为空/纯空白;"
                      "要清空标题请显式传空串",
            "title_before": read_title_value(page),
            "title_read_back": None,
        }
    new_title = cleaned_title

    title_before = read_title_value(page)
    box = _scroll_into_view(page, human, [_TITLE_INPUT], intent="标题框")
    if box is None:
        return {
            "status": "error",
            "reason": f"title_input_not_found: 选择器 {_TITLE_INPUT} 未命中或滚不进视口",
            "title_before": title_before,
            "title_read_back": None,
        }

    ok, err = _type_into(
        page, human, [_TITLE_INPUT], new_title, intent="标题",
        read_current=read_title_value,
    )
    if not ok:
        return {
            "status": "error",
            "reason": f"title_type_failed: {err}",
            "title_before": title_before,
            "title_read_back": read_title_value(page),
        }

    human.wait(0.3, 0.8, context="等标题渲染稳定")
    read_back = read_title_value(page)
    # **读回 None(定位失败/evaluate 异常)一律 error,不进全等比较**(fable 验收必修项):
    # 否则 title="" 清空路径下 _norm(None)=="" 与 _norm("") 相等,"根本没读到"会被误判成
    # "清空成功" —— 违反本模块"宁可漏报不可谎报"。content 因 min_length=1 天然免疫,
    # 只有清空标题这一条路径踩得到,恰恰它又是合法意图,必须堵死。
    if read_back is None:
        return {
            "status": "error",
            "reason": "title_readback_unavailable: 输入后读不回标题值,无法确认是否生效",
            "title_before": title_before,
            "title_read_back": None,
        }
    # 全等(空白归一后)才算成:标题没有"末尾会被追加东西"的情形,不存在正文那种前缀语义
    if _norm(read_back) != _norm(new_title):
        return {
            "status": "error",
            "reason": (
                f"title_readback_mismatch: 读回 {(read_back or '')[:40]!r} "
                f"!= 目标 {new_title[:40]!r}"
            ),
            "title_before": title_before,
            "title_read_back": read_back,
        }
    return {
        "status": "done",
        "title_before": title_before,
        "title_read_back": read_back,
    }


def apply_content_edit(page, human, new_content: str) -> dict:
    """整体替换正文:滚进视口 → 留底(含话题) → 清空重填 → 当场读回全等校验。

    Returns:
        ``{"status": "done"|"error", "reason"?: str, "body_before": str|None,
        "topics_dropped": list[str], "body_read_back": str|None,
        "length_limit": int}``。

    ``length_limit`` = ``max(XHS_MAX_BODY_LENGTH, L0)``,即**这篇的「不变长」上限**。它随
    每一条 return 带出去,是给紧随其后的 ``apply_topic_preserve`` 用的:保留话题要挂回去多少
    字,得跟正文步用**同一把尺**去量,编排层重算一遍就是两把尺子(0.24.14)。

    ``topics_dropped`` 取自**替换前**的旧正文:正文整体替换会把既有话题实体一并冲掉,
    **本函数自己不重建**(设计 1.2),只如实上报丢了哪些(设计 3.2)。0.24.14 起重建由
    紧随其后的独立一步 ``apply_topic_preserve`` 做(DEBT #52),``topics_dropped`` 正是
    它的名单来源之一 —— 所以这个键的语义没变,变的是编排层拿它去做了什么。

    **判据是编辑器内全等,不是 ``content_prefix_ok``**,两条别混用:

    - 这里是**写完当场**在编辑器里读,活动步排在正文步之后(设计 4.2①),此刻还没有任何
      话题被注进正文末尾 —— 全等成立,用前缀会把"只写进去一半"放过去;
    - ``content_prefix_ok`` 是**提交后重进页面**的回读判据(设计 3.2),那时活动步已经把
      话题追加到末尾,回读必然比目标长一截,只能用前缀。

    读回不等也兜住了 E6 未闭环的那一半:若 ``Ctrl+A`` 没把旧话题 chip 选中删掉,残留会让
    全等失败 → error → 编排层弃提交,残缺态不会被发出去。
    """
    body_before = read_body_value(page)
    if not body_before:
        # 旧正文**读到可疑值**(``None`` 读不出 / ``""`` 空)= 算不出要保留哪些话题
        # (0.24.14 审查 P1)。此前这里靠 ``extract_topics(None) == []`` 一路往下走:
        # topics_dropped 静默为空 → 保留步整个跳过 → 正文被替换、旧实体一个不剩 ——
        # 正是本车要堵的那起事故在源头复发,而且回执全绿(空名单看着就像"这篇本来没话题")。
        #
        # **缺席不是证据**。两个可疑值同一味药:**先换个时刻再读一次**(渲染/hydrate 抖动
        # 占多数),但二读之后的处置**按值分开**——
        #
        # - ``None``(选择器压根没命中 / 读抛异常)→ **fail-closed 整单判败**:正文框都定位
        #   不到,后面每一步都建立在猜上;
        # - ``""``(框在、``innerText`` 为空)→ **fail-open 照常放行**:只有标题和图、正文
        #   真空的笔记是合法存在的,一律拒会让那类笔记从此改不动;二读仍空就认它真空,
        #   ``topics_dropped`` 给空列表是诚实的。
        #
        # 二读堵死的是 tiptap **还没 hydrate** 那段窗口:框已挂上但 innerText 还是空,
        # 首读拿到 "" 会把一篇有话题的笔记误判成"没话题"。
        #
        # 与下面长度闸那条"读不出就退到 900 继续跑"**性质不同,不要照抄**:退 900 是往
        # **收紧**方向兜底(宁可拒收合法请求),而把名单当空是往**放松**方向兜底(放行一次
        # 会真丢数据的编辑)。同样是"读不出",安全的默认方向相反。
        human.wait(0.4, 0.9, context="正文读到可疑值,换个时刻重读一次")
        body_before = read_body_value(page)
    if body_before is None:
        return {
            "status": "error",
            "reason": "content_baseline_unreadable: 旧正文连读两次都读不出,算不出这篇原有哪些"
                      "话题实体(**读不出不等于没有**);正文整体替换会把它们冲掉,基线不可确认"
                      "就不动手 —— 一个字都没打,笔记原样未动",
            "body_before": None,
            "topics_dropped": [],
            "body_read_back": None,
            "length_limit": XHS_MAX_BODY_LENGTH,
        }
    topics_dropped = extract_topics(body_before)

    # 归一+清洗**两道都过**再量(0.24.12 审查):新正文侧是先归一话题分隔再清洗才量的,
    # 原文侧少归一这半道,chip 间分隔空格就会白送等量额度,「编辑不许变长」被超出 s 字。
    # 算在这里(所有 return 之前)是 0.24.14 的要求:``length_limit`` 要**随每一条 return
    # 带出去**给保留步当同一把尺子(见下方 Returns),放在长度闸旁边就有两条 return 带不上。
    #
    # **基线按「剥尾 + 投影」算,与保留步同构**(0.24.15 热修,生产首咬):0.24.14 这里量的是
    # 旧正文**字面长度**——尾部话题在里面是 ``#名[话题]#`` = 名+6;而保留步重挂时按
    # ``topic_entity_text`` 投影 = ``" #名[话题]#"`` = 名+7(多一个分隔空格)。**两侧差一把尺**,
    # 每个尾部话题净差 1 字;L0>900 的篇上限恰是 L0 精确值、零余量,于是**同内容原样回写必被拒**
    # (号6 6a69df0a:926 字带 6 个尾部话题,投影到第 6 个 932>926,整单弃提交)。
    #
    # 现在两侧逐项同构:正文侧量剥尾之后的文本,话题侧一律走投影尺。于是同内容回写两边逐项
    # 相等 → **必过**;真把正文写长一个字 → 仍拒。
    #
    # ⚠️ 投影只算**会被重挂的那些**(尾部、且不在剥尾后正文里),不是旧正文全部实体:
    # **中段**的 ``#x[话题]#`` 剥不掉、原样留在 head 里当字面文本,保留步读它时算 ``existing``
    # → 进 ``already`` → 一个字都不重打。把中段也投影一遍就是同一段字数算两次,等于白送
    # ``Σ(名+7)`` 的额度,「不变长」在带中段标记的笔记上就松了。
    base_head, base_tail = split_tail_topics(body_before)
    base_head_length = len(sanitize_typing_text(normalize_topic_separators(base_head)))
    base_already = set(extract_topics(base_head))
    base_remount = [n for n in normalize_topic_names(base_tail) if n not in base_already]
    original_length = base_head_length + sum(
        len(topic_entity_text(name)) for name in base_remount
    )
    length_limit = max(XHS_MAX_BODY_LENGTH, original_length)

    # 话题 chip 空格分隔 → 连写归一,**注入前**做(纯字符串变换,见 ``normalize_topic_separators``)。
    # 调用方常直接拿台账 content_text(话题空格分隔)当新正文回写,不归一编辑器认不出 chip 会
    # 丢话题(内容运营实测一篇丢 8 个)。归一只吞 chip 之间的分隔空白、长度只减不增,放在长度
    # 闸**之前** —— 闸量的就是真正注入的那份文本;读回全等比对也对这份归一后的文本比。
    new_content = normalize_topic_separators(new_content)

    # 控制字符清洗,**打字前、长度闸前**做(RCA 2026-08-17):平台回读正文的段落分隔实际
    # 形态是 ``\n\n\t\n\n``(带制表符),调用方改用平台现读当基底就把它带了回来;而 ``\t``
    # 在 tiptap 里是 Tab = 跳到下一个可聚焦元素,敲下去焦点当场离开正文框,后面的字全落在
    # 别处。08-17 真号 20 单按制表符数 100% 分离:制表 23/18/17/12 的 4 单全败,制表 0 的
    # 16 单一个真失败都没有。清洗口径与打字层兜底**共用同一个函数**(见 sanitize_typing_text),
    # 两边各写一份迟早漂移成"拿两把尺子量"。
    new_content = sanitize_typing_text(new_content)
    # 清洗后空目标守卫(0.24.12 审查 P0):REST 的 min_length=1 只拦字面空串,纯控制字符
    # ("\x01" / 单个 "\t"…)会被清洗成空/纯空白 —— 不拦的话,长度闸 0≤900 放行、清空后
    # 打零字、空==空全等闸再报 done:一篇好笔记被静默清空且回执全绿。清洗之前这类输入
    # 是 fail-closed 的(readback_mismatch),不能让清洗把它翻成毁数据。清空整篇正文
    # 不是本端点支持的意图,一律拒。
    if not _norm(new_content):
        return {
            "status": "error",
            "reason": "content_sanitized_to_empty: 正文清洗控制字符后为空/纯空白,拒绝执行"
                      "(否则等于清空整篇笔记);请检查调用方的基底数据来源",
            "body_before": body_before,
            "topics_dropped": topics_dropped,
            "body_read_back": None,
            "length_limit": length_limit,
        }

    # 长度闸,**动手之前判**(判据先于破坏):不合格就零点击、零清空,笔记原样未动。
    # 放在这里而不是 REST 层,是因为判据要用**这篇的原文长度**,REST 拿不到(台账里的
    # content_text 是压平文本,长度口径也未必与编辑器 innerText 一致,不能拿来当判据)。
    #
    # 判据 max(900, L0) 的两条边各治一种事故(2026-08-09 内容运营取证):
    # - 下界 900:平常写回还是按发布链路那条安全线来;
    # - 放宽到 L0:平台上真有 925(号1 6a6a0136)/ 937(号8 6a6b3c4c)字的存量笔记,一刀切
    #   900 会让它们**任何**写回都进不来 —— 连"把 ¥800 改成 ¥600"这种把正文改短的动作都被
    #   拒,调价被整个卡死;
    # - 上界仍是 L0 而不是无限:编辑只允许**不变长**,不许借编辑把笔记撑得比原来更长。
    #
    # ``body_before`` 读不回来的分支已在函数开头被 ``content_baseline_unreadable`` 拦死
    # (0.24.14 审查 P1),走到这里它一定非 None;``or ""`` 只是留给静态检查看的。原先那条
    # "L0 记 0 → 闸退到 900" 的 fail-closed 兜底因此不再可达 —— 拒得更早、更彻底了。
    #
    # L0 也按**清洗后**算(2026-08-17):新正文已经清洗过,拿"带制表符的原文"当上界就是
    # 两边两把尺子 —— 平台现读里那 50 个 CRLF 会白送 50 字额度。清洗只减不增,所以这只会
    # 让闸更严不会更松;代价是**存量笔记里控制字符越多、可写回的余量越小**(下界 900 仍在,
    # 900 字以内的编辑不受影响)。
    if len(new_content) > length_limit:
        return {
            "status": "error",
            "reason": (
                f"content_too_long_for_note: 新正文 {len(new_content)} 字超过该笔记允许上限 "
                f"max({XHS_MAX_BODY_LENGTH}, 原文投影 {original_length} 字)。"
                f"「原文投影」= 旧正文剥掉尾部话题标记后的长度 + 这些话题按实体投影的字数"
                f"(与重挂时同一把尺),所以**同内容原样回写必过**;这里被拒说明新正文真的更长"
            ),
            "body_before": body_before,
            "topics_dropped": topics_dropped,
            "body_read_back": None,
            "length_limit": length_limit,
        }

    box = _scroll_into_view(page, human, [_BODY_EDITOR], intent="正文框")
    if box is None:
        return {
            "status": "error",
            "reason": f"body_editor_not_found: 选择器 {_BODY_EDITOR} 未命中或滚不进视口",
            "body_before": body_before,
            "topics_dropped": topics_dropped,
            "body_read_back": None,
            "length_limit": length_limit,
        }

    ok, err = _type_into(
        page, human, [_BODY_EDITOR], new_content, intent="正文",
        read_current=read_body_value,
        # 正文框与补话题点的是同一个框、踩同一个 hover 遮罩:共用聚焦入口(挪鼠标 +
        # 落点复核 + 换点/再滚),别在这里退回"点矩形中心"那条旧路。
        focus=lambda: _focus_body_editor(page, human, intent="正文框"),
    )
    if not ok:
        return {
            "status": "error",
            "reason": f"content_type_failed: {err}",
            "body_before": body_before,
            "topics_dropped": topics_dropped,
            "body_read_back": read_body_value(page),
            "length_limit": length_limit,
        }

    human.wait(0.3, 0.8, context="等正文渲染稳定")
    read_back = read_body_value(page)
    # readback 比对**不关心**话题 chip 之间是连写还是空格分隔:编辑器把相邻话题 chip 读回成
    # 连写(``#A[话题]##B[话题]#``)还是空格分隔(``#A[话题]# #B[话题]#``),是 tiptap 的 DOM
    # 行为,未取证且可变。若编辑器读回带空格,而 ``new_content`` 注入前已归一成连写(见上方
    # 第 590 行),直接全等比就会判不等 → 带末尾话题的正文编辑一律 content_readback_mismatch
    # 假失败(推介笔记正文基本都带末尾话题,首单大概率直接撞)。故两边都先
    # ``normalize_topic_separators`` 归一到同一分隔形态、再 ``_norm``,只校验**实质内容**一致。
    # ``normalize_topic_separators`` 幂等,``new_content`` 此前已归一、这里再归一无副作用;
    # ``describe_diff`` 的两入参也吃归一后的值,诊断串才不会被话题分隔空格噪声污染。
    read_back_norm = _norm(normalize_topic_separators(read_back))
    new_content_norm = _norm(normalize_topic_separators(new_content))
    if read_back_norm != new_content_norm:
        return {
            "status": "error",
            "reason": (
                "content_readback_mismatch: "
                + describe_diff(read_back_norm, new_content_norm)
            ),
            "body_before": body_before,
            "topics_dropped": topics_dropped,
            "body_read_back": read_back,
            "length_limit": length_limit,
        }
    return {
        "status": "done",
        "body_before": body_before,
        "topics_dropped": topics_dropped,
        "body_read_back": read_back,
        "length_limit": length_limit,
    }


# ==================== 已发布笔记补挂话题(追加语义) ====================
#
# 需求 docs `2026-08-08 server需求-已发布笔记补挂话题`:存量视频笔记发布时话题 7/8 全空,
# 发布链路已修但存量丢的话题救不回来,需要编辑侧**补挂**能力。语义是**追加**不是替换:
# 传入话题追加到现有话题、去重、总数 >10 截断(全量替换在已有话题的笔记上太危险,一次
# 手滑清空别人的话题)。话题输入复用发布链那套「输 #话题名 → 浮层 → 正向判据选精确匹配」
# (``topic_dropdown.select_topic_option``,绝不走已定性有缺陷的旧「面积最小」近似)。


def normalize_topic_names(topics: list[str] | None) -> list[str]:
    """规整话题名:去前导 ``#``、去首尾空白、丢空串、按**首次出现**去重(保序)。

    ``extract_topics`` 出来的既有话题本就没有 ``#`` 前缀,调用方传的可能带可能不带,
    统一到"纯名字"这一种形态才比得了(追加语义的去重全靠它)。
    """
    out: list[str] = []
    seen: set[str] = set()
    for t in topics or []:
        name = (t or "").lstrip("#").strip()
        if name and name not in seen:
            seen.add(name)
            out.append(name)
    return out


def topic_entity_text(name: str) -> str:
    """一个话题挂上之后在**正文里占的整段文本**(含前导分隔空格)。

    与 ``mention_text`` 对称,长度闸按它算而**不是**按打字文本 ``" #名字"`` 算:点选之后
    编辑器把 ``#名字`` 变成实体 ``#名字[话题]#``,平台计长认的是实体这一版。按打字文本算
    每个话题会低估 6 个字符,正好在天花板边界上把尾巴送给平台静默剪掉。
    """
    return f" #{(name or '').lstrip('#').strip()}[话题]#"


def plan_topic_appends(
    existing: list[str] | None,
    requested: list[str] | None,
    cap: int = XHS_MAX_TOPICS,
    body_len: int = 0,
    limit: int = XHS_ABS_BODY_LIMIT,
) -> dict:
    """算出真正要补的话题**差集**(追加语义的纯逻辑,零 DOM 假设,单测直接覆盖)。

    追加语义三步 + 一道字数闸:
    1. **去重**:``requested`` 规整成纯名字并去重;
    2. **剔除已在**:已经挂在笔记上的(``existing``)不再补——这就是"原话题保留、不重复挂"
       (验收:job278 已有 1 个,补 4 个后应是 5 个,原 1 个保留);
    3. **总数封顶 cap**:``existing`` 占掉的名额先扣掉,``requested`` 里的新话题只补到把
       总数填满 ``cap``(小红书单篇 ≤10)为止,补不下的进 ``truncated`` 如实回执;
    4. **正文字数闸**:话题实体的字数**计入正文长度**,正文 + 话题不得超平台硬天花板
       ``XHS_ABS_BODY_LIMIT``。超了的进 ``over_limit``,**一个字都不打进去**。

    第 4 步存在的理由是平台对超长正文的处理是**静默截断**(运营实锤):挂上去再被剪掉,
    我们这边一路"成功"、笔记实际缺尾巴 —— 这条产品线最忌讳的假成功。故宁可当场报码让
    调用方缩正文 / 少给话题,也不把尾巴交给平台去剪。逐个而非整批裁决(与 ``plan_mentions``
    同款口径):装得下几个是几个,不为最后一个装不下就把前面的也扔了。

    ``body_len`` 默认 0 = **不设字数闸**,老调用方(纯补话题、不改正文)行为不变;编排层
    在正文可能被替换过的场景下必须显式传入**编辑之后**回读到的正文长度。

    Returns:
        ``{"existing":[...规整后...], "to_add":[...要补且补得下的...],
        "truncated":[...因超话题数上限没补的...],
        "over_limit":[{"tag","projected_length","limit"}...因超正文字数没补的],
        "already":[...请求里本就已挂的...]}``。
        ``to_add`` 保持 ``requested`` 的原始顺序(先来先补,截断截的是靠后的)。
    """
    existing_names = normalize_topic_names(existing)
    existing_set = set(existing_names)
    requested_names = normalize_topic_names(requested)
    already = [t for t in requested_names if t in existing_set]
    new = [t for t in requested_names if t not in existing_set]
    available = max(0, cap - len(existing_names))
    within_cap = new[:available]

    to_add: list[str] = []
    over_limit: list[dict] = []
    projected = body_len
    for name in within_cap:
        cost = len(topic_entity_text(name))
        if projected + cost > limit:
            over_limit.append({
                "tag": name,
                "projected_length": projected + cost,
                "limit": limit,
            })
            continue
        projected += cost
        to_add.append(name)

    return {
        "existing": existing_names,
        "to_add": to_add,
        "truncated": new[available:],
        "over_limit": over_limit,
        "already": already,
    }


# 补话题:聚焦正文框的焦点判据(只读 ``document.activeElement``,与 atomic_tasks step6
# 同款——不验焦点就打字 = 把话题打进虚空还以为是"下拉没匹配")。
_BODY_FOCUS_JS = r"""() => {
    const ae = document.activeElement;
    if (!ae) return false;
    if (ae.getAttribute && ae.getAttribute('contenteditable') === 'true') return true;
    return !!(ae.closest && ae.closest("[contenteditable='true']"));
}"""

# 聚焦正文框的尝试次数。原为 2(与 atomic_tasks step6 同),2026-08-18 加到 3:每轮之间
# 现在有"再滚一格"这个**真会改变几何**的动作(见 _nudge_editor_into_view),旧代码每轮做
# 的事完全一样、重试纯属复读,加轮数没意义;现在多一轮就多一次把正文框拉进视口的机会。
_FOCUS_TRIES = 3

# 一次聚焦调用里**真点下去**的次数上限。落点复核不过的候选一次都不点(只读探测不花点击),
# 所以这个闸管的是"复核过了、点了却没聚上焦"那类:小红书对短时高频点击有风控,宁可判败
# 让编排层重试,也不在同一个框上连点十几下。
_FOCUS_MAX_CLICKS = 4


# 聚焦失败取证(RCA 2026-08-09 号6播客):补话题第一步就报 ``content_box_focus_failed`` 时,
# 回执里只有一个原因码,分不清是**正文框选择器压根没命中**(该笔记编辑页结构异常/平台改版)
# 还是**命中了但点完焦点没落进去**(时序太早/被顶出视口)——两者处置天差地别。同期号1/号8
# 播客同选择器成功,故这不是播客页选择器普遍不同,是该笔记特异,不硬猜、只把当场证据带回:
# 主选择器是否命中、页面上有几个 contenteditable、命中框的矩形与视口高、以及是否滚进过视口。
#
# 首轮取证把范围收窄到"矩形命中了、也滚进了视口,焦点还是留在 body",于是加**落点反查**
# (``pt`` = 最后一次真点下去的坐标):``elementFromPoint`` 那一下究竟点在了谁身上、是不是
# 编辑器内部。这两个字段是**临时诊断字段**,底栏吞点击这个候选一旦被真号数据坐实/排除就该
# 撤掉(保质期挂在 guide 的 KNOWN_LIMITATIONS 里,别靠人记)。
# 链长度双闸(单层 ≤60 / 全链 ≤300)是临时取证的硬上限纪律:证据要够用,不许把整页 DOM
# 拖进回执。
_FOCUS_FORENSICS_JS = r"""(pt) => {
    const sel = "div.tiptap.ProseMirror[contenteditable='true']";
    const primary = document.querySelector(sel);
    const anyCe = document.querySelectorAll("[contenteditable='true']");
    const rect = primary ? primary.getBoundingClientRect() : null;
    const ae = document.activeElement;
    let chain = null;
    let inside = null;
    if (Array.isArray(pt) && pt.length === 2) {
        let el = document.elementFromPoint(pt[0], pt[1]);
        // 「读不出」与「确定不在」分开(0.24.12 审查):elementFromPoint 返回 null(视口外/
        // 边缘像素)或 primary 瞬时不在(重渲染中)时留 null —— 写成 false 会把「不知道」
        // 当成「被什么挡住了」送进取证,下游 RCA 按候选链归因就走偏了
        inside = (primary && el) ? primary.contains(el) : null;
        const parts = [];
        for (let i = 0; i < 5 && el; i++) {   // 落点元素本身 + 最多 4 层祖先
            const cls = typeof el.className === 'string' ? el.className.slice(0, 40) : '';
            const tag = String(el.tagName || '').toLowerCase();
            parts.push((cls ? tag + '.' + cls : tag).slice(0, 60));
            el = el.parentElement;
        }
        // 落点在视口外时 elementFromPoint 返回 null:链留 null 而不是空串,
        // 好与"点上了元素但链读不出"区分开
        chain = parts.length ? parts.join(' < ').slice(0, 300) : null;
    }
    return {
        primary_matched: !!primary,
        contenteditable_count: anyCe.length,
        primary_rect: rect ? {x: Math.round(rect.x), y: Math.round(rect.y),
                              w: Math.round(rect.width), h: Math.round(rect.height)} : null,
        viewport_h: window.innerHeight,
        active_tag: ae ? String(ae.tagName || '').toLowerCase() : null,
        point_element_chain: chain,
        point_inside_editor: inside,
    };
}"""


def _focus_forensics(page, point: tuple[float, float] | None) -> dict:
    """聚焦失败时抓一份当场证据;读不到只回最小骨架(取证绝不制造新异常)。

    ``point`` 是**最后一次真点下去的坐标**,页面据它反查落点身上是谁
    (``point_element_chain`` / ``point_inside_editor``)——没有它,"矩形命中了、焦点却
    没进去"只能靠猜。一次都没点成(定位不到框)时传 ``None``,这两个字段留空。
    """
    try:
        data = page.evaluate(_FOCUS_FORENSICS_JS, list(point) if point is not None else None)
        return dict(data) if isinstance(data, dict) else {"probe_error": "non_dict"}
    except Exception as exc:  # noqa: BLE001
        return {"probe_error": str(exc)[:120]}


# ── 图片区 hover 遮罩:只读探测 + 中性停靠(RCA 2026-08-16/17 生产实证)──
#
# 生产失败回执把成因指得很死:``point_element_chain = "div.mask hover-mask <
# div.img-container < … < div.img-preview-area"``、``active_tag="body"``。**上一步操作
# 结束时鼠标停在图片区**,该区的 hover 遮罩显形、盖住正文框落点,点击被它接管,焦点没进
# 编辑器,后续打字全部落空。绑定证据:同传 content+topics 时 24% 概率话题全灭(6/21 单),
# 而单独传 topics 无前置动作、鼠标不在图片区,100% 成功。
#
# 修法是**把鼠标挪到中性位置让遮罩自己消失**,而不是绕着遮罩找落点(遮罩在生产几何下盖满
# 正文框可见区,绕不开)。挪完必须**回读**确认它真的消失了 —— "做了动作就当动作生效"正是
# 这个缺陷的另一半(见 _scroll_into_view 与 scrolled_into_view 那笔账)。
#
# 探测只读:数遮罩、取矩形、顺带把视口尺寸带回来(中性停靠位算得着)。判"显形"要连
# display/visibility/opacity 一起看 —— hover 遮罩常年在 DOM 里,靠样式收起来。
_HOVER_MASK_JS = r"""() => {
    // hover-mask probe:图片区悬停遮罩(生产链 div.mask hover-mask < div.img-container)
    const sels = ".hover-mask, .img-preview-area .mask";
    const rects = [];
    for (const el of document.querySelectorAll(sels)) {
        const r = el.getBoundingClientRect();
        if (r.width <= 0 || r.height <= 0) continue;
        const st = getComputedStyle(el);
        if (st.display === 'none' || st.visibility === 'hidden') continue;
        if (parseFloat(st.opacity || '1') === 0) continue;
        rects.push({x: Math.round(r.x), y: Math.round(r.y),
                    w: Math.round(r.width), h: Math.round(r.height)});
        if (rects.length >= 12) break;      // 取证有硬上限,不把整页 DOM 拖进回执
    }
    return {visible: rects.length, rects: rects,
            iw: window.innerWidth, ih: window.innerHeight};
}"""

# 回执里最多留几个遮罩矩形(临时取证的长度纪律,同 point_element_chain 的 300 字上限)
_HOVER_MASK_RECT_CAP = 3


def _read_hover_masks(page) -> dict | None:
    """只读回当前显形的图片区悬停遮罩;**读不出返回 None(= 不知道,不是"没有")**。

    调用方必须把 None 当"不知道"处理:回执里写 None + probe_error,绝不当成 0 个遮罩
    然后照旧盲点 —— 数据缺失时给结论正是这条产品线反复付学费的地方。
    """
    try:
        data = page.evaluate(_HOVER_MASK_JS)
    except Exception as exc:  # noqa: BLE001 — 探测绝不制造新异常
        logger.warning(f"[note_editing] 悬停遮罩探测失败: {str(exc)[:120]}")
        return None
    if not isinstance(data, dict) or "visible" not in data:
        return None
    return data


def _rect_contains(rect: dict, point: tuple[float, float]) -> bool:
    x, y = point
    return (rect["x"] <= x <= rect["x"] + rect["w"]
            and rect["y"] <= y <= rect["y"] + rect["h"])


def _neutral_park_point(page, view: dict) -> tuple[float, float] | None:
    """鼠标的中性停靠位:优先标题输入框,否则视口左侧空白带;都不成立返回 None。

    停靠位**自己不能压在遮罩上**(停到另一张图上等于没挪),所以两个候选都要过一遍遮罩
    矩形。返回 None 时调用方如实上报"没找到中性位",不硬挑一个坐标去 hover。
    """
    rects = view.get("rects") or []
    box = _locate(page, [_TITLE_INPUT])
    if box and _point_in_viewport(box):
        point = _click_point(box)
        if not any(_rect_contains(r, point) for r in rects):
            return point
    iw, ih = view.get("iw"), view.get("ih")
    if not iw or not ih:
        return None
    point = (iw * 0.02, ih * 0.5)          # 视口左侧空白带(正文区从 x=442 才开始)
    return None if any(_rect_contains(r, point) for r in rects) else point


def _park_mouse_off_masks(page, human) -> dict:
    """点正文框**之前**把鼠标挪到中性位置让图片区 hover 遮罩消失,并**回读确认**。

    返回的是要挂进失败回执的取证片段(全部带 ``hover_mask_`` / ``mouse_parked_`` 前缀,
    与聚焦取证的键不打架):

    - ``hover_masks_before`` / ``hover_masks_after``:挪之前/之后显形的遮罩数,``None``
      表示**读不出**(不知道),``hover_mask_probe_error`` 说明为什么;
    - ``mouse_parked_at``:真挪到了哪(没挪就没有这个键);
    - ``hover_mask_rects``:还在的遮罩矩形(封顶 ``_HOVER_MASK_RECT_CAP`` 个)。

    这里**不判成败**:遮罩挪不掉不代表这次聚焦一定失败(遮罩可能压根不在落点上),真正
    的闸是后面的落点复核。本函数只负责"尽力挪 + 如实回读",不许把"挪过了"当成"消失了"。
    """
    view = _read_hover_masks(page)
    if view is None:
        logger.warning("[note_editing] 悬停遮罩读不出 —— 不当作「没有遮罩」,交给落点复核把关")
        return {"hover_masks_before": None, "hover_masks_after": None,
                "hover_mask_probe_error": "hover_mask_probe_unreadable"}
    if not view["visible"]:
        return {"hover_masks_before": 0, "hover_masks_after": 0}
    point = _neutral_park_point(page, view)
    if point is None:
        logger.warning("[note_editing] 有悬停遮罩但找不到中性停靠位,不硬挑坐标")
        return {"hover_masks_before": view["visible"],
                "hover_masks_after": view["visible"],
                "hover_mask_rects": view["rects"][:_HOVER_MASK_RECT_CAP],
                "hover_mask_probe_error": "no_neutral_park_point"}
    human.hover(point, reason="鼠标移到中性位置(让图片区悬停遮罩消失)")
    human.wait(0.3, 0.6, context="等悬停遮罩消退")
    after = _park_readback(page, view, point)
    if after["hover_masks_after"] != 0:
        logger.warning(
            f"[note_editing] 鼠标已挪到 {point} 但遮罩仍在/读不出:"
            f"{after['hover_masks_after']} 个 —— 落点复核继续把关"
        )
    return after


def _park_readback(page, before: dict, point: tuple[float, float]) -> dict:
    """挪完鼠标的回读:遮罩到底还在不在(读不出记 None,不记 0)。"""
    after = _read_hover_masks(page)
    out = {
        "hover_masks_before": before["visible"],
        "hover_masks_after": None if after is None else after["visible"],
        "mouse_parked_at": [round(point[0]), round(point[1])],
        "hover_mask_rects": (after or before)["rects"][:_HOVER_MASK_RECT_CAP],
    }
    if after is None:
        out["hover_mask_probe_error"] = "hover_mask_readback_unreadable"
    return out


# 聚焦落点在正文框**可见区带**里的相对高度:0.33 = 偏上三分之一(见 ``_focus_click_point``)
_FOCUS_BAND_RATIO = 0.33


def _focus_click_point(box: dict) -> tuple[float, float]:
    """正文框矩形 → 聚焦点击落点(**可见区带内偏上**,不是矩形死中心)。

    RCA 2026-08-09(号6播客 note 6a75fa99,三次复现):取证 ``primary_matched=true``、
    ``primary_rect={x:442, y:592, w:632, h:260}``、``viewport_h=794``、滚进视口也为真 ——
    框底 852 探出视口,死中心落点 (758, 722) 离视口底只剩 72px,正好压在编辑更新页底部那条
    固定操作栏上,点击被它吞掉、焦点留在 body(与 ``note_components.click_publish`` 加
    ``elementFromPoint`` 复核时踩过的是同一片透明区)。笔记级绑定也对得上:该笔记正文全场
    最长(182 字符 / 9 行)把编辑器矩形撑得最靠下,而拟人滚动的判据是"落点一进视口就停",
    于是唯独这篇的中心停进了底栏区;其余 7 篇正文短、落点高,全绿。

    改法:落点收进**可见区带**(矩形与视口的交集)并取偏上 ``_FOCUS_BAND_RATIO`` 处,
    水平仍走中心。落点在框内哪个位置**没有语义** —— 聚焦成功后紧跟 ``Control+End`` 把光标
    移到正文末尾,点可见区内任意一处等效,所以这里可以自由挑一个几何上更安全的点。
    """
    visible_top = max(box["y"], 0)
    visible_bottom = min(box["y"] + box["h"], box["ih"])
    cy = visible_top + (visible_bottom - visible_top) * _FOCUS_BAND_RATIO
    return box["x"] + box["w"] * 0.5, cy


# 备选落点在**可见区带**里的相对位置 (x, y)。首选沿用 ``_focus_click_point``(偏上带),
# 其余是它被挡住时的换点顺序:先往下挪(躲开压在上半屏的图片预览区),再左右挪(躲开贴着
# 中线的浮层),最后贴近带底(躲开顶栏)。**落点在框内哪个位置没有语义**(聚上焦后紧跟
# Control+End 把光标移到末尾),所以这几个点等效,可以纯按几何安全性排。
_FOCUS_CANDIDATE_RATIOS = ((0.5, 0.62), (0.28, 0.45), (0.72, 0.45), (0.5, 0.88))

# 失败回执里最多留几条候选点复核明细(临时取证的硬上限,同 _HOVER_MASK_RECT_CAP)
_FOCUS_CANDIDATE_LOG_CAP = 8

# 可见区带的边长下限(px):比这还窄就算不出可信落点(同 _intersection_anchor 的 min_side
# 纪律 —— 交集退化时**绝不回落**到几何中心,那等于把奇点请回来)。
_FOCUS_MIN_BAND = 8.0


def _focus_click_candidates(box: dict) -> list[tuple[float, float]]:
    """正文框矩形 → **一串**候选落点(首选 + 换点重试序列)。

    只在矩形与视口的**交集**里取点(``_intersection_anchor`` 的交集中心思路,这里是同一
    条纪律的正文框版):落点在视口外时 ``mouse.move`` 会被夹到视口边缘,点击静默落到别处。
    交集窄到 ``_FOCUS_MIN_BAND`` 以下 → 返回空列表(**算不出可信落点就一个都不给**,由
    调用方去滚动改几何,而不是硬点一个)。
    """
    visible_top = max(box["y"], 0.0)
    visible_bottom = min(box["y"] + box["h"], box["ih"])
    band_h = visible_bottom - visible_top
    if band_h < _FOCUS_MIN_BAND or box["w"] < _FOCUS_MIN_BAND:
        return []
    return [_focus_click_point(box)] + [
        (box["x"] + box["w"] * rx, visible_top + band_h * ry)
        for rx, ry in _FOCUS_CANDIDATE_RATIOS
    ]


def _nudge_editor_into_view(page, human, box: dict) -> dict | None:
    """正文框上/下探出视口时,朝把它拉回来的方向**再滚一格**,返回重新取的矩形。

    这是对 ``scrolled_into_view=true`` 与 ``y=-173`` 同时出现在同一份回执里那件事的直接
    修:``_scroll_into_view`` 的判据是"**落点**在不在视口内",正文框上沿探出 173px 时死
    中心仍在视口里,于是它一次都不滚就报告"滚好了"——做了(其实没做)动作就当动作生效。
    落点复核不过时再走这里,把探出去的那截真拉回来。

    整块已在视口内 → 原样返回(没什么可挪的,不做无谓滚动);滚完读不到矩形 → None
    (交回调用方按"定位不到"处理,不假装还拿着旧几何)。
    """
    if box["y"] >= 0 and box["y"] + box["h"] <= box["ih"]:
        return box
    human.scroll("up" if box["y"] < 0 else "down")
    human.wait(0.3, 0.7, context="微调正文框在视口里的位置")
    return _locate(page, [_BODY_EDITOR])


def _focus_body_editor(page, human, *, intent: str) -> tuple[bool, dict]:
    """挪开鼠标去遮罩 → 拟人滚进视口 → **落点复核** → 点击聚焦 → **验焦点**。

    **正文框的唯一聚焦入口**:改正文(``apply_content_edit`` 经 ``_type_into``)与补话题
    (``_focus_body_end``)点的是同一个框、踩的是同一个遮罩,所以走同一条路径 —— 两支各写
    一份的话,今天修好的这条几何明天必然只在一支上生效(``content_box_focus_failed`` 在
    两条路上都出现过,2026-08-16/17 生产实证)。

    返回 ``(ok, forensic)``:``ok=True`` 时 ``forensic`` 为空 dict;失败时 ``forensic`` 带
    当场证据(见 ``_FOCUS_FORENSICS_JS``),供调用方塞进 ``content_box_focus_failed`` 回执,
    把这个黑箱失败变成下一次可诊断的事件(RCA 2026-08-09 号6播客两单全败无从下手)。

    与 atomic_tasks step6 同款纪律(2026-08-03 文字版事故):正文框可能被上传预览顶出
    视口,``getBoundingClientRect`` 中心落在顶栏,点击根本没进正文框,后续打的字(正文
    全文 / ``#话题``)全部落空。所以每次都重新滚 + 重新取坐标 + 点完只读验 ``activeElement``。

    2026-08-16/17 生产实证补上的三件(债务台账 #19 / #25①,同一批回执里都有):

    1. **动手前把鼠标挪开**(``_park_mouse_off_masks``):上一步停在图片区的鼠标会让 hover
       遮罩显形并接管落点,挪完**回读**确认它真消失了;
    2. **点之前先复核落点**:``elementFromPoint`` 命中的是不是编辑器(或其后代),不是就
       **换点**(``_focus_click_candidates`` 给一串)、再不行**再滚一格**
       (``_nudge_editor_into_view``),而不是像以前那样一个点定生死、点空就判败;
    3. 复核不过 / 读不出(``inside=None``)一律**不点** —— 不确定就不点,与删图落点复核
       同一条纪律。全部候选都过不了才判 ``content_box_focus_failed``,并把候选点明细
       (落点 + 反查链 + 点没点)、遮罩挪前挪后的计数、正文框矩形与视口高一起带回。
    """
    scrolled_into_view = False
    last_click: tuple[float, float] | None = None
    clicks = 0
    park: dict = {}
    candidates_log: list[dict] = []
    for attempt in range(_FOCUS_TRIES):
        # 顺序必须「先滚后停靠」(0.24.12 审查 P1):human.scroll 的滚轮打在**鼠标当前
        # 位置**(创作中心翻页那条已付过学费的机制),而停靠的退化位在视口左侧空白带 ——
        # 停靠完再滚,滚轮打在内容列之外,页面若由内层容器滚动则整轮空转,编辑器永远进
        # 不了视口,假阴性判败。先用上一步留下的鼠标位滚(旧行为,生产验证过),滚到位
        # 再停靠;停靠只挪鼠标不滚动,几何不变,矩形便宜地重取一次求稳。
        box = _scroll_into_view(page, human, [_BODY_EDITOR], intent=intent)
        if box is None:
            continue
        scrolled_into_view = True
        if attempt:
            # 第二轮起先改几何再试:重复上一轮一模一样的动作只是复读
            box = _nudge_editor_into_view(page, human, box) or box
        # 每轮都停靠一次:上一轮的失败点击同样会把鼠标留在遮罩上
        park = _park_mouse_off_masks(page, human)
        box = _locate(page, [_BODY_EDITOR]) or box
        for point in _focus_click_candidates(box):
            probe = _focus_forensics(page, point)
            inside = probe.get("point_inside_editor")
            entry = {"point": [round(point[0]), round(point[1])], "inside": inside,
                     "chain": probe.get("point_element_chain"), "clicked": False}
            if len(candidates_log) < _FOCUS_CANDIDATE_LOG_CAP:
                candidates_log.append(entry)
            if inside is not True:
                # 落点上不是编辑器(遮罩/底栏/视口外),或者复核**读不出**(inside=None,
                # 不知道)—— 两种都不点,换下一个点。不确定就不点,这是删图落点复核同款纪律。
                continue
            if clicks >= _FOCUS_MAX_CLICKS:
                logger.warning(f"[note_editing] 聚焦点击已达上限 {_FOCUS_MAX_CLICKS} 次,停手")
                break
            last_click = point
            clicks += 1
            entry["clicked"] = True
            # 真点过的候选绝不因日志截断丢失(0.24.12 审查):截断发生在 clicked 置位之前,
            # 第 9 个及以后的候选真点了回执里却全是 clicked=false,风控口径也会少记点击
            if all(e is not entry for e in candidates_log):
                candidates_log.append(entry)
            human.click(point, reason=f"聚焦{intent}")
            human.wait(0.2, 0.5, context="聚焦后停顿")
            try:
                if bool(page.evaluate(_BODY_FOCUS_JS)):
                    return True, {}
            except Exception:  # noqa: BLE001 — 读焦点失败当没聚焦上,换点/重滚
                pass
            logger.warning("[note_editing] 落点复核过了但焦点仍不在编辑区,换下一个候选点")
        if clicks >= _FOCUS_MAX_CLICKS:
            break                      # 点击预算用完,再滚再换点也不会真点下去了
    forensic = _focus_forensics(page, last_click)
    forensic["scrolled_into_view"] = scrolled_into_view
    forensic["focus_candidates"] = candidates_log
    forensic.update(park)
    logger.warning(
        f"[note_editing] 聚焦{intent}失败 | 选择器命中={forensic.get('primary_matched')} "
        f"contenteditable数={forensic.get('contenteditable_count')} "
        f"矩形={forensic.get('primary_rect')} 视口高={forensic.get('viewport_h')} "
        f"滚进视口={scrolled_into_view} 落点={last_click} "
        f"落点在编辑器内={forensic.get('point_inside_editor')} "
        f"落点元素链={forensic.get('point_element_chain')} "
        f"遮罩(挪前/挪后)={forensic.get('hover_masks_before')}/"
        f"{forensic.get('hover_masks_after')} "
        f"候选点复核={candidates_log}"
    )
    return False, forensic


def _focus_body_end(page, human) -> tuple[bool, dict]:
    """补话题版聚焦:走共用入口 ``_focus_body_editor``,聚上焦再把光标移到正文末尾。

    ``Control+End`` 只属于**追加**语义(话题要挂在正文末尾);改正文那支紧接着是
    ``Ctrl+A`` 全选清空,不需要也不该借这一步的语义。
    """
    ok, forensic = _focus_body_editor(page, human, intent="正文框(补话题)")
    if ok:
        human.press_key("Control+End", reason="光标移到正文末尾(补话题)")
    return ok, forensic


def summarize_focus_forensic(forensic: dict) -> str:
    """把聚焦取证压成一行短串,给**只能带字符串**的回执用(如正文步的 ``reason``)。

    正文编辑的回执键集被 ``test_content_result_keys_are_stable`` 钉死(加字段会红,那条
    约束是有意的:调用方按固定形状解析),所以这条路上的证据只能挤进 ``reason``。压缩口径
    是"够定性、不刷屏":遮罩挪前挪后 + 正文框矩形与视口高 + 前两个候选点的反查链。
    完整明细仍在 ``logger.warning`` 那一行里(以及补话题回执的结构化字段里)。
    """
    cands = forensic.get("focus_candidates") or []
    brief = "; ".join(
        f"({c['point'][0]},{c['point'][1]})→{c['inside']}:{(c['chain'] or '')[:60]}"
        for c in cands[:2]
    )
    return (
        f"遮罩挪前/挪后={forensic.get('hover_masks_before')}/"
        f"{forensic.get('hover_masks_after')} 矩形={forensic.get('primary_rect')} "
        f"视口高={forensic.get('viewport_h')} 滚进视口={forensic.get('scrolled_into_view')} "
        f"候选={brief or '无(算不出可信落点)'}"
    )


# ── 补话题:等联想浮层的条件轮询预算(RCA 2026-08-09)──
# 旧实现是"打完字 → 定长等 1.5~2.5s → 只看一眼"。真号复验实证这一眼会漏:同一个词在
# 第 2 位补得上、在第 5 位补不上(位置败,不是词败),说明浮层是**晚到**而不是不来。
# 定长单次快照对晚到的浮层零容错,轮询才是对症的。
# 预算 8s / 最多 8 tick 两道闸都在:预算防"页面卡住时干等",tick 数防"每 tick 都被
# 拟人 wait 抽成 0 秒时空转"(测试里 human.wait 是空操作,没有 tick 闸就是死循环)。
_TOPIC_POLL_BUDGET_S = 8.0
_TOPIC_POLL_MAX_TICKS = 8
# 首 tick 等久一点(浮层通常很快就到,先给它一次从容的机会),之后短间隔快速复查
_TOPIC_POLL_FIRST_WAIT = (1.4, 1.8)
_TOPIC_POLL_NEXT_WAIT = (0.8, 1.2)


def _poll_topic_dropdown(page, human, tag_name: str) -> tuple[dict, list[dict]]:
    """输完 ``#话题`` 后**条件轮询**等话题联想浮层,弹出并命中即返回,不再只看一眼。

    返回 ``(option, poll_timeline)``:

    - ``option`` 是 ``select_topic_option`` 的原样结果(命中时 ``success=True``,超预算时
      是**最后一 tick** 的失败判定,带它那一刻的取证字段);
    - ``poll_timeline`` 是每个失败 tick 的
      ``{tick, elapsed_s, layers_seen, with_items, reason}``,失败时挂进回执 —— 它既是修复
      也是取证:真因两个候选(浮层异步渲染晚到 / chip 累积后光标几何变化把浮层挤出锚定
      区间)轮询对前者直接治愈,对后者靠时间线钉死 —— 2026-08-09 真号三单正是这么定的案
      (layers_seen 稳定 14-19 层、8 秒恒定 = 浮层不是晚到)。``with_items`` 是补上的最后
      一格:带话题选项的层数恒 0 = 联想内容压根没回来,非 0 = 浮层来了被判据拒掉。

    等待一律走 ``human.wait`` 保持拟人节奏(裸 sleep 是风控特征,本仓禁);每 tick 都
    **重新取**正文框矩形当几何锚,不持旧句柄(理由同 ``_focus_body_end``:重渲染会让旧
    句柄脱离)。
    """
    started = time.monotonic()
    deadline = started + _TOPIC_POLL_BUDGET_S
    timeline: list[dict] = []
    option: dict = {}
    for tick in range(1, _TOPIC_POLL_MAX_TICKS + 1):
        low, high = _TOPIC_POLL_FIRST_WAIT if tick == 1 else _TOPIC_POLL_NEXT_WAIT
        human.wait(low, high, context="等待话题下拉")
        box = _locate(page, [_BODY_EDITOR]) or {}
        editor_rect = (
            {"x": box.get("x"), "width": box.get("w")} if box.get("x") is not None else None
        )
        payload = page.evaluate(COLLECT_LAYERS_JS, tag_name)
        option = select_topic_option(payload, tag_name, editor_rect=editor_rect)
        if option and option.get("success"):
            return option, timeline
        timeline.append({
            "tick": tick,
            "elapsed_s": round(time.monotonic() - started, 1),
            "layers_seen": (option or {}).get("layers_seen", 0),
            # 本 tick 页面上有几层带话题选项(**不分收下还是拒掉**)。一个整数就把
            # "浮层压根不来"(恒 0)与"来了被判据拒掉"(非 0)分开 —— 两者的 reason 可以
            # 一样、layers_seen 也可能都非 0(页面常年浮着一堆无关 absolute 层)。
            "with_items": sum(
                1 for ly in (payload or {}).get("layers") or [] if topic_option_count(ly) > 0
            ),
            "reason": (option or {}).get("reason", "error"),
        })
        if time.monotonic() >= deadline:
            break
    return option, timeline


def append_topics(page, human, to_add: list[str]) -> dict:
    """在已打开更新页的正文框**末尾追加**话题(逐个 输 #话题 → 等浮层 → 正向判据点选)。

    ``to_add`` 是调用方(编排层)已经用 ``plan_topic_appends`` 算好的**追加差集**——本函数
    不再去重不再截断,只负责把它们逐个真挂上去。逐个独立成败:

    - 命中精确匹配 → 拟人点选,生成**真话题实体**(蓝色 chip,参与分发),记进
      ``in_editor_added``;
    - 没命中(下拉没弹 / 词不存在 / 抓错容器)→ **Escape + 回删**刚打进去的 ``#话题``,
      **绝不留残缺文本**(残缺话题会撑爆 10 个上限拦发布,RCA 2026-05-18),失败进
      ``failed`` 带当场证据(``topic_failure_detail``),**不连坐其余话题**。

    话题是**追加**而非破坏性编辑:失败只是"这个没挂上",正文原内容无损,故本步失败**不弃
    提交**(与标题/正文/图片那类破坏性编辑步的语义差异见编辑设计 4.4)。

    Returns:
        ``{"status": "done"|"partially_applied"|"error"|"skipped",
        "in_editor_added": [...编辑器内点选成功的...], "failed": [{tag, reason, ...证据}]}``。
        ``in_editor_added`` 是**编辑器内**的乐观结果(点选上了),**不等于**平台真挂上——
        那要靠编排层提交后重进页面回读平台实况确认(这条产品线的失败是静默的)。
    """
    if not to_add:
        return {"status": "skipped", "in_editor_added": [], "failed": []}
    focused, focus_forensic = _focus_body_end(page, human)
    if not focused:
        # 聚焦不上 = 一个都打不进去,全体失败(但正文原样未动,可整体重试)。带聚焦取证,
        # 让 content_box_focus_failed 不再是黑箱(RCA 2026-08-09 号6播客)。
        return {
            "status": "error",
            "in_editor_added": [],
            "failed": [
                {"tag": t, "reason": "content_box_focus_failed", **focus_forensic}
                for t in to_add
            ],
        }
    added: list[str] = []
    failed: list[dict] = []
    for tag in to_add:
        tag_name = str(tag).lstrip("#").strip()
        # 每个话题输入前补一个空格分隔(``#`` 与前一个话题实体/正文分开)。这是**保留的
        # 卫生措施,不是根因修复**:它曾被当成追加场景失败的根因("``#`` 粘在 chip 边界上
        # 编辑器不弹浮层"),但 RCA 2026-08-09 真号复验推翻了——加空格后 tail 确实变成
        # ``[话题]# #失眠``,浮层照样不弹。空格本身无害(从零场景多一个空格小红书会吞),
        # 且让回删长度语义清晰,故留着。
        # 真因是**浮层时序/锚定**:同一个词第 2 位成功、第 5 位失败 = 位置败不是词败。
        # 下面的条件轮询既是对"浮层晚到"的修复,也是对"chip 累积后光标几何变化"这个
        # 另一候选的取证(poll_timeline 会把每 tick 看到的层数与判定摊开)。
        typed_text = f" #{tag_name}"
        human.type_text(None, typed_text, click_first=False)
        option, poll_timeline = _poll_topic_dropdown(page, human, tag_name)
        if option and option.get("success"):
            human.click(
                (option["x"], option["y"]),
                reason=f"点选话题: {option.get('matched', '')[:20]}",
            )
            logger.info(f"[note_editing] ✓ 补话题下拉点选成功: {option.get('matched')!r}")
            added.append(tag_name)
        else:
            # 回删**之前**先取证(回删后正文框就看不出打进去过什么了)
            detail = topic_failure_detail(tag_name, option, (read_body_value(page) or "")[-40:])
            # topic_failure_detail 是白名单式取键,轮询时间线得显式挂上去
            detail["poll_timeline"] = poll_timeline
            logger.info(
                f"[note_editing] 补话题未选中({detail['reason']}),等满 "
                f"{len(poll_timeline)} 轮仍未弹/未命中,回删不插入 | "
                f"候选 {detail.get('candidates')} | 正文末尾「{detail['editor_tail']}」"
            )
            failed.append(detail)
            try:
                page.keyboard.press("Escape")
                # 连分隔空格一起回删干净:只删 ``#tag`` 会留下空格残留,逐个失败累积会撑坏
                # 正文(``len(typed_text)`` 已含开头那个分隔空格)。
                for _ in range(len(typed_text)):
                    page.keyboard.press("Backspace")
            except Exception as exc:  # noqa: BLE001 — 回删失败只记一笔,不阻断其余话题
                logger.info(f"[note_editing] 回删话题异常: {exc}")
        human.wait(0.8, 1.5, context="话题处理")
    if added and not failed:
        status = "done"
    elif added:
        status = "partially_applied"
    else:
        status = "error"
    return {"status": status, "in_editor_added": added, "failed": failed}


def apply_topic_preserve(
    page, human, preserve: list[str] | None, *, effective_limit: int | None = None,
) -> dict:
    """正文整体替换之后,在**同一编辑器会话**里把该保留的话题实体重新挂回去(0.24.14)。

    DEBT #52 的修向。``apply_content_edit`` 的"整体替换冲掉既有话题实体"是设计内行为,
    08-17 起调用方丢了配套的 ``topics`` 参数,≈23 篇笔记的话题实体被清零 —— 回执每单都
    如实报了 ``topics_dropped``,却没人读。裁决是**把保留做进编辑动作本身**:不是提交完
    再补一单(多步流程的第二步会安静地断),而是正文打完、**发布还没点**的时候就把话题挂
    回去,挂不回就整单弃提交、笔记原样未动。

    ``preserve`` 是编排层算好的名单(替换前的既有实体 ∪ 从请求 ``content`` 尾部剥下来的
    标记),本函数不去重不排序 —— ``normalize_topic_names`` 会在里面再规整一次,但**顺序
    由调用方定**(旧实体在前)。

    挂话题走的是**现有话题步那一套**(``plan_topic_appends`` 算差集 → ``append_topics``
    逐个输 #话题 → 正向判据点选),没有第二条挂话题的路。

    **判据**(两道,都在提交之前):

    1. 计划态:``truncated`` / ``over_limit`` 只要非空,就说明有保留话题**根本挂不回去**
       (话题数超上限 / 正文加上它超平台硬天花板)。此时**一个字都不打**直接判败 ——
       判据先于破坏,笔记原样未动;
    2. 效果态:挂完在**编辑器里回读正文**,``preserve`` 里每一个都要能读到实体形态才算数。
       "点选返回 success" 只是动作做了,不是效果达成。

    ⚠️ 判据的已知边界(不粉饰):``extract_topics`` 认的是**文本形态** ``#名字[话题]#``,
    真 chip 与字面文本读回来一模一样,本函数分辨不了。这是话题子系统一直以来的口径
    (``topics_dropped`` / ``applied.topics`` / ``topics_count`` 全都建在它上面),这里
    不引入新判据、也不假装能分辨。影响面:新正文**中段**恰好写了 ``#X[话题]#`` 字面量时,
    X 会被当成"已经在正文里",既不重挂也判它已保留。

    读不出正文时一律 ``error`` 且理由写明**是"读不出"不是"没有"** —— 提交是全量覆盖语义,
    确认不了就不提交(fail-closed;弃提交的代价只是重来一次,提交错的代价是覆盖真笔记)。

    **两条上限都在计划态闸里,一次判完**(``effective_limit``,0.24.14 收紧):

    - ``effective_limit`` = ``max(XHS_MAX_BODY_LENGTH, L0)``,**这篇的「不变长」上限**,由
      ``apply_content_edit`` 算好随结果带过来(0.23.2 文档化的不变量:编辑只许把笔记改短、
      不许改长)。它在这里必须再判一次 —— 正文步的闸量的是**剥完尾部标记的正文**,重挂回去
      的实体不在它账里,不补这一判,最终正文就能比上限长出"被保留话题的总字数"。L0 本来就
      含着这些实体的字数,所以把它们放回去**恰好**能装下,判据因此是精确的、不是保守估计;
    - ``XHS_ABS_BODY_LIMIT``:平台静默剪尾巴的硬顶,永远判。

    实际闸口取两者的**小者**,回执里点名撞的是哪一条 —— 两种处置不同(撞不变长上限 =
    新正文还得再短些;撞平台硬顶 = 同发布链那条老口径)。``effective_limit=None`` 时只判
    硬顶,老调用方(直接调本函数、没有正文步给尺子的)行为不变。

    ``body_len`` 也按"归一 + 清洗"量,与正文步那条闸**同一个表达式** —— 两边少一道就是拿
    两把尺子,chip 间的分隔空格会白送等量额度。

    Returns:
        ``{"status": "done"|"skipped"|"error", "reason"?: str, "requested": [...规整后的
        保留名单...], "in_editor_added": [...本次真点选上的...], "missing": [...没挂回的...]
        | None(读不出,不知道), "failed": [...append_topics 的逐个失败明细...]}``;
        ``done`` 时另带 ``body_read_back``(重挂之后的正文回读,编排层当差值基线用),
        计划态判败时另带 ``truncated`` / ``over_limit`` 原始明细。
    """
    names = normalize_topic_names(preserve)
    if not names:
        return {"status": "skipped", "requested": [], "in_editor_added": [],
                "missing": [], "failed": []}

    body = read_body_value(page)
    if body is None:
        return {
            "status": "error",
            "reason": "topic_preserve_body_unreadable: 正文回读不出,算不出保留话题该补哪几个"
                      "(**读不出不等于正文里没有**);提交是全量覆盖语义,确认不了就不提交",
            "requested": names, "in_editor_added": [], "missing": None, "failed": [],
        }

    # 与正文步那条闸同一个表达式量长度(见 docstring):少一道就是两把尺子
    body_len = len(sanitize_typing_text(normalize_topic_separators(body)))
    # 闸口取两条上限的小者:平台硬顶永远判,这篇的「不变长」上限在调用方给了尺子时一起判
    binding_limit = XHS_ABS_BODY_LIMIT
    if effective_limit is not None:
        binding_limit = min(binding_limit, effective_limit)
    plan = plan_topic_appends(
        extract_topics(body), names, body_len=body_len, limit=binding_limit,
    )
    over_limit_tags = [d["tag"] for d in plan["over_limit"]]
    if over_limit_tags or plan["truncated"]:
        # 挂不回去的保留话题 = 这次编辑会让笔记真丢话题。判据先于破坏:一个字都不打,
        # 由编排层整单弃提交。两支成因分开报,不把可能性之一写成主叙述。
        if over_limit_tags:
            reason = (
                f"topic_preserve_body_limit_exceeded: 保留话题 {over_limit_tags} 挂回去会让"
                f"正文超过**这篇的「不变长」上限** {binding_limit} 字"
                f"(= max({XHS_MAX_BODY_LENGTH}, 原文投影长度);两侧同一把投影尺,"
                f"**同内容原样回写必过**,撞上说明新正文真的更长)——"
                f"编辑只许把笔记改短、不许改长;一个字都没打,整单弃提交。"
                f"处置:把新正文再改短些,给旧话题的实体字数腾出位置"
                if binding_limit < XHS_ABS_BODY_LIMIT else
                f"topic_preserve_body_limit_exceeded: 保留话题 {over_limit_tags} 挂回去会让"
                f"正文超过平台硬天花板 {XHS_ABS_BODY_LIMIT} 字(话题实体的字数计入正文),"
                f"挂上去平台会静默剪尾巴;一个字都没打,整单弃提交。处置:把新正文改短再发"
            )
        else:
            reason = (
                f"topic_preserve_over_cap: 保留话题 {plan['truncated']} 挂回去会超过单篇 "
                f"{XHS_MAX_TOPICS} 个话题上限;一个字都没打,整单弃提交。"
                f"处置:新正文里少写几个话题标记,给旧实体腾出名额"
            )
        return {
            "status": "error", "reason": reason, "requested": names,
            "in_editor_added": [], "missing": plan["truncated"] + over_limit_tags,
            "truncated": plan["truncated"], "over_limit": plan["over_limit"], "failed": [],
        }

    step = (append_topics(page, human, plan["to_add"]) if plan["to_add"]
            else {"status": "skipped", "in_editor_added": [], "failed": []})
    added = list(step.get("in_editor_added") or [])
    step_failed = list(step.get("failed") or [])

    read_back = read_body_value(page)
    if read_back is None:
        return {
            "status": "error",
            "reason": "topic_preserve_readback_unreadable: 重挂之后正文回读不出,**不知道**挂回了"
                      "没有(不是「没挂回」);提交是全量覆盖语义,确认不了就不提交",
            "requested": names, "in_editor_added": added, "missing": None,
            "failed": step_failed,
        }
    present = set(extract_topics(read_back))
    missing = [t for t in names if t not in present]
    if missing:
        return {
            "status": "error",
            "reason": f"topic_preserve_not_remounted: 保留话题 {missing} 没能挂回编辑器,"
                      f"提交出去这几个就真丢了;整单弃提交,笔记原样未动。"
                      f"逐个成因见 failed[](下拉没弹 / 没精确匹配 / 聚焦失败)",
            "requested": names, "in_editor_added": added, "missing": missing,
            "failed": step_failed,
        }
    return {
        "status": "done", "requested": names, "in_editor_added": added,
        "missing": [], "failed": step_failed,
        # 重挂之后的正文回读:编排层拿它当"活动往正文追加了什么"的差值基线 —— 拿正文步的
        # 回读当基线的话,刚挂回去的旧话题会被算成"活动注入的"(topics_injected 假报)。
        "body_read_back": read_back,
    }
