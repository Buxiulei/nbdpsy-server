"""在本地空白页用系统快捷键复制，向原先获焦的编辑器粘贴一次。"""
import html
import os
import sys
import time
from pathlib import Path

from app.browser.account_window import current_window

_MOD = "Meta" if sys.platform == "darwin" else "Control"
_LOCK = Path.home() / ".cache" / "nbdpsy" / "keyboard" / "clipboard.lock"
_LOCK_TIMEOUT = 5.0
_READY = """el => el && el.isConnected && document.activeElement === el &&
    !el.closest('[inert],[aria-disabled="true"],[aria-readonly="true"]') &&
    (el.isContentEditable || (
        (el instanceof HTMLTextAreaElement ||
         (el instanceof HTMLInputElement && ['text','search','url','email','tel'].includes(el.type))) &&
        !el.readOnly && !el.matches(':disabled')))"""

EDITOR_READY = _READY

# 只在这次按键期间监听。按键中途失焦或剪贴板被替换时，阻止默认写入。
_WATCH = r"""(el, text) => {
    const ready = """ + _READY + r""";
    const read = () => el.value ?? el.innerText;
    const before = read();
    let pending;
    const cancel = () => pending?.preventDefault();
    const check = event => {
        // 富文本换行后，Chromium 可能把事件发给 <p> 内的 <br>。
        const target = event.target;
        const sameEditor = target === el || (target.isContentEditable &&
            target.closest('[contenteditable]') === el);
        const matches = event.type === 'paste' ? event.isTrusted &&
            event.clipboardData.getData('text/plain').replace(/\r\n?/g, '\n') === text : pending;
        if (matches && sameEditor && ready(el)) {
            pending = event;
        } else {
            event.preventDefault();
            event.stopImmediatePropagation();
        }
    };
    // 网站可能在 paste 或 beforeinput 处理函数内移走焦点。
    el.addEventListener('blur', cancel);
    window.addEventListener('paste', check, true);
    window.addEventListener('beforeinput', check, true);
    return () => {
        el.removeEventListener('blur', cancel);
        window.removeEventListener('paste', check, true);
        window.removeEventListener('beforeinput', check, true);
        return !!pending && (!pending.defaultPrevented || read() !== before);
    };
}"""


_VERIFY_COPY = r"""() => {
    document.addEventListener('copy', e => { window.copied = e; });
    document.addEventListener('paste', e => {
        e.preventDefault();
        if (e.isTrusted && e.clipboardData.getData('text/plain').replace(/\r\n?/g, '\n') === e.target.value)
            window.verified = e.target.id;
    });
}"""


def _open_clipboard_lock():
    _LOCK.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name == "posix":
        directory = _LOCK.parent.stat()
        if directory.st_uid != os.geteuid() or directory.st_mode & 0o077:
            raise PermissionError("剪贴板锁目录必须属于当前用户且仅当前用户可访问")
    return _LOCK.open("a")


def _try_lock(lock):
    # 两个项目的进程共用同一个用户级文件锁，关闭文件即释放。
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except (BlockingIOError, PermissionError):
        return False


def _source_html(text):
    # textarea 的首个换行会被 HTML 解析器剥掉。只在本地比对，不取回剪贴板内容。
    return ('<textarea readonly id="source">\n' + html.escape(text) +
            '</textarea><textarea readonly id="clear"> </textarea>')


def _copy(source, field):
    if source.url != "about:blank":
        raise RuntimeError("复制页已切换")
    source.bring_to_front()
    box = source.locator("#" + field).bounding_box(timeout=2000)
    if not box:
        raise RuntimeError("复制页文本框不可见")
    source.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    source.mouse.down()
    source.mouse.up()
    if not source.evaluate("id => document.activeElement.id === id", field):
        raise RuntimeError("复制页焦点已改变")
    source.keyboard.press(f"{_MOD}+a")
    source.keyboard.press(f"{_MOD}+c")
    if not source.evaluate(
        "id => window.copied?.isTrusted && !copied.defaultPrevented && copied.target.id === id", field
    ):
        raise RuntimeError("本地复制被阻止")
    source.keyboard.press(f"{_MOD}+v")
    if not source.evaluate("id => window.verified === id", field):
        raise RuntimeError("本地复制校验失败")


def paste_text(page, text: str) -> None:
    """不替调用方选择目标或清空字段。退出时用空格覆盖剪贴板。"""
    if not text:
        return
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    target = page.evaluate_handle("document.activeElement")
    try:
        if not target.evaluate(_READY):
            raise RuntimeError("当前焦点不是可编辑的文本框")
        with _open_clipboard_lock() as lock:
            deadline = time.monotonic() + _LOCK_TIMEOUT
            while not _try_lock(lock):
                time.sleep(0.025)
                if time.monotonic() >= deadline:
                    raise RuntimeError("等待剪贴板锁超时")
            window = current_window()
            source = window.clipboard_page(page) if window else page.context.new_page()
            cleared = False
            try:
                source.set_content(_source_html(text))
                source.evaluate(_VERIFY_COPY)
                try:
                    _copy(source, "source")
                    page.bring_to_front()
                    if not target.evaluate(_READY):
                        raise RuntimeError("粘贴前输入焦点已改变")
                    finish = target.evaluate_handle(_WATCH, text)
                    try:
                        page.keyboard.press(f"{_MOD}+v")
                    finally:
                        accepted = finish.evaluate("done => done()")
                        finish.dispose()
                    if not accepted:
                        raise RuntimeError("粘贴被阻止或目标不匹配")
                finally:
                    _copy(source, "clear")
                if window and source.url == "about:blank":
                    # 用新文档清掉文本、监听器和旧的剪贴板事件引用。
                    source.goto("about:blank", wait_until="commit", timeout=3000)
                    cleared = True
            finally:
                if not cleared:
                    source.close()
                page.bring_to_front()
    finally:
        target.dispose()
