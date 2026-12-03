"""登録されたhookと出力スキーマ・テストコードの対応を検証する。"""

import ast
import pathlib
import re

import pytest

from agent_toolkit._hooks import output_budget
from agent_toolkit._hooks import output_contract_test as cases
from agent_toolkit._testing.hook_output_contract import HOOK_OUTPUT_SCHEMAS
from scripts.verification_scan_rules import scan_files

_MODEL_CONTEXT_KEYS = {"additionalContext", "permissionDecisionReason", "ephemeralMessage"}


def test_fixture_table_covers_every_registered_hook() -> None:
    assert set(cases._FIXTURES) == cases._registered_hooks()  # pylint: disable=protected-access
    assert set(HOOK_OUTPUT_SCHEMAS) == {
        event_name
        for event_name, _ in cases._registered_hooks()  # pylint: disable=protected-access
    }


def test_codex_fixture_table_covers_every_registered_hook() -> None:
    manifest = pathlib.Path(__file__).resolve().parents[2] / "hooks" / "hooks.codex.json"
    assert set(cases._CODEX_FIXTURES) == cases._registered_hooks(manifest)  # pylint: disable=protected-access


@pytest.mark.parametrize("name", ["NOTICE_BODY_CHARS", "HOOK_CONTEXT_CHARS"])
def test_function_hook_and_command_hook_limits_match(name: str) -> None:
    module = pathlib.Path(__file__).resolve().parents[2] / "hooks" / "automated_message.ts"
    match = re.search(rf"^export const {name} = ([0-9_]+);", module.read_text(encoding="utf-8"), re.MULTILINE)
    assert match is not None and int(match[1]) == getattr(output_budget, name)


def _has_direct_output_literal(value: ast.expr) -> bool:
    if isinstance(value, ast.Constant):
        return isinstance(value.value, str) and bool(value.value.strip())
    if isinstance(value, ast.JoinedStr):
        return any(_has_direct_output_literal(part) for part in value.values)
    if isinstance(value, ast.IfExp):
        return _has_direct_output_literal(value.body) or _has_direct_output_literal(value.orelse)
    if isinstance(value, ast.BoolOp):
        return any(_has_direct_output_literal(part) for part in value.values)
    if isinstance(value, ast.BinOp):
        return _has_direct_output_literal(value.left) or _has_direct_output_literal(value.right)
    return False


def _is_context_key(key: ast.expr | None) -> bool:
    return isinstance(key, ast.Constant) and isinstance(key.value, str) and key.value in _MODEL_CONTEXT_KEYS


def _is_context_target(target: ast.expr) -> bool:
    return isinstance(target, ast.Subscript) and _is_context_key(target.slice)


def _direct_context_call_values(call: ast.Call) -> list[ast.expr]:
    if isinstance(call.func, ast.Attribute) and call.func.attr == "setdefault":
        return [call.args[1]] if len(call.args) == 2 and _is_context_key(call.args[0]) else []
    if not (
        isinstance(call.func, ast.Name)
        and call.func.id == "dict"
        or isinstance(call.func, ast.Attribute)
        and call.func.attr == "update"
    ):
        return []
    values = [keyword.value for keyword in call.keywords if keyword.arg in _MODEL_CONTEXT_KEYS]
    if len(call.args) == 1 and isinstance(call.args[0], (ast.List, ast.Tuple)):
        values.extend(
            pair.elts[1]
            for pair in call.args[0].elts
            if isinstance(pair, (ast.List, ast.Tuple)) and len(pair.elts) == 2 and _is_context_key(pair.elts[0])
        )
    return values


def _output_offenders(source: str, path: pathlib.Path) -> list[int]:
    offenders = []
    tree = ast.parse(source)
    permitted: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and (
            path.name == "dispatch.py"
            and node.name in {"_emit", "exit_with"}
            or path.name == "background_tasks.py"
            and node.name == "_emit_debug"
        ):
            permitted.update(id(child) for child in ast.walk(node))
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            direct = (
                any(keyword.arg == "file" and ast.unparse(keyword.value) == "sys.stderr" for keyword in node.keywords)
                or isinstance(node.func, ast.Attribute)
                and ast.unparse(node.func) == "sys.stderr.write"
            )
            if direct and id(node) not in permitted:
                offenders.append(node.lineno)
            offenders.extend(value.lineno for value in _direct_context_call_values(node) if _has_direct_output_literal(value))
        elif isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values, strict=True):
                if _is_context_key(key) and _has_direct_output_literal(value):
                    offenders.append(value.lineno)
        elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else (node.target,)
            if node.value is not None and any(map(_is_context_target, targets)) and _has_direct_output_literal(node.value):
                offenders.append(node.value.lineno)
    return offenders


@pytest.mark.cpu_limit(
    1.5,
    reason="hookの全製品ソースをAST走査し、診断の直書きと標識のない配送を検出する母集団を維持する（Linux CI CPU0.528秒）。",
)
def test_production_output_has_no_direct_diagnostics_or_unmarked_literals() -> None:
    (entry,) = scan_files(__file__, "entry")
    paths = [*scan_files(__file__), entry]
    failures = {str(path): lines for path in paths if (lines := _output_offenders(path.read_text(encoding="utf-8"), path))}
    assert not failures


@pytest.mark.parametrize(
    "source",
    [
        'print("診断", file=sys.stderr)',
        'sys.stderr.write("診断")',
        '{"additionalContext": "未標識の本文" + notice}',
        '{"additionalContext": f"未標識の本文: {notice}"}',
        '{"additionalContext": "未標識の本文" * count}',
        '{"ephemeralMessage": "未標識の本文"}',
        'context["additionalContext"] = f"未標識の本文: {notice}"',
        'context["permissionDecisionReason"]: str = "未標識の本文"',
        'context["ephemeralMessage"] += "未標識の本文"',
        'dict(additionalContext="未標識の本文")',
        'context.update(permissionDecisionReason=f"未標識の本文: {notice}")',
        'context.update([("ephemeralMessage", "未標識の本文")])',
        'context.setdefault("additionalContext", "未標識の本文")',
    ],
)
def test_output_invariant_rejects_introduced_bad_output(source: str) -> None:
    assert _output_offenders(source, pathlib.Path("posttooluse.py"))


@pytest.mark.parametrize("key", sorted(_MODEL_CONTEXT_KEYS))
@pytest.mark.parametrize(
    "expression",
    [
        '("未標識の本文" if ready else other) + suffix',
        '(other if ready else "未標識の本文") + suffix',
        '(other or "未標識の本文") + suffix',
    ],
)
def test_direct_branch_output_requires_formatting(key: str, expression: str) -> None:
    source = f'{{"{key}": {expression}}}'
    assert _output_offenders(source, pathlib.Path("posttooluse.py")) == [1]


def test_diagnostic_exception_does_not_allow_unmarked_context() -> None:
    source = 'def _emit():\n    print("診断", file=sys.stderr)\n    return {"additionalContext": "未標識の本文"}'
    assert _output_offenders(source, pathlib.Path("dispatch.py")) == [3]


@pytest.mark.parametrize(
    "source",
    [
        '{"additionalContext": format_notice(f"通知: {notice}") + "\\n"}',
        'context["additionalContext"] = "\\n".join(notices)',
        'other["sessionTitle"] = "任意の計画名"',
        'record(additionalContext="計測上の名称")',
        "context.update(additionalContext=format_notice(notice))",
        'context.update([("sessionTitle", "任意の計画名")])',
        'context.setdefault("additionalContext", format_notice(notice))',
    ],
)
def test_output_invariant_accepts_formatted_or_non_model_output(source: str) -> None:
    assert not _output_offenders(source, pathlib.Path("posttooluse.py"))
