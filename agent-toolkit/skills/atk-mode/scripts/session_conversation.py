"""保存した会話イベントの選択と、文書全体のUTF-8予算を持つ表示。"""

from __future__ import annotations

import argparse
import datetime
import json
import re
import shlex
from typing import Any

from agent_toolkit._common import display_time, message_format

# pylint: disable-next=useless-import-alias  # 呼び出し元へ互換名を再公開するため。
from agent_toolkit._common.session_conversation_rows import compact_assistant_reports as compact_assistant_reports
from agent_toolkit._common.session_conversation_rows import is_wait_only
from agent_toolkit._common.transcript import SEND_TO_USER_TOOL_SUFFIX
from session_conversation_arrivals import ARRIVAL_KIND

_MIN_RECLAIMED_EXCERPT_BYTES = 96


def positive_integer(value: str) -> int:
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("正整数を指定する")
    return number


def nonnegative_integer(value: str) -> int:
    number = int(value)
    if number < 0:
        raise argparse.ArgumentTypeError("非負整数を指定する")
    return number


def timestamp(value: str) -> datetime.datetime:
    try:
        parsed = datetime.datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            raise ValueError("timezoneが無い")
    except ValueError as error:
        raise argparse.ArgumentTypeError("timezone付きのISO8601日時を指定する") from error
    return parsed


def _event_time(event: dict[str, Any]) -> datetime.datetime | None:
    try:
        return timestamp(str(event.get("timestamp") or ""))
    except argparse.ArgumentTypeError:
        return None


def _clip(text: str, limit: int) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= limit:
        return text
    if limit < 3:
        return ""
    return encoded[: limit - 3].decode("utf-8", errors="ignore") + "…"


def window_document(
    events: list[dict[str, Any]],
    *,
    args: argparse.Namespace,
    observed_at: str,
    main_record: str | None,
    unresolved_count: int,
    recovered_count: int,
    detail_command: str,
    continue_command: str,
    max_bytes: int,
) -> tuple[str, dict[str, Any]]:
    """保存bundleから時系列順を定め、固定部も含めた有限表示と選択メタ情報を返す。

    位置は既知時刻の昇順と、その後の未知時刻区分を連結した1始まりの番号であり、結果も含む。
    同時刻と未知時刻区分内は元の抽出順を保つ。recentは期間・記録・afterを適用した後の既知時刻だけへ適用する。
    """
    after = args.conversation_after or 0
    if after > len(events):
        raise ValueError("--conversation-afterがbundleの範囲外。次の操作: 同じwork-dirの前回位置を指定する")
    records = args.conversation_record
    since, until = args.conversation_since, args.conversation_until

    ordered = sorted(
        ((_event_time(event), event) for event in events),
        key=lambda item: (item[0] is None, item[0] or datetime.datetime.min.replace(tzinfo=datetime.UTC)),
    )
    eligible: list[tuple[int, dict[str, Any]]] = []
    unknown = 0
    for position, (event_time, event) in enumerate(ordered, 1):
        if event.get("kind") not in {"utterance", "tool-call", "delegation-request"} or position <= after:
            continue
        if records and event["record"] not in records:
            continue
        if event_time is None:
            unknown += 1
            if since is not None or until is not None or args.conversation_recent is not None:
                continue
        if event_time is not None and (since is not None and event_time < since or until is not None and event_time > until):
            continue
        eligible.append((position, event))
    selected = eligible[-args.conversation_recent :] if args.conversation_recent else eligible
    known_records = {event["record"] for event in events}
    unknown_records = len(set(records or []) - known_records)
    conditions = {
        "record": records,
        "since": since.astimezone().isoformat() if since else None,
        "until": until.astimezone().isoformat() if until else None,
        "recent": args.conversation_recent,
        "after": after,
    }
    continue_options = ["--conversation-window", "--conversation-max-bytes", str(max_bytes)]
    for record_id in records or []:
        continue_options.extend(["--conversation-record", record_id])
    for option, value in (("--conversation-since", since), ("--conversation-until", until)):
        if value is not None:
            continue_options.extend([option, value.astimezone().isoformat()])
    if args.conversation_recent is not None:
        continue_options.extend(["--conversation-recent", str(args.conversation_recent)])
    continue_command += " " + shlex.join(continue_options)
    header = (
        "# 会話の流れ（少量表示）\n\n"
        f"観測時刻: {display_time.format_display_iso(observed_at, seconds=True)}\n"
        f"対象セッション・メイン担当: {main_record or '未確認'}。各行に担当記録を示す。\n"
        f"条件: {json.dumps(conditions, ensure_ascii=False)}\n"
        "順序: 既知時刻の昇順、同時刻は元の抽出順。番号は結果イベントも含む1始まりの位置。"
        "未知時刻は末尾の別区分に元の抽出順で示し、時系列順は未確定。recentは全担当の既知時刻だけから直近を選ぶ。"
        "発話は観測した途中経過であり、担当の完了・操作成功は実行状態と詳細で確認する。\n"
        f"未知時刻: {unknown}件（期間またはrecent指定時は選択から除外）。指定記録未確認: {unknown_records}件。"
        f"未解決: {unresolved_count}件、回復行: {recovered_count}件。"
        "全件はbundle/unconfirmed.jsonlとbundle/recovered.jsonl。\n\n"
    )

    def footer(count: int, cursor: int, clipped: int) -> str:
        remaining = len(selected) - count
        omitted_range = f"{selected[count][0]}〜{selected[-1][0]}" if remaining else "なし"
        return (
            f"\n対象{len(eligible)}件、件数条件後{len(selected)}件、表示{count}件。"
            f"件数条件の省略{len(eligible) - len(selected)}件、予算による省略{remaining}件（位置{omitted_range}）、"
            f"本文抜粋{clipped}件。\n"
            f"継続位置: {cursor}。同じbundle・条件の続き: `{continue_command} --conversation-after {cursor}`\n"
            "継続時は同じwork-dirの保存bundleを使う。件数条件の省略分はrecentを外してafter 0で取得する。\n"
            f"全文は元記録から取得する。詳細: `{detail_command} --detail <記録>:<行番号>`。\n"
        )

    cursor = after
    if len((header + footer(0, cursor, 0)).encode("utf-8")) > max_bytes:
        raise ValueError("会話表示の最小固定部が予算を超えた。次の操作: --conversation-max-bytesを増やして再実行する")
    rows: list[str] = []
    used = len(header.encode("utf-8"))
    clipped = 0
    for position, event in selected:
        label = event.get("role") if event["kind"] == "utterance" else event["kind"]
        if event["kind"] == "tool-call":
            result_line = event.get("result_line")
            label = (
                f"tool-call {event.get('tool') or 'unknown'}（結果位置{result_line if result_line is not None else '未確認'}）"
            )
        shown_time = (
            display_time.format_display_iso(event["timestamp"], seconds=True)
            if _event_time(event) is not None
            else "時刻不明（時系列順未確定）"
        )
        prefix = f"- [{position}] {label} {shown_time} {event['record']}:{event['line']}: "
        full_body = " ".join(str(event.get("text", "")).split())
        available = max_bytes - used - len(footer(len(rows) + 1, position, clipped + 1).encode("utf-8"))
        body_budget = min(1200, available - len(prefix.encode("utf-8")) - 1)
        if body_budget < 3:
            if not rows:
                raise ValueError("会話表示の記録位置を含む最小行が予算を超えた。次の操作: --conversation-max-bytesを増やす")
            break
        body = _clip(full_body, body_budget)
        clipped += body != full_body or bool(event.get("text_truncated"))
        row = prefix + body + "\n"
        rows.append(row)
        used += len(row.encode("utf-8"))
        cursor = position
    document = header + "".join(rows) + footer(len(rows), cursor, clipped)
    return document, {
        "mode": "window",
        "observed_at": observed_at,
        "conditions": conditions,
        "target_count": len(eligible),
        "selected_count": len(selected),
        "displayed_count": len(rows),
        "omitted_count": len(eligible) - len(rows),
        "excerpt_count": clipped,
        "unknown_timestamp_count": unknown,
        "unknown_timestamp_excluded_count": (
            unknown if since is not None or until is not None or args.conversation_recent is not None else 0
        ),
        "unknown_record_count": unknown_records,
        "unresolved_count": unresolved_count,
        "next_after": cursor,
        "has_more": len(rows) < len(selected),
    }


_DIGEST_RECENT_ASSISTANT = 8
"""長く示す直近のエージェント発話の件数。圧縮直前の報告と判断を読み取れる量にする。"""


_DIGEST_RECENT_BYTES = 1800


_DIGEST_OLDER_BYTES = 300


_DIGEST_ELIDED_MIN_BYTES = 600
"""中ほどを省くユーザー発話と委譲元の依頼に残す、下限のUTF-8バイト数。"""


_DIGEST_ARRIVAL_BYTES = 240


_AUTO_TAG = re.compile(rf"</?(?:{message_format.AUTO_ELEMENT_NAME_PATTERN})(?:\s[^>]*)?>")


_DIGEST_TRAILING_OPERATIONS = 20


_DIGEST_OPERATION_BYTES = 160


_OPERATION_TARGET_KEYS = (
    "file_path",
    "notebook_path",
    "path",
    "command",
    "cmd",
    "session_id",
    "to",
    "subagent_md_path",
    "skill",
    "pattern",
    "url",
    "query",
    "description",
)


def _omission_note(omitted: int, omitted_arrivals: int = 0) -> str:
    if not omitted and not omitted_arrivals:
        return ""
    parts = [f"古いエージェント発話{omitted}件" if omitted else "", f"古い到着{omitted_arrivals}件" if omitted_arrivals else ""]
    return f"- （{'と'.join(part for part in parts if part)}を省いた。残した行は元の順である）\n"


def _operation_summary(event: dict[str, Any]) -> str:
    tool = str(event.get("tool") or "unknown")
    text = str(event.get("text") or "")
    try:
        inputs = json.loads(text)
    except ValueError:
        inputs = None
    target = ""
    if isinstance(inputs, dict):
        target = next(
            (str(inputs[key]) for key in _OPERATION_TARGET_KEYS if isinstance(inputs.get(key), str | int) and str(inputs[key])),
            "",
        )
    elif text.strip():
        target = text
    target = " ".join(target.split())
    return _clip(f"{tool} {target}".strip(), _DIGEST_OPERATION_BYTES)


def _trailing_operations(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    last = max(
        (index for index, event in enumerate(events) if event.get("kind") == "utterance" and event.get("role") == "assistant"),
        default=-1,
    )
    return [event for event in events[last + 1 :] if event.get("kind") == "tool-call"]


def _elide_middle(text: str, limit: int) -> str:
    """先頭と末尾を残して中ほどを省き、省いた字数と原文の照会先を本文の中に示す。

    依頼の制約は末尾に置かれやすいため、末尾を省く`_clip`を使わない。
    """
    encoded = text.encode("utf-8")
    if len(encoded) <= limit:
        return text
    marker = "…（中ほど{}字を省いた。原文は冒頭のコマンドで照会する）…"
    keep = limit - len(marker.format(len(text)).encode("utf-8"))
    if keep < 2:
        return _clip(text, limit)
    head = encoded[: keep * 3 // 5].decode("utf-8", errors="ignore")
    tail = encoded[len(encoded) - (keep - keep * 3 // 5) :].decode("utf-8", errors="ignore")
    return head + marker.format(len(text) - len(head) - len(tail)) + tail


_REPLY_HEADING = re.compile(
    r"^(?:#{1,6}\s+)?\*{0,2}(正式回答|回答|一次回答|発話の理解|進捗報告|進捗|作業状況)"
    r"\*{0,2}(?:$|[\n:：])"
)
_LATER_FORMAL_REPLY = re.compile(
    r"正式回答(?:は(?:調査後|確認後|後ほど|次の(?:返信|返答)で(?:お届けします|送ります))|を残す)"
    r"|(?:調査後|確認後)に正式回答"
)
_CLARIFICATION_TOOLS = frozenset({"AskUserQuestion", "ask_question"})


def _reply_text_evidence(text: str, *, commentary: bool = False) -> str | None:
    text = text.strip()
    if not text.strip(" .。…⋯\n\t") or text.startswith("Message Type: FINAL_ANSWER") or is_wait_only(text):
        return None
    heading = _REPLY_HEADING.match(text)
    if heading and not text[heading.end() :].strip():
        return None
    label = heading[1] if heading else ""
    if label in {"正式回答", "回答"}:
        return "answered"
    if label == "一次回答" or (label == "発話の理解" and _LATER_FORMAL_REPLY.search(text)):
        return "primary"
    if commentary or label in {"発話の理解", "進捗報告", "進捗", "作業状況"}:
        return "unknown"
    return "answered"


def _reply_tool_evidence(event: dict[str, Any], outcome: str | None) -> str | None:
    tool = str(event.get("tool", ""))
    if tool in _CLARIFICATION_TOOLS:
        return "clarifying" if outcome == "succeeded" else "unknown" if outcome is None else None
    if not tool.endswith(SEND_TO_USER_TOOL_SUFFIX):
        return None
    if outcome != "succeeded":
        return "delivery-failed" if outcome == "failed" else "unknown"
    try:
        arguments = json.loads(event["text"])
    except KeyError, TypeError, ValueError:
        return "unknown"
    body = arguments.get("message") if isinstance(arguments, dict) else None
    return _reply_text_evidence(body) if isinstance(body, str) else "unknown"


def _reply_label(evidence: set[str], *, partial: bool) -> str:
    if "answered" in evidence:
        return "返答の記録あり"
    if partial:
        return "返答は未確認"
    if "primary" in evidence:
        return "一次回答のみ"
    if "clarifying" in evidence:
        return "確認中"
    if "unknown" in evidence:
        return "返答は未確認"
    if "delivery-failed" in evidence:
        return "返答の記録なし・送信失敗"
    return "返答の記録なし"


def _digest_reply_labels(events: list[dict[str, Any]], *, partial: bool) -> dict[int, str]:
    users: list[list[int]] = []
    for index, event in enumerate(events):
        if event.get("kind") != "utterance" or event.get("role") != "user":
            continue
        if (
            users
            and index == users[-1][-1] + 1
            and event.get("line") is not None
            and event["line"] == events[index - 1].get("line")
        ):
            users[-1].append(index)
        else:
            users.append([index])
    results = {
        (event.get("input_line"), event.get("call_id")): (index, event.get("result_status"))
        for index, event in enumerate(events)
        if event.get("kind") == "tool-result" and isinstance(event.get("call_id"), str)
    }
    labels: dict[int, str] = {}
    for group_index, group in enumerate(users):
        start = group[-1]
        end = users[group_index + 1][0] if group_index + 1 < len(users) else len(events)
        evidence: set[str] = set()
        for event in events[start + 1 : end]:
            observation = None
            if event.get("kind") == "utterance" and event.get("role") == "assistant":
                if event.get("delivery") != "send_to_user" and not event.get("handback"):
                    observation = _reply_text_evidence(
                        str(event.get("text") or ""), commentary=event.get("phase") == "commentary"
                    )
            elif event.get("kind") == "tool-call":
                position, outcome = results.get((event.get("line"), event.get("call_id")), (end, None))
                observation = _reply_tool_evidence(event, outcome if start < position < end else None)
            if observation is not None:
                evidence.add(observation)
        label = _reply_label(evidence, partial=partial)
        labels.update((id(events[index]), label) for index in group)
    return labels


def digest_document(
    events: list[dict[str, Any]],
    *,
    main_record: str | None,
    detail_command: str,
    max_bytes: int,
    partial: bool = False,
) -> tuple[str, dict[str, Any]]:
    """1つの会話の発話と委譲元の依頼を、話者と本文の並びで文書全体のUTF-8予算内に示す。

    会話圧縮後に、依頼・回答・進捗の流れを1回の読取で取り戻すために使う。
    委譲先の結果と他のセッションからの連絡は、届いた位置に担当・状態・記録位置と本文の冒頭を1行で示し、
    最後のエージェント発話より後のツール呼び出しを末尾に直近から一定数並べる。
    ユーザー発話と委譲元の依頼は全文を保ち、エージェント発話は直近を長く、古いものを短く示す。
    予算を超える分は古いエージェント発話と到着の行から古い順に省き、なお超える場合は直近のエージェント発話を短くする。
    それでも超える場合だけ、ユーザー発話と委譲元の依頼を長いものから順に、中ほどを省いて字数を行内へ示す。
    記録位置と時刻は行へ付けない。必要になったときに冒頭の照会コマンドで本文から調べる。  pyfltr: allow-comment
    """
    if main_record is None:
        main_record = next((str(event["record"]) for event in events if event.get("record")), None)
    same_record = [event for event in events if str(event.get("record")) == main_record]
    reply_labels = _digest_reply_labels(same_record, partial=partial)
    rows = [
        event
        for event in same_record
        if event.get("kind") in {"utterance", "delegation-request"}
        and str(event.get("text", "")).strip()
        or event.get("kind") == ARRIVAL_KIND
    ]
    rows, compacted = compact_assistant_reports(rows)
    operations = _trailing_operations(same_record)
    shown_operations = operations[-_DIGEST_TRAILING_OPERATIONS:]
    header = (
        "# 会話の要約（発話と届いた結果）\n\n"
        "この会話の発話を古い順に並べる。ユーザー発話と委譲元の依頼・追送は全文を示す。"
        "文書全体が上限を超える場合だけ、長いものから中ほどを省き、省いた字数をその行に示す。"
        f"エージェントの発話は直近{_DIGEST_RECENT_ASSISTANT}件を長く、それより前を短く示す。\n"
        "委譲先の結果と他のセッションからの連絡（Agentツールの完了報告、バックグラウンドの処理の完了、"
        "Codexの委譲の完了通知、`atk agents wait`の終了と即時通知、セッション間の連絡）は「到着」の行として"
        "届いた位置に、担当・状態・記録位置と本文の冒頭を示す。"
        f"最後のエージェント発話より後のツール呼び出しは、末尾に直近{_DIGEST_TRAILING_OPERATIONS}件まで種類と対象を示す。"
        "それ以外のツール呼び出しと結果は含まない。\n"
        "ユーザー行の印は次のユーザー発話までの記録を示す。内容が問いに答えたことや全論点の解決は原文で確かめる。\n"
        f"原文と前後の操作が必要になったら、`{detail_command}`へ`--fixed-string <本文の一部>`を続けて"
        "一致する記録位置（recordとline）を調べ、`--detail <record>:<line>`を続けて原文を取得する。"
        "要約は原文の改行を空白にしているため、本文の一部には改行を含まない短い語句を選び、一致しなければ別の短い語句で調べ直す。\n\n"
    )
    requests = [index for index, event in enumerate(rows) if event.get("kind") == "delegation-request"]
    arrivals = [index for index, event in enumerate(rows) if event.get("kind") == ARRIVAL_KIND]
    users = [index for index, event in enumerate(rows) if event.get("kind") == "utterance" and event.get("role") == "user"]
    assistants = [index for index, event in enumerate(rows) if event.get("kind") == "utterance" and event.get("role") != "user"]
    recent = assistants[-_DIGEST_RECENT_ASSISTANT:]
    older = assistants[: len(assistants) - len(recent)]
    bodies = [
        " ".join(
            (
                _AUTO_TAG.sub(" ", str(event.get("text", "")))
                if event.get("kind") == ARRIVAL_KIND
                else str(event.get("text", ""))
            ).split()
        )
        for event in rows
    ]

    def line(index: int, body: str) -> str:
        if rows[index].get("kind") == ARRIVAL_KIND:
            event = rows[index]
            return (
                f"- 到着（{event.get('source')}）: {event.get('who')} {event.get('status')} "
                f"記録位置 {event.get('record')}:{event.get('line')}: {body}\n"
            )
        if rows[index].get("kind") == "delegation-request":
            label = "委譲元の追送" if rows[index].get("follow_up") else "委譲元の依頼"
        elif rows[index].get("role") == "user":
            label = "ユーザー"
            body = f"【{reply_labels[id(rows[index])]}】{body}"
        else:
            label = "エージェント"
        return f"- {label}: {body}\n"

    lines = {index: line(index, bodies[index]) for index in (*requests, *users)}
    lines |= {index: line(index, _clip(bodies[index], _DIGEST_RECENT_BYTES)) for index in recent}
    lines |= {index: line(index, _clip(bodies[index], _DIGEST_OLDER_BYTES)) for index in older}
    lines |= {index: line(index, _clip(bodies[index], _DIGEST_ARRIVAL_BYTES)) for index in arrivals}
    trailer = ""
    if operations:
        skipped = len(operations) - len(shown_operations)
        trailer = (
            "\n## 最後のエージェント発話より後の操作\n\n"
            + (f"- （古い{skipped}件を省いた）\n" if skipped else "")
            + "".join(f"- {_operation_summary(event)}\n" for event in shown_operations)
        )
    total = len((header + trailer).encode("utf-8")) + sum(len(text.encode("utf-8")) for text in lines.values())
    older_set = frozenset(older)
    dropped: list[int] = []
    dropped_older = 0
    for index in sorted((*older, *arrivals)):
        note_now = _omission_note(dropped_older, len(dropped) - dropped_older)
        if total + len(note_now.encode("utf-8")) <= max_bytes:
            break
        total -= len(lines.pop(index).encode("utf-8"))
        dropped.append(index)
        dropped_older += index in older_set

    if dropped and dropped[-1] in older_set and any(compacted.values()):
        index = dropped[-1]
        shorter_note = _omission_note(dropped_older - 1, len(dropped) - dropped_older)
        allowance = max_bytes - total - len(shorter_note.encode("utf-8")) - len(line(index, "").encode("utf-8"))
        if allowance >= _MIN_RECLAIMED_EXCERPT_BYTES:
            lines[index] = line(index, _clip(bodies[index], allowance))
            total += len(lines[index].encode("utf-8"))
            dropped.pop()
            dropped_older -= 1

    omitted = dropped_older
    omitted_arrivals = len(dropped) - omitted
    note = _omission_note(omitted, omitted_arrivals)
    budget = max_bytes - len(note.encode("utf-8"))
    for index in recent:
        if total <= budget:
            break
        shorter = line(index, _clip(bodies[index], _DIGEST_OLDER_BYTES))
        total -= len(lines[index].encode("utf-8")) - len(shorter.encode("utf-8"))
        lines[index] = shorter
    elided = 0
    for index in sorted((*requests, *users), key=lambda item: len(bodies[item].encode("utf-8")), reverse=True):
        if total <= budget:
            break
        size = len(bodies[index].encode("utf-8"))
        shorter = line(index, _elide_middle(bodies[index], max(_DIGEST_ELIDED_MIN_BYTES, size - (total - budget))))
        if shorter == lines[index]:
            continue
        total -= len(lines[index].encode("utf-8")) - len(shorter.encode("utf-8"))
        lines[index] = shorter
        elided += 1
    if total > budget:
        # 省略を尽くした後の文書量を示し、同じ失敗を繰り返さない上限で再実行できるようにする。
        needed = total + len(note.encode("utf-8"))
        raise ValueError(
            f"会話の要約が上限{max_bytes}バイトを超えた（省略を尽くしても{needed}バイト）。"
            f"次の操作: --conversation-max-bytes {needed}を指定して再実行する"
        )
    excerpts = sum(
        1 for index, text in lines.items() if not text.endswith(bodies[index] + "\n") or bool(rows[index].get("text_truncated"))
    )
    document = header + note + "".join(lines[index] for index in sorted(lines)) + trailer
    return document, {
        "mode": "digest",
        **compacted,
        "user_count": len(users),
        "assistant_count": len(assistants),
        "request_count": len(requests),
        "omitted_assistant_count": omitted,
        "arrival_count": len(arrivals),
        "omitted_arrival_count": omitted_arrivals,
        "trailing_operation_count": len(operations),
        "omitted_trailing_operation_count": len(operations) - len(shown_operations),
        "elided_count": elided,
        "excerpt_count": excerpts,
    }
