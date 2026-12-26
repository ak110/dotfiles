import ast
import collections
import pathlib
import re

import pytest

from scripts.verification_scan_rules import scan_files

_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_PUBLICATION = re.compile(
    r"^[ \t]*(?:lazy[ \t]+)?from[ \t]+\S+[ \t]+import[ \t]+(?:\([^)]*\)|[^\n(]*)|^__all__[^=\n]*=[ \t]*[\[(][^\])]*[\])]",
    re.MULTILINE,
)
_RENAMED = re.compile(r"\b(\w+)\s+as\s+(?!\1\b)\w+")
_CALLED_FROM_TESTS = {
    "subscription_first",
    "save_config",
    "list_files",
    "saved_slot",
    "_git_head",
    "scan_activity",
    "bash_read_paths",
    "delivered_versions",
    "role_startup_reading",
    "dacl_sddl",
    "development_session_names",
    "reclaim_descendants",
    "take_launch_mark",
    "condition_requirements",
    "OUT_OF_SCOPE_COMMANDS",
    "REQUESTS",
    "SOURCE_PROCESS_LOOP",
    "TRACKED_OUTPUT_TARGETS",
    "basetemps",
    # 更新の途中で、旧バージョンの更新処理が新しいバージョンのこの関数を呼ぶ。 pyfltr: allow-comment(判断の理由)
    "sweep_for_update",
}


def _defined_names(node: ast.stmt) -> list[str]:
    if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
        return [] if node.decorator_list or re.fullmatch(r"__\w+__", node.name) else [node.name]
    targets = node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, ast.AnnAssign) else []
    return [target.id for target in targets if isinstance(target, ast.Name) and not re.fullmatch(r"__\w+__", target.id)]


def _without_publications(text: str) -> str:
    return _PUBLICATION.sub(lambda match: " ".join(_RENAMED.findall(match[0])), text)


def _unused(definitions: dict[str, str], references: list[str]) -> list[str]:
    counts: collections.Counter[str] = collections.Counter()
    for text in references:
        counts.update(_NAME.findall(_without_publications(text)))
    return [
        f"{path}:{node.lineno} {name}"
        for path, text in definitions.items()
        for node in ast.parse(text).body
        for name in _defined_names(node)
        if counts[name] == 1 and name not in _CALLED_FROM_TESTS
    ]


@pytest.mark.cpu_limit(8.0, reason="本体の全てのファイルの字句と構文木を1回ずつ読む")
def test_product_has_no_unused_module_level_definition() -> None:
    root = pathlib.Path(__file__).resolve().parents[1]
    definitions = {
        path.relative_to(root).as_posix(): path.read_text(encoding="utf-8") for path in scan_files(__file__, "definitions")
    }
    references = [path.read_text(encoding="utf-8", errors="replace") for path in scan_files(__file__)]
    unused = _unused(definitions, references)
    assert not unused, "本体から使われない定義がある。消すか、試験の側へ移す:\n" + "\n".join(unused)


def test_unused_definition_is_reported() -> None:
    text = """LIMIT = 1
UNUSED: int = 2
def used(): return LIMIT
def lost(): return used()
@route
def page(): ...
"""
    assert _unused({"a.py": text}, [text]) == ["a.py:2 UNUSED", "a.py:4 lost"]


def test_publishing_a_name_is_not_using_it() -> None:
    definition = """__all__ = ["lost", "used"]
def lost(): ...
def used(): ...
def renamed(): ...
"""
    facade = """from a import (
    lost,
    used,
)
from a import lost as lost
lazy from a import renamed as _renamed
__all__: list[str] = [
    "lost",
]
used(), _renamed()
"""
    assert _unused({"a.py": definition}, [definition, facade]) == ["a.py:2 lost"]
