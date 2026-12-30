import dataclasses
import datetime
import json
import pathlib
import re
from collections.abc import Iterator
from typing import Any, TextIO

from agent_toolkit._atk.wi import add_reports, frontmatter, layout
from agent_toolkit._common import (
    full_reads,
    session_record_paths,
    session_review,
    shell_cwd,
    skill_modes,
)
from agent_toolkit._common import review_batch_observation as rules
from agent_toolkit._common.shell_file_reads import invocation_read_paths
from agent_toolkit._common.shell_tokens import is_atk_command

_PLUGIN_ROOT = pathlib.Path(__file__).resolve().parents[2]
_REPORT_ADDED = re.compile(
    r"(?m)^成功: 1件を報告として保存した(?:（[^\n]*）)?\r?\n +.*[/\\](20[0-9]{6}-[0-9]{6}-[0-9]{3}\.md)\r?$"
)
_REPORT_EDITED = re.compile(r"(?m)^成功: 編集を反映した: (20[0-9]{6}-[0-9]{6}-[0-9]{3}\.md)$")


@dataclasses.dataclass(frozen=True)
class Attempt:
    run_id: str
    timestamp: str
    log_offset: int
    expected: dict[str, bool | None]
    notes: pathlib.Path


def start(batch: pathlib.Path, log_path: pathlib.Path) -> Attempt:
    writer = session_review.BatchWriter(batch)
    manifest = writer.load()
    initial = {
        rules.ANSWER_TRANSITIONS: True,
        rules.BATCH_PLAYBOOK: True,
        rules.REPORT_PLAYBOOK: None,
        rules.REPORT: None,
        **dict.fromkeys(rules.AGGREGATES),
    }
    try:
        analysis = session_review.batch_analysis_path(batch).read_text(encoding="utf-8")
        body = ("\n" + analysis).partition("\n## 横断の集計\n")[2].split("\n## ", 1)[0]
        for command, label in rules.AGGREGATES.items():
            match = re.search(rf"(?m)^- {re.escape(label)}: (.+)$", body)
            if match:
                initial[command] = rules.aggregate_expected(match[1].strip())
    except OSError, ValueError:
        pass
    notes = session_review.resolve_report_notes((manifest.model_extra or {}).get("report_notes"))
    return Attempt(run_id=manifest.run_id, timestamp=_now(), log_offset=log_path.stat().st_size, expected=initial, notes=notes)


def _now() -> str:
    return datetime.datetime.now().astimezone().isoformat()


def _log_events(path: pathlib.Path, offset: int) -> Iterator[dict[str, Any] | None]:
    with path.open("rb") as stream:
        stream.seek(offset)
        for line in stream:
            if not line.startswith(b"[stdout] "):
                continue
            try:
                value = json.loads(line.removeprefix(b"[stdout] "))
            except ValueError, UnicodeError:
                yield None
                continue
            yield value if isinstance(value, dict) else None


def _names(plugin_root: pathlib.Path) -> dict[pathlib.Path, str]:
    return {plugin_root / "skills" / key: key for key in rules.ITEMS if key.endswith(".md")}


def _status(code: object, error: object) -> rules.Evidence:
    if isinstance(code, int) and not isinstance(code, bool):
        return "success" if code == 0 else "failure"
    if isinstance(error, bool):
        return "failure" if error else "success"
    return "unknown"


def _paired_tools(
    event_stream: Iterator[dict[str, Any] | None],
) -> Iterator[tuple[str, dict[str, Any], object, rules.Evidence]]:
    calls: dict[str, tuple[str, dict[str, Any]]] = {}
    for event in event_stream:
        if event is None:
            continue
        if (event.get("type"), event.get("subtype")) == ("system", "compact_boundary"):
            yield "圧縮", {}, None, "unknown"
            continue
        item = event.get("item")
        if event.get("type") == "item.completed" and isinstance(item, dict) and item.get("type") == "command_execution":
            status = _status(item.get("exit_code"), None)
            yield "Bash", {"command": item.get("command")}, item.get("aggregated_output"), status
        elif isinstance(item, dict) and item.get("type") in {"mcp_tool_call", "collab_tool_call"}:
            yield "外部ツール", {}, None, "unknown"
        message = event.get("message")
        if event.get("parent_tool_use_id") or not isinstance(message, dict) or not isinstance(message.get("content"), list):
            continue
        for block in message["content"]:
            if not isinstance(block, dict):
                continue
            match block.get("type"):
                case "tool_use":
                    identifier, name, arguments = block.get("id"), block.get("name"), block.get("input")
                    if isinstance(identifier, str) and isinstance(name, str) and isinstance(arguments, dict):
                        calls[identifier] = name, arguments
                case "tool_result":
                    identifier = block.get("tool_use_id")
                    if isinstance(identifier, str) and (invocation := calls.pop(identifier, None)) is not None:
                        response = event.get("tool_use_result", event.get("toolUseResult", block.get("content")))
                        code = response.get("exitCode", response.get("exit_code")) if isinstance(response, dict) else None
                        status = _status(code, block.get("is_error"))
                        yield *invocation, response, status
    for name, arguments in calls.values():
        yield name, arguments, None, "unknown"


def _has_report_identity(notes: pathlib.Path, filename: str, run_id: str) -> bool:
    if (path := layout.unique_dated_entry_path(notes, filename)) is None:
        return False
    parsed = frontmatter.parse_frontmatter(path.read_text(encoding="utf-8"))
    if parsed is None:
        return False
    fields, _ = parsed
    return (
        fields.get("type") == "uwi"
        and fields.get("source") == "run-skill"
        and fields.get("run_skill_report") == "true"
        and fields.get("run_skill_run_id") == run_id
        and skill_modes.canonical_scope(str(fields.get("scope", ""))) == session_review.BATCH_SCOPE
    )


def _shell_items(command: str, cwd: str) -> tuple[set[str], bool]:
    invocations = list(shell_cwd.bash_invocation_cwds(command, cwd, effects=True))
    items = set()
    for invocation, _ in invocations:
        tokens = invocation.segment.tokens
        if not invocation.execution_known or not is_atk_command(tokens):
            continue
        if tokens[1:2] == ("run-script",) and tokens[2:3] and tokens[2] in rules.AGGREGATES:
            items.add(tokens[2])
        elif tokens[1:3] in {("wi", "add"), ("wi", "edit")} and not any(
            token == "--dry-run" or token.startswith("--dry-run=") for token in tokens
        ):
            items.add(rules.REPORT)
        elif tokens[1:5] == ("run-script", "session-review-state", "--", "finish"):
            items.add(rules.REPORT_PLAYBOOK)
    return items, len(invocations) == 1 and not invocations[0][0].background


def _stop_report_status(session_id: str | None, attempt: Attempt) -> rules.Evidence:
    if not session_id or not re.fullmatch(r"[a-zA-Z0-9_-]+", session_id):
        return "unknown"
    started = datetime.datetime.fromisoformat(attempt.timestamp)
    observed: rules.Evidence = "unknown"
    legacy_error = False
    try:
        with session_record_paths.stop_log_path(session_id).open(encoding="utf-8", errors="replace") as stream:
            for line in stream:
                stamp, _, decision = line.partition(" decision=")
                label, _, context = decision.strip().partition(" ")
                if label not in {
                    "approve_run_skill_report_saved",
                    "warn_run_skill_report_unsaved",
                    "run_skill_report_check_error",
                }:
                    continue
                metadata = context.partition(" error=")[0] if not context.startswith("error=") else ""
                fields = dict(word.split("=", 1) for word in metadata.split() if "=" in word)
                if fields.get("run_id", attempt.run_id) != attempt.run_id:
                    continue
                if checked_at := fields.get("checked_at"):
                    instant = datetime.datetime.fromisoformat(checked_at)
                    if instant.tzinfo is None:
                        return "unknown"
                else:
                    instant = datetime.datetime.fromisoformat(stamp).astimezone()
                if instant <= started:
                    continue
                if label == "approve_run_skill_report_saved":
                    observed = "success"
                elif label == "run_skill_report_check_error" or fields.get("report_check") == "error":
                    observed = "unknown"
                elif fields.get("report_check") == "unsaved" or (not checked_at and not legacy_error):
                    observed = "failure"
                else:
                    observed = "unknown"
                legacy_error = label == "run_skill_report_check_error"
    except OSError, ValueError:
        return "unknown"
    return observed


def _evidence(
    attempt: Attempt, tools: Iterator[tuple[str, dict[str, Any], object, rules.Evidence]], cwd: str, plugin_root: pathlib.Path
) -> dict[str, rules.Evidence]:
    names = _names(plugin_root)
    found: dict[str, rules.Evidence] = {}

    def remember(item: str, status: rules.Evidence) -> None:
        previous = found.get(item)
        if previous is None or status == "success" or (previous == "failure" and status == "unknown"):
            found[item] = status

    delegated = False
    for tool, arguments, result, status in tools:
        if tool == "圧縮":
            for item in names.values():
                if item in found:
                    found[item] = "unknown"
            continue
        delegated |= tool in {"Agent", "Task", "外部ツール", "functions.exec"} or "agents_server" in tool
        if (
            tool == "Skill"
            and isinstance(skill := arguments.get("skill"), str)
            and (item := f"{skill.rpartition(':')[2]}/SKILL.md") in names.values()
        ):
            remember(item, status)
        matched = full_reads.full_reads(tool, arguments, result, cwd, names.__contains__)
        for path in matched:
            remember(names[path], "success")
            if names[path] == rules.REPORT_PLAYBOOK:
                attempt.expected[rules.REPORT] = attempt.expected[rules.REPORT_PLAYBOOK] = True
        if (
            tool == "Read"
            and isinstance(filename := arguments.get("file_path"), str)
            and (item := names.get(pathlib.Path(filename)))
            and not matched
        ):
            remember(item, "failure" if isinstance(result, dict) and "file" in result else "unknown")
        command = arguments.get("command")
        if tool != "Bash" or not isinstance(command, str):
            continue
        for invocation, position in shell_cwd.bash_invocation_cwds(command, cwd, effects=True):
            for path in invocation_read_paths(invocation, position, include_partial=True, first_line_only=False):
                if path in names and path not in matched:
                    remember(names[path], "failure" if full_reads.response_text(result) else "unknown")
        items, standalone = _shell_items(command, cwd)
        for item in items:
            if item == rules.REPORT_PLAYBOOK:
                attempt.expected[rules.REPORT] = attempt.expected[rules.REPORT_PLAYBOOK] = True
            elif item == rules.REPORT:
                output = full_reads.response_text(result)
                saved = _REPORT_ADDED.search(output) or _REPORT_EDITED.search(output)
                if (
                    standalone
                    and status == "success"
                    and (
                        (saved and _has_report_identity(attempt.notes, saved[1], attempt.run_id))
                        or (
                            output.startswith("成功: 1件を、1日1件の通知に載せる分として保存した")
                            and add_reports.check_run_report_sync(attempt.notes, run_id=attempt.run_id) is None
                        )
                    )
                ):
                    attempt.expected[rules.REPORT] = attempt.expected[rules.REPORT_PLAYBOOK] = True
                    remember(item, "success")
                elif not standalone or status == "unknown":
                    remember(item, "unknown")
            else:
                remember(item, status if standalone else "unknown")
    if delegated:
        for item in rules.ITEMS:
            if item not in found:
                found[item] = "unknown"
    return found


def finish(
    attempt: Attempt,
    log: TextIO,
    log_path: pathlib.Path,
    cwd: str,
    *,
    complete: bool,
    session_id: str | None = None,
    plugin_root: pathlib.Path = _PLUGIN_ROOT,
) -> None:
    damaged = False
    terminal = False

    def events() -> Iterator[dict[str, Any] | None]:
        nonlocal damaged, terminal
        for event in _log_events(log_path, attempt.log_offset):
            if event is None:
                damaged = True
            elif event.get("type") in {"turn.completed", "result"}:
                terminal = True
            yield event

    evidence = _evidence(attempt, _paired_tools(events()), cwd, plugin_root)
    complete_record = complete and terminal and not damaged
    saved_here = evidence.get(rules.REPORT) == "success"
    if attempt.expected[rules.REPORT] is True:
        stop = _stop_report_status(session_id, attempt) if complete_record else "unknown"
        if (saved_here, stop) == (True, "success"):
            evidence[rules.REPORT] = "success"
        elif (saved_here, stop) == (False, "failure"):
            evidence[rules.REPORT] = "failure"
        else:
            evidence[rules.REPORT] = "unknown"
    if complete_record and attempt.expected[rules.REPORT] is None and evidence.get(rules.REPORT) != "unknown":
        attempt.expected[rules.REPORT_PLAYBOOK] = attempt.expected[rules.REPORT] = False
    findings = rules.classify(attempt.expected, evidence, complete=complete_record)
    _write(log, attempt.run_id, attempt.timestamp, attempt.log_offset, findings)


def childless(log_path: pathlib.Path, run_id: str) -> None:
    findings = tuple(rules.Finding(item, "対象外", "分析と報告は確定済みで子を起動しなかった") for item in rules.ITEMS)
    with log_path.open("a", encoding="utf-8") as log:
        _write(log, run_id, _now(), log_path.stat().st_size, findings)


def _write(log: TextIO, run_id: str, timestamp: str, offset: int, findings: tuple[rules.Finding, ...]) -> None:
    result = {
        "run_id": run_id,
        "started_at": timestamp,
        "log_offset": offset,
        "items": [dataclasses.asdict(row) for row in findings],
    }
    log.write(rules.LOG_PREFIX + json.dumps(result, ensure_ascii=False) + "\n")
    log.flush()
