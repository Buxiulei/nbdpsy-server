"""只从当前视口内可确认的上传入口打开文件选择器。"""
from contextlib import ExitStack, suppress
from pathlib import Path

from playwright.sync_api import Locator


_CHOOSER_TIMEOUT_MS = 5000

# 只读。常规入口返回已命中的坐标，透明文件控件只允许点承载它的可见上传区。
_UPLOAD_POINT = r"""([input, trigger]) => {
    const blocked = ':disabled, [aria-disabled="true"], [inert], [aria-hidden="true"], [hidden]';
    if (window !== window.top || !input.isConnected || !input.matches('input[type=file]') ||
        input.matches(':disabled, [webkitdirectory]') || input.closest('[aria-disabled=true], [inert]'))
        return null;
    const attachment = /附件|文档|上传文件|选择文件|attachment|\.pdf|\.doc|\.ppt|\.xls|application\//i;
    const text = el => (el.innerText || el.getAttribute('aria-label') || '').trim();
    const visible = el => el.checkVisibility({checkOpacity:true, checkVisibilityCSS:true});
    const uploadText = /^(点击上传|上传|(?:上传|选择|添加)(?:图片|视频|音频|封面|音频封面|合集封面))$/;
    if ([input.accept, input.id, input.name, text(input)].some(s => attachment.test(s))) return null;
    function point(el) {
        const label = el.closest('label');
        const button = el.closest('button, [role=button]');
        if (!el.isConnected || !visible(el) || el.closest(blocked) || el.closest('a[href], [type=submit]') ||
            (el.matches('input') && el !== input) || (label && label.control !== input) ||
            attachment.test(text(el))) return null;
        if (button && (attachment.test(text(button)) || /发布|提交|删除|取消/.test(text(button)) ||
            (button.form && button.type === 'submit')))
            return null;
        const r = el.getBoundingClientRect(), x = r.x + r.width / 2, y = r.y + r.height / 2;
        if (!r.width || !r.height || x < 0 || y < 0 || x >= innerWidth || y >= innerHeight) return null;
        const hit = document.elementFromPoint(x, y);
        if (!hit || !el.contains(hit)) return null;
        const action = hit.closest('button, a, input, label, [role=button]');
        if (action && el.contains(action) && action !== el && action !== input) return null;
        if (hit === input && el !== input) {
            // 只接受中心命中指定控件的可见上传文案，隐藏文字和 aria-label 不能作证。
            const caption = [el, ...el.querySelectorAll('*')].some(node => visible(node) &&
                Array.from(node.childNodes).some(n => n.nodeType === Node.TEXT_NODE &&
                    uploadText.test(n.textContent.trim())));
            return caption && el.querySelectorAll('input[type=file]').length === 1 ? el : null;
        }
        return {x, y};
    }
    if (trigger) return point(trigger);
    const own = point(input);
    if (own) return own;
    const labels = Array.from(input.labels, point).filter(Boolean);
    if (labels.length) return labels.length === 1 ? labels[0] : null;

    // 更新页的加号只对应批量图片通道，另有单张替换与附件 input。
    const area = input.closest('.img-upload-area');
    if (area && input.multiple && /image\/|\.jpg|\.png/i.test(input.accept) &&
        area.querySelectorAll('input[type=file][multiple]').length === 1) {
        const icons = Array.from(area.querySelectorAll('.add-img-icon'), point).filter(Boolean);
        if (icons.length) return icons.length === 1 ? icons[0] : null;
    }

    // 只查当前上传区。播客的音频与封面可能是透明 input 覆盖可见入口。
    let zone = input.parentElement;
    for (let i = 0; i < 3 && zone && zone !== document.body; i++, zone = zone.parentElement) {
        if (zone.querySelectorAll('input[type=file]').length !== 1) break;
        if (input.matches('.upload-input') && /上传/.test(text(zone))) {
            const p = point(zone);
            if (p === zone) return p;
        }
        const controls = zone.querySelectorAll(
            'button, [role=button], .upload-button, .btn-upload, .upload-btn, .upload-cover'
        );
        const candidates = Array.from(controls).filter(el =>
            uploadText.test(text(el)) ||
            (!text(el) && el.matches('.upload-button, .btn-upload, .upload-btn, .upload-cover'))
        ).map(point).filter(Boolean);
        if (candidates.length) return candidates.length === 1 ? candidates[0] : null;
        if (zone.matches('.drag-over, .img-upload-area, .upload-wrapper, .d-modal, form')) break;
    }
    return null;
}"""


def choose_files(page, human, file_input, paths, *, trigger=None) -> None:
    """点击一次并向同一个文件控件交付文件。找不到或无法核实时抛出 RuntimeError。"""
    files = [Path(path) for path in paths]
    if not files or not all(path.is_file() for path in files):
        raise RuntimeError("上传文件为空或不存在")
    owned = ExitStack()
    try:
        if isinstance(file_input, Locator):
            file_input = file_input.element_handle(timeout=_CHOOSER_TIMEOUT_MS)
            owned.callback(file_input.dispose)
        if isinstance(trigger, Locator):
            trigger = trigger.element_handle(timeout=_CHOOSER_TIMEOUT_MS)
            owned.callback(trigger.dispose)
        # 在目标页面解析句柄，拒绝其他标签页或 iframe 的坐标。
        resolved = page.evaluate_handle(_UPLOAD_POINT, [file_input, trigger])
        try:
            target = resolved.as_element()
            if target is None:
                point = resolved.json_value()
                if not point:
                    raise RuntimeError("未找到可确认且可点击的可见上传入口")
                target = (point["x"], point["y"])
            before = file_input.evaluate("el => ({multiple:el.multiple, accept:el.accept})")
            if len(files) > 1 and not before["multiple"]:
                raise RuntimeError("当前上传入口不支持多选")

            # 必须先让 Playwright 接管文件选择器，防止原生文件对话框阻塞桌面。
            with page.expect_file_chooser(timeout=_CHOOSER_TIMEOUT_MS) as pending:
                human.click(target, random_offset=False, reason="打开上传文件选择器")
            chooser = pending.value
            if chooser.element is not file_input:
                owned.callback(chooser.element.dispose)
        finally:
            resolved.dispose()
        matches = file_input.evaluate("""(input, [chosen, before]) =>
            chosen === input && input.isConnected && input.type === 'file' &&
            !input.matches(':disabled, [webkitdirectory]') &&
            !input.closest('[aria-disabled=true], [inert]') &&
            input.multiple === before.multiple && input.accept === before.accept
        """, [chooser.element, before])
        if not matches or chooser.is_multiple() != before["multiple"]:
            raise RuntimeError("文件选择器与原上传入口不一致或控件已失效")
        chooser.set_files(files)
        # 部分前端接收文件后会清空或重建控件，此时由上层核对预览和上传结果。
        names = file_input.evaluate("el => el.isConnected && Array.from(el.files, f => f.name)")
        if names and names != [path.name for path in files]:
            raise RuntimeError("回读的文件列表与预期数量或顺序不一致")
    except RuntimeError:
        raise
    except Exception as exc:
        raise RuntimeError("文件选择器未打开或选择文件失败，已停止上传") from exc
    finally:
        # 外部传入的 ElementHandle 仍由调用方使用。
        with suppress(Exception):
            owned.close()
