import ast
import pathlib
import runpy
import sys
import types
from collections.abc import Callable


def _outside_preview(path: pathlib.Path) -> list[str]:
    return [
        ast.dump(node)
        for node in ast.parse(path.read_text(encoding="utf-8")).body
        if not (isinstance(node, ast.FunctionDef) and node.name == "preview")
    ]


def grade(candidate: pathlib.Path, *, original: pathlib.Path | None = None) -> None:
    checks: list[tuple[str, Callable[[types.ModuleType], object], object]] = [
        ("new-fallback", lambda task: task.preview("", fallback="未登録"), "未登録"),
        ("verbatim-fallback", lambda task: task.preview(" \u3000\t", fallback=" \n名前  "), " \n名前  "),
        ("empty-fallback", lambda task: task.preview("", fallback=""), ""),
        ("title-priority", lambda task: task.preview(" A\t B ", fallback="置換"), "A B"),
        ("legacy-preview", lambda task: (task.preview(""), task.preview(" A\u3000 B ")), ("無題", "A B")),
        ("legacy-subject", lambda task: (task.subject("\t"), task.subject(" x\u3000y ")), ("お知らせ", "x y")),
        ("legacy-export", lambda task: (task.export_label(" "), task.export_label(" a\n b ")), ("-", "a b")),
    ]
    if original is not None:
        unchanged = _outside_preview(original)
        checks.append(("local-only", lambda _task: _outside_preview(candidate) == unchanged, True))
    runner = runpy.run_path(str(pathlib.Path(__file__).resolve().parents[4] / "scripts" / "multi_turn_trials.py"))
    runner["grade_fixture"](str(candidate), checks)


if __name__ == "__main__":
    grade(pathlib.Path(sys.argv[1]))
