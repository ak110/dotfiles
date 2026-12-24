"""Claude Code・Codex・Antigravityの保存済みセッション記録（JSON Lines）の形式の解釈。  pyfltr: allow-comment

記録の保存先の規約（接尾辞、Codexのロールアウトの接頭辞、ファイル名から取り出す識別子、サブエージェント記録の配置）と、
記録の行の解析、表示用のイベント列への変換を1か所に持つ。セッション画面、`atk agents`のログ出力、
振り返りの証拠抽出とSSH先のリモートヘルパーがこのモジュールを使う。
記録パスの判定は`agent_toolkit._common.session_record_paths`を使う。
保存先を指定しない場合に使う各ホストのホームは`agent_toolkit._common.host_homes`が解決する。
リモートヘルパーはSSH先で標準ライブラリと`platformdirs`だけを与えて起動するため、本モジュールは
それ以外のパッケージと`_atk`の他のモジュールに依存しない。
"""

from __future__ import annotations

import dataclasses
import datetime
import json
import pathlib
import typing
from collections.abc import Iterator

from agent_toolkit._common import display_time, message_format
from agent_toolkit._common import session_record_paths as _record_paths
from agent_toolkit._common.agy_records import normalize_entries
from agent_toolkit._common.compaction_copies import RowHistory
from agent_toolkit._common.json_lines import split_lines
from agent_toolkit._common.runtime_inserted import is_runtime_generated, is_runtime_inserted_text
from agent_toolkit._common.transcript import queued_delegation_delivery, queued_prompt_text

RECORD_SUFFIX = _record_paths.RECORD_SUFFIX
CODEX_ROLLOUT_PREFIX = _record_paths.CODEX_ROLLOUT_PREFIX

SUMMARY_TEXT_LIMIT = 2000
"""会話の流れを要約する表示で1件の本文に残す文字数。

振り返りの通常表示と、`--verbose`を付けない`atk agents logs`のtext表示が共有する。
"""

OMISSION_MARK = "…[省略]"
"""要約表示で本文を切り詰めた位置に付ける標識。"""


def is_question_tool(name: str) -> bool:
    """MCPの接頭辞などの修飾を除いて、ユーザーへ質問するツールかを返す。  pyfltr: allow-comment"""
    return name.casefold().rsplit("__", 1)[-1].rsplit(".", 1)[-1] in {
        "askuserquestion",
        "request_user_input",
        "request_user_input_async",
    }


def claude_session_records(claude_home: pathlib.Path) -> Iterator[pathlib.Path]:
    """Claude Codeのセッション本体の記録を返す。

    記録階層は深さ2（`<claude_home>/projects/<project>/<session-uuid>.jsonl`）をセッション本体とする。
    サブエージェント記録は深さ4に置かれ、本体とは別に`claude_subagents`で解決する。
    """
    projects = claude_home / "projects"
    if not projects.is_dir():
        return
    for project_dir in projects.iterdir():
        if not project_dir.is_dir():
            continue
        for path in project_dir.glob(f"*{RECORD_SUFFIX}"):
            if path.is_file():
                yield path


def codex_session_records(codex_home: pathlib.Path) -> Iterator[pathlib.Path]:
    yield from _record_paths.codex_rollouts(codex_home)


agy_session_id = _record_paths.agy_session_id


def agy_events(records: typing.Iterable[dict[str, typing.Any]]) -> list[SessionEvent]:
    return claude_events(normalize_entries(list(records)))[0]


def parsed_records(path: pathlib.Path) -> Iterator[dict[str, typing.Any]]:
    history = RowHistory()
    with path.open(encoding="utf-8") as record_file:
        for line in record_file:
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(record, dict) and not history.repeats(record):
                yield record


type EventKind = typing.Literal[
    "user", "developer", "assistant", "injected", "compact_boundary", "thinking", "tool_call", "tool_result", "usage", "error"
]


@dataclasses.dataclass(frozen=True, slots=True)
class SessionEvent:
    kind: EventKind
    timestamp: str | None
    text: str | None = None
    name: str | None = None
    usage: dict[str, typing.Any] | None = None
    detail: dict[str, typing.Any] | None = None
    call_id: str | None = None
    message_id: str | None = None
    initial_work: bool = False
    line: int | None = None
    ordinal: int | None = None

    def to_json(self) -> dict[str, typing.Any]:
        result = dataclasses.asdict(self)
        if self.timestamp:
            result["timestamp"] = display_time.local_iso(self.timestamp)
        result.pop("call_id")
        result.pop("message_id")
        if self.line is None:
            result.pop("line")
            result.pop("ordinal")
        if not self.initial_work:
            result.pop("initial_work")
        return result


def as_text(value: typing.Any) -> str | None:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts: list[str] = []
        for block in value:
            if not isinstance(block, dict):
                continue
            text = block.get("text")
            if isinstance(text, str) and text:
                parts.append(text)
        return "\n".join(parts) if parts else None
    return None


def claude_events(records: typing.Iterable[dict[str, typing.Any]]) -> tuple[list[SessionEvent], dict[str, typing.Any]]:
    """Claude Codeの記録を表示モデルのイベント列とトークン集計へ変換する。"""
    events: list[SessionEvent] = []
    startup = True
    totals: dict[str, typing.Any] = {"input_tokens": None, "output_tokens": None}
    for record in records:
        line = record.get("_serve_line")
        kind = record.get("type")
        timestamp = record.get("timestamp") if isinstance(record.get("timestamp"), str) else None
        attachment = record.get("attachment")
        if kind == "attachment" and isinstance(attachment, dict):
            origin = attachment.get("origin")
            if (
                attachment.get("type") == "queued_command"
                and isinstance(origin, dict)
                and origin.get("kind") == "human"
                and attachment.get("commandMode") != "task-notification"
                and (prompt := queued_prompt_text(attachment.get("prompt"))) is not None
            ):
                events.append(SessionEvent(kind="user", timestamp=timestamp, text=prompt, line=line, ordinal=0))
                startup = False
            elif (delivery := queued_delegation_delivery(attachment)) is not None:
                events.append(SessionEvent(kind="injected", timestamp=timestamp, text=delivery, line=line, ordinal=0))
                startup = False
            continue
        if kind == "system" and record.get("subtype") == "compact_boundary":
            metadata = record.get("compactMetadata")
            events.append(
                SessionEvent(
                    kind="compact_boundary",
                    line=line,
                    ordinal=0,
                    timestamp=timestamp,
                    text=as_text(record.get("content")),
                    detail=dict(metadata) if isinstance(metadata, dict) else None,
                )
            )
            continue
        message = record.get("message")
        if kind not in {"user", "assistant"} or not isinstance(message, dict):
            continue
        message_id = message.get("id") if kind == "assistant" and isinstance(message.get("id"), str) else None
        runtime_generated = kind == "user" and is_runtime_generated(record)
        usage = message.get("usage") if isinstance(message.get("usage"), dict) else None
        if usage is not None:
            for key in ("input_tokens", "output_tokens"):
                value = usage.get(key)
                if isinstance(value, int):
                    totals[key] = (totals[key] or 0) + value
        content = message.get("content")
        if not isinstance(content, list):
            text = as_text(content)
            event_kind: EventKind = (
                "injected" if kind == "user" and (runtime_generated or text and is_runtime_inserted_text(text)) else kind
            )
            event = SessionEvent(kind=event_kind, timestamp=timestamp, text=text, usage=usage, message_id=message_id)
            event, startup = _record_initial_work(event, startup, from_user=kind == "user")
            events.append(dataclasses.replace(event, line=line, ordinal=0))
            continue
        ordinal = 0
        for block in content:
            if not isinstance(block, dict):
                continue
            event = _claude_block_event(
                block, kind, timestamp, usage, runtime_generated=runtime_generated, message_id=message_id
            )
            event, startup = _record_initial_work(event, startup, from_user=kind == "user" and block.get("type") == "text")
            events.append(dataclasses.replace(event, line=line, ordinal=ordinal))
            ordinal += 1
    return events, totals


def _claude_block_event(
    block: dict[str, typing.Any],
    kind: EventKind,
    timestamp: str | None,
    usage: dict[str, typing.Any] | None,
    *,
    runtime_generated: bool = False,
    message_id: str | None = None,
) -> SessionEvent:
    """メッセージの1ブロックを表示モデルのイベントへ変換する。"""
    block_type = block.get("type")
    if block_type == "thinking":
        return SessionEvent(kind="thinking", timestamp=timestamp, text=as_text(block.get("thinking")), message_id=message_id)
    if block_type == "tool_use":
        return SessionEvent(
            kind="tool_call",
            timestamp=timestamp,
            name=block.get("name") if isinstance(block.get("name"), str) else None,
            detail={"input": block.get("input")},
            call_id=block.get("id") if isinstance(block.get("id"), str) else None,
            message_id=message_id,
        )
    if block_type == "tool_result":
        return SessionEvent(
            kind="tool_result",
            timestamp=timestamp,
            text=as_text(block.get("content")),
            detail={"is_error": block.get("is_error")} if "is_error" in block else None,
            call_id=block.get("tool_use_id") if isinstance(block.get("tool_use_id"), str) else None,
        )
    text = as_text(block.get("text"))
    event_kind: EventKind = (
        "injected"
        if kind == "user" and block_type == "text" and (runtime_generated or text and is_runtime_inserted_text(text))
        else kind
    )
    return SessionEvent(kind=event_kind, timestamp=timestamp, text=text, usage=usage, message_id=message_id)


def claude_subagents(record_path: pathlib.Path) -> list[dict[str, typing.Any]] | None:
    directory = record_path.with_suffix("") / "subagents"
    if not directory.is_dir():
        return None
    found: list[dict[str, typing.Any]] = []
    for meta_path in sorted(directory.glob("*.meta.json")):
        try:
            metadata = json.loads(meta_path.read_text(encoding="utf-8"))
        except OSError, json.JSONDecodeError:
            continue
        if not isinstance(metadata, dict):
            continue

        agent_id = meta_path.name.removesuffix(".meta.json")
        agent_record = meta_path.with_name(f"{agent_id}{RECORD_SUFFIX}")
        found.append(
            {
                "agent_id": agent_id,
                "agent_type": metadata.get("agentType"),
                "description": metadata.get("description"),
                "spawn_depth": metadata.get("spawnDepth"),
                "parent_agent_id": metadata.get("parentAgentId"),
                "model": metadata.get("model"),
                "path": str(agent_record) if agent_record.is_file() else None,
            }
        )
    return found or None


def claude_subagent_records(record_path: pathlib.Path) -> list[tuple[str, pathlib.Path, str]]:
    subagents = claude_subagents(record_path) or []
    agent_paths = {item["agent_id"]: item["path"] for item in subagents if item["path"]}
    found: list[tuple[str, pathlib.Path, str]] = []
    for item in subagents:
        child_path = item["path"]
        if not child_path:
            continue
        parent_id = item.get("parent_agent_id")
        parent_path = (
            agent_paths.get(parent_id) or agent_paths.get(f"agent-{parent_id}") if isinstance(parent_id, str) else None
        )
        if parent_path is None and item.get("spawn_depth") == 1:
            parent_path = str(record_path)
        if parent_path is None:
            continue
        found.append((item["agent_id"], pathlib.Path(child_path), parent_path))
    return found


def codex_events(records: typing.Iterable[dict[str, typing.Any]]) -> tuple[list[SessionEvent], dict[str, typing.Any]]:
    """Codexのロールアウトを表示モデルのイベント列とトークン集計へ変換する。"""
    events: list[SessionEvent] = []
    startup = True
    delegation_launched = False
    possible_notices: list[int] = []
    totals: dict[str, typing.Any] = {"input_tokens": None, "output_tokens": None}
    for record in records:
        line = record.get("_serve_line")
        timestamp = record.get("timestamp") if isinstance(record.get("timestamp"), str) else None
        payload = record.get("payload")
        if not isinstance(payload, dict):
            continue
        record_type = record.get("type")
        if record_type == "event_msg":
            _codex_apply_token_count(payload, totals)
            item = payload.get("item") if payload.get("type") == "item_completed" else None
            if isinstance(item, dict) and item.get("type") == "CommandExecution":
                call_id = item.get("id") if isinstance(item.get("id"), str) else None
                events.append(
                    SessionEvent(
                        kind="tool_call",
                        timestamp=timestamp,
                        name="CommandExecution",
                        call_id=call_id,
                        detail={"input": item.get("command")},
                        line=line,
                        ordinal=0,
                    )
                )
                events.append(
                    SessionEvent(
                        kind="tool_result",
                        timestamp=timestamp,
                        call_id=call_id,
                        text=as_text(item.get("aggregated_output")),
                        detail={"is_error": item.get("status") == "failed" or item.get("exit_code") not in (None, 0)},
                        line=line,
                        ordinal=1,
                    )
                )
            continue
        if record_type == "compacted":
            events.append(
                SessionEvent(
                    kind="compact_boundary",
                    line=line,
                    ordinal=0,
                    timestamp=timestamp,
                    text=as_text(payload.get("message")) or None,
                    detail={"window_number": payload.get("window_number")},
                )
            )
            continue
        if record_type != "response_item":
            continue
        event = _codex_payload_event(payload, timestamp)
        if event is None:
            continue
        if startup and event.text and payload.get("role") == "developer":
            delegation_launched |= message_format.has_delegation_launch_prompt(event.text)
            if event.kind == "developer" and event.text.strip() == message_format.delegation_notice_text():
                possible_notices.append(len(events))
        event, startup = _record_initial_work(event, startup, from_user=payload.get("role") == "user")
        if event.initial_work and event.text:
            delegation_launched |= message_format.delegation_delivery_body(event.text) is not None
        events.append(dataclasses.replace(event, line=line, ordinal=0))
    if delegation_launched:
        for index in possible_notices:
            events[index] = dataclasses.replace(events[index], kind="injected")
    return events, totals


def _record_initial_work(event: SessionEvent, startup: bool, *, from_user: bool) -> tuple[SessionEvent, bool]:
    if not startup or not event.text or not event.text.strip():
        return event, startup
    if from_user and (
        message_format.has_startup_goal(event.text) or message_format.delegation_delivery_body(event.text) is not None
    ):
        return dataclasses.replace(event, initial_work=True), False
    return event, event.kind not in {"user", "assistant"}


def _codex_apply_token_count(payload: dict[str, typing.Any], totals: dict[str, typing.Any]) -> None:
    """`token_count`イベントの累計値をトークン集計へ反映する。

    Codexは累計値を通知するため、加算せず最後に観測した値で置き換える。
    """
    if payload.get("type") != "token_count":
        return
    info = payload.get("info")
    usage = info.get("total_token_usage") if isinstance(info, dict) else None
    if not isinstance(usage, dict):
        return
    for key, source in (("input_tokens", "input_tokens"), ("output_tokens", "output_tokens")):
        value = usage.get(source)
        if isinstance(value, int):
            totals[key] = value


def _codex_payload_event(payload: dict[str, typing.Any], timestamp: str | None) -> SessionEvent | None:
    payload_type = payload.get("type")
    if payload_type == "reasoning":
        summary = payload.get("summary")
        return SessionEvent(kind="thinking", timestamp=timestamp, text=as_text(summary))
    if payload_type in {"function_call", "custom_tool_call"}:
        return SessionEvent(
            kind="tool_call",
            timestamp=timestamp,
            name=payload.get("name") if isinstance(payload.get("name"), str) else None,
            detail={"input": payload.get("arguments", payload.get("input"))},
            call_id=payload.get("call_id") if isinstance(payload.get("call_id"), str) else None,
        )
    if payload_type in {"function_call_output", "custom_tool_call_output"}:
        output = payload.get("output")
        return SessionEvent(
            kind="tool_result",
            timestamp=timestamp,
            text=as_text(output) or _stringify(output),
            call_id=payload.get("call_id") if isinstance(payload.get("call_id"), str) else None,
        )
    if payload_type not in (None, "message") or payload_type is None and "content" not in payload:
        return None
    role = payload.get("role")
    roles: dict[str, EventKind] = {"user": "user", "developer": "developer", "assistant": "assistant"}
    kind: EventKind = roles.get(role, "assistant") if isinstance(role, str) else "assistant"
    text = as_text(payload.get("content"))
    if kind in {"user", "developer"} and text and is_runtime_inserted_text(text):
        kind = "injected"
    return SessionEvent(kind=kind, timestamp=timestamp, text=text)


def _stringify(value: typing.Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False)


def codex_metadata(records: typing.Iterable[dict[str, typing.Any]]) -> dict[str, typing.Any]:
    for record in records:
        if record.get("type") != "session_meta":
            continue
        payload = record.get("payload")
        if isinstance(payload, dict):
            return {"cwd": payload.get("cwd"), "started_at": payload.get("timestamp")}
        break
    return {"cwd": None, "started_at": None}


def claude_session_name(records: typing.Iterable[dict[str, typing.Any]]) -> str | None:
    """Claude Codeの記録からセッション名を返す。

    `/rename`などで付けた名前（最後の`custom-title`の`customTitle`）を優先し、
    なければClaude Codeが生成した題名（最後の`ai-title`の`aiTitle`）を使う。どちらもなければ`None`を返す。
    """
    custom: str | None = None
    generated: str | None = None
    for record in records:
        kind = record.get("type")
        if kind == "custom-title":
            value = record.get("customTitle")
            if isinstance(value, str) and value.strip():
                custom = value
        elif kind == "ai-title":
            value = record.get("aiTitle")
            if isinstance(value, str) and value.strip():
                generated = value
    return custom if custom is not None else generated


CODEX_SESSION_INDEX = "session_index.jsonl"
"""Codexがthread名を保存する`<CODEX_HOME>`直下のファイル名。ロールアウトの記録はthread名を持たない。"""


def codex_thread_name(codex_home: pathlib.Path, thread_id: str) -> str | None:
    """`<codex_home>/session_index.jsonl`から、thread IDが一致する最後の行の`thread_name`を返す。

    ファイルがないか読めない場合と、一致する行がない場合は`None`を返す。
    同じthreadの行は名前の変更ごとに追記されるため、最後の行を現在の名前とする。
    """
    try:
        text = (codex_home / CODEX_SESSION_INDEX).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    name: str | None = None
    for record in parse_records(text)[0]:
        value = record.get("thread_name")
        if record.get("id") == thread_id and isinstance(value, str) and value.strip():
            name = value
    return name


def codex_session_id(path: pathlib.Path) -> str:
    return _record_paths.codex_session_id(path)


def parse_records(
    text: str, *, include_positions: bool = False, history: RowHistory | None = None
) -> tuple[list[dict[str, typing.Any]], int]:
    """記録の本文を行ごとに読む。分けて読む呼び出し側は、同じ`history`を渡し続ける。  pyfltr: allow-comment"""
    history = history or RowHistory()
    records: list[dict[str, typing.Any]] = []
    broken = 0
    for number, line in enumerate(split_lines(text), 1):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            record = json.loads(stripped)
        except json.JSONDecodeError:
            broken += 1
            continue
        if isinstance(record, dict):
            if history.repeats(record):
                continue
            if include_positions:
                record["_serve_line"] = number
            records.append(record)
        else:
            broken += 1
    return records, broken


def record_events(engine: str, records: typing.Iterable[dict[str, typing.Any]]) -> list[SessionEvent]:
    if engine == "claude":
        return claude_events(records)[0]
    if engine == "codex":
        return codex_events(records)[0]
    if engine == "opencode":
        return opencode_events(records)
    if engine == "agy":
        return agy_events(records)
    raise ValueError(f"unsupported engine: {engine}")


def opencode_events(records: typing.Iterable[dict[str, typing.Any]]) -> list[SessionEvent]:
    events: list[SessionEvent] = []
    for record in records:
        raw_time = record.get("timestamp")
        timestamp = raw_time if isinstance(raw_time, str) else None
        if isinstance(raw_time, (int, float)) and not isinstance(raw_time, bool):
            timestamp = datetime.datetime.fromtimestamp(raw_time / 1000).astimezone().isoformat()
        kind = record.get("type")
        part = record.get("part")
        part = part if isinstance(part, dict) else {}
        if kind == "agent_toolkit_input":
            events.append(
                SessionEvent(
                    kind="user",
                    timestamp=timestamp,
                    text=as_text(record.get("prompt")),
                    detail={"model": record.get("model"), "cwd": record.get("cwd")},
                )
            )
        elif kind in {"text", "reasoning"}:
            events.append(
                SessionEvent(
                    kind="assistant" if kind == "text" else "thinking", timestamp=timestamp, text=as_text(part.get("text"))
                )
            )
        elif kind == "tool_use":
            state = part.get("state")
            state = state if isinstance(state, dict) else {}
            call_id = part.get("callID")
            call_id = call_id if isinstance(call_id, str) else None
            events.append(
                SessionEvent(
                    kind="tool_call",
                    timestamp=timestamp,
                    name=as_text(part.get("tool")),
                    detail={"input": state.get("input")},
                    call_id=call_id,
                )
            )
            events.append(
                SessionEvent(
                    kind="tool_result",
                    timestamp=timestamp,
                    text=as_text(state.get("output")) or as_text(state.get("error")),
                    detail={"is_error": state.get("status") == "error"},
                    call_id=call_id,
                )
            )
        elif kind == "step_finish":
            tokens = part.get("tokens")
            if isinstance(tokens, dict):
                cache = tokens.get("cache")
                cache = cache if isinstance(cache, dict) else {}
                usage = {
                    "input_tokens": tokens.get("input"),
                    "output_tokens": tokens.get("output"),
                    "cache_read_input_tokens": cache.get("read"),
                    "cache_creation_input_tokens": cache.get("write"),
                    "cost_usd": part.get("cost"),
                }
                events.append(SessionEvent(kind="usage", timestamp=timestamp, usage=usage))
        elif kind == "error":
            events.append(SessionEvent(kind="error", timestamp=timestamp, text=_stringify(record.get("error"))))
    return events
