"""`atk agents wait`とMCPの`agents_server`の`wait`ツールの呼び出しを記録から特定し、結果の本文を取り出す。

改善点の候補の抽出と、会話圧縮後の要約が載せる委譲先の結果の到着が、同じ判定を使う。  pyfltr: allow-comment
"""

from __future__ import annotations

import contextlib
import json
import re
from typing import Any

import session_evidence_execution
from agent_toolkit._agents_server.wait_summary import TERMINAL_LINE_PREFIX, WAIT_BODY_END_PREFIX, WAIT_BODY_START_PREFIX
from agent_toolkit._common.json_lines import split_lines
from agent_toolkit._common.shell_tokens import is_atk_command as _is_atk_command
from session_evidence_candidates_wi import _ADHOC_SHELL_TOOLS
from session_evidence_extract import _Record
from session_evidence_tool_calls import _conversation_tool_calls, _record_tool_calls

_NOTICE_COUNT_PREFIX = "通知: "


def wait_result_events(records: list[_Record]) -> list[tuple[dict[str, Any], list[str]]]:
    calls = _record_tool_calls(records)
    wait_lines = {
        call.line
        for call in calls
        if call.tool.casefold().rsplit("__", 1)[-1].rsplit(".", 1)[-1] in _ADHOC_SHELL_TOOLS
        and any(
            _is_atk_command(list(simple.words)) and list(simple.words)[1:3] == ["agents", "wait"]
            for command in session_evidence_execution.command_inputs(call.tool, call.text)
            if _may_contain_agents_wait(command)
            for simple in session_evidence_execution.shell_simple_commands(command)
        )
        or "agents_server" in call.tool
        and call.tool.endswith("__wait")
    }
    if not wait_lines:
        return []
    handles: set[tuple[str, int | str]] = set()
    results: list[tuple[dict[str, Any], list[str]]] = []
    for event in sorted(_conversation_tool_calls(records), key=lambda row: row["line"]):
        if event.get("kind") == "tool-call":
            if handles & session_evidence_execution.continuation_handles(event["tool"], event["text"]):
                wait_lines.add(event["line"])
            continue
        if event.get("kind") != "tool-result" or event.get("input_line") not in wait_lines:
            continue
        bodies, resumed = _wait_response_parts(event["text"])
        handles.update(resumed)
        results.append((event, bodies))
    return results


def _may_contain_agents_wait(command: str) -> bool:
    """シェル解析の前に、`agents`と`wait`の語を含みえない命令を除く。  pyfltr: allow-comment

    引用符・バックスラッシュ・行継続で語が分割されていても残すよう、それらを除いた文字列で判定する。
    長い記録では全ての命令の解析が待ちの大半を占めるため、解析の対象を絞る。
    """
    folded = command.replace("\\\n", "").replace("\\", "").replace("'", "").replace('"', "")
    return "agents" in folded and "wait" in folded


def _wait_response_parts(value: Any) -> tuple[list[str], set[tuple[str, int | str]]]:
    bodies: list[str] = []
    handles: set[tuple[str, int | str]] = set()
    if isinstance(value, list):
        children = value
    elif isinstance(value, dict):
        notices = value.get("notices")
        bodies = (
            [notice["body"] for notice in notices if isinstance(notice, dict) and isinstance(notice.get("body"), str)]
            if isinstance(notices, list)
            else []
        )
        session = value.get("session_id")
        if isinstance(session, int) and not isinstance(session, bool):
            handles.add(("session_id", session))
        cell = value.get("cell_id")
        if isinstance(cell, str):
            handles.add(("cell_id", cell))
        children = [value[key] for key in ("stdout", "output", "text", "content", "results") if key in value]
    elif isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            children = []
            cell_match = re.match(r"^Script running with cell ID (\S+)", value)
            if cell_match:
                handles.add(("cell_id", cell_match[1]))
            active: list[str] | None = None
            session_text = ""
            for line in split_lines(value):
                if line.startswith(WAIT_BODY_START_PREFIX):
                    active, session_text = [], line.removeprefix(WAIT_BODY_START_PREFIX)
                elif active is not None and line == f"{WAIT_BODY_END_PREFIX}{session_text}":
                    bodies.append("\n".join(active))
                    active = None
                elif active is not None:
                    active.append(line)
                elif line.startswith("{"):
                    with contextlib.suppress(json.JSONDecodeError):
                        children.append(json.loads(line))
        else:
            return _wait_response_parts(parsed) if not isinstance(parsed, str) else ([], set())
    else:
        return [], set()
    for child in children:
        child_bodies, child_handles = _wait_response_parts(child)
        bodies.extend(child_bodies)
        handles.update(child_handles)
    return bodies, handles


def wait_arrivals(value: Any) -> list[dict[str, str]]:
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return _summary_arrivals(value)
        return wait_arrivals(parsed) if not isinstance(parsed, str) else _summary_arrivals(parsed)
    if isinstance(value, list):
        return [arrival for child in value for arrival in wait_arrivals(child)]
    if not isinstance(value, dict):
        return []
    arrivals: list[dict[str, str]] = []
    session = value.get("session_id")
    who = _who(session, value.get("label"))
    notices = value.get("notices")
    for notice in notices if isinstance(notices, list) else []:
        if isinstance(notice, dict) and isinstance(notice.get("body"), str):
            arrivals.append({"who": who, "status": "即時通知", "text": notice["body"]})
    status = value.get("status")
    if isinstance(session, str) and isinstance(status, str):
        message = value.get("agent_message")
        arrivals.append({"who": who, "status": status, "text": message if isinstance(message, str) else ""})
        return arrivals
    for key in ("stdout", "output", "text", "content", "results"):
        if key in value:
            arrivals.extend(wait_arrivals(value[key]))
    return arrivals


def _who(session: object, label: object) -> str:
    name = str(session) if session is not None else "不明"
    if isinstance(label, str) and label.strip() and label != "なし":
        return f"{name}({label})"
    return name


def _summary_arrivals(text: str) -> list[dict[str, str]]:
    arrivals: list[dict[str, str]] = []
    notice_sessions: set[str] = set()
    terminal: dict[str, dict[str, str]] = {}
    active: list[str] | None = None
    session_text = ""
    for line in split_lines(text):
        if active is not None:
            if line == f"{WAIT_BODY_END_PREFIX}{session_text}":
                body = "\n".join(active)
                target = terminal.get(session_text)
                if target is not None and not target["text"]:
                    target["text"] = body
                elif session_text in notice_sessions:
                    arrivals.append({"who": session_text, "status": "即時通知", "text": body})
                active = None
            else:
                active.append(line)
            continue
        if line.startswith(WAIT_BODY_START_PREFIX):
            active, session_text = [], line.removeprefix(WAIT_BODY_START_PREFIX)
        elif line.startswith(TERMINAL_LINE_PREFIX):
            fields = dict(re.findall(r"(\w+)=(\S+)", line.removeprefix(TERMINAL_LINE_PREFIX)))
            session = fields.get("session_id", "不明")
            arrival = {"who": _who(session, fields.get("label")), "status": fields.get("status", "不明"), "text": ""}
            terminal[session] = arrival
            arrivals.append(arrival)
        elif line.startswith(_NOTICE_COUNT_PREFIX):
            notice_sessions.update(re.findall(r"[0-9a-f][0-9a-f-]{7,}", line))
    # 本文を通知本文ファイルへ逃がして標準出力に区切り行がない通知も、到着したことは示す。  pyfltr: allow-comment
    shown = {arrival["who"] for arrival in arrivals if arrival["status"] == "即時通知"}
    arrivals[:0] = [
        {"who": session, "status": "即時通知", "text": ""} for session in sorted(notice_sessions) if session not in shown
    ]
    return arrivals
