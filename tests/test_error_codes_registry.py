"""错误码注册表的一致性守卫——**防"新增错误码绕过注册表"的闸**。

这个文件不是在测"字典能不能读"。它测的是注册表与真实代码之间的双向一致:

* 表里写了、仓里没有 → 码被改名/删了而表没跟着动,调用方按幽灵码写的分支永远不触发;
* 仓里有、表里没写 → 新码绕过了注册表,又一个"语义只活在文案里"的失败码。

第二条正是收敛方案 C 级流程止血的落地(**写码先写 remediation,写不出=没想清楚**)。
新加一个 reason 码而不入册,本文件立刻红。
"""

import re
from pathlib import Path

from app.browser.error_codes import (
    CONFIDENCES,
    ERROR_CODES,
    REMEDIATIONS,
    lookup,
    registry_stats,
)
from tests.rest_helpers import ADMIN_KEY, bearer, rest_client

# 扫描范围:浏览器层与包装它的 service 层(与注册表收录口径同一句话)。
_SCAN_DIRS = ("browser", "services")
# 注册表自己不参与扫描(它整篇都在讲这些码)。
_SELF = "error_codes.py"

# 本仓 reason 约定:失败串以 ``snake_case码: 中文现场`` 起头。
# 冒号后的空格不强求——audience_collect 的 ``tab_not_found:{label}`` 就没有,
# 而它是个真码。放宽后实测只多收它这一个(176 → 177),没有引入误伤。
_CODE_PAT = re.compile(r'''["']([a-z][a-z0-9_]{3,60}):''')

# 形态二:**结构化 reason**——码不写在 ``"码: 现场"`` 串里,而是单独赋给 reason
# 字段/形参。只认冒号的形态一对整族这样的码是瞎的:``topic_dropdown_not_shown`` /
# ``comment_entry_detached`` / ``content_box_not_found`` 等 13 个真码一直在仓里,
# 守卫一次都没看见过——"新码不入册即红"这句话对它们从来没生效。
_CODE = r'''([a-z][a-z0-9_]{3,60})'''
_STRUCTURED_PATS = (
    # reason = "码" / reason, focus = "码"(元组解包)/ {"reason": "码"}
    re.compile(r'''\breason\b["'\]\s,\w]*[:=]\s*["']''' + _CODE + r'''["']'''),
    # _fail_rest("码", pending) —— 把同一个码记给剩下所有目标的批量记账帮手
    re.compile(r'''_fail_rest\(\s*["']''' + _CODE + r'''["']'''),
    # ``d.get("reason", "码")`` —— 码在**默认值位**上。形态二认不出它(``reason`` 后面
    # 跟的是 ``", "`` 不是 ``:``/``=``),而兜底码恰恰最该入册:它只在异常路径发射,
    # 没人见过,却会原样出现在运营的回执里(2026-08-16 topic_dropdown_miss 案)。
    re.compile(r'''\.get\(\s*["'][^"']*["']\s*,\s*["']''' + _CODE + r'''["']'''),
)

# 显式豁免:扫描出来但**不是**错误码的字符串(正则误伤)。
# 加条目必须写清为什么不是码——这个清单越长,说明扫描口径越该修,而不是越该豁免。
EXEMPT: dict[str, str] = {
    "no_textarea": "JS 取证块 _TEXTAREA_READY_JS 的内部子原因,拼在 "
                   "``comment_input_not_ready:`` 后面出去,自己从来不是码。",
    "zero_rect": "同 no_textarea:_TEXTAREA_READY_JS 的内部子原因,"
                 "只作为 comment_input_not_ready 的现场文案出现。",
}

# 注册表里有、扫描器**看不见**的码。这是 test_every_registered_code_exists_in_repo
# 的白名单,每条必须写清属于哪一类,且**只有这两类**配得上:
#   ① 码是 f-string 拼出来的,仓里根本没有静态字面量可扫(wall 族);
#   ② 预登记的待合并分支码——发射点在别的分支上,合车后从这里删掉。
# 它削弱的是"幽灵码"那道闸,所以宁短勿长:想不清属于哪一类,就别往表里加那个码。
_UNSCANNABLE: dict[str, str] = {
    "wall": "① note_comments_read 里是裸 error=\"wall\",无下划线、无冒号,两道过滤都拦。",
    "wall_scan_qr": "① 发射形态是 f\"wall_{kind}: …\",花括号断掉字面量。",
    "wall_rate_limit": "① 同上,f\"wall_{kind}: …\" / f\"wall_{wall['wall_type']}: …\"。",
    "wall_unknown": "① 同上,f-string 拼接。",
}

# 强制入册的前缀:引用/封面/笔记三族是本周两次误导的案发区,不许有漏网的。
_MANDATORY_PREFIXES = ("quote_", "cover_", "note_")


def _app_dir() -> Path:
    import app

    return Path(app.__file__).parent


def _scan_repo_codes() -> dict[str, list[str]]:
    """扫出仓里真实存在的失败码 → 出现位置。"""
    app_dir = _app_dir()
    found: dict[str, list[str]] = {}
    for sub in _SCAN_DIRS:
        for path in sorted((app_dir / sub).rglob("*.py")):
            if path.name == _SELF:
                continue
            for lineno, line in enumerate(
                path.read_text(encoding="utf-8").splitlines(), 1
            ):
                # 正则字面量不是失败串:``re.compile(r"mean_volume:\s*...")`` 这种
                # 形状与 reason 一模一样但压根不是码。实测本仓没有任何真码写在
                # re.compile 行上,所以这条过滤零代价——不加则 media_tools 那类
                # 解析用正则会平白撞红这道闸,逼后来者去弱化闸而不是修口径。
                if "re.compile" in line:
                    continue
                for pat in (_CODE_PAT, *_STRUCTURED_PATS):
                    for m in pat.finditer(line):
                        code = m.group(1)
                        if "_" not in code:  # 单词不是本仓的码形态
                            continue
                        found.setdefault(code, []).append(
                            f"app/{path.relative_to(app_dir)}:{lineno}"
                        )
    return found


def test_scanner_actually_finds_codes():
    """自检:扫描器没瞎——扫不到东西的话,下面两条一致性测试会静默全绿。"""
    found = _scan_repo_codes()
    assert len(found) > 100, f"扫描器只扫到 {len(found)} 个码,口径疑似坏了"


def test_scanner_sees_codes_in_dict_get_default_position():
    """口径盲区(2026-08-16 发现):码写在 ``dict.get(键, "码")`` 的**默认值位**上。

    案发:``_finalize_topics`` 里 ``step_failed[tag].get("reason", "topic_dropdown_miss")``
    的兜底码绕过了守卫整整一个版本——形态一要冒号(它没有),形态二要 ``reason`` 后面
    直接跟 ``:`` 或 ``=``(它跟的是 ``", "``),两道都不认。

    补的是**口径不是那一例**:兜底默认值恰恰是最该入册的那种码——它只在异常路径上发射,
    没人见过它,却会原样出现在运营的回执里。
    """
    line = 'x = step_failed[tag].get("reason", "some_fallback_code")'
    hits = [
        m.group(1)
        for pat in (_CODE_PAT, *_STRUCTURED_PATS)
        for m in pat.finditer(line)
    ]
    assert "some_fallback_code" in hits, "dict.get 默认值位上的码仍是守卫盲区"


def test_every_registered_code_exists_in_repo():
    """表里的每个码,仓里真的存在(防幽灵码)。"""
    found = _scan_repo_codes()
    ghosts = sorted(set(ERROR_CODES) - set(found) - set(_UNSCANNABLE))
    assert not ghosts, (
        f"注册表里这些码在 app/{{{','.join(_SCAN_DIRS)}}} 里找不到,"
        f"疑似被改名或删除而表没跟着动: {ghosts}"
    )


def test_unscannable_entries_are_registered_and_reasoned():
    """白名单只能装**表里有、扫不到**的码,且每条写清理由。

    装了个表里没有的码 = 这条白名单在放行一个不存在的东西(多半是合车后忘了删),
    它会一直挡着幽灵码那道闸不让它对这个名字生效。

    "扫得到就不许留在这里"是它的**自清扫机制**:② 类那几个待合并分支码,合车当天
    扫描器就看得见了,这条闸当场红一次提醒把它们删掉——不然白名单只会越攒越长,
    而攒长了的白名单等于没有幽灵码那道闸。
    """
    found = _scan_repo_codes()
    for code, why in _UNSCANNABLE.items():
        assert why.strip(), f"白名单 {code} 没写理由"
        assert code in ERROR_CODES, (
            f"{code} 在 _UNSCANNABLE 里却不在注册表里——合车/改名后请把它删掉"
        )
        assert code not in found, (
            f"{code} 现在扫得到了({found[code][0]}),不再需要白名单——请把它从 "
            f"_UNSCANNABLE 里删掉,让幽灵码那道闸重新管住它"
        )


def test_mandatory_prefix_codes_all_registered():
    """**不可下调的底线**:quote_/cover_/note_ 三族的码必须全部入册。"""
    found = _scan_repo_codes()
    missing = sorted(
        code for code in found
        if code.startswith(_MANDATORY_PREFIXES)
        and code not in ERROR_CODES and code not in EXEMPT
    )
    assert not missing, (
        f"这些 quote_/cover_/note_ 码没入注册表(写码先写 remediation): {missing}"
    )


def test_mandatory_prefix_codes_cannot_be_exempted():
    """三族的码不许走 EXEMPT 后门——否则上面那道"底线"是可以绕开的。

    上面那条带着 ``and code not in EXEMPT``,与全量闸零增量差异:任何一个三族的码
    只要塞进 EXEMPT,两道闸同时哑掉,"不可下调的底线"就成了一句话。EXEMPT 的自述是
    "扫描出来但**不是**错误码的字符串(正则误伤)",而 quote_/cover_/note_ 开头的
    snake_case 串不可能是误伤,所以这条收紧零代价。
    """
    smuggled = sorted(c for c in EXEMPT if c.startswith(_MANDATORY_PREFIXES))
    assert not smuggled, (
        f"quote_/cover_/note_ 开头的码不许豁免,必须入册: {smuggled}"
    )


def test_every_repo_code_is_registered():
    """全量覆盖:仓里每个失败码都要入册,否则加进 EXEMPT 并写明为什么不是码。"""
    found = _scan_repo_codes()
    missing = sorted(set(found) - set(ERROR_CODES) - set(EXEMPT))
    assert not missing, (
        "这些码绕过了注册表——先写 remediation 再入册(想不出就标 investigating),"
        f"确认不是错误码则加进 EXEMPT 并注明理由: "
        + ", ".join(f"{c}({found[c][0]})" for c in missing)
    )


def test_structured_reason_codes_are_scanned():
    """扫描器认得**结构化 reason** 形态——防口径退回只认冒号那一版。

    这一族(``reason = "码"`` / ``{"reason": "码"}`` / ``_fail_rest("码", …)``)整族
    绕过过守卫:码全在仓里、闸全绿。挑三个不同形态、且**只以结构化形态出现**的真码
    钉住,任何一个形态被从口径里去掉都会红。
    """
    found = _scan_repo_codes()
    for code in ("topic_dropdown_not_shown",   # reason, focus = "码", None(元组解包)
                 "content_box_not_found",      # {"tag": …, "reason": "码"}
                 "comment_entry_detached"):    # {"status": "error", "reason": "码"}
        assert code in found, f"{code} 只以结构化形态发射,扫描口径漏了它"


def test_exempt_entries_have_reasons():
    """豁免必须写理由,不许空着蒙混。"""
    for code, why in EXEMPT.items():
        assert why.strip(), f"豁免 {code} 没写理由"


_ENTRY_KEYS = {"meaning", "remediation", "confidence", "note", "scenes"}
_SCENE_KEYS = {"match", "meaning", "remediation", "confidence", "note"}


def _all_verdicts() -> list[tuple[str, dict]]:
    """表层裁决 + 所有场景分支裁决——语义闸对两层一视同仁。"""
    out: list[tuple[str, dict]] = []
    for code, entry in ERROR_CODES.items():
        out.append((code, entry))
        for scene in entry.get("scenes", []):
            out.append((f"{code}[场景:{scene['match']}]", scene))
    return out


def test_entry_shape_and_enums():
    """每条的字段与枚举合法:remediation 只能取六值之一,confidence 两值之一。"""
    for code, entry in ERROR_CODES.items():
        assert set(entry) <= _ENTRY_KEYS, (
            f"{code} 有多余字段: {sorted(set(entry) - _ENTRY_KEYS)}"
        )
        for scene in entry.get("scenes", []):
            assert set(scene) <= _SCENE_KEYS, (
                f"{code} 的场景有多余字段: {sorted(set(scene) - _SCENE_KEYS)}"
            )
            assert scene["match"].strip(), f"{code} 有场景没写判别子串"
    for label, verdict in _all_verdicts():
        assert verdict["meaning"].strip(), f"{label} 没写语义"
        assert verdict["remediation"] in REMEDIATIONS, (
            f"{label} 的 remediation={verdict['remediation']!r} 非法,"
            f"合法值 {sorted(REMEDIATIONS)}"
        )
        assert verdict["confidence"] in CONFIDENCES, (
            f"{label} 的 confidence={verdict['confidence']!r} 非法,"
            f"合法值 {sorted(CONFIDENCES)}"
        )


def test_investigating_is_never_high_confidence():
    """investigating 的意思就是"还不知道",不存在"高置信的不知道"。"""
    bad = [
        label for label, v in _all_verdicts()
        if v["remediation"] == "investigating" and v["confidence"] == "high"
    ]
    assert not bad, f"这些码标了 investigating 又标 high,自相矛盾: {bad}"


def test_change_target_requires_high_confidence():
    """change_target = "对这个目标重试永远不会成功",低置信下这么判会误杀目标。

    quote_target_not_quotable 就是这么错的:曾按 change_target 处置,被人工操作证伪。
    """
    bad = [
        label for label, v in _all_verdicts()
        if v["remediation"] == "change_target" and v["confidence"] != "high"
    ]
    assert not bad, (
        f"change_target 只允许高置信(误判会把还能救的目标判死): {bad}"
    )


def test_fix_request_requires_high_confidence():
    """fix_request = "请求本身写错了",这类语义是确定的,不该有 provisional。

    拿不准是不是入参问题,就该留在 investigating,而不是标一个低置信的 fix_request。
    """
    bad = [
        label for label, v in _all_verdicts()
        if v["remediation"] == "fix_request" and v["confidence"] != "high"
    ]
    assert not bad, f"fix_request 只允许高置信(拿不准请留 investigating): {bad}"


# fix_request 名册:入参校验类失败——必填项没给 / 值越界 / id 不存在 / 名字冲突。
# 显式钉死是防**指标注水**:investigating 占比是本表要对外报告的诚实数字,
# 把"其实不知道怎么办"的码随手塞进 fix_request 能让那个数好看,但会直接误导调用方。
# 新增一条必须动这里,让它成为一次自觉的决定而不是顺手。
# 场景分支的成员写成 ``码[场景:判别词]``(与 _all_verdicts 的标签同形),当前一条都没有。
_FIX_REQUEST_ROSTER = {
    "activity_not_found",
    "add_images_empty",
    "collection_name_already_exists",
    "collection_name_empty",
    "collection_not_found",
    "comment_text_empty",
    "content_sanitized_to_empty",
    "content_too_long_for_note",
    "expected_image_count_missing",
    "mention_body_limit_exceeded",
    "no_component_requested",
    "note_id_missing",
    "note_not_eligible",
    "title_sanitized_to_empty",
    "topic_body_limit_exceeded",
    "topic_preserve_body_limit_exceeded",
    "topic_preserve_over_cap",
    "topic_truncated_over_cap",
    "unsupported_privacy",
}


def test_fix_request_roster_is_explicit():
    """fix_request 的成员必须与名册完全一致(防把未知码塞进来粉饰 investigating 占比)。

    收集口径与其它语义闸对齐(``_all_verdicts``):只看表层的话,场景分支里填一个
    fix_request 就能绕开名册——一码多义的码正是最该被钉住的那种。
    """
    actual = {
        label for label, v in _all_verdicts() if v["remediation"] == "fix_request"
    }
    assert actual == _FIX_REQUEST_ROSTER, (
        f"多出的: {sorted(actual - _FIX_REQUEST_ROSTER)}; "
        f"少掉的: {sorted(_FIX_REQUEST_ROSTER - actual)}"
    )


def test_verdict_codes_carry_the_decisions():
    """首批 9 条裁决照录不走样——防后来者顺手"优化"掉血的教训。"""
    expected = {
        "quote_card_offscreen": ("retry", "high"),
        "quote_target_not_quotable": ("investigating", "provisional"),
        "quote_card_select_not_applied": ("investigating", "provisional"),
        "quote_candidates_unavailable": ("retry", "provisional"),
        "quoted_note_not_in_candidates_after_scroll": ("change_target", "high"),
        # cover_exception 原为 ("retry_via_update_page", "high"),0.24.16 降为保守回落:
        # 那条裁决的依据是「发布路径坏、更新页通」,而支撑它的**发布页内联链已删**
        # (两条路径改走同一条弹窗链),证据不再描述任何活着的代码。这一改是**跟着事实
        # 走**,不是这条测试要防的"顺手优化"——真要防的是在没有新证据时把它调回 high。
        "cover_exception": ("investigating", "provisional"),
        "ambiguous_title": ("manual", "high"),
        "profile_not_loaded": ("manual", "high"),
    }
    for code, (remediation, confidence) in expected.items():
        entry = ERROR_CODES[code]
        assert (entry["remediation"], entry["confidence"]) == (remediation, confidence), (
            f"{code} 的裁决被改动了: {entry['remediation']}/{entry['confidence']} "
            f"≠ {remediation}/{confidence}"
        )


def test_note_not_found_scene_verdicts():
    """note_not_found 一码两义:两支裁决相反,且表层必须是保守回落而非任一支。"""
    entry = ERROR_CODES["note_not_found"]
    # 表层拿裸码查不到可用裁决——这是刻意的,不许被"优化"成某一支。
    assert (entry["remediation"], entry["confidence"]) == (
        "investigating", "provisional"
    ), "note_not_found 表层必须是保守回落,填任一场景的裁决就是在复刻一码两义的坑"
    scenes = {s["match"]: s for s in entry["scenes"]}
    assert scenes["笔记管理页"]["remediation"] == "manual"
    assert scenes["笔记管理页"]["confidence"] == "high"
    assert scenes["发布者主页"]["remediation"] == "investigating"
    assert scenes["发布者主页"]["confidence"] == "provisional"


def test_close_point_mismatch_scene_verdicts():
    """close_point_mismatch 一码两义:「落点上站着别人」与「算不出落点」要查的东西不同。

    两支目前**处置相同**(都是 investigating),分场景的价值在 meaning/note ——
    前者叫人去查是谁盖在上面,后者叫人拿两个矩形去比对夹具。表层照例是保守回落。
    """
    entry = ERROR_CODES["close_point_mismatch"]
    assert (entry["remediation"], entry["confidence"]) == (
        "investigating", "provisional"
    ), "表层必须是保守回落,填任一场景的裁决就是在复刻一码两义的坑"

    occluded = lookup(
        "close_point_mismatch: 落点 (443,229) 上是 tag='DIV' class='img-list-footer' "
        "所属图容器文案=None,不是第 7 张图的删除按钮,拒绝点击"
    )
    degenerate = lookup(
        "close_point_mismatch: 内元素矩形 {'x': 913} 与容器矩形 {'x': 832} 的交集只有 "
        "1.0x11.0(下限 4.0),算不出可信落点,拒绝点击"
    )

    assert occluded["scene"] == "落点" and degenerate["scene"] == "内元素矩形"
    assert occluded["meaning"] != degenerate["meaning"], "两支的诊断必须真的不同"
    assert "img-list-footer" in occluded["note"], "遮挡那支要带上已知的那个占位者"
    assert "几何" in degenerate["note"], "退化那支要说清这是几何变更信号"
    # 认不出场景 → 回落表层,且不带 scene 字段
    assert "scene" not in lookup("close_point_mismatch: 还没登记过的新写法")


def test_same_code_different_reason_yields_different_verdict():
    """同一个码、不同 reason 原文 → 不同处置。scenes 机制的核心断言。"""
    delete = lookup("note_not_found: 笔记管理页未找到标题「为什么心理咨询不给建议」的卡片")
    interact = lookup("note_not_found: 发布者主页未找到 note_id='68abc' / 标题「x」的笔记卡")

    assert delete["remediation"] == "manual", "删除场景应判转人工(免删直发)"
    assert interact["remediation"] == "investigating", (
        "互刷场景有假阳性在案,不许判成确定性结论"
    )
    assert delete["remediation"] != interact["remediation"], "两支裁决必须真的不同"
    assert delete["scene"] == "笔记管理页" and interact["scene"] == "发布者主页"
    # 认不出场景 → 回落表层保守裁决,且不带 scene 字段
    fallback = lookup("note_not_found: 某个还没登记过的新场景")
    assert fallback["remediation"] == "investigating"
    assert "scene" not in fallback
    # 裸码同样只拿到保守回落(所以文档反复强调要传整条 reason)
    assert lookup("note_not_found")["remediation"] == "investigating"


def test_scene_match_is_anchored_not_substring():
    """判别子串只认**码后那截现场文案的开头**,不在整条 reason 里乱捞。

    两个发射点都把**用户可控的笔记标题**内插进 reason(``note_delete`` 的
    「未找到标题「{title}」的卡片」、``matrix_interact`` 的「标题「{title}」的笔记卡」),
    而两支判别词恰好是对方文案里的常见词。整串找子串 + 首中即返时,标题里带上另一支的
    判别词就把场景串了过去——两支裁决相反,串过去等于把互刷那支**有假阳性在案**的
    investigating 判成删除场景的 manual/high,凭一个笔记标题就熔断一篇。
    """
    # 互刷场景,笔记标题里恰好含另一支的判别词「笔记管理页」
    interact = lookup(
        "note_not_found: 发布者主页未找到 note_id='68abc' / 标题「笔记管理页怎么用」的笔记卡"
    )
    assert interact["scene"] == "发布者主页", "标题里的词把互刷串成了删除场景"
    assert interact["remediation"] == "investigating"
    # 删除场景,笔记标题里恰好含另一支的判别词「发布者主页」
    delete = lookup("note_not_found: 笔记管理页未找到标题「发布者主页改版了吗」的卡片")
    assert delete["scene"] == "笔记管理页", "标题里的词把删除串成了互刷场景"
    assert delete["remediation"] == "manual"


def test_lookup_accepts_full_reason_string():
    """调用方手里通常是整条 reason,lookup 要能吃带现场文案的形态。"""
    assert lookup("quote_card_offscreen")["remediation"] == "retry"
    assert lookup("quote_card_offscreen: 候选卡「x」滚 6 次仍在弹窗外")["remediation"] == "retry"
    assert lookup("这个码不存在") is None


def test_registry_stats_sums_up():
    """统计口径自洽:各 remediation 计数之和 = 总数。"""
    stats = registry_stats()
    assert sum(stats[name] for name in REMEDIATIONS) == stats["total"]
    assert sum(stats[f"confidence_{n}"] for n in CONFIDENCES) == stats["total"]


# ---------------------------------------------------------------------------
# GET /api/error-codes:注册表的对外面
# ---------------------------------------------------------------------------


async def test_error_codes_requires_apikey(tmp_path, monkeypatch):
    """鉴权与其它 /api/* 同款:裸调 401。"""
    async with rest_client(tmp_path, monkeypatch) as client:
        r = await client.get("/api/error-codes")
        assert r.status_code == 401


async def test_error_codes_returns_full_table(tmp_path, monkeypatch):
    """全表交付:码数与内存表一致,枚举说明与统计一并给出。"""
    async with rest_client(tmp_path, monkeypatch) as client:
        r = await client.get("/api/error-codes", headers=bearer(ADMIN_KEY))
        assert r.status_code == 200, r.text
        data = r.json()
        assert set(data["codes"]) == set(ERROR_CODES)
        assert data["stats"]["total"] == len(ERROR_CODES)
        assert set(data["remediations"]) == set(REMEDIATIONS)
        assert set(data["confidences"]) == set(CONFIDENCES)
        # 调用方只认 remediation 就够用——枚举说明必须自带,不能逼人回来读源码。
        assert data["remediations"]["investigating"]
        assert data["note"]


async def test_error_codes_in_manifest_and_grouped(tmp_path, monkeypatch):
    """接线自检:进了 manifest 且归了能力域(否则 guide 的防漂移测试会红)。"""
    from app.http import ALL_MANIFEST_ENTRIES
    from app.http.guide import CAPABILITY_GROUPS

    assert "/api/error-codes" in {e["path"] for e in ALL_MANIFEST_ENTRIES}
    assert "/api/error-codes" in {p for g in CAPABILITY_GROUPS for p in g["paths"]}
