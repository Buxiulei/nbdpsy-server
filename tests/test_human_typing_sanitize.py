"""打字层的控制字符清洗:``\\t`` 绝不能当普通字符敲进编辑器。

RCA 2026-08-17(号6 三篇 + 号7 一篇编辑单全败,与制表符数 100% 分离、零例外):

    制表 23 / 18 / 17 / 12  → 真失败(4 单)
    制表 0                  → 16 单里一个真失败都没有

机制:平台回读正文的段落分隔实际形态是 ``\\n\\n\\t\\n\\n``(**带制表符**),而台账
``content_text`` 是压平过的、无制表符;调用方改用"更准的"平台现读当基底,把制表符一起
带了回来。``\\t`` 在 tiptap 里的语义是 **Tab = 跳到下一个可聚焦元素**,不是插入一个制表
符 —— 焦点当场被踢出正文框,后面的字全落在别处。

这里钉的是**下游兜底**那一层(上游清洗在 ``note_editing.apply_content_edit``,见
``tests/test_note_editing_text.py``)。两层都要:上游清洗是"这次不出事",下游兜底是
"以后也不出事" —— 将来任何新调用方漏清洗,也不该把焦点敲飞。
"""

import pytest

from app.browser import sync_human_actions as sha


# ==================== 纯函数:清洗规则 ====================


def test_tab_becomes_space_not_dropped():
    """``\\t`` → 单个空格,**不是删掉**:行内制表符是词间分隔,删掉会把词粘成一坨。"""
    assert sha.sanitize_typing_text("甲\t乙") == "甲 乙"


def test_platform_paragraph_separator_loses_only_the_tab():
    """平台段落分隔 ``\\n\\n\\t\\n\\n``:换行一个不动,只有制表符被换掉。"""
    assert sha.sanitize_typing_text("上段\n\n\t\n\n下段") == "上段\n\n \n\n下段"


def test_newlines_are_preserved():
    """``\\n`` 是正文的段落结构,必须原样留着(它不是要清的控制字符)。"""
    assert sha.sanitize_typing_text("一\n二\n\n三") == "一\n二\n\n三"


def test_crlf_normalized_to_lf():
    """``\\r\\n`` / 裸 ``\\r`` 归一成 ``\\n``:直接删 ``\\r`` 会把两行粘成一行。"""
    assert sha.sanitize_typing_text("一\r\n二\r三") == "一\n二\n三"


def test_other_control_chars_are_removed():
    """其余 C0 控制字符与 DEL 一律剔除(它们进编辑器只会是垃圾或更怪的按键语义)。"""
    assert sha.sanitize_typing_text("正\x00文\x0b\x1b\x7f内容") == "正文内容"


def test_sanitize_never_grows_the_text():
    """清洗**只减不增** —— "编辑不许比原来更长"那道闸才不会被清洗本身撑破。"""
    for raw in ["甲\t乙", "一\r\n二", "\x00\x01\t\n", "普通文本", "", "\t" * 50]:
        assert len(sha.sanitize_typing_text(raw)) <= len(raw)


def test_sanitize_is_idempotent():
    """幂等:上游清洗过再经下游兜底,不会被改第二遍(两层规则同源,不许各清各的)。"""
    once = sha.sanitize_typing_text("甲\t乙\r\n丙\x07")
    assert sha.sanitize_typing_text(once) == once


def test_clean_text_is_returned_unchanged():
    """不含控制字符的正常正文原样返回(清洗不许顺手动别的字符)。"""
    text = "今天聊聊拖延 —— 它不是懒,是情绪调节问题。\n\n#心理科普[话题]#"
    assert sha.sanitize_typing_text(text) is text or sha.sanitize_typing_text(text) == text


# ==================== 打字层:兜底不敲 Tab ====================


class _Keyboard:
    def __init__(self):
        self.typed = []
        self.pressed = []

    def type(self, text, delay=None):
        self.typed.append(text)

    def press(self, key):
        self.pressed.append(key)


class _Page:
    def __init__(self):
        self.keyboard = _Keyboard()


@pytest.fixture
def instant(monkeypatch):
    """把拟人节奏的 sleep 抽成 0:测的是敲了什么,不是敲多慢。"""
    monkeypatch.setattr(sha.time, "sleep", lambda *_a, **_kw: None)


def test_type_text_never_sends_a_tab(instant):
    """兜底闸:上游漏清洗时,打字层也绝不把 ``\\t`` 敲下去(敲下去就是把焦点敲飞)。"""
    page = _Page()
    human = sha.SyncHumanActions(page)

    human.type_text(None, "上段\n\n\t\n\n下段", click_first=False)

    assert "\t" not in "".join(page.keyboard.typed), "制表符被当普通字符敲了"
    assert "Tab" not in page.keyboard.pressed, "更不许按 Tab 键"
    # 内容仍完整送达(只有那个制表符变成了空格)
    assert "".join(page.keyboard.typed).replace(" ", "") == "上段\n\n\n\n下段"


def test_type_text_keeps_newlines(instant):
    """兜底不许误伤换行:段落结构是正文语义的一部分。"""
    page = _Page()
    sha.SyncHumanActions(page).type_text(None, "一\n二", click_first=False)

    assert "".join(page.keyboard.typed) == "一\n二"
