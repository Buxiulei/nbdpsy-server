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

# 显式豁免:扫描出来但**不是**错误码的字符串(正则误伤)。
# 加条目必须写清为什么不是码——这个清单越长,说明扫描口径越该修,而不是越该豁免。
EXEMPT: dict[str, str] = {}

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
                for m in _CODE_PAT.finditer(line):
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


def test_every_registered_code_exists_in_repo():
    """表里的每个码,仓里真的存在(防幽灵码)。"""
    found = _scan_repo_codes()
    ghosts = sorted(set(ERROR_CODES) - set(found))
    assert not ghosts, (
        f"注册表里这些码在 app/{{{','.join(_SCAN_DIRS)}}} 里找不到,"
        f"疑似被改名或删除而表没跟着动: {ghosts}"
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


def test_every_repo_code_is_registered():
    """全量覆盖:仓里每个失败码都要入册,否则加进 EXEMPT 并写明为什么不是码。"""
    found = _scan_repo_codes()
    missing = sorted(set(found) - set(ERROR_CODES) - set(EXEMPT))
    assert not missing, (
        "这些码绕过了注册表——先写 remediation 再入册(想不出就标 investigating),"
        f"确认不是错误码则加进 EXEMPT 并注明理由: "
        + ", ".join(f"{c}({found[c][0]})" for c in missing)
    )


def test_exempt_entries_have_reasons():
    """豁免必须写理由,不许空着蒙混。"""
    for code, why in EXEMPT.items():
        assert why.strip(), f"豁免 {code} 没写理由"


def test_entry_shape_and_enums():
    """每条的字段与枚举合法:remediation 只能取五值之一,confidence 两值之一。"""
    for code, entry in ERROR_CODES.items():
        assert set(entry) <= {"meaning", "remediation", "confidence", "note"}, (
            f"{code} 有多余字段: {sorted(set(entry) - {'meaning', 'remediation', 'confidence', 'note'})}"
        )
        assert entry["meaning"].strip(), f"{code} 没写语义"
        assert entry["remediation"] in REMEDIATIONS, (
            f"{code} 的 remediation={entry['remediation']!r} 非法,"
            f"合法值 {sorted(REMEDIATIONS)}"
        )
        assert entry["confidence"] in CONFIDENCES, (
            f"{code} 的 confidence={entry['confidence']!r} 非法,"
            f"合法值 {sorted(CONFIDENCES)}"
        )


def test_investigating_is_never_high_confidence():
    """investigating 的意思就是"还不知道",不存在"高置信的不知道"。"""
    bad = [
        c for c, e in ERROR_CODES.items()
        if e["remediation"] == "investigating" and e["confidence"] == "high"
    ]
    assert not bad, f"这些码标了 investigating 又标 high,自相矛盾: {bad}"


def test_change_target_requires_high_confidence():
    """change_target = "对这个目标重试永远不会成功",低置信下这么判会误杀目标。

    quote_target_not_quotable 就是这么错的:曾按 change_target 处置,被人工操作证伪。
    """
    bad = [
        c for c, e in ERROR_CODES.items()
        if e["remediation"] == "change_target" and e["confidence"] != "high"
    ]
    assert not bad, (
        f"change_target 只允许高置信(误判会把还能救的目标判死): {bad}"
    )


def test_verdict_codes_carry_the_decisions():
    """首批 9 条裁决照录不走样——防后来者顺手"优化"掉血的教训。"""
    expected = {
        "quote_card_offscreen": ("retry", "high"),
        "quote_target_not_quotable": ("investigating", "provisional"),
        "quote_card_select_not_applied": ("investigating", "provisional"),
        "quote_candidates_unavailable": ("retry", "provisional"),
        "quoted_note_not_in_candidates_after_scroll": ("change_target", "high"),
        "cover_exception": ("retry_via_update_page", "high"),
        "note_not_found": ("manual", "high"),
        "ambiguous_title": ("manual", "high"),
        "profile_not_loaded": ("manual", "high"),
    }
    for code, (remediation, confidence) in expected.items():
        entry = ERROR_CODES[code]
        assert (entry["remediation"], entry["confidence"]) == (remediation, confidence), (
            f"{code} 的裁决被改动了: {entry['remediation']}/{entry['confidence']} "
            f"≠ {remediation}/{confidence}"
        )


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
