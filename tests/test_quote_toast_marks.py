"""平台拒绝引用的 toast 话术匹配:至少两套话术都必须被识别为 not_quotable。

2026-08-16 号7 实锤:「商业笔记不可被引用」不含老话术「无法引用」子串,toast 读取
落空错报 quote_card_select_not_applied,0.24.5 整个修复方向被带偏。
"""

import pytest

from app.browser.note_components import _QUOTE_TOAST_REJECT_MARKS


@pytest.mark.parametrize("toast", [
    "非公开可见笔记，无法引用",
    "商业笔记不可被引用",
])
def test_both_reject_phrasings_are_recognized(toast):
    assert any(mark in toast for mark in _QUOTE_TOAST_REJECT_MARKS), (
        f"平台话术「{toast}」没有任何 mark 命中——会错报成 select_not_applied"
    )


def test_marks_do_not_swallow_normal_text():
    """普通提示不得被误判成拒绝引用。"""
    for text in ("已引用笔记", "引用成功", "网络异常请重试"):
        assert not any(mark in text for mark in _QUOTE_TOAST_REJECT_MARKS)


def test_not_quotable_guidance_branches_by_phrasing():
    """两套话术的归因指引方向相反,绝不能共用(0.24.5 被共用文案带偏的学费)。

    「不可被引用」= 商业笔记按篇硬禁(2026-08-16 号7 双探针实锤)→ 换目标;
    「无法引用」  = 有 2026-08-14 人工引用成功的误报先例 → 先重试别换目标。
    """
    from app.browser.note_components import _not_quotable

    hard_ban = _not_quotable("某商业笔记", "商业笔记不可被引用")
    assert "重试无用" in hard_ban["reason"]
    assert "换引用目标" in hard_ban["reason"]
    assert "不能据此断定" not in hard_ban["reason"], (
        "硬禁话术不得附加旧话术的误报警告——对已确证不可引用的笔记给反向指引"
    )

    soft = _not_quotable("某普通笔记", "非公开可见笔记，无法引用")
    assert "不能据此断定该笔记不可被引用" in soft["reason"]
    for verdict in ("重试无用", "换引用目标"):
        assert verdict not in soft["reason"], f"「{verdict}」对旧话术已被人工操作证伪"
