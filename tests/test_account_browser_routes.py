"""浏览器任务必须把整段同步操作交给账号窗口线程。"""
import ast
from pathlib import Path


def test_browser_services_use_account_windows():
    app = Path(__file__).resolve().parents[1] / "app"
    violations = []
    for path in [*(app / "services").rglob("*.py"), app / "publish/scheduler.py"]:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        # 识别实际构造 SyncClient 的同步段，另覆盖登录与发布的公共入口。
        targets = {"check_login_once", "publish_once", "sync_client.check_login_once", "sync_client.publish_once"}
        for fn in tree.body:
            if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) and any(
                isinstance(call, ast.Call) and ast.unparse(call.func) in {"SyncClient", "sync_client.SyncClient"}
                for call in ast.walk(fn)
            ):
                if isinstance(fn, ast.AsyncFunctionDef):
                    violations.append(f"{path.relative_to(app)}:{fn.lineno} {fn.name} 直接创建 SyncClient")
                targets.add(fn.name)
        routed = {
            call.args[1] for call in ast.walk(tree)
            if isinstance(call, ast.Call) and ast.unparse(call.func) == "run_browser" and len(call.args) >= 3
            and ast.unparse(call.args[2]) == "account_id"
        }
        for node in ast.walk(tree):
            if isinstance(node, (ast.Name, ast.Attribute)) and node not in routed and ast.unparse(node) in targets:
                violations.append(f"{path.relative_to(app)}:{node.lineno} {ast.unparse(node)}")
    assert not violations, "\n".join(violations)
