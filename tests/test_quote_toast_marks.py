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
