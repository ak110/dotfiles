"""応答の分類と、是正やAWIの起草で使うスキルの未起動を案内する。  pyfltr: allow-comment

判定は入力から確定できる条件（`分類:`の行、作業の起動、`atk wi add`の実行、スキルの起動の観測）に限る。
どの案内も遮断せず、是正の案内は直近のユーザー発話ごと、AWIの案内は作業の起動ごとに1回とする。

- 分類の欠落（Claude Codeのメインだけ）: 直近の発話の後に届けた応答か最終応答があり、`分類:`の行が無いときに
  書式を案内する。未送達の下書きは数えず、発話の文面から是正かどうかは推定しない。
- 是正（Claude Codeのメインだけ）: `send_to_user`の本文か応答に`分類:`の行があり、最後の行の値が是正を含むときに、
  直近のユーザー発話の後に`agent-basics:bugfix`の起動を観測しないまま次のツールを呼ぶか、ターンを終えると案内する。
  Codexは応答本文をStopの`last_assistant_message`でしか受け取れず、Stopの非遮断の通知をモデルへ返す経路がないため対象外とする
  （`docs/development/internals-session-state-operation-skills.md`）。
- 再発防止の検収（Claude Codeのメインだけ）: 是正に分類した直近のユーザー発話の後、`send_to_user`で完了報告を届けたか、
  最終応答に`再発防止:`の行があり、
  同じ発話の後に役割`recurrence-review`の起動（agents_serverの`start`・`start_submit`か`atk agents start`）を
  セッション記録に観測できないときに、ターンの終わりで案内する。
- AWIの起草: 作業`add-awi-by-user`の起動の後に`agent-toolkit:intake-request`の起動を観測しないまま
  `atk wi add`（`--dry-run`を含む）を実行するときに案内する。
- 公開（対話のメインだけ）: `agent-toolkit:publish-changes`の起動を観測しないままBashで`git push`を実行する
  とき、公開手順をセッション内で1回案内する。ヘルプや試行では案内しない。
- X投稿の取得（Claude Code）: `WebFetch`（REPLの中の`tools.WebFetch`を含む）がX投稿のURLを取得するとき、
  同じ呼出主体が`agent-basics:fetch-sources`の起動を観測していなければ、起動と投稿者のスレッドの取得を案内する。
  取得した主体が本文を読んで判断するため、メインの起動をサブエージェントの判定に使わない。案内は投稿ごとに1回で、取得は止めない。

委譲先での実行可否: X投稿の取得はサブエージェントと委譲先も呼出主体ごとに判定する。
他の案内は最上位セッションのメインだけを対象とし、サブエージェントと委譲先は判定しない。
"""

from __future__ import annotations

import json
import os
import pathlib
import re
from typing import TYPE_CHECKING, NamedTuple

if TYPE_CHECKING:
    from agent_toolkit._hooks.notice import NoticeText

lazy from agent_toolkit._atk.run_skill_state import RUN_ID_ENV
lazy from agent_toolkit._common import full_reads, git_invocation
lazy from agent_toolkit._common.agents_server_tools import MCP_NAMESPACES
lazy from agent_toolkit._common.bash_invocations import atk_advisory_tokens, extract_bash_effects
lazy from agent_toolkit._common.claude_turn import human_prompt_text
lazy from agent_toolkit._common.completion_exit import delivered_messages, has_delivered_result
lazy from agent_toolkit._common.correction_evidence import _reverse_lines, classified, latest_turn, unquoted_lines
lazy from agent_toolkit._common.prevention_kinds import states_summary
lazy from agent_toolkit._common.session_conversation_rows import CORRECTION_CATEGORY, interpretation_categories
lazy from agent_toolkit._common.session_state import PROCESS_WI_STATE_KEY, read_state, update_state
lazy from agent_toolkit._common.shell_segments import extract_execution_segments
lazy from agent_toolkit._common.shell_tokens import ATK_SHELL_TOOLS, is_atk_command
lazy from agent_toolkit._hooks import notice, notice_render, termination_evidence_state
lazy from agent_toolkit._hooks.agent_id import MAIN_AGENT_ID, is_main_agent_context, resolve_hook_agent_id
lazy from agent_toolkit._hooks.host import is_antigravity_payload, is_codex_payload
lazy from agent_toolkit._hooks.notice_text import (
    CORRECTION_BUGFIX_NOT_STARTED,
    CORRECTION_CLASSIFICATION_MISSING,
    INTAKE_REQUEST_NOT_STARTED,
    RECURRENCE_REVIEW_NOT_STARTED,
)
lazy from agent_toolkit._hooks.pretooluse import intake_edit, operation_skills
lazy from agent_toolkit._hooks.transcript_scan import read_correction_turn

CORRECTION_SOURCE = "bugfix-correction"
_CLASSIFICATION_SOURCE = "correction-classification-missing"
FETCH_SOURCES_SOURCE = "fetch-sources-x-post"
RECURRENCE_SOURCE = "recurrence-review"
INTAKE_SOURCE = "intake-request-launch"
PUBLISH_SOURCE = "publish-changes-launch"
_STATE_KEY = "skill_launch_notices"
_WORK = "add-awi-by-user"
_SKILL_ENTRY_NAMES = frozenset({"SKILL.md", "antigravity-full-instructions.md"})
_RECURRENCE_ROLE = "recurrence-review"
_RECURRENCE_LINE = re.compile(r"^\s*(?:[-*] )?再発防止[：:][ \t]*\S")
_PREVENTION_LABEL = re.compile(r"^\s*(?:[-*+][ \t]+|[0-9]+[.)][ \t]+)?[*_]*再発防止[*_]*[ \t]*[:：]")
_CLI_START = re.compile(r"\bagents\s+start(?:-submit)?\b")
_CLI_SEND = re.compile(r"\bagents\s+send[-_]message\b")
_SESSION_ID_TEXT = re.compile(r"""(?:["']?session_id["']?\s*[:=]\s*["']?)([0-9a-zA-Z_-]+)""")
_MUTATION_TOOLS = frozenset({"Edit", "Write", "NotebookEdit", "MultiEdit"})
_WI_MUTATION_SUBCOMMANDS = frozenset(
    {"add", "edit", "adopt", "reject", "rm", "set-dependencies", "return-to-inbox", "commit", "hold", "answer"}
)
_GIT_MUTATION_SUBCOMMANDS = frozenset({"commit", "push", "merge", "cherry-pick"})


class CorrectionSpan(NamedTuple):
    human_id: str
    entries: list[dict]
    current_entries: list[dict]
    review_started: bool
    has_mutation: bool


_X_POST_URL = re.compile(
    r"\Ahttps?://(?:(?:www\.|mobile\.)?(?:x|twitter)\.com/[^/?#]+/status(?:es)?/(\d+)"
    r"|api\.fxtwitter\.com/(?:2/(?:status|thread)|[^/?#]+/status)/(\d+))",
    re.IGNORECASE,
)


def _latest_human_id(path: object) -> str | None:
    if not isinstance(path, str) or not path:
        return None
    turn = latest_turn(path)
    return turn[2] if turn is not None else None


def _position(path: object) -> int | None:
    try:
        return os.stat(path).st_size if isinstance(path, str) and path else None
    except OSError, ValueError:
        return None


def _is_skill_entry_name(path: pathlib.Path) -> bool:
    return path.name in _SKILL_ENTRY_NAMES


def _started_skills(payload: dict, tool_name: str, tool_input: dict, cwd: str) -> list[str]:
    """Codexなどスキルを入口の読取で始めるホストのため、入口の全文の読取も起動とする。  pyfltr: allow-comment"""
    if tool_name == "Skill":
        name = operation_skills.canonical_skill_name(tool_input.get("skill"))
        return [name] if name is not None else []
    if tool_name != "Read" and tool_name not in ATK_SHELL_TOOLS:
        return []
    found = []
    response = payload.get("tool_response")
    for path in full_reads.full_reads(tool_name, tool_input, response, cwd, _is_skill_entry_name):
        entry = full_reads.skill_entry(path)
        name = operation_skills.canonical_skill_name(f"{entry[0]}:{entry[1]}") if entry is not None else None
        if name is not None:
            found.append(name)
    return found


def observe(payload: dict, session_id: str, tool_name: str, tool_input: dict, cwd: str) -> None:
    names = _started_skills(payload, tool_name, tool_input, cwd)
    if not names or not session_id:
        return
    subject = resolve_hook_agent_id(payload)
    path = payload.get("transcript_path")
    # pyfltr: allow-comment -- サブエージェントの入力もメインの記録を指すため、発話との対応はメインだけで取る。
    human_id = _latest_human_id(path) if subject == MAIN_AGENT_ID and not is_codex_payload(payload) else None
    for name in names:
        operation_skills.observe_skill(session_id, subject, name, human_id=human_id, position=_position(path))


def _response_categories(response: str) -> tuple[str, ...]:
    for line in reversed(list(unquoted_lines(response))):
        if categories := interpretation_categories(line):
            return categories
    return ()


def _classified_as_correction(entries: list[dict], last_message: object) -> bool:
    if isinstance(last_message, str) and (categories := _response_categories(last_message)):
        return CORRECTION_CATEGORY in categories
    return classified(entries)


def _claim(session_id: str, kind: str, value: str) -> bool:
    def remember(state: dict) -> dict | None:
        records = state.get(_STATE_KEY)
        records = dict(records) if isinstance(records, dict) else {}
        if records.get(kind) == value:
            return None
        records[kind] = value
        state[_STATE_KEY] = records
        return state

    return bool(update_state(session_id, remember))


def _current_claude_turn(payload: dict, session_id: str) -> tuple[list[dict], str] | None:
    """Claude Codeのメインで、直近のユーザー発話の後の記録と発話の識別子を返す。  pyfltr: allow-comment"""
    if not session_id or not is_main_agent_context(payload) or is_codex_payload(payload) or is_antigravity_payload(payload):
        return None
    path = payload.get("transcript_path")
    if not isinstance(path, str) or not _position(path):
        return None
    current = read_correction_turn(path)
    if current is None or not current[2]:
        return None
    return current[1], current[2]


def _correction_notice(session_id: str, human_id: str) -> str:
    records = read_state(session_id).get(_STATE_KEY)
    if isinstance(records, dict) and records.get("correction") == human_id:
        return ""
    started = operation_skills.observation(session_id, MAIN_AGENT_ID, operation_skills.BUGFIX_SKILL)
    if started is not None and started.get("human") == human_id:
        return ""
    if not _claim(session_id, "correction", human_id):
        return ""
    return notice.warning_formatter(CORRECTION_SOURCE)(
        CORRECTION_BUGFIX_NOT_STARTED,
        cause=CORRECTION_SOURCE,
        session_id=session_id,
        removable_cause=True,
        fingerprint_input=human_id,
    )


def _missing_classification_notice(entries: list[dict], last_message: object, session_id: str, human_id: str) -> str:
    replies = [text for _, _, text in delivered_messages(entries)]
    if isinstance(last_message, str) and last_message.replace("…", "").strip():
        replies.append(last_message)
    if not replies or any(_response_categories(text) for text in replies):
        return ""
    if not _claim(session_id, "classification-missing", human_id):
        return ""
    return notice.warning_formatter(_CLASSIFICATION_SOURCE)(
        CORRECTION_CLASSIFICATION_MISSING,
        cause=_CLASSIFICATION_SOURCE,
        session_id=session_id,
        removable_cause=True,
        fingerprint_input=human_id,
    )


def correction_notices(payload: dict, tool_name: str, tool_input: dict, session_id: str, *, include_bugfix: bool) -> list[str]:
    # pyfltr: allow-comment -- REPLの外側ではなく、内側のツール呼び出しを判定する。
    if tool_name == "REPL" or (turn := _current_claude_turn(payload, session_id)) is None:
        return []
    entries, human_id = turn
    texts = [_missing_classification_notice(entries, None, session_id, human_id)]
    if (
        include_bugfix
        and not (
            tool_name == "Skill"
            and operation_skills.canonical_skill_name(tool_input.get("skill")) == operation_skills.BUGFIX_SKILL
        )
        and _classified_as_correction(entries, None)
    ):
        texts.append(_correction_notice(session_id, human_id))
    return [part for part in texts if part]


def _starts_recurrence_review(name: object, args: object) -> bool:
    if not isinstance(name, str) or not isinstance(args, dict):
        return False
    if name in ATK_SHELL_TOOLS:
        command = args.get("command")
        return isinstance(command, str) and _RECURRENCE_ROLE in command and _CLI_START.search(command) is not None
    if not any(name in (namespace + "start", namespace + "start_submit") for namespace in MCP_NAMESPACES):
        return False
    arguments = args.get("arguments") if name.endswith("__start_submit") else args
    role = arguments.get("subagent_md_path") if isinstance(arguments, dict) else None
    return isinstance(role, str) and _RECURRENCE_ROLE in role


def _sends_to_recurrence_review(name: object, args: object, review_sessions: set[str]) -> bool:
    if not review_sessions or not isinstance(name, str) or not isinstance(args, dict):
        return False
    if name in ATK_SHELL_TOOLS:
        command = args.get("command")
        return (
            isinstance(command, str)
            and _CLI_SEND.search(command) is not None
            and any(sid in command for sid in review_sessions)
        )
    if not any(name == namespace + "send_message" for namespace in MCP_NAMESPACES):
        return False
    sid = args.get("session_id")
    return isinstance(sid, str) and sid in review_sessions


def _extract_session_id_from_content(content: object) -> str | None:
    texts: list[str] = []
    if isinstance(content, str):
        texts.append(content)
    elif isinstance(content, list):
        texts.extend(block["text"] for block in content if isinstance(block, dict) and isinstance(block.get("text"), str))
    for text in texts:
        try:
            parsed = json.loads(text)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            sid = parsed.get("session_id")
            if isinstance(sid, str) and sid:
                return sid
            inner = parsed.get("result")
            if isinstance(inner, dict) and isinstance(inner.get("session_id"), str) and inner["session_id"]:
                return inner["session_id"]
        if match := _SESSION_ID_TEXT.search(text):
            return match.group(1)
    return None


def _collect_review_sessions(turns: list[tuple[str, list[dict]]]) -> set[str]:
    start_ids: set[str] = set()
    sessions: set[str] = set()
    for _, entries in reversed(turns):
        for entry in entries:
            message = entry.get("message")
            content = message.get("content") if isinstance(message, dict) else None
            for block in content if isinstance(content, list) else ():
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype == "tool_use" and _starts_recurrence_review(block.get("name"), block.get("input")):
                    tid = block.get("id")
                    if isinstance(tid, str) and tid:
                        start_ids.add(tid)
                elif (
                    btype == "tool_result"
                    and block.get("tool_use_id") in start_ids
                    and (sid := _extract_session_id_from_content(block.get("content")))
                ):
                    sessions.add(sid)
    return sessions


def _has_review_activity(entries: list[dict], review_sessions: set[str]) -> bool:
    for entry in entries:
        message = entry.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        for block in content if isinstance(content, list) else ():
            if not isinstance(block, dict) or block.get("type") != "tool_use":
                continue
            name, args = block.get("name"), block.get("input")
            if _starts_recurrence_review(name, args) or _sends_to_recurrence_review(name, args, review_sessions):
                return True
    return False


def _is_mutation_tool(name: object, args: object) -> bool:
    if not isinstance(name, str) or not isinstance(args, dict):
        return False
    if name in _MUTATION_TOOLS:
        return True
    if name not in ATK_SHELL_TOOLS:
        return False
    command = args.get("command")
    if not isinstance(command, str) or not command.strip():
        return False
    if name == "Bash":
        commands = [atk_advisory_tokens(invocation) for invocation in extract_bash_effects(command)]
    else:
        commands = [segment.tokens for segment in extract_execution_segments(command) if segment.resolved]
    for tokens in commands:
        if not tokens or {"--help", "-h"} & set(tokens):
            continue
        if is_atk_command(tokens):
            if len(tokens) >= 3 and tokens[1] == "wi" and tokens[2] in _WI_MUTATION_SUBCOMMANDS:
                return True
            if tokens[1:4] == ("wi", "process-loop", "tell"):
                return True
        if tokens[0] == "git" and len(tokens) >= 2 and tokens[1] in _GIT_MUTATION_SUBCOMMANDS:
            return True
    return False


def _has_mutation(entries: list[dict]) -> bool:
    for entry in entries:
        message = entry.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        for block in content if isinstance(content, list) else ():
            if (
                isinstance(block, dict)
                and block.get("type") == "tool_use"
                and _is_mutation_tool(block.get("name"), block.get("input"))
            ):
                return True
    return False


def _has_valid_prevention_line(text: str) -> bool:
    return any(
        (label := _PREVENTION_LABEL.match(line)) is not None and states_summary(line[label.end() :])
        for line in unquoted_lines(text)
    )


def _entries_have_valid_prevention(entries: list[dict]) -> bool:
    for _, _, text in delivered_messages(entries):
        if _has_valid_prevention_line(text):
            return True
    for entry in entries:
        if entry.get("type") != "assistant":
            continue
        message = entry.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        for block in content if isinstance(content, list) else ():
            if (
                isinstance(block, dict)
                and block.get("type") == "text"
                and isinstance(block.get("text"), str)
                and _has_valid_prevention_line(block["text"])
            ):
                return True
    return False


def _read_turns(path: str) -> list[tuple[str, list[dict]]] | None:
    """transcriptの非sidechainエントリを新しい順のターン列 `(human_id, entries)` で返す。  pyfltr: allow-comment"""
    turns: list[tuple[str, list[dict]]] = []
    current: list[dict] = []
    try:
        for line in _reverse_lines(path):
            entry = json.loads(line.decode("utf-8"))
            if not isinstance(entry, dict):
                return None
            if entry.get("isSidechain"):
                continue
            if human_prompt_text(entry) is not None:
                value = entry.get("uuid")
                current.reverse()
                turns.append((value if isinstance(value, str) and value else "", current))
                current = []
            else:
                current.append(entry)
    except OSError, ValueError, RecursionError:
        return None
    return turns


def active_correction_span(path: str, last_message: object = None) -> CorrectionSpan | None:
    """直近の未完了な是正ターンから現在までの区間を返す。間の承認ターンをまたいでも維持する。  pyfltr: allow-comment"""
    turns = _read_turns(path)
    if not turns:
        return None
    corr_idx: int | None = None
    for idx, (_, entries) in enumerate(turns):
        is_corr = _classified_as_correction(entries, last_message) if idx == 0 else classified(entries)
        if is_corr:
            corr_idx = idx
            break
    if corr_idx is None:
        return None
    human_id = turns[corr_idx][0]
    if not human_id:
        return None
    review_sessions = _collect_review_sessions(turns)
    span_turns = list(reversed(turns[: corr_idx + 1]))
    prior_entries = [entry for _, ents in span_turns[:-1] for entry in ents]
    if corr_idx > 0 and _has_review_activity(prior_entries, review_sessions) and _entries_have_valid_prevention(prior_entries):
        return None
    span_entries = [entry for _, ents in span_turns for entry in ents]
    current_entries = turns[0][1]
    return CorrectionSpan(
        human_id=human_id,
        entries=span_entries,
        current_entries=current_entries,
        review_started=_has_review_activity(span_entries, review_sessions),
        has_mutation=_has_mutation(current_entries),
    )


def recurrence_preflight_warning(payload: dict, draft: object) -> NoticeText | None:
    """send_to_user_preflightの下書きに`再発防止:`があり検収未起動なら警告文を返す。  pyfltr: allow-comment"""
    if (
        not is_main_agent_context(payload)
        or is_codex_payload(payload)
        or is_antigravity_payload(payload)
        or not isinstance(draft, str)
        or not any(_RECURRENCE_LINE.match(line) for line in unquoted_lines(draft))
    ):
        return None
    path = payload.get("transcript_path")
    if not isinstance(path, str) or not path:
        return None
    span = active_correction_span(path)
    if span is None or span.review_started:
        return None
    return RECURRENCE_REVIEW_NOT_STARTED


def _recurrence_notice(session_id: str, last_message: object, span: CorrectionSpan) -> str:
    if span.review_started:
        return ""
    if not has_delivered_result(span.current_entries) and not (
        isinstance(last_message, str) and any(_RECURRENCE_LINE.match(line) for line in unquoted_lines(last_message))
    ):
        return ""
    if not _claim(session_id, "recurrence", span.human_id):
        return ""
    return notice.warning_formatter(RECURRENCE_SOURCE)(
        RECURRENCE_REVIEW_NOT_STARTED,
        cause=RECURRENCE_SOURCE,
        session_id=session_id,
        removable_cause=True,
        fingerprint_input=span.human_id,
    )


def evaluate(payload_text: str) -> tuple[str, str]:
    try:
        payload = json.loads(payload_text)
    except ValueError:
        return "approve", ""
    if not isinstance(payload, dict) or not isinstance(session_id := payload.get("session_id"), str):
        return "approve", ""
    notice.set_warning_session_id(session_id)
    last_message = payload.get("last_assistant_message")
    texts: list[str] = []
    if (turn := _current_claude_turn(payload, session_id)) is not None:
        entries, human_id = turn
        texts.append(_missing_classification_notice(entries, last_message, session_id, human_id))
        if _classified_as_correction(entries, last_message):
            texts.append(_correction_notice(session_id, human_id))
    path = payload.get("transcript_path")
    if (
        session_id
        and is_main_agent_context(payload)
        and not is_codex_payload(payload)
        and not is_antigravity_payload(payload)
        and isinstance(path, str)
        and _position(path)
        and (span := active_correction_span(path, last_message)) is not None
    ):
        texts.append(_recurrence_notice(session_id, last_message, span))
    text = "\n".join(part for part in texts if part)
    return ("notify", text) if text else ("approve", "")


def _adds_wi(command: str, tool_name: str) -> bool:
    if tool_name == "Bash":
        commands = (atk_advisory_tokens(invocation) for invocation in extract_bash_effects(command))
    else:
        commands = (
            segment.tokens
            for segment in extract_execution_segments(command)
            if segment.resolved and is_atk_command(segment.tokens)
        )
    return any(tokens[1:3] == ("wi", "add") and not {"--help", "-h"} & set(tokens) for tokens in commands)


def intake_notice(payload: dict, tool_name: str, tool_input: dict, session_id: str) -> str:
    command = tool_input.get("command")
    if (
        not session_id
        or tool_name not in ATK_SHELL_TOOLS
        or not isinstance(command, str)
        or not is_main_agent_context(payload)
        or not _adds_wi(command, tool_name)
    ):
        return ""
    state = read_state(session_id)
    if termination_evidence_state.active_work(state, session_id) != _WORK:
        return ""
    origin = termination_evidence_state.active_work_origin(state, session_id)
    if intake_edit.intake_request_started(session_id, origin):
        return ""
    if not _claim(session_id, "intake", json.dumps(origin)):
        return ""
    return notice.warning_formatter(INTAKE_SOURCE)(
        INTAKE_REQUEST_NOT_STARTED,
        cause=INTAKE_SOURCE,
        session_id=session_id,
        removable_cause=True,
        fingerprint_input=json.dumps(origin),
    )


def _is_push_preview(arguments: tuple[str, ...]) -> bool:
    options = iter(arguments)
    for option in options:
        if option == "--":
            break
        if option in {"--help", "--dry-run"}:
            return True
        if option in termination_evidence_state._GIT_PUSH_VALUE_OPTIONS:
            next(options, None)
            continue
        if option.startswith("-") and not option.startswith("--"):
            for index, short in enumerate(option[1:], 1):
                if short in "nh":
                    return True
                if short == "o":
                    if index == len(option) - 1:
                        next(options, None)
                    break
    return False


def _git_information_only(arguments: tuple[str, ...]) -> bool:
    options = iter(arguments)
    for option in options:
        if option in {"--help", "--version", "--exec-path", "--html-path", "--man-path", "--info-path"}:
            return True
        if option.split("=", 1)[0] == "--list-cmds":
            return True
        if option in git_invocation.GLOBAL_OPTIONS_WITH_VALUE:
            next(options, None)
    return False


def _push_requested(command: str) -> bool:
    for invocation in extract_bash_effects(command):
        if (
            invocation.execution_known
            and (parsed := git_invocation.git_subcommand_tokens(invocation.segment)) is not None
            and parsed[0] == "push"
            and not _git_information_only(git_invocation.git_global_options(invocation.segment) or ())
            and not _is_push_preview(parsed[1])
        ):
            return True
    return False


def publish_notice(payload: dict, tool_name: str, tool_input: dict, session_id: str) -> str:
    command = tool_input.get("command")
    if (
        not session_id
        or tool_name != "Bash"
        or not isinstance(command, str)
        or not is_main_agent_context(payload)
        or not _push_requested(command)
        or os.environ.get(RUN_ID_ENV)
        or read_state(session_id).get(PROCESS_WI_STATE_KEY)
        or operation_skills.observation(session_id, MAIN_AGENT_ID, operation_skills.PUBLISH_SKILL) is not None
        or not _claim(session_id, "publish", "once")
    ):
        return ""
    return notice.warning_formatter(PUBLISH_SOURCE)(
        notice.NoticeText(
            "`git push`の前に`agent-toolkit:publish-changes`の起動を確認できない。",
            "公開前に`agent-toolkit:publish-changes`を起動してください。"
            "プロジェクトが公開スキルを指定していれば、それも起動してください。"
            "起動済みの手順は繰り返しません。push後はプロジェクトの公開規範にあるCI・レビュー確認の節を読み、"
            "CIの結果とレビューbotの指摘を確かめてください。",
        ),
        cause=PUBLISH_SOURCE,
        session_id=session_id,
        removable_cause=True,
    )


def x_post_id(url: object) -> str | None:
    """X投稿（`x.com`・`twitter.com`・`api.fxtwitter.com`）のURLなら投稿IDを返す。  pyfltr: allow-comment"""
    match = _X_POST_URL.match(url.strip()) if isinstance(url, str) else None
    return next((group for group in match.groups() if group), None) if match else None


def fetch_sources_notice(payload: dict, tool_name: str, tool_input: dict, session_id: str) -> str:
    if not session_id or tool_name != "WebFetch" or is_codex_payload(payload):
        return ""
    post_id = x_post_id(tool_input.get("url"))
    if post_id is None:
        return ""
    subject = resolve_hook_agent_id(payload)
    if operation_skills.observation(session_id, subject, operation_skills.FETCH_SOURCES_SKILL) is not None:
        return ""
    return notice.warning_formatter(FETCH_SOURCES_SOURCE)(
        notice_render.x_post_fetch(post_id=post_id),
        cause=FETCH_SOURCES_SOURCE,
        session_id=session_id,
        removable_cause=True,
        fingerprint_input=post_id,
    )
