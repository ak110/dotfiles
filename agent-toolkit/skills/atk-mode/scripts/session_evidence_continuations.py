from __future__ import annotations

import argparse
import collections
import dataclasses
import datetime
import json
import pathlib
import re
import socket
from collections.abc import Mapping
from typing import Any

from agent_toolkit._agents_server import peer_sessions
from agent_toolkit._agents_server.result_contract import (
    _VALID_CLASSIFICATIONS,
    has_completed_line,
    is_wait_statement,
)
from agent_toolkit._agents_server.result_projection import visible_result_lines
from agent_toolkit._common import (
    background_priority,
    registry_index,
    session_record_paths,
    session_registry,
    task_documents,
)
from agent_toolkit._common.delegated_session import FINAL_RESPONSE_NOTICE
from agent_toolkit._common.message_format import delegation_delivery_body, without_request_marker
from agent_toolkit._common.record_rows import RowHistory, decode_row, is_codex_event, is_codex_item, is_sidechain, rows
from agent_toolkit._common.runtime_identity import observed_model
from agent_toolkit._common.session_family import _codex_text_blocks, _text_blocks
from agent_toolkit._common.session_registry_records import parse_resume_info
from session_evidence_stats import _parse_cli_timestamp

_PLUGIN_ROOT = pathlib.Path(__file__).resolve().parents[3]

# 文面が示すのは形式の診断か不足申告の有無だけで、担当内で続けられる作業を残した返却かはどの文面でも判別できない。
# このため回復は全件をその点で理由不明として別に数える。 pyfltr: allow-comment(判断の理由)
AUTO_FORMAT_PREFIX = "直前の返却は返却形式の契約に適合しない。"
AUTO_RECHECK_PREFIX = "直前の不足申告の前提を一度再確認する。"
AUTO_RECOVERY_MARKER = "担当内で補える作業を完遂した上で所定の返却形式を返せ。"
CHILD_RESUME_PREFIX = "あなたが起動した子は終了した。"
PROCESS_RESUME_PREFIX = "この担当を動かすプロセスが途中で止まったため、同じ会話を続きから再開した。"
SUPERVISOR_PREFIX = "[スーパーバイザーから "
INFRA_RESUME_PATTERN = re.compile(
    # `turn`と書いた文面は2026年12月25日まで送っていた。 pyfltr: allow-comment(外部制約)
    r"\A(?:直前の(?:ターン|turn)は(?:モデルの過負荷|\S+の利用上限|Claudeの接続の失敗)|"
    # 2026-12-24まで、Codexの接続先を替えた後に送っていた文面。過去の記録の集計に残す。 pyfltr: allow-comment(判断の理由)
    r"以前の会話と実行結果を確認し、完了済みの操作を繰り返さず、未完了の作業を続けて所定の返却形式を返せ。)"
)
CONTINUATION_CUE = re.compile(r"続け|続行|完遂|再開|最後まで|残り|残工程|未完了|途中")
_CUE_NEGATION = re.compile(r"(?:続け|続行|再開)(?:せず|ず|ないで|しないで|不要)|だけ教えて|状況だけ|進捗だけ")
# 継続の語を含んでも別の対象や引用を伴う追送は前の返却の続きと確かめられないため判別不能へ倒す。
# pyfltr: allow-comment(判断の理由)
_PURE_CONTINUE = re.compile(
    r"(?:(?:では|じゃあ|はい|了解|OK)[、。,]?)?"
    r"(?:(?:残り|続き|残りの作業|残工程|作業|未完了の作業|未完了の部分|途中の作業)(?:を|は)?)?(?:最後まで)?"
    r"(?:続けて|続行して|再開して|完遂して|進めて|終えて|やって|続けよ|続行せよ|再開せよ|完遂せよ|進めよ)"
    r"(?:ください|下さい|くれ)?[。．.!！]?"
)
_INQUIRY = re.compile(r"教えて|知らせて|報告して|示して|ですか|ますか|[？?]|状況|進捗")
_CONTINUE_VERB = re.compile(r"続け|続行|再開|完遂|進め")
_CONTRACT_UPDATE_OPENING = '\n\n<atk-auto source="agents-server" kind="work-contract-update">'
_CLASSIFICATION_PREFIX = "続行できない区分:"
_REASON_PREFIX = "続行できない理由:"
_ANSWER_CLASSIFICATIONS = frozenset({"user_decision", "owner_input", "authorization", "external_wait"})

CONTINUATION_REASONS = ("auto_format", "auto_insufficiency_recheck", "auto_unknown", "owner_continue")
UNCOUNTED_KINDS = (
    "after_wait",
    "declared_stage",
    "answer",
    "new_work_or_inquiry",
    "infra_resume",
    "supervisor_message",
    "duplicate_for_same_return",
)


@dataclasses.dataclass
class Turn:
    delivery: str | None
    model: str | None
    effort: str | None
    final: str | None = None
    seconds: float | None = None


@dataclasses.dataclass(frozen=True)
class Role:
    name: str
    task: bool = False
    instructions: frozenset[str] = frozenset()
    result_heads: tuple[str, ...] = ()


@dataclasses.dataclass(frozen=True)
class Delegation:
    engine: str
    model_type: str | None
    role: Role
    followups: tuple[str, ...]
    turns: tuple[Turn, ...]


def _role(info: session_registry.ResumeInfo) -> Role:
    document = task_documents.launched_task_document(info.launch_info.prompt)
    if document is None:
        return Role(info.launch_kind)
    name = document.name.removesuffix(task_documents.TASK_DOCUMENT_SUFFIX)
    if not document.is_file():
        document = task_documents.find_role_document(_PLUGIN_ROOT, document.name) or document
    try:
        declaration = task_documents.read_declaration(document)
    except OSError, UnicodeError, ValueError:
        return Role(name, task=True)
    if isinstance(declaration, str):
        return Role(name, task=True)
    return Role(
        name,
        task=True,
        instructions=frozenset(item.instruction for item in declaration.continuations),
        result_heads=declaration.result_heads,
    )


def return_state(text: str | None, role: Role) -> str:
    if not text or not text.strip():
        return "missing"
    if is_wait_statement(text, role.result_heads):
        return "wait"
    visible = visible_result_lines(text)
    lines = [line.strip() for line in visible if line.strip()]
    if not lines:
        return "unknown"
    classes = [
        line.strip().removeprefix(_CLASSIFICATION_PREFIX).strip().strip("`")
        for line, following in zip(visible, visible[1:], strict=False)
        if _paired_reason(line, following)
    ]
    if classes:
        return "cannot_continue:" + (classes[0] if classes[0] in _VALID_CLASSIFICATIONS else "invalid")
    if has_completed_line(lines) or any(lines[0].startswith(head) for head in role.result_heads):
        return "completed"
    return "unknown" if role.task or role.name == "shell" else "no_success_line"


def _paired_reason(line: str, following: str) -> bool:
    indent = line[: len(line) - len(line.lstrip())]
    return (
        line.startswith(indent + _CLASSIFICATION_PREFIX)
        and following.startswith(indent + _REASON_PREFIX)
        and bool(following.removeprefix(indent + _REASON_PREFIX).strip())
    )


def delivered_text(body: str) -> str:
    body = without_request_marker(body)
    head, opening, notice = body.rpartition(_CONTRACT_UPDATE_OPENING)
    if opening and notice.rstrip().endswith("</atk-auto>") and "<atk-auto" not in notice:
        body = head
    return without_request_marker(body)


def _owner_input_after_incomplete(body: str) -> str:
    if _PURE_CONTINUE.fullmatch("".join(body.split())):
        return "owner_continue"
    if _CUE_NEGATION.search(body) or _CONTINUE_VERB.search(body):
        return "unidentified"
    return "new_work_or_inquiry" if _INQUIRY.search(body) else "unidentified"


def classify_input(body: str, previous: str | None, delegation: Delegation, *, occurrences: int = 1) -> str:
    state = return_state(previous, delegation.role)
    if state == "wait" or body.startswith(CHILD_RESUME_PREFIX):
        return "after_wait"
    body = delivered_text(body)
    if body.startswith(PROCESS_RESUME_PREFIX):
        return "infra_resume"
    if body.startswith(SUPERVISOR_PREFIX):
        return "supervisor_message"
    recorded = sum(followup.strip() == body for followup in delegation.followups)
    if 0 < recorded < occurrences:
        return "unidentified"
    if recorded:
        first = body.partition("\n")[0].strip().removesuffix("。")
        if first in delegation.role.instructions:
            return "declared_stage"
        if state == "completed":
            return "unidentified" if CONTINUATION_CUE.search(body) else "new_work_or_inquiry"
        if state.removeprefix("cannot_continue:") in _ANSWER_CLASSIFICATIONS:
            return "answer"
        if state.startswith("cannot_continue:") or state == "no_success_line":
            return _owner_input_after_incomplete(body)
        return "unidentified"
    if body.startswith(AUTO_FORMAT_PREFIX):
        return "auto_format"
    if body.startswith(AUTO_RECHECK_PREFIX):
        return "auto_insufficiency_recheck"
    if INFRA_RESUME_PATTERN.match(body):
        return "infra_resume"
    if AUTO_RECOVERY_MARKER in body and body.rstrip().endswith(FINAL_RESPONSE_NOTICE):
        return "auto_unknown"
    return "unidentified"


def _codex_turns(path: pathlib.Path) -> list[Turn]:
    turns: list[Turn] = []
    with path.open("rb") as stream:
        for raw in stream:
            if not any(key in raw for key in (b"task_started", b"turn_context", b"task_complete", b'"user"')):
                continue
            if (entry := decode_row(raw)) is None:
                continue
            payload = entry.get("payload")
            if not isinstance(payload, dict):
                continue
            kind = payload.get("type")
            if is_codex_event(entry) and kind == "task_started":
                if payload.get("root_turn_id", payload.get("turn_id")) == payload.get("turn_id"):
                    turns.append(Turn(None, None, None))
            elif not turns:
                continue
            elif entry.get("type") == "turn_context":
                turns[-1].model = observed_model(entry, "codex")
                turns[-1].effort = payload.get("effort") if isinstance(payload.get("effort"), str) else None
            elif is_codex_item(entry) and kind == "message" and payload.get("role") == "user":
                body = delegation_delivery_body("\n".join(_codex_text_blocks(payload.get("content"))))
                if body is not None and turns[-1].delivery is None:
                    turns[-1].delivery = body
            elif is_codex_event(entry) and kind == "task_complete":
                message = payload.get("last_agent_message")
                turns[-1].final = message if isinstance(message, str) else None
                duration = payload.get("duration_ms")
                if isinstance(duration, (int, float, str)) and str(duration).isdigit():
                    turns[-1].seconds = int(duration) / 1000
    return turns


def _claude_turns(path: pathlib.Path, turn_seq: int) -> list[Turn] | None:
    segments: list[tuple[Turn, str]] = []
    pending_tools: set[str] = set()
    after_tool_result = False
    ended = False
    with path.open("rb") as stream:
        for entry in (row.entry for row in rows(stream, history=RowHistory())):
            message = entry.get("message")
            if not isinstance(message, dict) or is_sidechain(entry):
                continue
            content = message.get("content")
            blocks = [block for block in content if isinstance(block, dict)] if isinstance(content, list) else []
            if entry.get("type") == "user":
                results = {str(block.get("tool_use_id")) for block in blocks if block.get("type") == "tool_result"}
                if results:
                    pending_tools -= results
                    after_tool_result = True
                    continue
                body = delegation_delivery_body("\n".join(_text_blocks(content)))
                if body is None:
                    continue
                if not segments or ended:
                    kind = "start"
                elif pending_tools or after_tool_result:
                    kind = "steer"
                else:
                    kind = "unknown"
                segments.append((Turn(body, None, None), kind))
                if kind != "steer":
                    ended, pending_tools, after_tool_result = False, set(), False
            elif entry.get("type") == "assistant" and segments:
                after_tool_result = False
                pending_tools |= {str(block.get("id")) for block in blocks if block.get("type") == "tool_use"}
                model = observed_model(entry, "claude")
                if entry.get("isApiErrorMessage") is True:
                    ended = True
                elif model is not None:
                    ended = message.get("stop_reason") == "end_turn"
                if model is not None:
                    effort = entry.get("effort")
                    segments[-1][0].model = model
                    segments[-1][0].effort = effort if isinstance(effort, str) and effort else None
    starts = sum(kind == "start" for _turn, kind in segments)
    unknown = sum(kind == "unknown" for _turn, kind in segments)
    if starts == turn_seq:
        new_turn = {"start"}
    elif starts + unknown == turn_seq:
        new_turn = {"start", "unknown"}
    else:
        return None
    turns: list[Turn] = []
    for turn, kind in segments:
        if kind in new_turn:
            turns.append(turn)
        elif turn.model is not None:
            turns[-1].model, turns[-1].effort = turn.model, turn.effort
    return turns


def launched_at(
    session_id: str, runner_records: Mapping[str, dict[str, Any]]
) -> tuple[session_registry.ResumeInfo | None, datetime.datetime | None]:
    if (record := runner_records.get(session_id)) is not None:
        info = parse_resume_info(record)
    else:
        try:
            resolution = session_registry.resolve_conversation(session_id)
        except OSError, ValueError:
            return None, None
        info = resolution.resume_info or resolution.handoff_info
    if info is None or info.launch_info.created_at is None:
        return info, None
    try:
        return info, _parse_cli_timestamp(info.launch_info.created_at)
    except ValueError:
        return info, None


def load_delegation(
    session_id: str,
    info: session_registry.ResumeInfo,
    *,
    codex_home: pathlib.Path | None = None,
    claude_home: pathlib.Path | None = None,
) -> tuple[Delegation | None, str | None]:
    if info.engine not in {"codex", "claude"}:
        return None, f"unsupported_engine:{info.engine}"
    record = session_record_paths.find_session_record(session_id, codex_home=codex_home, claude_home=claude_home)
    if record is None or record.engine != info.engine or len(record.paths) != 1:
        return None, "record_unresolved"
    try:
        turns = _codex_turns(record.paths[0]) if info.engine == "codex" else _claude_turns(record.paths[0], info.turn_seq) or []
    except OSError:
        return None, "record_unreadable"
    if len(turns) != info.turn_seq or not turns or turns[0].delivery is None:
        return None, "turn_boundary_unresolved"
    finals = dict(info.launch_info.final_responses)
    for index, turn in enumerate(turns, 1):
        turn.final = finals.get(index, turn.final)
    delegation = Delegation(info.engine, info.model_type, _role(info), info.launch_info.followup_prompts, tuple(turns))
    return delegation, None


def _group_key(delegation: Delegation, turn: Turn) -> tuple[str, str | None, str | None, str | None, str]:
    return delegation.engine, turn.model, turn.effort, delegation.model_type, delegation.role.name


def _empty_group() -> dict[str, Any]:
    return {
        "delegations": 0,
        "returns": 0,
        "final_returns": 0,
        "delegations_with_continuation": 0,
        "continuations": dict.fromkeys(CONTINUATION_REASONS, 0),
        "auto_left_work_unidentified": 0,
        "unidentified": 0,
        "uncounted": dict.fromkeys(UNCOUNTED_KINDS, 0),
        "final_without_continuation": collections.Counter(),
        "final_incomplete_with_unidentified_input": 0,
        "final_state_unknown": 0,
        "continuation_turn_seconds": 0.0,
        "continuation_turn_seconds_missing": 0,
    }


def tally(delegations: list[Delegation]) -> tuple[dict[tuple, dict[str, Any]], dict[str, int]]:
    groups: dict[tuple, dict[str, Any]] = collections.defaultdict(_empty_group)
    summary: dict[str, int] = dict.fromkeys(
        (
            "delegations_with_continuation",
            "delegations_incomplete_without_continuation",
            "delegations_incomplete_with_unidentified_input",
            "delegations_without_return",
            "delegations_final_state_unknown",
        ),
        0,
    )
    for delegation in delegations:
        continued: set[tuple] = set()
        touched: set[tuple] = set()
        unidentified = False
        consumed_returns: set[int] = set()
        last_return: int | None = None
        starts = collections.Counter(delivered_text(turn.delivery) for turn in delegation.turns[1:] if turn.delivery)
        for index, turn in enumerate(delegation.turns):
            if index and turn.delivery is not None and last_return is not None:
                previous = delegation.turns[last_return]
                key = _group_key(delegation, previous)
                kind = classify_input(
                    turn.delivery, previous.final, delegation, occurrences=starts[delivered_text(turn.delivery)]
                )
                if kind in CONTINUATION_REASONS and last_return in consumed_returns:
                    kind = "duplicate_for_same_return"
                group = groups[key]
                if kind in CONTINUATION_REASONS:
                    consumed_returns.add(last_return)
                    group["continuations"][kind] += 1
                    if kind.startswith("auto_"):
                        group["auto_left_work_unidentified"] += 1
                    continued.add(key)
                    if turn.seconds is None:
                        group["continuation_turn_seconds_missing"] += 1
                    else:
                        group["continuation_turn_seconds"] += turn.seconds
                elif kind == "unidentified":
                    group["unidentified"] += 1
                    unidentified = True
                else:
                    group["uncounted"][kind] += 1
            if turn.final is not None and turn.final.strip():
                groups[_group_key(delegation, turn)]["returns"] += 1
                touched.add(_group_key(delegation, turn))
                last_return = index
        for key in continued:
            groups[key]["delegations_with_continuation"] += 1
        for key in touched:
            groups[key]["delegations"] += 1
        summary["delegations_with_continuation"] += bool(continued)
        if last_return is None:
            summary["delegations_without_return"] += 1
            continue
        final_turn = delegation.turns[last_return]
        final_group = groups[_group_key(delegation, final_turn)]
        final_group["final_returns"] += 1
        state = return_state(final_turn.final, delegation.role)
        if continued or state in {"completed", "wait"}:
            continue
        if state in {"unknown", "missing"}:
            summary["delegations_final_state_unknown"] += 1
            final_group["final_state_unknown"] += 1
        elif unidentified:
            summary["delegations_incomplete_with_unidentified_input"] += 1
            final_group["final_incomplete_with_unidentified_input"] += 1
        else:
            final_group["final_without_continuation"][state] += 1
            summary["delegations_incomplete_without_continuation"] += 1
    return groups, summary


def _period(value: str, *, end: bool) -> datetime.datetime:
    moment = _parse_cli_timestamp(value)
    if end and len(value) == 10:
        moment = _parse_cli_timestamp((datetime.date.fromisoformat(value) + datetime.timedelta(days=1)).isoformat())
    return moment


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="atk run-script continuation-count",
        description=(
            "agents_serverの登録簿から解決できた委譲先の記録で、継続の入力を送った委譲と継続なしの未完了を、"
            "帰属するターンのengine・model・effort・model_type・役割別に数える。本文と識別子は出力しない。"
        ),
        epilog=(
            "continuations: auto_format=返却形式の診断を伴う自動の回復、auto_insufficiency_recheck=不足の申告の再確認、"
            "auto_unknown=診断の種類を文面から判別できない自動の回復、owner_continue=未完了の返却への委譲元の継続指示。"
            "auto_left_work_unidentifiedは自動の回復の件数で、担当内で続けられる作業を残した返却かはどの文面でも判別できない"
            "（0件や形式だけの不適合と読まない）。"
            "unidentifiedは出所か目的を判別できない入力。uncountedは継続に数えない入力で、after_wait=待機の後、"
            "declared_stage=役割の定型の工程継続、answer=判断・入力・認可・外部の待ちを求めた返却への回答、"
            "new_work_or_inquiry=完了の後の新しい依頼や照会と、未完了の後の照会、infra_resume=障害の後の自動の再開、supervisor_message=process-loopのスーパーバイザーからの伝言、"
            "duplicate_for_same_return=同じ返却への2回目以降の継続。継続は直前の返却、継続なしの未完了は最終の返却のターンに帰属させる。"
            "modelとeffortは記録の観測値（Codexはturn_context、Claudeはassistant行）だけを使い、無ければnullの欠測とする。"
        ),
    )
    parser.add_argument(
        "--since",
        required=True,
        help="実行ホストの登録簿にある委譲の起動日時の開始。YYYY-MM-DDかISO 8601日時。開始を含む。",
    )
    parser.add_argument("--until", required=True, help="起動日時の終了日（その日を含む）またはISO 8601日時（終了を含まない）。")
    args = parser.parse_args(argv)
    try:
        since, until = _period(args.since, end=False), _period(args.until, end=True)
        if since >= until:
            raise ValueError("開始は終了より前を指定する")
    except ValueError, OverflowError:
        parser.error("範囲をYYYY-MM-DDかISO 8601日時で指定する。開始は終了より前を指定する。")
    excluded: collections.Counter[str] = collections.Counter()
    delegations: list[Delegation] = []
    registered = undated = 0
    runner_records = peer_sessions.launch_records()
    registered_ids = {path.stem for path in session_registry.registry_directory().glob("*.json")}
    conversations = registry_index.runner_conversations()
    # 起動に失敗してやり直した会話は記録がなく、同じ担当の記録のある会話が代表する。 pyfltr: allow-comment(判断の理由)
    abandoned = {
        session_id
        for session_id, agent in conversations.items()
        if session_id not in runner_records and not runner_records.keys().isdisjoint(agent.conversations)
    }
    for session_id in sorted((registered_ids | conversations.keys()) - abandoned):
        info, launched = launched_at(session_id, runner_records)
        if launched is None:
            undated += 1
            continue
        if not since <= launched < until:
            continue
        registered += 1
        assert info is not None
        delegation, reason = load_delegation(session_id, info)
        if delegation is None:
            excluded[reason or "unknown"] += 1
        else:
            delegations.append(delegation)
    groups, summary = tally(delegations)
    rows = [
        {
            "engine": key[0],
            "model": key[1],
            "effort": key[2],
            "model_type": key[3],
            "role": key[4],
            **{name: dict(value) if isinstance(value, collections.Counter) else value for name, value in group.items()},
        }
        for key, group in sorted(groups.items(), key=lambda item: tuple(str(part) for part in item[0]))
    ]
    print(
        json.dumps(
            {
                "host": socket.gethostname(),
                "since": since.astimezone().isoformat(),
                "until_exclusive": until.astimezone().isoformat(),
                "registered_in_period": registered,
                "undated_registrations": undated,
                "analyzed_delegations": len(delegations),
                "excluded": dict(sorted(excluded.items())),
                **summary,
                "unattributed_values": "modelとeffortのnullは該当ターンの記録に観測値が無い欠測",
                "acceptance": "欠測（登録簿と委譲先の記録に委譲元の受け入れが残らない）",
                "tokens": "全件欠測（ターンごとに集計していない）",
                "auto_recovery_left_work": (
                    "理由不明（auto_left_work_unidentified）。回復の文面は形式の診断と不足申告の有無だけを示し、"
                    "担当内で続けられる作業を残した返却かは記録から判別できない"
                ),
                "groups": rows,
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    background_priority.lower_for_direct_run(__file__)
    raise SystemExit(main())
