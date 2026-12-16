"""静态检查生产自动化代码，不启动浏览器。"""
import ast
import re
from pathlib import Path


JS_ACTION = re.compile(
    r"\b(?:fetch|XMLHttpRequest)\s*\(|"
    r"\.\s*(?:(?:click|dblclick|focus|blur|dispatchEvents?|execCommand|submit|requestSubmit|"
    r"scroll(?:IntoView(?:IfNeeded)?|By|To)?)\s*(?:\?\.)?\s*\("
    r"|(?:scrollTop|scrollLeft)\s*(?:[+\-*/]?=(?!=)|\+\+|--)"
    r"|(?:value|innerText|textContent|innerHTML)\s*=(?!=))"
)
DIRECT_ACTIONS = {
    "fill", "type", "insert_text", "set_input_files", "scroll_into_view_if_needed",
    "dispatch_event", "press_sequentially", "focus", "click", "dblclick", "hover",
}


def test_visible_control_contract():
    app = Path(__file__).resolve().parents[1] / "app"
    paths = list((app / "browser").rglob("*.py"))
    paths.extend(p for p in (app.parent / "scripts").glob("*.py")
                 if "SyncClient(" in p.read_text(encoding="utf-8"))
    assert paths, "未找到生产浏览器代码"
    violations = []
    for path in sorted(paths):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        # 跳过文档字符串，保留内联脚本、模块级 JS 常量和 f-string 的静态片段。
        literals = {n.value for n in ast.walk(tree) if isinstance(n, ast.Expr)}
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and node not in literals:
                for match in JS_ACTION.finditer(node.value):
                    line = node.lineno + node.value.count("\n", 0, match.start())
                    violations.append(f"{path.relative_to(app.parent)}:{line} JS {match.group()}")
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            method = node.func.attr
            if method not in DIRECT_ACTIONS:
                continue
            receiver = ast.unparse(node.func.value)
            if method in {"click", "dblclick", "hover"}:
                if receiver.split(".")[-1] in {"human", "mouse"}:
                    continue
                if receiver.startswith(("HumanActions(", "SyncHumanActions(")):
                    continue
                if receiver == "self" and path.name in {"human_actions.py", "sync_human_actions.py"}:
                    continue
            violations.append(f"{path.relative_to(app.parent)}:{node.lineno} {receiver}.{method}")
    assert not violations, "\n" + "\n".join(violations)
