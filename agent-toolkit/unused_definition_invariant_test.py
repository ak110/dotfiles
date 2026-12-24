"""配布する本体のモジュール直下に、本体のどこからも名前で参照されない定義が残らないことを検査する。  pyfltr: allow-comment

試験だけが参照する定義は、製品の動きに関わらないのに保守と読む手間を増やし、試験が通っても製品の動作を確かめたことにならない。
名前の出現で数えるため、同じ名前が別の場所にあれば見逃す。見つけるのは、名前が定義の1か所にしか現れないものだけである。
"""

import ast
import collections
import pathlib
import re

import pytest

from scripts.verification_scan_rules import scan_files

_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_CALLED_FROM_TESTS = {
    # 本体の処理を試験から1回で呼ぶための薄い入口。  pyfltr: allow-comment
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
    # 本体と同じ場所に置かないと追従が漏れる、試験の実行環境の処理と、不変条件の試験が読む一覧。  pyfltr: allow-comment
    "development_session_names",
    "reclaim_descendants",
    "take_launch_mark",
    "condition_requirements",
    "OUT_OF_SCOPE_COMMANDS",
    "REQUESTS",
    "SOURCE_PROCESS_LOOP",
    "TRACKED_OUTPUT_TARGETS",
    "SOURCE_SUFFIXES",
    "SKILL_INVOCATION_PATTERN",
    "SKILL_PATH_PATTERN",
    "QUALIFIED_RESOURCE_PATTERN",
    "PYTHON_PATH_PATTERN",
    # pytestが名前で呼ぶ。  pyfltr: allow-comment
    "basetemps",
    # 更新の途中で、旧版の更新処理が新しい版のこの関数を呼ぶ。  pyfltr: allow-comment
    "sweep_for_update",
    # 撤去する変更を別に進めている。  pyfltr: allow-comment
    "validate_commit_path",
    "source_for_relative_commit",
    "owned_lane_wis",
    "find_wi_source",
}


def _defined_names(node: ast.stmt) -> list[str]:
    if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
        # デコレーターは定義を登録しうるため、名前の参照がなくても使われているとみなす。  pyfltr: allow-comment
        return [] if node.decorator_list or re.fullmatch(r"__\w+__", node.name) else [node.name]
    targets = node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, ast.AnnAssign) else []
    return [target.id for target in targets if isinstance(target, ast.Name) and not re.fullmatch(r"__\w+__", target.id)]


def _unused(definitions: dict[str, str], references: list[str]) -> list[str]:
    counts: collections.Counter[str] = collections.Counter()
    for text in references:
        counts.update(_NAME.findall(text))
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
    # cmdファイルはShift_JISで、字句として数える名前はASCIIだけなので、読めない文字は置き換える。  pyfltr: allow-comment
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
