import collections
import datetime
import json
import re
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

from agent_toolkit._common import renamed_fields
from agent_toolkit._common.codex_execution_inputs import command_input_observations
from agent_toolkit._common.json_lines import split_lines
from agent_toolkit._common.shell_segments import ExecutionSegment, extract_execution_pipelines
from agent_toolkit._common.shell_tokens import is_atk_command, redirection_kind, strip_redirections
from session_evidence_candidates_wi import _ADHOC_SHELL_TOOLS
from session_evidence_extract import _CollectedRecord, _parse_timestamp, _record_timestamp
from session_evidence_tool_calls_records import _record_tool_calls, _recorded_input, _recorded_result

_RESULT_FILE = re.compile(rf"(?m)^({'|'.join(renamed_fields.REVIEW_RESULT_FILE_LABELS)}): (.+)$")
_CELL_TOKEN = re.compile(
    r'//[^\n]*|/\*[\s\S]*?(?:\*/|$)|"(?:\\[\s\S]|[^"\\])*"|'
    r"'(?:\\[\s\S]|[^'\\])*'|`(?:\\[\s\S]|[^`\\])*`|&&|\|\||\?\?|=>|[$\w]+|[^\s]"
)


_CELL_REGEXP = re.compile(r"/(?:\\[^\n]|\[(?:\\[^\n]|[^\]\n\\])*\]|[^/\[\n\\])+/[a-zA-Z]*")
_REGEXP_CONTEXT = frozenset({"=", "(", ":", "{", ",", "[", "!", "?", ";", "return", "=>", ">", "&&", "||", "??"})


def _cell_tokens(source: str) -> list[str]:
    tokens: list[str] = []
    offset = 0
    while match := _CELL_TOKEN.search(source, offset):
        token = match[0]
        offset = match.end()
        if token.startswith(("//", "/*")):
            continue
        if (
            token == "/"
            and (not tokens or tokens[-1] in _REGEXP_CONTEXT)
            and (literal := _CELL_REGEXP.match(source, match.start()))
        ):
            token, offset = literal[0], literal.end()
        tokens.append(token)
    return tokens


def _cell_object_fields(tokens: list[str]) -> tuple[dict[str, list[str]], bool]:
    if not tokens or tokens[0] != "{":
        return {}, True
    uncertain = False
    fields: dict[str, list[str]] = {}
    depth = 0
    start = 1
    for idx, token in enumerate(tokens[1:], 1):
        if depth == 0 and token in {",", "}"}:
            field = tokens[start:idx]
            if len(field) >= 3 and field[1] == ":":
                fields[field[0].strip("\"'")] = field[2:]
            elif field:
                uncertain = True
            if token == "}":
                return fields, uncertain or idx != len(tokens) - 1
            start = idx + 1
        depth += (token in {"{", "(", "["}) - (token in {"}", ")", "]"})
    return fields, True


def _result_text(value: Any, depth: int = 0) -> str:
    if depth > 32:
        return ""
    if isinstance(value, str):
        try:
            decoded, _ = json.JSONDecoder().raw_decode(value[value.index("{") :])
        except ValueError, RecursionError:
            return value
        return _result_text(decoded, depth + 1) or value
    if isinstance(value, list):
        return "\n".join(_result_text(item, depth + 1) for item in value)
    if isinstance(value, dict):
        return "\n".join(
            _result_text(value[key], depth + 1) for key in ("output", "content", "text", "agent_message") if key in value
        )
    return ""


def _ci_result_text(raw: str) -> str:
    try:
        event = json.loads(raw)
    except ValueError, RecursionError:
        return _result_text(raw)
    if isinstance(event, dict) and event.get("type") == "CommandExecution":
        output = event.get("aggregated_output")
        if isinstance(output, str):
            if output.lstrip().startswith('"'):
                try:
                    decoded = json.loads(output)
                except ValueError, RecursionError:
                    pass
                else:
                    if isinstance(decoded, str):
                        output = decoded
            return _result_text(output)
    return _result_text(raw)


def _shown_run(value: str, depth: int = 0) -> dict[str, Any] | None:
    if depth > 32:
        return None
    try:
        decoded, _ = json.JSONDecoder().raw_decode(value[value.index("{") :])
    except ValueError, RecursionError:
        return None
    if not isinstance(decoded, dict):
        return None
    if decoded.get("kind") == "meta" and isinstance(decoded.get("run_id"), str) and isinstance(decoded.get("argv"), list):
        try:
            rows = [json.loads(line) for line in split_lines(value) if line.strip().startswith("{")]
        except ValueError, RecursionError:
            return None
        return {
            "run_id": decoded["run_id"],
            "meta": decoded,
            "commands": [row for row in rows if isinstance(row, dict) and row.get("kind") == "command"],
        }
    if (
        isinstance(decoded.get("run_id"), str)
        and isinstance(decoded.get("meta"), dict)
        and isinstance(decoded.get("commands"), list)
    ):
        return decoded
    for key in ("output", "text"):
        if isinstance(decoded.get(key), str) and (found := _shown_run(decoded[key], depth + 1)) is not None:
            return found
    return None


def _review_bodies(body: str) -> list[tuple[str | None, str]]:
    parts = re.split(r"(?m)^本文開始: session_id=(\S+)\r?\n", body)
    return [
        (None, parts[0]),
        *[(parts[index], parts[index + 1].split("\n本文終了:", 1)[0]) for index in range(1, len(parts), 2)],
    ]


def _review_result(body: str) -> tuple[str, list[str]]:
    missing: list[str] = []
    seen_label: dict[str, str] = {}

    def read_result_file(match: re.Match[str]) -> str:
        value = match[2].strip()
        # 改名の前後の両方の見出しで同じファイルを示した返却を、2回数えない。  pyfltr: allow-comment
        if match[1] != seen_label.setdefault(value, match[1]):
            return ""
        path = Path(value)
        if path.is_absolute() and path.suffix == ".md":
            try:
                return path.read_text(encoding="utf-8")
            except OSError, UnicodeError:
                pass
        missing.append(value)
        return ""

    return _RESULT_FILE.sub(read_result_file, body), missing


def _condition_outcome(tail: str, findings: int) -> str:
    statuses = re.findall(r"(?m)^(?:\S+ )?(?:完成条件\d+|原文要求\d+「.+」): (達成|未達|根拠不足)(?: — 根拠:.*)?$", tail)
    return "failure" if findings or "未達" in statuses else "unknown" if not statuses or "根拠不足" in statuses else "success"


def _run_outcome(shown: dict[str, Any]) -> str:
    results = shown["commands"]
    expected = shown["meta"].get("commands")
    exit_code = shown["meta"].get("exit_code")
    if (
        not isinstance(expected, list)
        or not expected
        or not all(isinstance(name, str) for name in expected)
        or not isinstance(exit_code, int)
        or isinstance(exit_code, bool)
        or any(
            not isinstance(row, dict)
            or not isinstance(row.get("command"), str)
            or not isinstance(row.get("status"), str)
            or row.get("status") not in {"succeeded", "failed", "skipped", "formatted", "warning"}
            for row in results
        )
        or {row["command"] for row in results} != set(expected)
    ):
        return "unknown"
    pytest_results = [row for row in results if row["command"] == "pytest"]
    if not pytest_results:
        return "unknown"
    if exit_code == 0 and all(row["status"] == "skipped" for row in pytest_results):
        return "not-performed"
    return (
        "success"
        if exit_code == 0
        and all(row["status"] == "succeeded" for row in pytest_results)
        and all(row["status"] in {"succeeded", "skipped"} for row in results)
        else "failure"
    )


_CI_RESULT_LINE = re.compile(r"(?m)^([^\n:]+): completed/(success|failure|timed_out|cancelled|skipped) (https?://\S+)")
_CI_WRITTEN_BASELINE = re.compile(r"(?m)^\[wait_ci\] baseline保存: (.+) \(0件\)\s*$")


def _ci_argument(command: str, name: str) -> str | None:
    pattern = rf"""(?<!\S)--{name}(?:[ =]+)(?:"([^"]+)"|'([^']+)'|([^\s;&|"'`]+))"""
    matches = [next(part for part in match.groups() if part is not None) for match in re.finditer(pattern, command)]
    if len(matches) == 1 and not any(char in matches[0] for char in "$%{}\\"):
        return matches[0]
    return None


def _ci_repository(value: str) -> str:
    normalized = re.sub(r"(?i)^(?:https?://|ssh://)", "", value)
    if match := re.fullmatch(r"[^@/]+@([^:/]+)[:/](.+)", normalized):
        normalized = f"{match[1]}/{match[2]}"
    return normalized.rstrip("/").removesuffix(".git").casefold()


def _ci_checkout(entries: dict[int, dict[str, Any]]) -> tuple[str, str, str] | None:
    scopes: set[tuple[str, str, str]] = set()
    for entry in entries.values():
        if entry.get("type") != "session_meta" or not isinstance(payload := entry.get("payload"), dict):
            continue
        git = payload.get("git")
        root = payload.get("cwd")
        if not isinstance(git, dict) or not isinstance(root, str) or not root:
            continue
        branch, remote = git.get("branch"), git.get("repository_url")
        if not isinstance(branch, str) or branch in {"", "HEAD"} or not isinstance(remote, str):
            continue
        name = _ci_repository(remote)
        if not re.fullmatch(r"[^/\s]+/[^/\s]+(?:/[^/\s]+)+", name):
            continue
        ref = branch if branch.startswith("refs/heads/") else f"refs/heads/{branch}"
        scopes.add((root, name, ref))
    return next(iter(scopes)) if len(scopes) == 1 else None


_CI_START_OPERATIONS = frozenset({"start", "start_submit", "start_status"})
_CI_WAIT_TOOLS = _ADHOC_SHELL_TOOLS | {"commandexecution", "powershell"}


_CI_SILENT_COMMANDS = frozenset({"cd"})
_CI_COUNT_OPTION = re.compile(r"-(?:[nc][+-]?\d+|\d+|-(?:lines|bytes)=[+-]?\d+)")
_CI_GREP_FLAGS = frozenset("EFGPchHiInoqsvwxyz")
_CI_GREP_COUNTS = frozenset({"-m", "-A", "-B", "-C"})


def _ci_wait_segment(segment: ExecutionSegment) -> bool:
    return segment.resolved and is_atk_command(segment.tokens) and segment.tokens[1:3] == ("run-script", "wait-ci")


def _ci_stdin_filter(segment: ExecutionSegment) -> bool:
    if (
        not segment.resolved
        or not segment.tokens
        or any(redirection_kind(token) is not None and "<" in token for token in segment.tokens)
    ):
        return False
    name, *arguments = strip_redirections(segment.tokens)
    if name == "tee":
        return True
    if name in {"head", "tail"}:
        index = 0
        while index < len(arguments):
            if (
                arguments[index] in {"-n", "-c"}
                and index + 1 < len(arguments)
                and re.fullmatch(r"[+-]?\d+", arguments[index + 1])
            ):
                index += 2
            elif _CI_COUNT_OPTION.fullmatch(arguments[index]):
                index += 1
            else:
                return arguments[index:] == ["--"]
        return True
    if name != "grep":
        return False
    positionals = 0
    patterns = 0
    ended = False
    index = 0
    while index < len(arguments):
        argument = arguments[index]
        if ended or argument == "-" or not argument.startswith("-"):
            positionals += 1
        elif argument == "--":
            ended = True
        elif argument in _CI_GREP_COUNTS and index + 1 < len(arguments) and arguments[index + 1].isdigit():
            index += 1
        elif argument == "-e" and index + 1 < len(arguments):
            patterns += 1
            index += 1
        elif argument.startswith("--") or not set(argument[1:]) <= _CI_GREP_FLAGS:
            return False
        index += 1
    return positionals == (0 if patterns else 1)


def _ci_silent(segment: ExecutionSegment) -> bool:
    return segment.resolved and segment.tokens[:1] != () and segment.tokens[0] in _CI_SILENT_COMMANDS


def _ci_wait_call(tool: str, text: str) -> bool:
    """結果全体が待機の出力だと確かめられる呼び出しだけを真とする。 pyfltr: allow-comment

    待機と表示を連結した呼び出しは結果の行の出所を区別できないため、帰属不明の欠測として残す。
    Codexのセルは内側の実行ごとの記録を別に持つため、実行が1つのセルに限る。
    待機の後段は、引数から標準入力だけを読むと確定する形（`cd`以外の区間はtee、数値指定だけのhead・tail、パターン1つのgrep）に限る。
    実引数を補間した実行は、テンプレートの固定部分で待機かを確かめる。
    """
    leaf = tool.casefold().rsplit("__", 1)[-1].rsplit(".", 1)[-1]
    if leaf not in _CI_WAIT_TOOLS or "wait" not in text:
        return False
    observations = command_input_observations(tool, text)
    if len(observations) != 1:
        return False
    command = observations[0]["command"] or observations[0].get("command_template")
    if command is None:
        return False
    waits = 0
    for pipeline in extract_execution_pipelines(command):
        if _ci_wait_segment(pipeline[0]):
            waits += 1
            if not all(_ci_stdin_filter(segment) for segment in pipeline[1:]):
                return False
        elif not all(_ci_silent(segment) for segment in pipeline):
            return False
    return waits == 1


def _ci_literal(value: str) -> str | None:
    if value.startswith('"'):
        try:
            decoded = json.loads(value)
        except ValueError:
            return None
        return decoded if isinstance(decoded, str) else None
    if value.startswith(("'", "`")) and "\\" not in value and "${" not in value:
        return value[1:-1]
    return None


def _ci_cell_fields(tokens: list[str], depth: int = 0) -> dict[str, Any]:
    if depth > 2:
        return {}
    fields, dynamic = _cell_object_fields(tokens)
    if dynamic:
        return {}
    result: dict[str, Any] = {}
    for key, value in fields.items():
        key = key.replace(r"\u8a08\u753b", "計画")
        if key in {"arguments", "extra_params"}:
            result[key] = _ci_cell_fields(value, depth + 1)
        elif key in {"subagent_md_path", "request_id", "計画"} and len(value) == 1:
            result[key] = _ci_literal(value[0])
    return result


def _ci_launch_input(tool: str, command: str, inputs: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
    prefix = "mcp__agents_server__"
    if tool.startswith(prefix) and (operation := tool.removeprefix(prefix)) in _CI_START_OPERATIONS:
        return operation, inputs
    if tool.rsplit(".", 1)[-1] == "exec" and prefix in command:
        tokens = _cell_tokens(command)
        locations = [index for index, token in enumerate(tokens) if token == "tools"]
        if len(locations) != 1:
            return None
        index = locations[0]
        attribute = tokens[index + 1 : index + 4]
        if (
            len(attribute) == 3
            and attribute[0] == "."
            and attribute[1].startswith(prefix)
            and (operation := attribute[1].removeprefix(prefix)) in _CI_START_OPERATIONS
            and attribute[2] == "("
        ):
            depth = 1
            for end in range(index + 4, len(tokens)):
                depth += (tokens[end] == "(") - (tokens[end] == ")")
                if depth == 0:
                    return operation, _ci_cell_fields(tokens[index + 4 : end])
    if command.startswith("agents_server ") and (
        call := re.fullmatch(r"agents_server (start|start_submit|start_status) (\{.*\})", command)
    ):
        try:
            args = json.loads(call[2])
        except ValueError:
            return None
        if isinstance(args, dict):
            return call[1], args
    return None


def _ci_review_launch_table(inputs: dict[str, Any]) -> str | None:
    role, extra = inputs.get("subagent_md_path"), inputs.get("extra_params")
    if not isinstance(role, str) or re.split(r"[/\\]", role)[-1] not in {"exec-review", "exec-review.subagent.md"}:
        return None
    plan = extra.get("計画") if isinstance(extra, dict) else None
    if isinstance(plan, str) and plan.endswith(".md"):
        for path in (PurePosixPath(plan), PureWindowsPath(plan)):
            if path.is_absolute():
                return f"{path.stem}.exec-review.tsv"
    return None


def _ci_child_checkouts(collected: list[_CollectedRecord]) -> dict[str, set[tuple[str | None, tuple[str, str, str]]]]:
    evidence: dict[str, set[tuple[str | None, tuple[str, str, str]]]] = collections.defaultdict(set)
    for item in collected:
        session = item.record_id.partition(":")[2]
        if (
            item.role != "main"
            and re.fullmatch(r"[0-9a-f-]{36}", session)
            and (checkout := _ci_checkout({record.line: record.entry for record in item.records})) is not None
        ):
            evidence[session].add((item.source_record, checkout))
    return evidence


def _ci_ref(value: str) -> str:
    return value if value.startswith("refs/") else f"refs/heads/{value}"


def _ci_sha(value: str | None) -> str | None:
    return value.lower() if value is not None and re.fullmatch(r"[0-9a-fA-F]{40}", value) else None


def _ci_publication_scope(
    command: str, run_url: str, baselines: dict[str, tuple[str | None, str, str, str | None]]
) -> tuple[str | None, str, str, str] | None:
    path = _ci_argument(command, "baseline")
    if path is None or path not in baselines or "--follow-cancelled" in command:
        return None
    table, repository, ref, sha = baselines[path]
    provided_repo = _ci_argument(command, "repo")
    provided_ref = _ci_argument(command, "ref")
    provided_sha = _ci_sha(_ci_argument(command, "sha"))
    if "--repo" in command:
        if provided_repo is None:
            return None
        normalized = _ci_repository(provided_repo)
        if normalized != repository and f"github.com/{normalized}" != repository:
            return None
    if "--ref" in command and (provided_ref is None or _ci_ref(provided_ref) != ref):
        return None
    if sha is None or "--sha" in command and provided_sha != sha:
        return None
    expected = _ci_repository(run_url).split("/actions/runs/", 1)[0].split("/-/pipelines/", 1)[0]
    if "/" in repository and (repository == expected or expected == f"github.com/{repository}"):
        return table, repository, ref, sha
    return None


def collect_quality_events(collected: list[_CollectedRecord], workflow: str) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    reviewed_heads: dict[tuple[str, str], str] = {}
    ci_run_works: dict[str, str] = {}
    ci_review_tables: dict[tuple[str, str, str], set[str]] = collections.defaultdict(set)
    legacy_ci_sources: set[str] = set()
    ci_child_checkouts = _ci_child_checkouts(collected)
    for item in collected:
        pending: dict[str, tuple[str, list[str], bool]] = {}
        entries = {record.line: record.entry for record in item.records}
        calls = _record_tool_calls(item.records)
        active_tables: list[str] = []
        review_sessions: dict[str, list[str]] = {}
        ci_review_sessions: dict[str, str] = {}
        ci_review_requests: dict[str, str] = {}
        ci_baselines: dict[str, tuple[str | None, str, str, str | None]] = {}
        cwd = next(
            (
                entry.get("cwd") or entry.get("payload", {}).get("cwd")
                for entry in entries.values()
                if isinstance(entry.get("cwd"), str)
                or isinstance(entry.get("payload"), dict)
                and isinstance(entry["payload"].get("cwd"), str)
            ),
            None,
        )
        for call in calls:
            if any(marker in call.text for marker in ("extra_params", "review-table", "plan-progress")):
                active_tables = (
                    sorted({token for token in re.findall(r"[^\s/\\\"'`<>]+", call.text) if token.endswith(".exec-review.tsv")})
                    or active_tables
                )
            if call.result_line is None or call.timestamp is None:
                continue
            try:
                timestamp = _parse_timestamp(call.timestamp)
            except ValueError:
                continue
            inputs = _recorded_input(entries[call.line], call.call_id)
            handle = inputs.get("session_id", inputs.get("cell_id"))
            if handle is None and (match := re.search(r"(?:session_id|cell_id)\s*:\s*[\"']?(\d+)", call.text)):
                handle = match[1]
            command, command_tables, ci_wait = pending.get(
                str(handle), (call.text, active_tables, _ci_wait_call(call.tool, call.text))
            )
            raw = _recorded_result(entries[call.result_line], call.call_id) or ""
            result_sessions = re.findall(r'"session_id"\s*:\s*"([0-9a-f-]{36})"', raw)
            if len(active_tables) == 1 and "start" in command and "agents_server" in command:
                for session in result_sessions:
                    review_sessions[session] = active_tables.copy()
            if launch := _ci_launch_input(call.tool, command, inputs):
                operation, arguments = launch
                request = arguments.get("request_id")
                request_id = request if isinstance(request, str) and re.fullmatch(r"[0-9a-f-]{36}", request) else None
                if operation == "start_status":
                    table = ci_review_requests.get(request_id) if request_id is not None else None
                elif operation == "start_submit":
                    inner = arguments.get("arguments")
                    table = _ci_review_launch_table(inner) if isinstance(inner, dict) else None
                    if table is not None and request_id is not None:
                        ci_review_requests[request_id] = table
                else:
                    table = _ci_review_launch_table(arguments)
                sessions = set(result_sessions)
                if table is not None and len(sessions) == 1:
                    ci_review_sessions[next(iter(sessions))] = table
            for handle in re.findall(r'"session_id"\s*:\s*(\d+)', raw):
                pending[handle] = command, command_tables, ci_wait
            if match := re.search(r"Script running with cell ID (\S+)", raw):
                pending[match[1]] = command, command_tables, ci_wait
            body = _result_text(raw)
            common: dict[str, Any] = {
                "work": f"table:{active_tables[0]}" if len(active_tables) == 1 else item.record_id,
                "timestamp": timestamp,
                "workflow": workflow,
                "source": f"{item.record_id}:{call.result_line}",
                "environment": {"runtime": item.runtime},
                "review_tables": active_tables if len(active_tables) == 1 else [],
            }
            versions = set(re.findall(r"\b[0-9a-f]{40}\b", command))
            common["version"] = next(iter(versions)) if len(versions) == 1 else None
            if (
                "show-run" in command
                and (shown := _shown_run(_recorded_result(entries[call.result_line], call.call_id) or "")) is not None
            ):
                argv = shown["meta"].get("argv", [])
                if (
                    isinstance(argv, list)
                    and argv
                    and all(isinstance(token, str) for token in argv)
                    and argv[0] in {"run", "ci"}
                    and "--no-fix" in argv
                    and "--no-always-targets" not in argv
                    and "--only-failed" not in argv
                    and cwd is not None
                    and shown["meta"].get("cwd") == cwd
                ):
                    events.append(
                        {
                            **common,
                            "stage": "final-verification",
                            "identity": f"run:{shown['run_id']}",
                            "outcome": _run_outcome(shown) if len(active_tables) == 1 else "unknown",
                            "scope": argv,
                            "environment": {
                                "cwd": shown["meta"].get("cwd"),
                                "pyfltr": shown["meta"].get("version"),
                                "python": shown["meta"].get("python"),
                                "platform": shown["meta"].get("platform"),
                            },
                        }
                    )
            if "agents wait" in command or "agents_server" in call.tool and call.tool.endswith("wait"):
                mapped_tables = {table for session in result_sessions for table in review_sessions.get(session, [])}
                result_tables = (
                    sorted(mapped_tables) if len(mapped_tables) == 1 else active_tables if not review_sessions else []
                )
                fallback_tables = result_tables
                for session, segment in _review_bodies(body):
                    result_tables = review_sessions.get(session, fallback_tables) if session is not None else fallback_tables
                    review_body, missing = _review_result(segment)
                    context = f"table:{result_tables[0]}" if len(result_tables) == 1 else item.record_id
                    for original in missing:
                        events.append(
                            {
                                **common,
                                "work": context if result_tables else f"{context}:review:original:{session or original}",
                                "review_tables": result_tables,
                                "stage": "review",
                                "version": None,
                                "outcome": "unknown",
                                "identity": f"unreadable-original:{session or original}",
                            }
                        )
                    pattern = (
                        r"状態: completed\nレビューHEAD: ([0-9a-f]{40})\n未解決の指摘数: ([0-9]+)\n"
                        r"([\s\S]*?前回確認版HEAD: [^\n]+)"
                    )
                    for match in re.finditer(pattern, review_body):
                        initial = all(label in match[3] for label in ("読者別探索:", "前回確認版HEAD: なし"))
                        tail = review_body[match.end() :].split("本文終了:", 1)[0].split("\n状態: completed", 1)[0]
                        outcome = _condition_outcome(tail, int(match[2]))
                        previous = re.search(r"(?m)^前回確認版HEAD: ([0-9a-f]{40})$", match[3])
                        context = f"table:{result_tables[0]}" if len(result_tables) == 1 else item.record_id
                        work = (
                            reviewed_heads.get((context, previous[1]), f"{context}:review:unknown:{previous[1]}")
                            if previous is not None
                            else context
                            if result_tables
                            else f"{item.record_id}:review:{match[1]}"
                        )
                        reviewed_heads[context, match[1]] = work
                        if outcome == "success" and session is not None and session in ci_review_sessions:
                            scopes = {
                                (checkout[1], checkout[2])
                                for parent, checkout in ci_child_checkouts.get(session, set())
                                if parent in {item.record_id, None}
                            }
                            if len(scopes) == 1:
                                repository, ref = next(iter(scopes))
                                ci_review_tables[repository, ref, match[1]].add(ci_review_sessions[session])
                        events.append(
                            {
                                **common,
                                "work": work,
                                "review_tables": result_tables if len(result_tables) == 1 else [],
                                "stage": "review",
                                "version": match[1],
                                "initial": initial,
                                "outcome": outcome,
                                "findings": int(match[2]),
                                "identity": match[0]
                                + "\n"
                                + "\n".join(
                                    re.findall(r"(?m)^.*(?:完成条件\d+|原文要求\d+「.+」): (?:達成|未達|根拠不足).*$", tail)
                                ),
                                "scope": re.findall(r"(?m)^((?:\S+ )?(?:完成条件\d+|原文要求\d+「.+」)): ", tail),
                            }
                        )
            if ci_wait:
                if _CI_RESULT_LINE.search(body):
                    legacy_ci_sources.add(item.record_id)
                ci_body = _ci_result_text(raw)
                if baseline := _ci_argument(command, "write-baseline"):
                    ci_baselines.pop(baseline, None)
                    repo = _ci_argument(command, "repo")
                    ref = _ci_argument(command, "ref")
                    saved = _CI_WRITTEN_BASELINE.search(ci_body)
                    sha = _ci_sha(_ci_argument(command, "sha")) or _ci_sha(_ci_argument(command, "source-ref"))
                    if repo and ref and saved and saved[1] == baseline:
                        repository = _ci_repository(repo)
                        if repository.count("/") == 1:
                            repository = f"github.com/{repository}"
                        ref = _ci_ref(ref)
                        tables = ci_review_tables.get((repository, ref, sha), set()) if sha else set()
                        ci_baselines[baseline] = next(iter(tables)) if len(tables) == 1 else None, repository, ref, sha
                for match in _CI_RESULT_LINE.finditer(ci_body):
                    outcome = (
                        "success"
                        if match[2] == "success"
                        else "failure"
                        if match[2] in {"failure", "timed_out"}
                        else "not-performed"
                    )
                    scope = _ci_publication_scope(command, match[3], ci_baselines)
                    table = scope[0] if scope else None
                    context = (
                        f"table:{table}" if table else f"push:{scope[1]}:{scope[2]}:{scope[3]}" if scope else item.record_id
                    )
                    work = f"{context}:{match[1]}"
                    if ci_run_works.setdefault(match[3], work) != work:
                        continue
                    events.append(
                        {
                            **common,
                            "work": work,
                            "review_tables": [table] if table else [],
                            "stage": "ci",
                            "identity": match[3],
                            "observed_outcome": outcome,
                            "outcome": outcome if scope else "unknown",
                        }
                    )

    original_works = legacy_ci_sources | {event["source"].rsplit(":", 1)[0] for event in events if event["stage"] != "ci"}
    if not original_works and collected:
        original_works.add(collected[0].record_id)
    ci_works = original_works | {event["source"].rsplit(":", 1)[0] for event in events if event["stage"] == "ci"}
    timestamps = [value for item in collected for record in item.records if (value := _record_timestamp(record)) is not None]
    if timestamps:
        for stage, works in (("review", original_works), ("final-verification", original_works), ("ci", ci_works)):
            for work in works:
                if not any(event["source"].rsplit(":", 1)[0] == work and event["stage"] == stage for event in events):
                    events.append(
                        {
                            "work": work,
                            "stage": stage,
                            "timestamp": min(timestamps),
                            "workflow": workflow,
                            "outcome": "unknown",
                            "source": work,
                            "identity": "missing",
                            "version": None,
                            "environment": None,
                        }
                    )
    return events


def first_pass_metrics(
    events: list[dict[str, Any]],
    since: datetime.datetime,
    until: datetime.datetime,
) -> list[dict[str, Any]]:
    """段階別の分子・観測分母を返し、レビュー対象の変更後も初回失敗を保持する。"""
    units: dict[tuple[str, str], list[dict[str, Any]]] = collections.defaultdict(list)
    for event in events:
        units[event["work"], event["stage"]].append(event)
    groups: dict[tuple[str, str, str], dict[str, Any]] = {}

    def group_for(row: dict[str, Any]) -> dict[str, Any]:
        day = row["timestamp"].astimezone().date()
        week = (day - datetime.timedelta(days=day.weekday())).isoformat()
        key = (week, row["workflow"], row["stage"])
        return groups.setdefault(
            key,
            {
                "kind": "cost-metrics-first-pass",
                "week": week,
                "workflow": key[1],
                "stage": row["stage"],
                "since": since.astimezone().isoformat(),
                "until": until.astimezone().isoformat(),
                "first_success_count": 0,
                "observed_count": 0,
                "unknown_count": 0,
                "not_performed_count": 0,
                "unresolved_count": 0,
                "units": [],
            },
        )

    for (work, stage), records in sorted(units.items()):
        unique: dict[str, dict[str, Any]] = {}
        for row in sorted(records, key=lambda row: (row["timestamp"], row["source"])):
            identity = row.get("identity", row["source"])
            if identity in unique:
                unique[identity] = {
                    **unique[identity],
                    "latest_outcome": row["outcome"],
                    "latest_source": row["source"],
                    "latest_timestamp": row["timestamp"],
                }
            else:
                unique[identity] = row
        records = list(unique.values())
        versions = [row["version"] for row in records if row.get("version") is not None]
        scopes = [row["scope"] for row in records if row.get("scope") is not None]
        scope_changes = sum(left != right for left, right in zip(scopes, scopes[1:], strict=False)) if scopes else None
        corrections = sum(left != right for left, right in zip(versions, versions[1:], strict=False)) if versions else None
        first = records[0]
        if not since <= first["timestamp"] <= until:
            continue
        group = group_for(first)
        outcome = first["outcome"] if first.get("initial", True) else "unknown"
        group["observed_count"] += outcome in {"success", "failure"}
        group["first_success_count"] += outcome == "success"
        group["unknown_count"] += outcome == "unknown"
        group["not_performed_count"] += outcome == "not-performed"
        group["unresolved_count"] += records[-1].get("latest_outcome", records[-1]["outcome"]) != "success"
        unit = {
            "work": work,
            "first_outcome": outcome,
            "version": first.get("version"),
            "environment": first.get("environment"),
            "source": first["source"],
            "latest_source": records[-1].get("latest_source", records[-1]["source"]),
            "attempts": len(records),
            "repeat_count": max(0, len(records) - 1),
            "finding_count": None,
            "accepted_finding_count": None,
            "review_tables": first.get("review_tables", []),
            "scope_change_count": scope_changes,
            "unresolved_finding_observations": sum(row.get("findings", 0) for row in records) if stage == "review" else None,
            "correction_count": corrections,
            "elapsed_seconds": (
                records[-1].get("latest_timestamp", records[-1]["timestamp"]) - first["timestamp"]
            ).total_seconds(),
        }
        if stage == "ci" and outcome == "failure" and (run_url := first.get("identity")):
            unit["run_url"] = run_url
        group["units"].append(unit)
    for group in groups.values():
        count = group["observed_count"]
        group["first_success_ratio"] = group["first_success_count"] / count if count else None
    return list(groups.values())


def quality_metrics(collected: list[_CollectedRecord], workflow: str = "unknown") -> list[dict[str, Any]]:
    events = collect_quality_events(collected, workflow)
    if not events:
        return []
    return first_pass_metrics(events, min(row["timestamp"] for row in events), max(row["timestamp"] for row in events))
