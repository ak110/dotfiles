"""実行レビュー担当の記録から、その担当が`atk review-table`で登録した指摘本文と照合値を求める。

採否集計（`review_adoption`）が、表の行を登録した担当へ帰属するために使う。
pyfltr: allow-comment
"""

from __future__ import annotations

import ast
import json
import posixpath
import re
import shlex
from pathlib import PurePosixPath, PureWindowsPath
from typing import Any, NamedTuple
from urllib.parse import unquote, urlsplit

from agent_toolkit._common import heredocs
from agent_toolkit._common.bash_invocations import (
    STATIC_UNKNOWN,
    BashInvocation,
    extract_bash_effects,
    is_read_predicate,
    is_unknown_word,
)
from agent_toolkit._common.json_lines import split_lines
from agent_toolkit._common.shell_segments import shell_c_argument
from agent_toolkit._common.shell_tokens import is_atk_command
from agent_toolkit._review import review_table_format

CODEX_TOOL_TYPES = frozenset({"function_call", "custom_tool_call", "local_shell_call", "web_search_call"})
# 照合値の欄は、照合値を出す前のCLIが残した記録も読めるよう省略を許す。  # pyfltr: allow-comment
_DIGEST = rf"[0-9a-f]{{{review_table_format.ISSUE_DIGEST_LENGTH}}}"
_ADD_RECEIPT_PREFIX = "成功: 指摘行を"
_RECHECK_RECEIPT_PREFIX = "成功: 再確認を記録した:"
ADD_RECEIPT = re.compile(
    rf"^{_ADD_RECEIPT_PREFIX}([1-9][0-9]*)件追加した: (.+\.tsv)"
    rf"（[0-9]+件(?:、照合値: ({_DIGEST}(?:,{_DIGEST})*))?）$",
    re.MULTILINE,
)
_CARRIED_RECEIPT = re.compile(
    rf"^{_RECHECK_RECEIPT_PREFIX} (.+\.exec-review\.tsv)（row-id ([1-9][0-9]{{0,17}})、"
    rf"再確認: ラウンド([1-9][0-9]*) (対応不十分|未対応) 行[1-9][0-9]*(?:、照合値: ({_DIGEST}))?）$",
    re.MULTILINE,
)
_RECEIPT_COMMAND = re.compile(r"\breview-table\s+(?:add|recheck)\b")
_RECHECK_DONE_RECEIPT = re.compile(
    rf"{_RECHECK_RECEIPT_PREFIX} (.+\.exec-review\.tsv)（row-id ([1-9][0-9]*)、再確認: ラウンド([1-9][0-9]*) 完了）"
)
_VALIDATE_RECEIPT = re.compile(r"成功: (?:構造|応答欄を含めて)を?検証した: (.+\.exec-review\.tsv)（[0-9]+件）")


def successful_output(value: object) -> str:
    items = value if isinstance(value, list) else [value]
    for item in items:
        raw = item.get("text") if isinstance(item, dict) else item
        try:
            result = json.loads(raw) if isinstance(raw, str) else None
        except ValueError, RecursionError:
            continue
        if not isinstance(result, dict):
            continue
        code = result.get("exit_code")
        if isinstance(code, int) and not isinstance(code, bool) and code == 0 and isinstance(result.get("output"), str):
            return result["output"]
    return ""


def _absolute_path(value: str) -> str | None:
    if STATIC_UNKNOWN in value or is_unknown_word(value):
        return None
    if PureWindowsPath(value).is_absolute():
        return PureWindowsPath(value).as_posix()
    return PurePosixPath(value).as_posix() if value.startswith("/") else None


def _invalidate_file_write(files: dict[str, str], path: str | None, *, posix: bool = False) -> None:
    if path is None:
        files.clear()
        return

    def alias(value: str) -> str:
        normalized = posixpath.normpath(value)
        return "/" + normalized.lstrip("/") if posix and normalized.startswith("/") else normalized

    # 見かけ上同じ場所は書込証拠の失効だけに使い、本文を取得する鍵には使わない。  # pyfltr: allow-comment
    key = alias(path)
    for previous in tuple(files):
        if alias(previous) == key:
            del files[previous]


def _python_value(node: ast.AST, names: dict[str, Any], argv: list[str]) -> Any:
    match node:
        case ast.Constant(value=str() | int() as value):
            return value
        case ast.Name(id=name) if name in names:
            return names[name]
        case ast.List(elts=items):
            return [_python_value(item, names, argv) for item in items]
        case ast.Dict(keys=keys, values=values) if all(
            isinstance(key, ast.Constant) and isinstance(key.value, str) for key in keys
        ):
            return {
                key.value: _python_value(value, names, argv)
                for key, value in zip(keys, values, strict=True)
                if isinstance(key, ast.Constant)
            }
        case ast.Call(func=ast.Name(id="dict"), args=[], keywords=items) if all(item.arg is not None for item in items):
            return {item.arg: _python_value(item.value, names, argv) for item in items}
        case ast.JoinedStr(values=parts):
            return "".join(str(_python_value(part, names, argv)) for part in parts)
        case ast.FormattedValue(value=ast.Name(id=name), conversion=-1, format_spec=None) if name in names and isinstance(
            names[name], (str, PurePosixPath)
        ):
            return names[name]
        case ast.Subscript(
            value=ast.Attribute(value=ast.Name(id="sys"), attr="argv"), slice=ast.Constant(value=int() as index)
        ):
            return argv[index]
        case ast.Call(func=ast.Name(id="Path"), args=[argument], keywords=[]):
            return PurePosixPath(_python_value(argument, names, argv))
        case ast.Call(
            func=ast.Name(id="map"),
            args=[
                ast.Attribute(value=ast.Name(id="pathlib"), attr="Path"),
                ast.Subscript(
                    value=ast.Attribute(value=ast.Name(id="sys"), attr="argv"),
                    slice=ast.Slice(lower=ast.Constant(value=1), upper=None, step=None),
                ),
            ],
            keywords=[],
        ):
            return tuple(map(PurePosixPath, argv[1:]))
        case ast.BinOp(left=left, op=ast.Div(), right=right):
            parent, child = (_python_value(arg, names, argv) for arg in (left, right))
            if isinstance(parent, PurePosixPath) and isinstance(child, str):
                return parent / child
    raise ValueError


def _python_items_file(source: str, argv: list[str]) -> tuple[str, str] | None:
    # 記録されたPythonを実行せず、引数とリテラルで構成したJSONの書込だけを確定する。  # pyfltr: allow-comment
    try:
        module = ast.parse(source)
        names: dict[str, Any] = {}
        for node in module.body[:-1]:
            match node:
                case ast.Import(names=imports) if all(
                    alias.name in {"json", "pathlib", "sys"} and alias.asname is None for alias in imports
                ):
                    pass
                case ast.ImportFrom(module="pathlib", names=[ast.alias(name="Path", asname=None)], level=0):
                    pass
                case ast.Assign(targets=[ast.Name(id=name)], value=value) if name not in {
                    "json",
                    "pathlib",
                    "sys",
                    "Path",
                    "map",
                    "dict",
                }:
                    names[name] = _python_value(value, names, argv)
                case ast.Assign(targets=[ast.Tuple(elts=targets)], value=value) if all(
                    isinstance(target, ast.Name) and target.id not in {"json", "pathlib", "sys", "Path", "map", "dict"}
                    for target in targets
                ):
                    for target, item in zip(targets, _python_value(value, names, argv), strict=True):
                        if isinstance(target, ast.Name):
                            names[target.id] = item
                case _:
                    return None
        match module.body[-1]:
            case ast.Expr(value=ast.Call(func=ast.Attribute(value=target, attr="write_text"), args=[argument], keywords=[])):
                value = (
                    argument.left
                    if isinstance(argument, ast.BinOp)
                    and isinstance(argument.op, ast.Add)
                    and isinstance(argument.right, ast.Constant)
                    and argument.right.value == "\n"
                    else argument
                )
                match value:
                    case ast.Call(
                        func=ast.Attribute(value=ast.Name(id="json"), attr="dumps"), args=[items], keywords=options
                    ) if all(
                        option.arg in {"ensure_ascii", "indent"} and isinstance(option.value, ast.Constant)
                        for option in options
                    ):
                        path = _absolute_path(str(_python_value(target, names, argv)))
                        data = _python_value(items, names, argv)
                        if path is not None and isinstance(data, list):
                            return path, json.dumps(data, ensure_ascii=False)
    except IndexError, TypeError, ValueError, SyntaxError, RecursionError:
        pass
    return None


def _literal_writes(command: str, effects: list[BashInvocation]) -> dict[int, tuple[str, str]]:
    bodies = heredocs.heredoc_bodies(command)
    inline = [index for index, effect in enumerate(effects) if effect.inline_input]
    if len(inline) != len(bodies) or "<<<" in heredocs.mask_heredoc_bodies(command):
        return {}
    writes: dict[int, tuple[str, str]] = {}
    for index, body in zip(inline, bodies, strict=True):
        effect = effects[index]
        tokens, stdout = effect.variable_tokens, effect.variable_outputs[0]
        head = command[command.rfind("\n", 0, body.start - 1) + 1 : body.start]
        if (
            body.expands
            or not effect.assignments_definite
            or body.end == body.terminator_end
            or "<<-" in head
            or effect.cwd_scope
            or effect.background
            or effect.captured
        ):
            continue
        content = command[body.start : body.end]
        if tokens == ("cat",) and isinstance(stdout, str) and (path := _absolute_path(stdout)) and ">>" not in head:
            writes[index] = path, content
        elif (
            len(tokens) >= 3
            and re.fullmatch(r"python(?:3(?:\.\d+)?)?", PurePosixPath(tokens[0]).name)
            and tokens[1] == "-"
            and all(_absolute_path(arg) for arg in tokens[2:])
            and (result := _python_items_file(content, list(tokens[1:])))
        ):
            writes[index] = result
    return writes


def _review_options(args: tuple[str, ...]) -> dict[str, str]:
    options: dict[str, str] = {}
    cursor = 0
    while cursor < len(args):
        key, equals, value = args[cursor].partition("=")
        cursor += 1
        if not key.startswith("--") or key in options:
            return {}
        if not equals:
            if cursor == len(args) or args[cursor].startswith("--"):
                return {}
            value = args[cursor]
            cursor += 1
        options[key] = value
    return options


def _add_bodies(options: dict[str, str], files: dict[str, str], count: str) -> list[str]:
    if options.get("--track") != "exec-review":
        return []
    if "--items-file" not in options:
        issue = files.get(_absolute_path(options.get("--issue-file", "")) or "")
        return [issue] if issue is not None and count == "1" else []
    try:
        items = json.loads(files.get(_absolute_path(options["--items-file"]) or "", ""))
    except ValueError, RecursionError:
        return []
    if not isinstance(items, list) or str(len(items)) != count:
        return []
    if all(isinstance(item, dict) and isinstance(item.get("issue"), str) for item in items):
        return [item["issue"] for item in items]
    return []


def _read_only_command(tokens: tuple[str, ...]) -> bool:
    match tokens:
        case ("cat" | "cmp" | "cut" | "printf" | "realpath" | "set" | "test" | "wc" | "[" | ":", *_):
            return True
        case ("sed", "-n", expression, *_) if re.fullmatch(r"[0-9]+(?:,[0-9]+)?p", expression):
            return True
        case ("git", "diff", *args):
            return not any(arg.startswith(("--output", "--ext-diff")) for arg in args)
        case _:
            return is_read_predicate(tokens)


def _expected_receipt(action: str, table: str, args: tuple[str, ...], line: str) -> bool:
    if action == "add":
        return bool((match := ADD_RECEIPT.fullmatch(line)) and _absolute_path(match[2]) == table)
    if action == "recheck":
        options = _review_options(args)
        if match := _CARRIED_RECEIPT.fullmatch(line):
            verdict = match[4]
        else:
            match = _RECHECK_DONE_RECEIPT.fullmatch(line)
            verdict = review_table_format.RECHECK_DONE
        return bool(
            match
            and _absolute_path(match[1]) == table
            and match[2] == options.get("--row-id")
            and match[3] == options.get("--round")
            and verdict == options.get("--verdict")
        )
    if action == "validate":
        return bool((match := _VALIDATE_RECEIPT.fullmatch(line)) and _absolute_path(match[1]) == table)
    if action != "show" or _review_options(args).get("--format") != "summary":
        return False
    try:
        summary = json.loads(line)
    except ValueError, RecursionError:
        return False
    return (
        isinstance(summary, dict)
        and summary.get("track") == "exec-review"
        and {"round", "total_count", "unanswered_count", "answered_count"} <= summary.keys()
    )


class _ProvenPrefix(NamedTuple):
    stop: int
    receipts: dict[int, str]


def _proven_prefix(effects: list[BashInvocation], writes: dict[int, tuple[str, str]], output: str) -> _ProvenPrefix | None:
    lines = iter(output.splitlines())
    receipts: dict[int, str] = {}
    errexit = False
    for index, effect in enumerate(effects):
        tokens = effect.variable_tokens
        stdout, stderr = effect.variable_outputs
        if not tokens and effect.standalone_assignments and effect.assignments_definite and (stdout, stderr) == (1, 2):
            continue
        if effect.background or effect.captured or effect.cwd_scope or stderr != 2 or not tokens:
            return None
        if tokens in {("set", "-e"), ("set", "-eu"), ("set", "-euo", "pipefail")} and stdout == 1:
            errexit = True
            continue
        if index in writes and ((tokens == ("cat",) and isinstance(stdout, str)) or errexit and stdout == 1):
            continue
        if tokens[0] == "printf" and isinstance(stdout, str) and _absolute_path(stdout) and not effect.inline_input:
            continue
        if len(tokens) < 4 or tokens[1] != "review-table" or not is_atk_command(tokens) or stdout != 1:
            return None
        action, table = tokens[2], _absolute_path(tokens[3])
        line = next(lines, "")
        if table is None or not _expected_receipt(action, table, tokens[4:], line):
            return None
        if action in {"add", "recheck"}:
            receipts[index] = line
        if action == "show":
            # ここから後の出力は書込の成功も登録の受領も保証しない。  # pyfltr: allow-comment
            return _ProvenPrefix(index + 1, receipts)
    return _ProvenPrefix(len(effects), receipts) if next(lines, None) is None else None


def _registered_command_issues(command: str, cwd: str, output: str, files: dict[str, str]) -> set[str]:
    unc_cwd = cwd.startswith("\\\\")
    if cwd.startswith("file:"):
        try:
            uri = urlsplit(cwd)
        except ValueError:
            files.clear()
            return set()
        unc_cwd = bool(uri.netloc)
        cwd = unquote(uri.path) if not (uri.netloc or uri.query or uri.fragment) else ""
    if cwd.startswith("/"):
        # CommandExecutionのcwdを使い、記録中のパスを現環境で解決しない。  # pyfltr: allow-comment
        head, separator, tail = command.partition("\n")
        head = re.sub(
            r'(^|;\s*)([A-Za-z_][A-Za-z_0-9]*=)\$\((?:realpath \.\.|dirname "\$PWD")\)(?=[; \t]|$)',
            lambda match: match[1] + match[2] + shlex.quote(str(PurePosixPath(cwd).parent)),
            head,
        )
        command = f"PWD={shlex.quote(cwd)}\n{head}{separator}{tail}"
    effects = extract_bash_effects(command)
    if not effects:
        files.clear()
    writes = _literal_writes(command, effects)
    proven = _proven_prefix(effects, writes, output)
    posix = not unc_cwd and re.match(r"^/?[A-Za-z]:", cwd) is None
    found: dict[tuple[str, ...], list[str]] = {}
    ambiguous: set[tuple[str, ...]] = set()
    for index, effect in enumerate(effects):
        tokens = effect.variable_tokens
        for target in effect.variable_outputs:
            if isinstance(target, str):
                _invalidate_file_write(files, _absolute_path(target), posix=posix)
        if index in writes:
            path, content = writes[index]
            _invalidate_file_write(files, path, posix=posix)
            if proven is not None and index < proven.stop:
                files[path] = content
        if not tokens:
            continue
        if len(tokens) < 4 or tokens[1] != "review-table" or not is_atk_command(tokens):
            if index not in writes and not _read_only_command(tokens):
                files.clear()
            continue
        if effect.cwd_scope or effect.background or effect.captured:
            files.clear()
            continue
        action, raw = tokens[2], tokens[3]
        table = _absolute_path(raw)
        if table is None or not table.endswith(".exec-review.tsv"):
            continue
        options = _review_options(tokens[4:])
        bodies: list[str] = []
        key = (action, table)
        receipt = proven.receipts.get(index, "") if proven is not None else ""
        if action == "add" and (added := ADD_RECEIPT.fullmatch(receipt)):
            bodies = _add_bodies(options, files, added[1])
        elif action == "recheck":
            key = (*key, *(options.get(arg, "") for arg in ("--row-id", "--round", "--verdict")))
            if carried := _CARRIED_RECEIPT.fullmatch(receipt):
                path = _absolute_path(options.get("--issue-file", ""))
                if path is not None and path in files:
                    bodies = [review_table_format.carried_issue(files[path], int(carried[2]))]
        if key in found:
            ambiguous.add(key)
        found[key] = bodies
    return {
        key
        for registration, bodies in found.items()
        if registration not in ambiguous
        for body in bodies
        if (key := review_table_format.issue_key(body))
    }


def _command_input(value: object) -> str:
    if isinstance(value, list) and all(isinstance(arg, str) for arg in value):
        return shell_c_argument(value) or shlex.join(value)
    return value if isinstance(value, str) else ""


def _completed_item(line: str) -> dict[str, Any] | None:
    if '"item_completed"' not in line or not any(kind in line for kind in ('"CommandExecution"', '"FileChange"')):
        return None
    try:
        entry = json.loads(line)
    except ValueError, RecursionError:
        return None
    event = entry.get("payload") if isinstance(entry, dict) and entry.get("type") == "event_msg" else None
    item = event.get("item") if isinstance(event, dict) and event.get("type") == "item_completed" else None
    return item if isinstance(item, dict) else None


def _last_possible_issue_receipt(lines: list[str]) -> int:
    for index in range(len(lines) - 1, -1, -1):
        item = _completed_item(lines[index])
        if not item or item.get("type") != "CommandExecution" or item.get("status") != "completed":
            continue
        output = item.get("aggregated_output")
        if isinstance(output, str) and (_ADD_RECEIPT_PREFIX in output or _RECHECK_RECEIPT_PREFIX in output):
            return index
    return -1


def registered_issues(text: str) -> set[str]:
    if "review-table" not in text:
        return set()
    lines = split_lines(text)
    # 最後の登録候補より後の操作は、収集済みの本文を変えず、次の登録にも使われない。  # pyfltr: allow-comment
    last = _last_possible_issue_receipt(lines)
    if last < 0:
        return set()
    files: dict[str, str] = {}
    issues: set[str] = set()
    for line in lines[: last + 1]:
        if (item := _completed_item(line)) is None:
            continue
        if item.get("status") != "completed":
            files.clear()
            continue
        if item.get("type") == "FileChange" and isinstance(changes := item.get("changes"), dict):
            for raw, value in changes.items():
                path = _absolute_path(raw)
                _invalidate_file_write(files, path, posix=raw.startswith("/"))
                if (
                    path is not None
                    and isinstance(value, dict)
                    and value.get("type") == "add"
                    and isinstance(body := value.get("content"), str)
                ):
                    files[path] = body
        elif item.get("type") == "CommandExecution":
            output, cwd, code = (item.get(key) for key in ("aggregated_output", "cwd", "exit_code"))
            command = _command_input(item.get("command"))
            if (
                not isinstance(output, str)
                or not isinstance(cwd, str)
                or not isinstance(code, int)
                or isinstance(code, bool)
                or code != 0
            ):
                files.clear()
                continue
            if command and ("review-table" in command or files or "<<" in command):
                issues.update(_registered_command_issues(command, cwd, output, files))
    return issues


def _draft_add_matches(command: str, table: str) -> bool:
    adds = [
        tokens
        for effect in extract_bash_effects(command)
        if (tokens := effect.variable_tokens)[1:3] == ("review-table", "add") and is_atk_command(tokens)
    ]
    if len(adds) != 1 or len(adds[0]) < 4 or _review_options(adds[0][4:]).get("--track") != "exec-review":
        return False
    target = adds[0][3]
    if absolute := _absolute_path(target):
        return absolute == _absolute_path(table)
    return PureWindowsPath(target).name == PureWindowsPath(table).name


def _receipt_digests_in(command: str, output: str) -> set[str]:
    if not _RECEIPT_COMMAND.search(command):
        return set()
    digests: set[str] = set()
    for line in output.splitlines():
        if added := ADD_RECEIPT.fullmatch(line):
            if added[3] and (added[2].endswith(".exec-review.tsv") or _draft_add_matches(command, added[2])):
                digests.update(added[3].split(","))
        elif carried := _CARRIED_RECEIPT.fullmatch(line):
            digests.add(carried[5] or "")
    digests.discard("")
    return digests


def _claude_tool_output(block: dict[str, Any]) -> str:
    content = block.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(item["text"] for item in content if isinstance(item, dict) and isinstance(item.get("text"), str))
    return ""


def receipt_digests(text: str) -> set[str]:
    """成功したCLIの受領行から、登録した指摘本文の照合値を集める。

    受領行はCLI自身の出力なので、本文を変数展開・任意のスクリプト・登録前の書き換えで作った記録でも登録の事実と本文を結び付けられる。
    pyfltr: allow-comment
    """
    if "review-table" not in text:
        return set()
    digests: set[str] = set()
    calls: dict[str, str] = {}
    for line in split_lines(text):
        if "review-table" not in line and ".tsv" not in line:
            continue
        try:
            entry = json.loads(line)
        except ValueError, RecursionError:
            continue
        if not isinstance(entry, dict):
            continue
        payload = entry.get("payload")
        message = entry.get("message")
        if entry.get("type") == "event_msg" and isinstance(payload, dict) and payload.get("type") == "item_completed":
            item = payload.get("item")
            if (
                isinstance(item, dict)
                and item.get("type") == "CommandExecution"
                and item.get("status") == "completed"
                and type(item.get("exit_code")) is int
                and item["exit_code"] == 0
                and isinstance(output := item.get("aggregated_output"), str)
            ):
                digests |= _receipt_digests_in(_command_input(item.get("command")), output)
        elif entry.get("type") == "response_item" and isinstance(payload, dict) and isinstance(payload.get("call_id"), str):
            if payload.get("type") in CODEX_TOOL_TYPES and isinstance(
                command := payload.get("input", payload.get("arguments")), str
            ):
                calls[payload["call_id"]] = command
            elif payload.get("type") in {"custom_tool_call_output", "function_call_output"} and payload["call_id"] in calls:
                digests |= _receipt_digests_in(calls.pop(payload["call_id"]), successful_output(payload.get("output")))
        elif (
            entry.get("type") in {"assistant", "user"}
            and isinstance(message, dict)
            and isinstance(message.get("content"), list)
        ):
            for block in message["content"]:
                if not isinstance(block, dict):
                    continue
                if (
                    block.get("type") == "tool_use"
                    and isinstance(block.get("id"), str)
                    and isinstance(tool_input := block.get("input"), dict)
                    and isinstance(command := tool_input.get("command"), str)
                ):
                    calls[block["id"]] = command
                elif (
                    block.get("type") == "tool_result"
                    and block.get("tool_use_id") in calls
                    and block.get("is_error") is not True
                ):
                    digests |= _receipt_digests_in(calls.pop(block["tool_use_id"]), _claude_tool_output(block))
    return digests
