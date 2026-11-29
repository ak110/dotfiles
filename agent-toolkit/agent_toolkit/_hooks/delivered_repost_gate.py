"""`send_to_user`の呼出しと送達後の応答を、同じターンの記録で検査する。  pyfltr: allow-comment

送達に失敗した場合は未表示の情報を通常本文で伝えられる。
`send_to_user`を使えるメインには、現在の入力に限らず常に`send_to_user`を求める（記録全体に端末modの送達の指定の添付があるかで判定する）。
入力ごとの指定は圧縮の後や完了通知で始まるターンに添わず、通常本文へ戻る事象が続いたためである（2026-11-22、ユーザー指摘）。
連続blockの上限は`stop.py`が管理する。

委譲先での実行可否: ユーザーへ送達するメインだけを対象とし、サブエージェントと委譲先、`send_to_user`の無いCodexは判定しない。
"""

import json
import re
from collections.abc import Iterator
lazy import hashlib
lazy import os
lazy import unicodedata

from agent_toolkit._common.agents_server_tools import is_send_to_user_tool
from agent_toolkit._hooks import notice
lazy from agent_toolkit._common import process_loop_session, session_state, transcript
lazy from agent_toolkit._common.completion_exit import ui_receipt
lazy from agent_toolkit._common.json_lines import split_joined_line
lazy from agent_toolkit._common.message_format import starts_with_auto_element
lazy from agent_toolkit._hooks import agent_id
lazy from agent_toolkit._hooks import stop_session as _stop_session
lazy from agent_toolkit._hooks.background_tasks_notifications import _delivered_user_body
lazy from agent_toolkit._hooks.host import is_antigravity_payload, is_codex_payload
lazy from agent_toolkit._hooks.transcript_scan import read_stop_entries
lazy from agent_toolkit._hooks.user_response_advisor import _human_prompt, _input_text

_SEND_CONTRACT = '<atk-auto source="send-to-user-contract" kind="notice">'
_SEND_CALL = "tools['mcp__plugin_agent-toolkit_agents_server__send_to_user']({message})"

_block_notice = notice.block_formatter("delivered_repost_gate")
_delivery_notice = notice.formatter("delivered_repost_gate")


def send_fix() -> str:
    return (
        f"必要な項目を同じ本文にそろえ、`REPL`では`await {_SEND_CALL}`、直接呼べる場合は"
        "`mcp__plugin_agent-toolkit_agents_server__send_to_user`で1回送達してください。"
        "送達に失敗した場合は診断を解消し、送れていない内容だけを送り直してください。"
        "同じ入力に対して全項目の送達に成功し、新しい成果もなければ、再送・再掲せず `…` だけで終えてください。"
        "新しい入力や成果があれば、今回必要な内容だけを送達してください。"
    )


def send_required(entries: list[dict]) -> bool:
    for entry in entries:
        attachment = entry.get("attachment") if entry.get("type") == "attachment" else None
        if (
            isinstance(attachment, dict)
            and attachment.get("type") == "hook_additional_context"
            and attachment.get("hookEvent") == "UserPromptSubmit"
            and attachment.get("hookName") == "prompt.submit"
            and isinstance(content := attachment.get("content"), list)
            and any(isinstance(item, str) and item.startswith(_SEND_CONTRACT) for item in content)
        ):
            return True
    return False


def _send_attempts(entries: list[dict]) -> Iterator[tuple[int, int, str | None, dict, dict]]:
    calls: dict[str, tuple[int, str | None]] = {}
    for index, entry in enumerate(entries):
        message = entry.get("message")
        blocks = message.get("content") if isinstance(message, dict) else None
        for block in blocks if isinstance(blocks, list) else ():
            if not isinstance(block, dict):
                continue
            if (
                entry.get("type") == "assistant"
                and block.get("type") == "tool_use"
                and is_send_to_user_tool(block.get("name"))
                and isinstance(identifier := block.get("id"), str)
            ):
                args = block.get("input")
                text = args.get("message") if isinstance(args, dict) else None
                calls[identifier] = index, text if isinstance(text, str) else None
            elif (
                entry.get("type") == "user"
                and block.get("type") == "tool_result"
                and isinstance(identifier := block.get("tool_use_id"), str)
                and (request := calls.pop(identifier, None)) is not None
            ):
                sent_at, sent_text = request
                yield sent_at, index, sent_text, entry, block


def delivered_messages(entries: list[dict]) -> Iterator[tuple[int, int, str]]:
    for sent, index, text, entry, block in _send_attempts(entries):
        if text is not None and block.get("is_error") is not True and ui_receipt(entry, block) is not None:
            yield sent, index, text


_PROGRESS_HEADER = '<atk-auto source="progress-self-check" kind="notice">'
_PROGRESS_BLOCK_SOURCE = "atk-throughput-report"
_PROGRESS_TAIL_BYTES = 4 * 1024 * 1024
INITIAL_TARGET_PENDING = "3時間目標: 初回の評価待ち。"
_ACTION_CATEGORIES = (
    "レーン数の増減",
    "割当の寄せ直し",
    "ffの順番・まとめ方の変更",
    "検証の再利用・影響範囲への縮小",
    "担当の起動・回収",
    "レビューのエスカレーション対応",
)


def unavailable_throughput(now: float, *, initial_target_pending: bool = False) -> str:
    target_line = "\n" + INITIAL_TARGET_PENDING if initial_target_pending else ""
    return (
        "\nWI処理量: adopted 未確認、統合済み（観測待ち）未確認、新規未確認、処理可能の残り未確認。"
        "\n律速の観測: 検証枠・CPUの1分load・交代・レビュー不合格の集計未確認。"
        f"{target_line}\n点検時刻: {int(now)}。"
    )


def _progress_actions(body: str) -> set[str]:
    actions: set[str] = set()
    for line in body.splitlines():
        if not line.startswith("打ち手: "):
            continue
        text = unicodedata.normalize("NFKC", line.removeprefix("打ち手: "))
        category, _, details = text.partition(":")
        target, separator, change = details.partition(";")
        old, arrow, new = change.partition("→")
        if category.strip() not in _ACTION_CATEGORIES or not separator or not arrow:
            continue
        subject, before, after = (re.sub(r"\s+", "", value).casefold().strip("。") for value in (target, old, new))
        if subject and before and after and before != after:
            actions.add(f"{category.strip()}:{subject};{before}→{after}")
    return actions


def throughput_records(path: object) -> list[dict]:
    if not isinstance(path, str) or not path:
        return []
    try:
        offset = max(0, os.stat(path).st_size - _PROGRESS_TAIL_BYTES)
        data = transcript.read_transcript_bytes(path, offset=offset)
    except OSError, ValueError:
        return []
    if data is None:
        return []
    entries = []
    for line in data.split(b"\n")[bool(offset) :]:
        if not any(
            marker in line for marker in (b"progress-self-check", b"send_to_user", b"tool_result", b"atk-throughput-report")
        ):
            continue
        try:
            entry = json.loads(line)
        except UnicodeError, ValueError:
            continue
        if isinstance(entry, dict) and not entry.get("isSidechain"):
            entries.append(entry)
    sends = list(delivered_messages(entries))
    rejections = _report_rejections(entries)
    records: list[dict] = []
    for index, entry in enumerate(entries):
        attachment = entry.get("attachment")
        if not isinstance(attachment, dict) or attachment.get("type") != "hook_additional_context":
            continue
        for text in attachment.get("content") or ():
            if not isinstance(text, str) or not text.startswith(_PROGRESS_HEADER):
                continue
            figures = re.search(r"^WI処理量: (.+?)。", text, re.MULTILINE)
            checked_at = re.search(r"^点検時刻: (\d+)。", text, re.MULTILINE)
            if not figures or not checked_at:
                continue
            conditions = re.search(r"^要打ち手: (.+?)。", text, re.MULTILINE)
            target = re.search(
                r"^3時間目標: (\d+)件、前値(\d+)件、実績(\d+|未確認)件、(達成|未達|未確認)。", text, re.MULTILINE
            )
            bottlenecks = re.search(r"^律速の観測: (.+?)。", text, re.MULTILINE)
            records.append(
                {
                    "time": int(checked_at[1]),
                    "figures": figures[1],
                    "conditions": set(conditions[1].split("、")) if conditions else set(),
                    "target": target.groups() if target else None,
                    "initial_target_pending": INITIAL_TARGET_PENDING in text.splitlines(),
                    "index": index,
                    "bottlenecks": bottlenecks[1] if bottlenecks else None,
                }
            )
    for i, record in enumerate(records):
        index = record.pop("index")
        limit = records[i + 1]["index"] if i + 1 < len(records) else len(entries)
        report = next((body for request, receipt, body in sends if index < request <= receipt < limit), None)
        record["reported"] = report is not None
        record["already_rejected"] = any(index < attempt <= rejected < limit for attempt, rejected in rejections)
        record["actions"] = _progress_actions(report or "")
    return records


def _report_rejections(entries: list[dict]) -> list[tuple[int, int]]:
    marker = f'<atk-auto source="{_PROGRESS_BLOCK_SOURCE}" kind="block">'
    rejected = [
        (request, index)
        for request, index, _, _, block in _send_attempts(entries)
        if block.get("is_error") is True and isinstance(content := block.get("content"), str) and marker in content
    ]
    for index, entry in enumerate(entries):
        attachment = entry.get("attachment")
        if (
            isinstance(attachment, dict)
            and attachment.get("type") == "hook_blocking_error"
            and attachment.get("hookEvent") == "Stop"
        ):
            error = attachment.get("blockingError")
            error = error.get("message") if isinstance(error, dict) else error
            if isinstance(error, str) and marker in error:
                rejected.append((index, index))
    return rejected


def throughput_report_check(payload: dict, message: str) -> tuple[str | None, bool]:
    session = payload.get("session_id")
    if not isinstance(session, str) or not process_loop_session.is_identified_process_loop_session(session, os.environ):
        return None, False
    checks = throughput_records(payload.get("transcript_path"))
    if not checks or checks[-1]["reported"]:
        return None, False
    return _missing_progress(checks, message), checks[-1]["already_rejected"]


def _missing_progress(checks: list[dict], message: str) -> str | None:
    latest = checks[-1]
    figures = str(latest["figures"])
    if figures not in message:
        return f"進捗点検後の最初の報告に、通知の4件数を入れてください: {figures}"
    if (bottlenecks := latest.get("bottlenecks")) and bottlenecks not in message:
        return f"進捗点検で通知した律速の値を入れてください: {bottlenecks}"
    conditions = latest["conditions"]
    if not conditions:
        return None
    actions = _progress_actions(message)
    if not actions or any(condition not in message for condition in conditions):
        choices = "、".join(_ACTION_CATEGORIES)
        return (
            f"該当条件（{'、'.join(sorted(conditions))}）と、打ち手を報告してください。"
            "書式: 打ち手: 分類：対象；変更前→変更後。 "
            f"分類: {choices}"
        )
    for condition in conditions:
        prior = next(
            (check for check in reversed(checks[:-1]) if condition != "停滞" or check.get("target")),
            None,
        )
        if prior and condition in prior["conditions"] and actions <= prior["actions"]:
            return "前の区間と同じ条件が続いています。前の報告とは別の打ち手を実行して1行で報告してください。"
    return None


def throughput_block(reason: str) -> str:
    return notice.block_formatter(_PROGRESS_BLOCK_SOURCE)(reason, fix="不足した項目を同じ報告に入れてください。")


def _latest_delivery_error(entries: list[dict]) -> bool | None:
    sends: set[str] = set()
    latest_error: bool | None = None
    for entry in entries:
        message = entry.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict):
                continue
            if (
                entry.get("type") == "assistant"
                and block.get("type") == "tool_use"
                and is_send_to_user_tool(block.get("name"))
                and isinstance(identifier := block.get("id"), str)
                and identifier
            ):
                sends.add(identifier)
            elif block.get("type") == "tool_result" and str(block.get("tool_use_id", "")) in sends:
                latest_error = block.get("is_error") is True
    return latest_error


def turn_prompt(entry: dict) -> str | None:
    attachment = entry.get("attachment")
    if (
        entry.get("type") == "attachment"
        and isinstance(attachment, dict)
        and attachment.get("commandMode") == "task-notification"
    ):
        prompt = attachment.get("prompt")
        return prompt if isinstance(prompt, str) else None
    return _input_text(entry) or _delivered_user_body(entry)


def turn_boundary(entry: dict) -> bool:
    if entry.get("isCompactSummary") is True or (entry.get("type") == "system" and entry.get("subtype") == "compact_boundary"):
        return True
    return (text := turn_prompt(entry)) is not None and (
        _human_prompt(entry, text) is not None
        or starts_with_auto_element(text)
        or text.lstrip().startswith("<task-notification")
    )


def _current_turn(entries: list[dict]) -> list[dict]:
    for index in range(len(entries) - 1, -1, -1):
        if turn_boundary(entries[index]):
            return entries[index + 1 :]
    return entries


def _progress_turn(path: str, session_id: str, *, reuse_cursor: bool = True) -> list[dict]:
    try:
        stat = os.stat(path)
    except OSError, ValueError:
        return []
    identity = [path, stat.st_dev, stat.st_ino]
    cursor = session_state.read_state(session_id).get("delivery_progress_cursor") if reuse_cursor else None
    if not isinstance(cursor, dict):
        cursor = {}
    offset, boundary = cursor.get("offset"), cursor.get("boundary")
    if (
        cursor.get("identity") != identity
        or not isinstance(offset, int)
        or not isinstance(boundary, int)
        or not 0 <= boundary <= offset <= stat.st_size
    ):
        cursor, offset, boundary = {}, 0, 0
    required = cursor.get("required") is True
    anchor = max(0, offset - 128)
    start = min(boundary, anchor) if required else anchor
    data = transcript.read_transcript_bytes(path, offset=start)
    if data is None:
        return []
    if offset and hashlib.sha256(data[anchor - start : offset - start]).hexdigest() != cursor.get("anchor"):
        data = transcript.read_transcript_bytes(path)
        if data is None:
            return []
        start, offset, boundary, required, cursor = 0, 0, 0, False, {}

    turn: list[dict] = []
    position = max(boundary, start) if required else offset
    complete = offset
    for raw in data[position - start :].split(b"\n"):
        if not raw and position == start + len(data):
            break
        position += len(raw) + 1
        finished = position <= start + len(data)
        if finished:
            complete = max(complete, position)
        try:
            entry = json.loads(raw.decode("utf-8"))
        except ValueError, RecursionError:
            joined = split_joined_line(raw)
            entry = joined[1] if joined is not None else None
        if not isinstance(entry, dict) or entry.get("isSidechain"):
            continue
        if not required and send_required([entry]):
            if not finished:
                return _current_turn(_conversation_entries(transcript.read_transcript_lines(path) or []))
            required = True
            if offset > boundary:
                return _progress_turn(path, session_id, reuse_cursor=False)
        if turn_boundary(entry):
            if finished:
                boundary = position
            turn.clear()
        else:
            turn.append(entry)
    state = {
        "identity": identity,
        "offset": complete,
        "boundary": boundary,
        "required": required,
        "anchor": hashlib.sha256(data[max(0, complete - start - 128) : complete - start]).hexdigest(),
    }
    if state != cursor:
        session_state.update_state(session_id, lambda old: {**old, "delivery_progress_cursor": state})
    return turn if required else []


def _conversation_entries(lines: list[str]) -> list[dict]:
    entries: list[dict] = []
    for line in lines:
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(entry, dict) and not entry.get("isSidechain"):
            entries.append(entry)
    return entries


def current_turn_delivery(entries_path: str) -> tuple[list[dict], bool | None]:
    entries = [entry for entry in read_stop_entries(entries_path) if not entry.get("isSidechain")]
    return entries, _latest_delivery_error(_current_turn(entries))


def _visible_response_id(entries: list[dict], tool_use_id: str) -> str | None:
    visible: set[str] = set()
    response_id = None
    for entry in reversed(entries):
        if entry.get("isApiErrorMessage"):
            break
        message = entry.get("message")
        if entry.get("type") != "assistant" or not isinstance(message, dict):
            continue
        content = message.get("content")
        if not isinstance(content, list):
            continue
        identifier = message.get("id")
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use" and block.get("id") == tool_use_id:
                if not isinstance(identifier, str) or not identifier:
                    return None
                response_id = identifier
            if (
                isinstance(identifier, str)
                and block.get("type") == "text"
                and isinstance(body := block.get("text"), str)
                and body.strip()
            ):
                visible.add(identifier)
    return response_id if response_id in visible else None


def pretooluse_notice(payload: dict, session_id: str) -> str | None:
    path = payload.get("transcript_path")
    tool_use_id = payload.get("tool_use_id")
    if (
        not session_id
        or not isinstance(path, str)
        or not path
        or not isinstance(tool_use_id, str)
        or not tool_use_id
        or tool_use_id.startswith("repl_")
        or is_codex_payload(payload)
        or is_antigravity_payload(payload)
        or not agent_id.is_main_agent_context(payload)
    ):
        return None
    turn = _progress_turn(path, session_id)
    response_id = _visible_response_id(turn, tool_use_id)
    if response_id is None:
        return None
    latest_error = _latest_delivery_error(turn)
    if latest_error is True:
        return None

    def claim(state: dict) -> dict | None:
        ids = state.get("delivery_notice_response_ids")
        if not isinstance(ids, list):
            ids = []
        if response_id in ids:
            return None
        return {**state, "delivery_notice_response_ids": [*ids, response_id]}

    if session_state.update_state(session_id, claim):
        return _delivery_notice(
            "送達指定のある会話で、ツール呼び出しと同じ応答に通常本文があります。",
            fix="次の進捗報告や確認から、通常本文ではなく `send_to_user` を使ってください。",
            subject=response_id,
        )
    return None


def evaluate(
    payload_text: str, *, quiet_intermission: bool = False, delivery: tuple[list[dict], bool | None] | None = None
) -> tuple[str, str]:
    if quiet_intermission:
        return "approve", ""
    resolved = _stop_session.parse_stop_session(payload_text, lambda: None)
    if resolved is None:
        return "approve", ""
    _, payload = resolved
    path = payload.get("transcript_path")
    if (
        is_codex_payload(payload)
        or is_antigravity_payload(payload)
        or not agent_id.is_main_agent_context(payload)
        or not isinstance(path, str)
        or not path
    ):
        return "approve", ""
    last_message = payload.get("last_assistant_message")
    gap, rejected = throughput_report_check(payload, last_message if isinstance(last_message, str) else "")
    if gap:
        if rejected:
            return "notify_user", "30分点検の未報告: " + gap
        return "block", throughput_block(gap)
    entries, latest_error = delivery if delivery is not None else current_turn_delivery(path)
    if (
        latest_error is None
        and isinstance(last := payload.get("last_assistant_message"), str)
        and last.replace("…", "").strip()
        and send_required(entries)
    ):
        return "block", _block_notice(
            "`send_to_user` を使える会話で、このターンに `send_to_user` の結果が無い。通常本文での終了を止めた。",
            fix=send_fix(),
        )
    return "approve", ""
