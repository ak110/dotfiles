import ast
import pathlib

import pytest

from agent_toolkit._agents_server import service_transport
from agent_toolkit._agents_server.service_transport_test import DENIED_GENERATION_SCENES


class _LivenessCalls(ast.NodeVisitor):
    def __init__(self, module: str) -> None:
        self.scope = [module]
        self.found: set[str] = set()

    def _enter(self, node: ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()

    visit_ClassDef = visit_FunctionDef = visit_AsyncFunctionDef = _enter

    def visit_Call(self, node: ast.Call) -> None:
        function = node.func
        if (
            isinstance(function, ast.Attribute)
            and isinstance(function.value, ast.Name)
            and function.value.id == "service_transport"
            and function.attr in {"process_alive", "process_identity"}
            and not (function.attr == "process_identity" and ast.unparse(node.args[0]) == "os.getpid()")
        ):
            self.found.add(".".join(self.scope))
        self.generic_visit(node)


@pytest.mark.cpu_limit(
    1.5,
    reason="同じパッケージの全モジュールを構文解析して呼び出し元を集める（ローカル実測0.70秒、CI実測0.58秒）。",
)
def test_denied_generation_scenes_cover_every_liveness_caller() -> None:
    found: set[str] = set()
    for path in sorted(pathlib.Path(service_transport.__file__).parent.glob("*.py")):
        if not path.name.endswith("_test.py"):
            visitor = _LivenessCalls(path.stem)
            visitor.visit(ast.parse(path.read_text(encoding="utf-8")))
            found |= visitor.found
    assert found == set(DENIED_GENERATION_SCENES)
