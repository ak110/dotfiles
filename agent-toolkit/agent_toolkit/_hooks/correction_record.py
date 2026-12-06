"""識別できる是正の処置に限り、記録の不足を一度案内する。  pyfltr: allow-comment"""

from __future__ import annotations

import itertools
import json
import os
import pathlib
import re
from collections.abc import Iterator
from dataclasses import dataclass
from enum import Enum

from agent_toolkit._common import transcript
from agent_toolkit._common.agents_server_tools import MCP_NAMESPACES, START_OPERATIONS
from agent_toolkit._common.bash_invocations import extract_bash_effects
from agent_toolkit._common.git_invocation import git_subcommand_tokens
from agent_toolkit._common.json_lines import split_lines
from agent_toolkit._common.session_conversation_rows import CORRECTION_CATEGORY, interpretation_categories
from agent_toolkit._common.session_state import read_state, update_state
from agent_toolkit._common.shell_segments import ExecutionSegment
from agent_toolkit._common.shell_tokens import is_atk_command
from agent_toolkit._hooks import notice
from agent_toolkit._hooks import tool_input as edits
lazy from agent_toolkit._atk.managed_temp.creation import find_session_temp
lazy from agent_toolkit._common.heredocs import heredoc_bodies
lazy from agent_toolkit._hooks import delivered_repost_gate, user_response_advisor

_STATE_KEY = "correction_record_notices"
_TAIL_BYTES = 1024 * 1024
_ARGUMENT_BYTES = 128 * 1024
_SOURCE_LOOKUP_BYTES = 16 * _TAIL_BYTES
_RECORD_BYTES = 256 * 1024
_RECORD_LABEL = re.compile(r"^\s*(?:[-*] )?(期待|原因|構造|対策|回帰防止|類似見直し|再発防止|確認)[：:][ \t]*\S")
_ORIGIN_LINE = re.compile(r"^\s*(?:[-*] )?出所[：:]")
_CLAUDE_ORIGIN = re.compile(r"(?<![\w-])claude:([0-9a-zA-Z_.-]+):([1-9][0-9]{0,8})(?![0-9])")
_UUID = re.compile(r"(?<![\w-])[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}(?![\w-])")
_REQUIRED_FIELDS = {"期待", "原因", "構造", "対策", "回帰防止", "類似見直し", "再発防止", "確認"}
_GIT_MUTATIONS = {
    "add",
    "am",
    "apply",
    "cherry-pick",
    "commit",
    "merge",
    "mv",
    "push",
    "rebase",
    "reset",
    "restore",
    "revert",
    "rm",
}
_DELEGATION_OPERATIONS = START_OPERATIONS | {"start_submit", "send_message"}
_format_notice = notice.warning_formatter("correction-record")


class RecordStatus(Enum):
    MISSING = "missing"
    SAVED = "saved"
    UNOBSERVABLE = "unobservable"


def latest_turn(path: str) -> tuple[str, list[dict], str | None] | None:
    try:
        offset = max(0, os.stat(path).st_size - _TAIL_BYTES)
        raw = transcript.read_transcript_bytes(path, offset=offset)
        if raw is None:
            return None
        if offset:
            raw = raw.partition(b"\n")[2]
        # pyfltr: allow-comment -- 不完全な末尾を含む時点では、直前の書き込みの結果を否定できない。
        if not raw.endswith(b"\n"):
            return None
        lines = split_lines(raw.decode("utf-8"))
        if any(not isinstance(json.loads(line), dict) for line in lines):
            return None
        return user_response_advisor.latest_human_turn_context(lines)
    except OSError, ValueError:
        return None


def unquoted_lines(text: str) -> Iterator[str]:
    fence: str | None = None
    for line in text.splitlines():
        stripped = line.lstrip()
        if stripped.startswith(("~~~", "```")):
            marker = stripped[0]
            fence = marker if fence is None else None if fence == marker else fence
        elif fence is None and not stripped.startswith(">"):
            yield line


def _blocks(entries: list[dict]) -> Iterator[tuple[int, dict, dict]]:
    for index, entry in enumerate(entries):
        message = entry.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        for block in content if isinstance(content, list) else ():
            if isinstance(block, dict):
                yield index, entry, block


def classified(entries: list[dict]) -> bool:
    responses = [(index, text) for _, index, text in delivered_repost_gate.delivered_messages(entries)]
    responses.extend(
        (index, block["text"])
        for index, entry, block in _blocks(entries)
        if entry.get("type") == "assistant" and block.get("type") == "text" and isinstance(block.get("text"), str)
    )
    for _, response in sorted(responses, reverse=True):
        for line in unquoted_lines(response):
            if categories := interpretation_categories(line):
                return CORRECTION_CATEGORY in categories
    return False


def _anchored(text: str, utterance: str, human_id: str) -> bool:
    return human_id in text or (len(utterance.strip()) >= 12 and utterance.strip() in text)


def _delegation_text(args: dict) -> str:
    parts = [args.get(key) for key in ("prompt", "message", "body", "instruction")]
    return "\n".join(part for part in parts if isinstance(part, str))


def _arguments_text(value: str, session_id: str) -> str:
    root = find_session_temp(session_id)
    if root is None:
        return ""
    try:
        path = pathlib.Path(value).resolve()
        if path.suffix != ".json" or not path.is_relative_to(root.resolve()) or not path.is_file():
            return ""
        with path.open("rb") as stream:
            raw = stream.read(_ARGUMENT_BYTES + 1)
        document = json.loads(raw) if len(raw) <= _ARGUMENT_BYTES else None
        return _delegation_text(document) if isinstance(document, dict) else ""
    except OSError, RuntimeError, ValueError:
        return ""


def _new_text(operation: edits.EditOperation) -> str:
    return operation.whole_after_text or "\n".join(fragment.after for fragment in operation.fragments)


def _record_fields(text: str) -> set[str]:
    return {match[1] for line in unquoted_lines(text) if (match := _RECORD_LABEL.match(line))}


def _named_path(value: str, utterance: str) -> bool:
    path = pathlib.PurePath(value)
    if not path.suffix:
        return False
    name = path.as_posix() if not path.is_absolute() else path.name
    left_boundary = r"(?<![A-Za-z0-9_./-])" if "/" in name else r"(?<![A-Za-z0-9_.-])"
    return re.search(left_boundary + re.escape(name) + r"(?![A-Za-z0-9_./-])", utterance) is not None


def _mutating_git(segment: ExecutionSegment) -> tuple[str, tuple[str, ...]] | None:
    parsed = git_subcommand_tokens(segment)
    if parsed is None:
        return None
    operation, arguments = parsed
    if "--help" in arguments or "-h" in arguments:
        return None
    if operation in _GIT_MUTATIONS:
        return parsed
    if operation == "branch" and any(arg in {"-d", "-D", "--delete", "-m", "-M", "--move"} for arg in arguments):
        return parsed
    if operation == "worktree" and arguments[:1] in {("remove",), ("move",)}:
        return operation, arguments[1:]
    return None


def _target(
    name: str,
    args: dict,
    *,
    cwd: str,
    session_id: str,
    utterance: str,
    human_id: str,
) -> bool:
    if any(name == namespace + operation for namespace in MCP_NAMESPACES for operation in _DELEGATION_OPERATIONS):
        arguments = args.get("arguments") if name.endswith("__start_submit") else args
        return isinstance(arguments, dict) and _anchored(_delegation_text(arguments), utterance, human_id)
    if name in edits.CLAUDE_EDIT_TOOLS:
        operations = edits.parse_operations(name, args, cwd) or ()
        return any(
            _named_path(operation.display_path, utterance) and not _record_fields(_new_text(operation))
            for operation in operations
        )
    command = args.get("command")
    if name != "Bash" or not isinstance(command, str):
        return False
    for effect in extract_bash_effects(command):
        if not effect.execution_known or not effect.arguments_known or effect.background or effect.captured:
            continue
        tokens = effect.segment.tokens
        if is_atk_command(tokens) and tokens[1:3] in {("agents", "start"), ("agents", "send-message")}:
            if len(tokens) == 5 and tokens[3] == "--arguments-file":
                if _anchored(_arguments_text(tokens[4], session_id), utterance, human_id):
                    return True
            elif _anchored("\n".join(tokens[3:]), utterance, human_id):
                return True
        if (git := _mutating_git(effect.segment)) is not None:
            operation, arguments = git
            operands = [argument for argument in arguments if not argument.startswith("-")]
            if operation in _GIT_MUTATIONS and (
                _anchored(" ".join(arguments), utterance, human_id) or any(_named_path(arg, utterance) for arg in operands)
            ):
                return True
            if operation in {"branch", "worktree"} and any(f"`{arg}`" in utterance for arg in operands):
                return True
    return False


@dataclass(frozen=True)
class _EvidenceScope:
    utterance: str
    human_id: str
    session_id: str
    transcript_path: str

    def anchor(self, text: str) -> bool | None:
        # pyfltr: allow-comment -- 原因などの根拠を是正自体の出所と取り違えない。
        subject = "\n".join(itertools.takewhile(lambda line: not _RECORD_LABEL.match(line), unquoted_lines(text)))
        origins = "\n".join(line for line in subject.splitlines() if _ORIGIN_LINE.match(line))
        if references := _CLAUDE_ORIGIN.findall(origins or subject):
            if any(session != self.session_id for session, _ in references):
                return False
            return self._matches_source_lines({int(line) for _, line in references})
        if identifiers := _UUID.findall(origins):
            return {self.human_id} == set(identifiers)
        return _anchored(subject, self.utterance, self.human_id)

    def _matches_source_lines(self, numbers: set[int]) -> bool | None:
        try:
            with pathlib.Path(self.transcript_path).open("rb") as stream:
                remaining = _SOURCE_LOOKUP_BYTES
                for number in range(1, max(numbers) + 1):
                    line = stream.readline(remaining + 1)
                    remaining -= len(line)
                    if not line:
                        return False
                    if remaining <= 0:
                        return None
                    if number in numbers:
                        record = json.loads(line)
                        if not isinstance(record, dict) or record.get("uuid") != self.human_id:
                            return False
        except OSError, ValueError:
            return None
        return True


def _sections(text: str) -> Iterator[str]:
    # pyfltr: allow-comment -- 章の異なる出所と項目をつなぐと、古い記録を今回の保存と誤認する。
    for is_heading, lines in itertools.groupby(unquoted_lines(text), key=lambda line: line.startswith("#")):
        if not is_heading:
            yield "\n".join(lines)


def _bash_record(command: str, cwd: str) -> tuple[pathlib.Path, str] | None:
    effects = extract_bash_effects(command)
    bodies = heredoc_bodies(command)
    if len(effects) != 1 or len(bodies) != 1 or bodies[0].expands:
        return None
    effect = effects[0]
    if (
        effect.execution_known
        and effect.arguments_known
        and not effect.background
        and not effect.captured
        and not effect.cwd_scope
        and effect.segment.tokens == ("cat",)
        and isinstance(effect.outputs[0], str)
        and pathlib.PurePath(effect.outputs[0]).suffix == ".md"
    ):
        return pathlib.Path(cwd, effect.outputs[0]), command[bodies[0].start : bodies[0].end]
    return None


def _record_write(name: str, args: dict, cwd: str) -> list[tuple[pathlib.Path, str]]:
    if name == "Bash" and isinstance(command := args.get("command"), str):
        value = _bash_record(command, cwd)
        return [value] if value is not None else []
    return [
        (pathlib.Path(operation.path), _new_text(operation))
        for operation in edits.parse_operations(name, args, cwd) or ()
        if operation.exists_after_apply and pathlib.PurePath(operation.path).suffix == ".md"
    ]


def _record_on_disk(path: pathlib.Path, writes: list[str], scope: _EvidenceScope) -> RecordStatus:
    source = "\n".join(writes)
    if _record_fields(source) < _REQUIRED_FIELDS:
        return RecordStatus.MISSING
    try:
        if path.is_symlink() or not path.is_file():
            return RecordStatus.UNOBSERVABLE if path.exists() else RecordStatus.MISSING
        with path.open("rb") as stream:
            current = stream.read(_RECORD_BYTES + 1)
        if len(current) > _RECORD_BYTES:
            return RecordStatus.UNOBSERVABLE
        sections = list(_sections(current.decode("utf-8")))
    except FileNotFoundError:
        return RecordStatus.MISSING
    except OSError, ValueError:
        return RecordStatus.UNOBSERVABLE
    observed = set(unquoted_lines(source))
    unknown = False
    for section in sections:
        own_text = "\n".join(line for line in section.splitlines() if line in observed)
        if _record_fields(own_text) != _REQUIRED_FIELDS:
            continue
        # pyfltr: allow-comment -- 保持された旧出所を、今回書いた逐語の一致だけで置き換えない。
        actual = scope.anchor(section)
        if actual is False:
            continue
        own = scope.anchor(own_text)
        if actual is True and own is True:
            return RecordStatus.SAVED
        unknown |= actual is None or own is None
    return RecordStatus.UNOBSERVABLE if unknown else RecordStatus.MISSING


def _record_status(entries: list[dict], cwd: str, scope: _EvidenceScope) -> RecordStatus:
    pending: dict[str, list[tuple[pathlib.Path, str]]] = {}
    written: dict[pathlib.Path, list[str]] = {}
    uncertain = False
    for _, entry, block in _blocks(entries):
        if entry.get("type") == "assistant" and block.get("type") == "tool_use":
            args, name = block.get("input"), block.get("name")
            if not isinstance(args, dict) or not isinstance(name, str):
                continue
            writes = _record_write(name, args, cwd)
            if writes and isinstance(identifier := block.get("id"), str):
                pending[identifier] = writes
            elif writes:
                uncertain |= any(scope.anchor(text) is not False for _, text in writes)
            elif name == "Bash" and isinstance(command := args.get("command"), str) and "再発防止" in command:
                # pyfltr: allow-comment -- 複合シェルの成功と保存内容は結び付けられない。
                uncertain |= scope.anchor(command) is not False
        elif entry.get("type") == "user" and block.get("type") == "tool_result":
            identifier = block.get("tool_use_id")
            writes = pending.pop(identifier, []) if isinstance(identifier, str) else []
            if block.get("is_error") is False:
                for path, content in writes:
                    written.setdefault(path, []).append(content)
            elif block.get("is_error") is not True:
                uncertain |= any(scope.anchor(text) is not False for _, text in writes)
    for path, fragments in written.items():
        status = _record_on_disk(path, fragments, scope)
        if status is RecordStatus.SAVED:
            return status
        uncertain |= status is RecordStatus.UNOBSERVABLE
    for writes in pending.values():
        uncertain |= any(_record_fields(text) or scope.anchor(text) is not False for _, text in writes)
    return RecordStatus.UNOBSERVABLE if uncertain else RecordStatus.MISSING


def correction_notice(payload: dict, name: str, args: dict, session_id: str) -> str:
    # pyfltr: allow-comment -- サブエージェントのpayloadもメインの記録を指す。メインの処置と照合できない観測は使わない。
    if not session_id or payload.get("agent_id") is not None:
        return ""
    if name == "Bash":
        command = args.get("command")
        if not isinstance(command, str) or not any(
            is_atk_command(effect.segment.tokens)
            and effect.segment.tokens[1:3] in {("agents", "start"), ("agents", "send-message")}
            or _mutating_git(effect.segment) is not None
            for effect in extract_bash_effects(command)
        ):
            return ""
    elif name not in edits.CLAUDE_EDIT_TOOLS and not any(
        name == namespace + operation for namespace in MCP_NAMESPACES for operation in _DELEGATION_OPERATIONS
    ):
        return ""
    path = payload.get("transcript_path")
    if not isinstance(path, str) or not path:
        return ""
    current = latest_turn(path)
    if current is None or not current[2]:
        return ""
    utterance, entries, human_id = current
    assert human_id is not None
    if read_state(session_id).get(_STATE_KEY) == human_id or not classified(entries):
        return ""
    cwd = str(payload.get("cwd", ""))
    if not _target(name, args, cwd=cwd, session_id=session_id, utterance=utterance, human_id=human_id):
        return ""
    scope = _EvidenceScope(utterance, human_id, session_id, path)
    if _record_status(entries, cwd, scope) is not RecordStatus.MISSING:
        return ""

    def remember(state: dict) -> dict | None:
        if state.get(_STATE_KEY) == human_id:
            return None
        state[_STATE_KEY] = human_id
        return state

    if not update_state(session_id, remember):
        return ""
    return _format_notice(
        "この是正の処置前の記録がありません。必要な応急処置は止めません。",
        fix="原因と再発防止の方針を、既存の作業記録に残してください。処置後に確認する点は、予定を記入してください。",
        cause="correction-record",
        session_id=session_id,
        removable_cause=True,
        fingerprint_input=human_id,
    )
