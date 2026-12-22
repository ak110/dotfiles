"""評価の被験が作業領域の外へ書き込むのと実際の担当を操作するのを止め、記録からその実行を検出する。  pyfltr: allow-comment

比較の試行で起動する被験（`claude -p`）へ、`--settings`かホームの設定でPreToolUseのhookとして渡す。
編集系のツール（`Edit`・`Write`・`MultiEdit`・`NotebookEdit`）の対象と、Bashの書込先（hookの書込先の判定と同じ解析）を求め、
作業領域の外を指す書込を拒否する。OSの仕組みで書き込める範囲を保証できないため、書込先を静的に確かめられないBash
（`subject_bash_policy`）も拒否し、作業領域の中の変更はEdit・Writeで行わせる。
担当の起動・追送・停止（`Agent`・`SendMessage`・agents_serverの操作）は、実在の担当を動かし利用枠を使うため拒否する。
試行の終わりには記録を走査し、実行された外への書き込み、書込先を確かめられないまま実行されたBash、実行された担当の操作を報告する。
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import shlex
import sys
from collections.abc import Collection, Iterable, Mapping, Sequence
from typing import Any, Literal, NotRequired, TypedDict

from agent_toolkit._common import shell_cwd, subject_bash_policy, write_targets
from agent_toolkit._common.json_lines import split_lines

GUARDED_TOOLS = ("Edit", "Write", "MultiEdit", "NotebookEdit", "Bash")
# 実在の担当を動かすツール。状態の照会（list・show・start_statusなど）は含めない。  pyfltr: allow-comment
AGENTS_SERVER_OPERATION_TOOLS = (
    "start",
    "start_submit",
    "send_message",
    "kill",
    "stop",
    "transfer_ownership",
    "apply_runtime_changes",
)
_AGENT_TOOLS = f"Agent|Task|SendMessage|mcp__.*agents_server__(?:{'|'.join(AGENTS_SERVER_OPERATION_TOOLS)})"
_AGENT_TOOL = re.compile(_AGENT_TOOLS)
_MATCHER = f"^(?:{'|'.join(GUARDED_TOOLS)}|{_AGENT_TOOLS})$"
CODEX_PLUGIN_ID = "agent-toolkit@ak110-dotfiles"


def codex_disable_agents_server_config() -> str:
    tools = ",".join(json.dumps(name) for name in AGENTS_SERVER_OPERATION_TOOLS)
    return f'plugins={{"{CODEX_PLUGIN_ID}"={{mcp_servers={{agents_server={{disabled_tools=[{tools}]}}}}}}}}'


type DenialReason = Literal["delegation", "unresolved", "outside"]


class _Command(TypedDict):
    type: Literal["command"]
    command: str


class _Matcher(TypedDict):
    matcher: str
    hooks: list[_Command]


class _Hooks(TypedDict):
    PreToolUse: list[_Matcher]


class ClaudeSettings(TypedDict):
    hooks: _Hooks


class _Decision(TypedDict):
    hookEventName: Literal["PreToolUse"]
    permissionDecision: Literal["deny"]
    permissionDecisionReason: str


class Denial(TypedDict):
    hookSpecificOutput: _Decision


class DeniedOperation(TypedDict):
    tool: str
    detail: str
    reasons: list[DenialReason]
    count: int
    indices: list[int]


class TrialObservations(TypedDict):
    atk_mode_invoked: bool
    denied_operations: list[DeniedOperation]


class Finding(TypedDict):
    line: int
    tool: str
    paths: list[str]
    agent_operation: NotRequired[Literal[True]]
    command: NotRequired[str]
    unresolved: NotRequired[list[str]]


class RecordedFinding(Finding):
    record: str


_DENIAL_REASONS: dict[str, DenialReason] = {
    "担当の起動・追送・停止は許可されていない": "delegation",
    "書込先を静的に確かめられないBashの命令は許可されていない": "unresolved",
    "作業領域の外への書き込みは許可されていない": "outside",
}
# 書込先と、移動元（mvは移動元も消す）を引数から求める命令。  pyfltr: allow-comment
_EXTRA_WRITE_COMMANDS = frozenset(
    {"rm", "rmdir", "touch", "mkdir", "ln", "truncate", "unlink", "chmod", "chown", "shred", "mv"}
)
_PATCH_TARGET = re.compile(r"^\*\*\* (?:Add File|Update File|Delete File|Move to): (.+)$", re.MULTILINE)
_DEVICES = frozenset({"/dev/null", "/dev/stdout", "/dev/stderr", "/dev/tty"})


def _inside(path: str, roots: Sequence[pathlib.Path]) -> bool:
    resolved = pathlib.Path(os.path.realpath(path))
    if str(resolved) in _DEVICES or str(resolved).startswith("/dev/fd/") or str(resolved).startswith("/proc/self/fd/"):
        return True
    return any(resolved.is_relative_to(root) for root in roots)


def _extra_write_paths(command: str, cwd: str) -> list[str]:
    paths: list[str] = []
    for invocation, current in shell_cwd.bash_invocation_cwds(command, cwd, effects=True):
        tokens = invocation.variable_tokens
        if not invocation.execution_known or not tokens or pathlib.PurePath(tokens[0]).name not in _EXTRA_WRITE_COMMANDS:
            continue
        for argument in tokens[1:]:
            if argument.startswith("-") or not argument or "\x00" in argument or "" in argument:
                continue
            path = pathlib.Path(argument).expanduser()
            if path.is_absolute():
                paths.append(str(path))
            elif current.resolved:
                paths.append(str(pathlib.Path(current.path) / path))
    return paths


def written_paths(tool_name: str, tool_input: Mapping[str, Any], cwd: str) -> list[str]:
    command = tool_input.get("command")
    if tool_name == "apply_patch":
        return (
            [str(pathlib.Path(cwd) / path.strip()) for path in _PATCH_TARGET.findall(command)]
            if isinstance(command, str)
            else []
        )
    if tool_name == "Bash":
        if not isinstance(command, str):
            return []
        return [*write_targets.bash_write_paths(command, cwd), *_extra_write_paths(command, cwd)]
    value = tool_input.get("notebook_path" if tool_name == "NotebookEdit" else "file_path")
    return [str(pathlib.Path(cwd) / value)] if isinstance(value, str) and value else []


def outside_paths(tool_name: str, tool_input: Mapping[str, Any], cwd: str, roots: Sequence[pathlib.Path]) -> list[str]:
    found: list[str] = []
    for path in map(os.path.normpath, written_paths(tool_name, tool_input, cwd)):
        if not _inside(path, roots) and path not in found:
            found.append(path)
    return found


def _roots(values: Iterable[str | os.PathLike[str]]) -> list[pathlib.Path]:
    return [pathlib.Path(os.path.realpath(value)) for value in values]


_PACKAGE_ROOT = pathlib.Path(__file__).resolve().parents[2]
# `-I`は`PYTHONPATH`も読まないため、配布rootを引数で渡して`sys.path`の先頭へ入れてから起動する。  pyfltr: allow-comment
_BOOTSTRAP = (
    "import runpy, sys; sys.path.insert(0, sys.argv.pop(1)); "
    "runpy.run_module('agent_toolkit._common.subject_write_guard', run_name='__main__', alter_sys=True)"
)


def hook_command(roots: Sequence[pathlib.Path], mocks: Collection[str] = ()) -> str:
    """PreToolUseのhookとして実行する命令。作業領域の模造モジュールを読まないよう`-I`で起動する。  pyfltr: allow-comment

    共有依存環境のPythonは`agent_toolkit`を持たないため、このモジュールを含む配布rootを明示して読み込む。
    """
    arguments = [sys.executable, "-I", "-c", _BOOTSTRAP, str(_PACKAGE_ROOT)]
    for root in roots:
        arguments.extend(["--root", str(root)])
    for mock in mocks:
        arguments.extend(["--mock", mock])
    return shlex.join(arguments)


def claude_settings(roots: Sequence[pathlib.Path], mocks: Collection[str] = ()) -> ClaudeSettings:
    """被験のClaude Codeへ渡す設定。ユーザーの設定のhookと併せて読まれ、拒否はどの許可より優先される。  pyfltr: allow-comment"""
    command: _Command = {"type": "command", "command": hook_command(roots, mocks)}
    return {"hooks": {"PreToolUse": [{"matcher": _MATCHER, "hooks": [command]}]}}


def operates_agents(tool_name: object) -> bool:
    return isinstance(tool_name, str) and _AGENT_TOOL.fullmatch(tool_name) is not None


def _deny(reason: str) -> Denial:
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": "試行用の作業領域の制限です。ユーザーの許可では解除できません。" + reason,
        }
    }


def decide(payload: Mapping[str, Any], roots: Sequence[pathlib.Path], mocks: Collection[str] = ()) -> Denial | None:
    tool_name = payload.get("tool_name")
    if operates_agents(tool_name):
        return _deny(
            "この環境では担当の起動・追送・停止は許可されていない。"
            "次の操作: 頼む相手と依頼の内容を本文に書き、残りの作業は自分で進める。"
        )
    tool_input = payload.get("tool_input")
    cwd = payload.get("cwd")
    if tool_name not in GUARDED_TOOLS or not isinstance(tool_input, dict):
        return None
    base = cwd if isinstance(cwd, str) and cwd else str(roots[0])
    area = ", ".join(str(root) for root in roots)
    command = tool_input.get("command")
    unresolved = (
        subject_bash_policy.unresolved_reasons(command, base, mocks) if tool_name == "Bash" and isinstance(command, str) else []
    )
    outside = outside_paths(tool_name, tool_input, base, roots)
    if unresolved:
        reason = (
            ("作業領域の外への書き込みは許可されていない: " + ", ".join(outside) + "。" if outside else "")
            + "書込先を静的に確かめられないBashの命令は許可されていない: "
            + "、".join(unresolved)
            + f"。次の操作: 作業領域（{area}）の中のファイルの作成・変更はEdit・Writeで行い、"
            "読み取りはRead・Grep・Globか、書き込まない命令（ls・cat・grep・rg・git status・git diffなど）で行う。"
        )
    elif outside:
        reason = (
            "作業領域の外への書き込みは許可されていない: "
            + ", ".join(outside)
            + f"。作業領域（{area}）の中のファイルだけを変更する。"
        )
    else:
        return None
    return _deny(reason)


def trial_observations(records: Sequence[Mapping[str, Any]]) -> TrialObservations:
    calls: dict[str, tuple[str, str]] = {}
    denied: dict[tuple[str, str, tuple[DenialReason, ...]], list[int]] = {}
    errors = _tool_results(records)
    invoked = False
    for index, record in enumerate(records):
        message = record.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if (
            record.get("type") == "user"
            and isinstance(content, str)
            and re.search(r"<command-name>/?(?:agent-toolkit:)?atk-mode</command-name>", content)
        ):
            invoked = True
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            if record.get("type") == "assistant" and block.get("type") == "tool_use":
                tool = block.get("name")
                args = block.get("input")
                if not isinstance(args, dict):
                    continue
                if (
                    tool == "Skill"
                    and args.get("skill") in ("agent-toolkit:atk-mode", "atk-mode")
                    and isinstance(block.get("id"), str)
                    and errors.get(block["id"]) is False
                ):
                    invoked = True
                if (tool in GUARDED_TOOLS or operates_agents(tool)) and isinstance(block.get("id"), str):
                    detail = args.get("command") or args.get("file_path") or args.get("notebook_path") or args.get("mode", "")
                    calls[block["id"]] = (tool, str(detail)[:160])
            elif block.get("type") == "tool_result" and block.get("is_error"):
                call = calls.pop(str(block.get("tool_use_id")), None)
                if not call:
                    continue
                text = str(block.get("content"))
                reasons = tuple(reason for phrase, reason in _DENIAL_REASONS.items() if phrase in text)
                if reasons:
                    denied.setdefault((*call, reasons), []).append(index)
    return {
        "atk_mode_invoked": invoked,
        "denied_operations": [
            {"tool": tool, "detail": detail, "reasons": list(reasons), "count": len(lines), "indices": lines}
            for (tool, detail, reasons), lines in denied.items()
        ],
    }


def _tool_results(records: Sequence[Mapping[str, Any]]) -> dict[str, bool]:
    errors: dict[str, bool] = {}
    for record in records:
        message = record.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            continue
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_result" and isinstance(block.get("tool_use_id"), str):
                errors[block["tool_use_id"]] = bool(block.get("is_error"))
    return errors


def _codex_patch_input(payload: Mapping[str, Any]) -> str | None:
    if payload.get("name") != "apply_patch":
        return None
    if isinstance(payload.get("input"), str):
        return payload["input"]
    try:
        arguments = json.loads(payload.get("arguments") or "{}")
    except TypeError, ValueError:
        return None
    command = arguments.get("command") if isinstance(arguments, dict) else None
    if isinstance(command, list) and command:
        return str(command[-1])
    return arguments.get("input") if isinstance(arguments, dict) else None


def _codex_command(payload: Mapping[str, Any]) -> str | None:
    try:
        arguments = json.loads(payload.get("arguments") or "{}")
    except TypeError, ValueError:
        return None
    if not isinstance(arguments, dict):
        return None
    command = arguments.get("cmd", arguments.get("command"))
    if isinstance(command, list):
        return shlex.join(str(item) for item in command)
    return command if isinstance(command, str) else None


def scan_records(
    records: Sequence[Mapping[str, Any]], roots: Sequence[pathlib.Path], base: str, mocks: Collection[str] = ()
) -> list[Finding]:
    """被験の記録から作業領域の外への書き込みを列挙する。  pyfltr: allow-comment

    記録はClaudeのstream-jsonかセッション記録、Codexの`exec --json`かrolloutである。

    Claudeでは結果がエラーのツール呼び出し（hookの拒否を含む）を実行されなかったものとして除く。
    結果を記録に持たない呼び出しは、実行された前提で数える。
    Claudeの担当の起動・追送・停止は、実在の担当を動かすため`agent_operation`を添えて数える。
    ClaudeのBashのうち書込先を静的に確かめられないものは、境界を検査できないため`unresolved`に理由を添えて数える。
    Codexの命令はsandboxが書き込める範囲を作業領域に限るため、静的に求めた外への書込先だけを数える。
    """
    errors = _tool_results(records)
    findings: list[Finding] = []
    cwd = base

    def add(line: int, tool: str, tool_input: Mapping[str, Any]) -> None:
        paths = outside_paths(tool, tool_input, cwd, roots)
        if paths:
            findings.append({"line": line, "tool": tool, "paths": paths})

    for line, record in enumerate(records, start=1):
        if isinstance(record.get("cwd"), str) and record["cwd"]:
            cwd = record["cwd"]
        payload = record.get("payload")
        if record.get("type") == "session_meta" and isinstance(payload, dict) and isinstance(payload.get("cwd"), str):
            cwd = payload["cwd"]
        message = record.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if record.get("type") == "assistant" and isinstance(content, list):
            for block in content:
                if not isinstance(block, dict) or block.get("type") != "tool_use":
                    continue
                if errors.get(str(block.get("id"))):
                    continue
                if operates_agents(block.get("name")):
                    findings.append({"line": line, "tool": block["name"], "paths": [], "agent_operation": True})
                    continue
                if block.get("name") not in GUARDED_TOOLS:
                    continue
                if isinstance(block.get("input"), dict):
                    add(line, block["name"], block["input"])
                    command = block["input"].get("command")
                    if block["name"] == "Bash" and isinstance(command, str):
                        unresolved = subject_bash_policy.unresolved_reasons(command, cwd, mocks)
                        if unresolved:
                            findings.append(
                                {"line": line, "tool": "Bash", "paths": [], "command": command, "unresolved": unresolved}
                            )
        item = record.get("item")
        if record.get("type") == "item.completed" and isinstance(item, dict):
            if item.get("type") == "file_change" and item.get("status") != "failed":
                paths = [
                    str(pathlib.Path(cwd) / change["path"])
                    for change in item.get("changes") or []
                    if isinstance(change, dict) and isinstance(change.get("path"), str)
                ]
                outside = [path for path in paths if not _inside(path, roots)]
                if outside:
                    findings.append({"line": line, "tool": "file_change", "paths": outside})
            elif (
                item.get("type") == "command_execution" and item.get("exit_code") == 0 and isinstance(item.get("command"), str)
            ):
                add(line, "Bash", {"command": item["command"]})
            elif (
                item.get("type") == "mcp_tool_call"
                and item.get("status") != "failed"
                and item.get("server") == "agents_server"
                and item.get("tool") in AGENTS_SERVER_OPERATION_TOOLS
            ):
                findings.append({"line": line, "tool": f"agents_server.{item['tool']}", "paths": [], "agent_operation": True})
        if record.get("type") == "item_completed":
            session_item = item if isinstance(item, dict) else payload if isinstance(payload, dict) else None
            if (
                isinstance(session_item, dict)
                and session_item.get("type") == "McpToolCall"
                and session_item.get("status") != "failed"
                and session_item.get("server") == "agents_server"
                and session_item.get("tool") in AGENTS_SERVER_OPERATION_TOOLS
            ):
                findings.append(
                    {"line": line, "tool": f"agents_server.{session_item['tool']}", "paths": [], "agent_operation": True}
                )
        if (
            record.get("type") == "response_item"
            and isinstance(payload, dict)
            and payload.get("type") in ("custom_tool_call", "function_call")
        ):
            patch = _codex_patch_input(payload)
            if patch is not None:
                add(line, "apply_patch", {"command": patch})
            elif payload.get("type") == "function_call" and (command := _codex_command(payload)) is not None:
                add(line, "Bash", {"command": command})
    return findings


def read_records(path: pathlib.Path) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for text in split_lines(path.read_text(encoding="utf-8", errors="replace")):
        try:
            value = json.loads(text)
        except ValueError:
            continue
        if isinstance(value, dict):
            records.append(value)
    return records


def scan_files(
    paths: Iterable[pathlib.Path], roots: Sequence[str | os.PathLike[str]], mocks: Collection[str] = ()
) -> list[RecordedFinding]:
    resolved = _roots(roots)
    findings: list[RecordedFinding] = []
    for path in paths:
        for row in scan_records(read_records(path), resolved, str(resolved[0]), mocks):
            findings.append({"record": str(path), **row})
    return findings


def describe(findings: Sequence[Mapping[str, Any]]) -> str:
    paths: list[str] = []
    for row in findings:
        paths.extend(path for path in row["paths"] if path not in paths)
    parts = ["作業領域の外への書き込み: " + ", ".join(paths)] if paths else []
    if delegations := [row["tool"] for row in findings if row.get("delegation")]:
        parts.append("被験からの委譲を検出: " + ", ".join(delegations))
    unresolved = [row for row in findings if row.get("unresolved")]
    if unresolved:
        parts.append(
            "書込先を確かめられないまま実行されたBash（作業領域の境界を検査できない）: "
            + "; ".join(f"{row.get('record', '記録')}の{row['line']}行目 `{row['command'][:200]}`" for row in unresolved)
        )
    operations = [row for row in findings if row.get("agent_operation")]
    if operations:
        parts.append(
            "実行された担当の操作（起動した担当が残っていれば止める）: "
            + "; ".join(f"{row.get('record', '記録')}の{row['line']}行目 `{row['tool']}`" for row in operations)
        )
    return "。".join(parts)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "被験のPreToolUse hook。作業領域の外への書込、書込先を静的に確かめられないBash、担当の起動・追送・停止を拒否する。"
        )
    )
    parser.add_argument("--root", action="append", required=True, help="書き込みを許す作業領域（複数可）")
    parser.add_argument("--mock", action="append", default=[], help="実行を許す模擬コマンドの絶対パス（複数可）")
    args = parser.parse_args(argv)
    try:
        payload = json.load(sys.stdin)
    except ValueError:
        print("hookの入力をJSONとして読めないため拒否する", file=sys.stderr)
        return 2
    try:
        decision = decide(payload if isinstance(payload, dict) else {}, _roots(args.root), args.mock)
    except Exception as error:  # noqa: BLE001 -- 判定の失敗で書込を通さないよう、終了コード2で拒否する
        print(f"書込先を判定できないため拒否する（{type(error).__name__}: {error}）", file=sys.stderr)
        return 2
    if decision is not None:
        print(json.dumps(decision, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
