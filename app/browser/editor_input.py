"""正文末尾输入和撤回检查。仅回读目标编辑器，所有改动通过键盘完成。"""

from app.browser.keyboard_paste import EDITOR_READY


EDITOR_END_JS = r"""el => {
    const ready = """ + EDITOR_READY + r""";
    if (!ready(el)) return null;
    if (el instanceof HTMLTextAreaElement) {
        if (el.selectionStart !== el.value.length || el.selectionEnd !== el.value.length)
            return null;
        return {text: el.value, plain: el.value};
    }
    const s = getSelection();
    if (!s?.isCollapsed || !el.contains(s.focusNode)) return null;
    const entity = 'a,[contenteditable=false],[data-topic],[data-user],[data-user-id],' +
        '[data-userid],[data-user_id],[data-uid],[userid],span[data-id],[data-mention-user-id],' +
        '[data-mention-user],[data-mention-id],[data-type=mention],.mention,.tiptap-at,.tiptap-topic';
    let n = s.focusNode;
    const leaf = n.nodeType === Node.TEXT_NODE;
    if ((leaf ? n.parentElement : n).closest(entity)) return null;
    if (leaf && s.focusOffset !== n.length) return null;
    // Ctrl+End 后光标可能在最后一行的占位 BR 之前。不能只检验字符数，
    // 否则空段落、图片、不可编辑实体前的光标也会被当作末尾。
    let next = leaf ? null : n.childNodes[s.focusOffset];
    while (true) {
        if (next && (next.nodeName !== 'BR' || next.nextSibling)) return null;
        if (n === el) break;
        next = n.nextSibling;
        n = n.parentNode;
    }
    const tail = document.createRange();
    tail.selectNodeContents(el);
    let last = Array.from(el.querySelectorAll(entity)).at(-1);
    // 嵌套图标也可能带 data-id，保护整个实体及其后半段文字。
    while (last?.parentElement.closest(entity)) last = last.parentElement.closest(entity);
    if (last) tail.setStartAfter(last);
    return {text: el.textContent, plain: tail.toString()};
}"""

# 页面可能在按键回调中途移动光标。只在这一次退格期间检查默认删除目标，
# 正常事件原样交给富文本编辑器处理。
_WATCH_BACKSPACE = r"""(el, [before, suffix]) => {
    const read = """ + EDITOR_END_JS + r""";
    const controller = new AbortController();
    const {signal} = controller;
    let pending;
    const check = event => {
        pending = event;
        const state = read(el);
        if (state && state.text.replace(/\xa0/g, ' ') === before + suffix &&
            state.plain.replace(/\xa0/g, ' ').endsWith(suffix)) return;
        event.preventDefault();
        if (event.eventPhase === Event.CAPTURING_PHASE) event.stopImmediatePropagation();
    };
    el.addEventListener('blur', () => pending?.preventDefault(), {signal});
    for (const type of ['keydown', 'beforeinput']) {
        window.addEventListener(type, check, {capture: true, signal});
        window.addEventListener(type, check, {signal});
    }
    return () => controller.abort();
}"""


def read_editor_end(content_el) -> str | None:
    """光标不在目标末尾时返回 None。保留所有空白，只统一浏览器插入的不换行空格。"""
    state = content_el.evaluate(EDITOR_END_JS)
    return state["text"].replace("\xa0", " ") if state else None


def _suffix(content_el, before: str, typed: str) -> str | None:
    state = content_el.evaluate(EDITOR_END_JS)
    if not state:
        return None
    current = state["text"].replace("\xa0", " ")
    if not current.startswith(before):
        return None
    suffix = current[len(before):]
    if typed.startswith(suffix) and state["plain"].replace("\xa0", " ").endswith(suffix):
        return suffix
    return None


def suffix_matches(content_el, before: str, typed: str) -> bool:
    return _suffix(content_el, before, typed) == typed


def cleanup_editor_suffix(page, content_el, before: str, typed: str) -> bool:
    """仅撤回本次新增的纯文字。每次按键都要看到同一前文和严格缩短的后缀。"""
    suffix = _suffix(content_el, before, typed)
    if not suffix:
        return suffix == ""
    page.keyboard.press("Escape")
    suffix = _suffix(content_el, before, suffix)
    while suffix:
        stop = content_el.evaluate_handle(_WATCH_BACKSPACE, [before, suffix])
        try:
            page.keyboard.press("Backspace")
        finally:
            stop.evaluate("off => off()")
            stop.dispose()
        remaining = _suffix(content_el, before, suffix)
        if remaining == suffix:
            return False
        suffix = remaining
    return suffix == ""
