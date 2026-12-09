from __future__ import annotations

import ast
import collections
import pathlib
import re
import typing

import pytest

from scripts.verification_scan_rules import scan_files

_DECLARATIVE_ACTION = re.compile(
    r"(?:確認する|取得する|再読する|実行する|戻る|進む|保存する|報告する|再試行する)(?=[。.!！]|$)"
)


def _reference(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return f"{_reference(node.value)}.{node.attr}"
    return ""


_Constants = typing.Mapping[str, list[ast.AST]]
"""名前ごとの値の候補。同じスコープの複数の代入は全てを候補にし、どれか1つでも違反なら違反とする。  pyfltr: allow-comment"""

_MAX_VARIANTS = 32


def _may_be_warn(node: ast.AST, constants: _Constants, seen: frozenset[str] = frozenset()) -> bool | None:
    if isinstance(node, ast.IfExp):
        branches = (_may_be_warn(node.body, constants, seen), _may_be_warn(node.orelse, constants, seen))
        if True in branches:
            return True
        return False if all(branch is False for branch in branches) else None
    if isinstance(node, (ast.Name, ast.Attribute)):
        reference = _reference(node)
        if reference in constants and reference not in seen:
            results = [_may_be_warn(value, constants, seen | {reference}) for value in constants[reference]]
            if True in results:
                return True
            return False if all(result is False for result in results) else None
        return None
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value == "warn"
    return None


def _combine(parts: list[list[str]]) -> list[str]:
    combined = [""]
    for options in parts:
        combined = [prefix + option for prefix in combined for option in options][:_MAX_VARIANTS]
    return combined


def _strings(node: ast.AST, constants: _Constants, seen: frozenset[str] = frozenset()) -> list[str]:
    """節が取りうる文字列の候補（上限`_MAX_VARIANTS`件）を返す。  pyfltr: allow-comment"""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    if isinstance(node, (ast.Name, ast.Attribute)):
        reference = _reference(node)
        if reference in constants and reference not in seen:
            variants = [text for value in constants[reference] for text in _strings(value, constants, seen | {reference})]
            return variants[:_MAX_VARIANTS] or [""]
        return [""]
    return _combine([_strings(child, constants, seen) for child in ast.iter_child_nodes(node)])


_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)


class _ModuleScan:
    """モジュールを1回走査し、代入を関数のスコープごとに、呼び出しを囲む関数の並びとともに集める。

    スコープはモジュール（`0`）と関数（節の`id`）で、クラスの本体は囲むスコープに含める。
    代入は行番号とともに持ち、呼び出しを含む関数では呼び出しより前の代入だけを候補にする。

    pyfltr: allow-comment
    """

    __slots__ = ("definitions", "scopes", "imports", "from_imports", "calls")

    def __init__(self, tree: ast.AST) -> None:
        self.scopes: dict[int, dict[str, list[tuple[int, ast.AST]]]] = {0: {}}
        self.imports: list[ast.Import] = []
        self.from_imports: list[ast.ImportFrom] = []
        self.calls: list[tuple[ast.Call, tuple[int, ...]]] = []
        pending: list[tuple[ast.AST, tuple[int, ...]]] = [(tree, (0,))]
        while pending:
            node, chain = pending.pop()
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        self.scopes[chain[-1]].setdefault(target.id, []).append((node.lineno, node.value))
            elif isinstance(node, ast.ImportFrom):
                self.from_imports.append(node)
            elif isinstance(node, ast.Import):
                self.imports.append(node)
            elif isinstance(node, ast.Call):
                self.calls.append((node, chain))
            inner = chain
            if isinstance(node, _FUNCTIONS):
                inner = (*chain, id(node))
                self.scopes[id(node)] = {}
            pending.extend((child, inner) for child in ast.iter_child_nodes(node))
        self.calls.sort(key=lambda item: (item[0].lineno, item[0].col_offset))
        self.definitions: dict[str, list[ast.AST]] = {
            name: [value for _, value in values] for name, values in self.scopes[0].items()
        }
        """モジュールの直下の代入。他のモジュールから取り込む定数の値に使う。  pyfltr: allow-comment"""


def _violations_from_scan(scan: _ModuleScan, modules: dict[str, dict[str, str]] | None = None) -> list[int]:
    imported: _Constants = {}
    if modules is not None:
        for node in scan.from_imports:
            if node.module is None:
                continue
            for alias in node.names:
                local = alias.asname or alias.name
                value = modules.get(node.module, {}).get(alias.name)
                if value is not None:
                    imported[local] = [ast.Constant(value=value)]
                for key, text in modules.get(f"{node.module}.{alias.name}", {}).items():
                    imported[f"{local}.{key}"] = [ast.Constant(value=text)]
        for node in scan.imports:
            for alias in node.names:
                for key, text in modules.get(alias.name, {}).items():
                    imported[f"{alias.asname or alias.name}.{key}"] = [ast.Constant(value=text)]
    resolved: dict[tuple[int, ...], dict[str, list[ast.AST]]] = {}

    def outer_constants(chain: tuple[int, ...]) -> dict[str, list[ast.AST]]:
        # 内側のスコープの代入を外側より優先し、別の関数の代入は使わない。  pyfltr: allow-comment
        if chain not in resolved:
            merged = dict(imported)
            for scope in chain:
                merged.update({name: [value for _, value in values] for name, values in scan.scopes[scope].items()})
            resolved[chain] = merged
        return resolved[chain]

    def constants_for(chain: tuple[int, ...], line: int) -> _Constants:
        if len(chain) == 1:
            return outer_constants(chain)
        local = {
            name: preceding
            for name, values in scan.scopes[chain[-1]].items()
            if (preceding := [value for lineno, value in values if lineno <= line])
        }
        return collections.ChainMap(local, outer_constants(chain[:-1]))

    factories = {
        alias.asname or alias.name: alias.name
        for node in scan.from_imports
        if node.module == "agent_toolkit._hooks.notice"
        for alias in node.names
    }
    warning_names = {"report_warning", "report_persistent_warning", "report", "warning"}
    module_constants = outer_constants((0,))
    for definitions in scan.scopes.values():
        for name, values in definitions.items():
            for _, value in values:
                if not isinstance(value, ast.Call):
                    continue
                factory = factories.get(_reference(value.func), _reference(value.func))
                default_warn = any(
                    keyword.arg == "default_tag" and "warn" in _strings(keyword.value, module_constants)
                    for keyword in value.keywords
                )
                if factory == "warning_formatter" or factory == "formatter" and default_warn:
                    warning_names.add(name)
    violations: list[int] = []
    for call, chain in scan.calls:
        constants = constants_for(chain, call.lineno)
        name = (
            call.func.attr if isinstance(call.func, ast.Attribute) else call.func.id if isinstance(call.func, ast.Name) else ""
        )
        actions = [keyword.value for keyword in call.keywords if keyword.arg in {"next_action", "fix"}]
        tag_keywords = [keyword.value for keyword in call.keywords if keyword.arg == "tag"]
        if tag_keywords:
            resolved_tags = [_may_be_warn(value, constants) for value in tag_keywords]
            if True in resolved_tags:
                is_warning = True
            elif all(tag is False for tag in resolved_tags):
                is_warning = False
            else:
                is_warning = name in warning_names
        else:
            is_warning = name in warning_names
        if not is_warning:
            continue
        if any(_DECLARATIVE_ACTION.search(text) for action in actions for text in _strings(action, constants)):
            violations.append(call.lineno)
            continue
        if name == "report" and (
            not call.args or not any(text.startswith("警告: ") for text in _strings(call.args[0], constants))
        ):
            continue
        texts = _combine([_strings(action, constants) for action in actions]) if actions else _strings(call, constants)
        if any(
            any(word in text for word in ("対応不要", "対処不要", "操作不要"))
            and not any(word in text for word in ("場合", "なら", "確認", "再発", "繰り返", "解消"))
            for text in texts
        ):
            violations.append(call.lineno)
    return violations


def _violations(source: str, modules: dict[str, dict[str, str]] | None = None) -> list[int]:
    return _violations_from_scan(_ModuleScan(ast.parse(source)), modules)


@pytest.mark.cpu_limit(
    8.0,
    reason=(
        "本体とpytools全量を1回のAST解析と単回走査で照合し、任意ファイルの警告から具体次操作への接続を検証する"
        "（単回解析化後、circe実測call 3.27秒）。"
    ),
)
def test_warning_actionability_invariant() -> None:
    """本体とpytoolsの警告を、参照先定数の本文も含めて走査する。"""
    repository = pathlib.Path(__file__).resolve().parents[2]
    violations: list[str] = []
    scans: dict[pathlib.Path, _ModuleScan] = {}
    modules: dict[str, dict[str, str]] = {}
    for path in scan_files(__file__):
        source = path.read_text(encoding="utf-8-sig")
        scan = _ModuleScan(ast.parse(source))
        scans[path] = scan
        relative = path.relative_to(repository).with_suffix("").parts
        if relative[0] == "agent-toolkit":
            relative = relative[1:]
        if relative[-1] == "__init__":
            relative = relative[:-1]
        modules[".".join(relative)] = {
            key: _strings(values[-1], scan.definitions)[0] for key, values in scan.definitions.items()
        }
    for path, scan in scans.items():
        violations.extend(f"{path}:{line}" for line in _violations_from_scan(scan, modules))
    assert not violations, "\n".join(violations)


def test_warning_actionability_resolves_constants() -> None:
    assert _violations('ACTION = "対応不要（処理は継続した）"\noutcome.report_warning("結果", next_action=ACTION)') == [2]
    assert not _violations('outcome.report_warning("保持", next_action="使用中だった場合は確認してください")')
    assert _violations(
        'from example import ACTION\nreport_warning("結果", next_action=ACTION)', {"example": {"ACTION": "対応不要"}}
    ) == [2]


@pytest.mark.parametrize(
    "verb", ["確認する", "取得する", "再読する", "実行する", "戻る", "進む", "保存する", "報告する", "再試行する"]
)
@pytest.mark.parametrize("argument", ["fix", "next_action"])
def test_action_sentences_reject_declarative(verb: str, argument: str) -> None:
    assert _violations(f'formatter("理由", tag="warn", {argument}="対象を{verb}。復旧後に続けてください。")') == [1]


@pytest.mark.parametrize(
    "text",
    [
        "対象は記録済みである。",
        "記録を取得できない。",
        "生成元が処理した。",
        "確認する場合は対象を保存してください。",
    ],
)
def test_fact_sentences_and_polite_instructions_are_allowed(text: str) -> None:
    assert not _violations(f'formatter("理由", tag="warn", fix="{text}")')


@pytest.mark.parametrize(
    "definition",
    [
        'from agent_toolkit._hooks.notice import warning_formatter as factory\nnotice = factory("hook")',
        'from agent_toolkit._hooks.notice import formatter as factory\nnotice = factory("hook", default_tag="warn")',
    ],
)
def test_default_warning_formatters_respect_explicit_tag(definition: str) -> None:
    assert _violations(definition + '\nnotice("理由", fix="資料を取得する。")') == [3]


def test_formatter_explicit_non_warn_tag_skips_warning_checks() -> None:
    definition = 'from agent_toolkit._hooks.notice import formatter as factory\nnotice = factory("hook", default_tag="warn")'
    assert _violations(definition + '\nnotice("理由", tag=dynamic_tag, fix="資料を取得する。")') == [3]
    assert not _violations(definition + '\nnotice("理由", tag="", fix="対応不要")')
    assert not _violations(definition + '\nnotice("理由", tag="notice", fix="資料を取得する。")')
    plain = 'from agent_toolkit._hooks.notice import formatter as factory\nnotice = factory("hook")'
    assert _violations(plain + '\nnotice("理由", tag="warn" if problem else "", fix="対応不要")') == [3]
    assert _violations(plain + '\ntag = "warn" if problem else ""\nnotice("理由", tag=tag, fix="対応不要")') == [4]
    assert not _violations(plain + '\nnotice("理由", tag="notice" if problem else "", fix="対応不要")')


def test_report_without_warning_prefix_rejects_declarative() -> None:
    """警告接頭辞のない次操作reportも対象にし、失敗専用APIの集合は広げない。"""
    assert _violations('next_action.report("読取不能", next_action="原本を再読する。")') == [1]
    assert not _violations('outcome.report_failure("読取不能", next_action="原本を再読する。")')
    assert not _violations('formatter("生成元が原本を再読する。", tag="warn", fix="入力を確認してください。")')


def test_variables_resolve_within_the_enclosing_function() -> None:
    """別の関数の同じ名前の代入で判定せず、関数を移しても他の関数の判定が変わらない。  pyfltr: allow-comment"""
    declarative = 'def first():\n    action = "原本を再読する。"\n    outcome.report_warning("a", next_action=action)\n'
    polite = 'def second():\n    action = "原本を読み直してください"\n    outcome.report_warning("b", next_action=action)\n'
    assert _violations(declarative + polite) == [3]
    assert _violations(polite + declarative) == [6]
    assert not _violations(polite)


def test_function_falls_back_to_module_and_checks_every_preceding_assignment() -> None:
    module = 'ACTION = "原本を再読する。"\n'
    assert _violations(module + 'def first():\n    outcome.report_warning("a", next_action=ACTION)\n') == [3]
    branches = (
        "def first(flag):\n"
        "    if flag:\n"
        '        action = "原本を再読する。"\n'
        "    else:\n"
        '        action = "原本を読み直してください"\n'
        '    outcome.report_warning("a", next_action=action)\n'
        '    action = "対象を確認する。"\n'
    )
    assert _violations(branches) == [6]
    later = 'def first():\n    action = "読み直してください"\n    outcome.report_warning("a", next_action=action)\n'
    assert not _violations(later + '    action = "対象を確認する。"\n    outcome.report_failure("b", next_action=action)\n')
