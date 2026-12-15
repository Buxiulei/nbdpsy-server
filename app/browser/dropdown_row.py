"""把下拉选择器的匹配结果绑定到采集时的行，滚轮和点击交给 SyncHumanActions。"""


_GUARD = r"""(row, text, layer, verify) => {
    const parent = row.parentElement;
    // 滚轮会改变视口坐标；比较行在列表内的位置和身份，防止复用同一 DOM 展示另一条。
    const identity = () => JSON.stringify([
        row.id, row.dataset, row.getAttribute('href'), row.offsetLeft, row.offsetTop
    ]);
    const initial = identity();
    let bounds;
    return point => {
        if (!row.isConnected || row.parentElement !== parent || (layer && !layer.contains(row))
            || row.innerText.trim().replace(/\s+/g, ' ') !== text || identity() !== initial
            || (verify && !verify())) return null;
        // 滚轮露出时允许位置变化。拿到坐标后到鼠标按下前，即使只是 CSS 平移也要拦截。
        const rect = JSON.stringify(row.getBoundingClientRect());
        if (point && rect !== bounds) return null;
        bounds = rect;
        return row;
    };
}"""


class _DropdownRow:
    """仅保留命中行的只读句柄。每次取几何、悬停后命中检查都必须是原行原文。"""

    def __init__(self, handle):
        self._handle = handle

    def evaluate(self, expression, arg=None):
        # 同一轮 JS 里完成复核和几何读取，不能在两次调用之间复用节点换行。
        result = self._handle.evaluate(
            """(read, arg) => {
                const row = read(arg);
                return row ? [(""" + expression + """)(row, arg)] : [];
            }""", arg,
        )
        if not result:
            raise RuntimeError("下拉候选已变化")
        return result[0]

    def dispose(self):
        self._handle.dispose()


def guarded_row(row, expected):
    """为已通过专用选择器定位的候选提供相同的点击前校验。"""
    return _DropdownRow(row.evaluate_handle(_GUARD, expected))


def resolve_option(page, collector, select, name, editor_rect):
    """同批次保留行引用。仅传可序列化的数据给 Python 选择器，成功后由调用方释放 element。"""
    capture = r"""name => {
        const rows = [];
        const guard = """ + _GUARD + """;
        const keep = (layer, row, text, verify) => rows.push(guard(row, text, layer, verify)) - 1;
        const data = (""" + collector + """)(name, keep);
        return {data, rows};
    }"""
    batch = page.evaluate_handle(capture, name)
    try:
        result = select(batch.evaluate("batch => batch.data"), name, editor_rect=editor_rect)
        if result["success"]:
            read = batch.evaluate_handle("(batch, i) => batch.rows[i]", result.pop("row_index"))
            result["element"] = _DropdownRow(read)
        return result
    finally:
        batch.dispose()
