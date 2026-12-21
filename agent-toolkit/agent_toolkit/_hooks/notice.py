"""Hook識別子を固定したLLM通知整形関数を生成する。"""

from __future__ import annotations

from typing import Any, NamedTuple
lazy import contextlib
lazy import hashlib
lazy import inspect
lazy import json
lazy from collections.abc import Callable, Generator, Iterator, Mapping, Sequence

lazy from agent_toolkit._common import message_format as _common_message_format
lazy from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._common.session_state import read_state, update_state
lazy from agent_toolkit._hooks import message_format as _message_format

_WARN_TAG = "warn"
_REPEAT_FIELD = "warn_notice_counts"
"""通知ごとの配送済みの指紋。同じ原因の警告が処置されないまま何回届いたかを数える。  pyfltr: allow-comment

処置の後に再発しても数え直さない。本文が1回目と同じになると、配送側の同文の重複除去で再発が届かなくなるためである。
遮断は実際の操作条件で決め、この回数だけで警告を遮断へ上げない。
"""
_warning_context: dict[str, object] = {"session_id": "", "blocks": []}
_delivery_candidates: list[dict[str, str]] = []
_output_context = {"deferred": 0}

_informational: list[str] = []


class NoticeText(NamedTuple):
    body: str
    fix: str | None = None
    unabridged_body: str | None = None


def begin_delivery() -> None:
    if not _output_context["deferred"]:
        _delivery_candidates.clear()


def reset_informational() -> None:
    _informational.clear()


def informational(text: str) -> str:
    if text:
        _informational.append(text)
    return text


def user_copy(response: dict, generated: Sequence[_common_message_format.GeneratedMessage]) -> str:
    text = output_text(response)
    present = [item for item in dict.fromkeys(generated) if item.text in text]
    outer = [
        item
        for item in present
        if item.text not in _informational and not any(other is not item and item.text in other.text for other in present)
    ]
    outer.sort(key=lambda item: text.find(item.text))
    copies = [item.text for item in outer]
    return "\n\n".join(dict.fromkeys(copies))


def stage_delivery(
    text: str,
    session_id: str,
    field: str,
    key: str,
    value: str,
    *,
    replace: bool = False,
    merge_snapshot: bool = False,
    effect: str = "",
) -> None:
    if text and session_id:
        receipt = {"text": text, "session_id": session_id, "field": field, "key": key, "value": value}
        if effect:
            receipt["effect"] = effect
        if merge_snapshot:
            receipt["merge_snapshot"] = "1"
        elif replace:
            receipt["replace"] = "1"
        if receipt not in _delivery_candidates:
            _delivery_candidates.append(receipt)


def delivery_receipts(text: str) -> list[dict[str, str]]:
    return [dict(item) for item in _delivery_candidates if item["text"] in text]


def transfer_delivery(text: str, reference: str) -> None:
    restore_delivery_receipts([{**receipt, "text": reference} for receipt in delivery_receipts(text)])


def restore_delivery_receipts(receipts: object) -> None:
    if not isinstance(receipts, list):
        return
    for item in receipts:
        if (
            isinstance(item, dict)
            and all(isinstance(item.get(key), str) and item[key] for key in ("text", "session_id", "field", "key", "value"))
            and item not in _delivery_candidates
        ):
            _delivery_candidates.append(item)


@contextlib.contextmanager
def defer_delivery() -> Generator[None]:
    _output_context["deferred"] += 1
    try:
        yield
    finally:
        _output_context["deferred"] -= 1


def record_delivery(text: str) -> None:
    # pyfltr: allow-comment 通知元はNoticeTextとformatterを参照するため、受渡しときまで読み込まない。
    if _output_context["deferred"]:
        return
    for receipt in sorted(delivery_receipts(text), key=lambda item: not item.get("effect")):
        if receipt.get("effect") == "progress":
            from agent_toolkit._hooks import progress_self_check

            progress_self_check.finish_notice(receipt["session_id"], receipt["key"], receipt["value"], delivered=True)
            _delivery_candidates.remove(receipt)
            continue
        if receipt.get("effect") == "wi_queue":
            from agent_toolkit._hooks import process_wi_notifications

            process_wi_notifications.finish_notice(receipt["session_id"], receipt["value"])
            _delivery_candidates.remove(receipt)
            continue

        def record(state: dict, item: dict[str, str] = receipt) -> dict:
            mapping = state.get(item["field"], {})
            mapping = dict(mapping) if isinstance(mapping, dict) else {}
            values = mapping.get(item["key"], [])
            values = list(values) if isinstance(values, list) else []
            if item.get("merge_snapshot") == "1":
                updates = snapshot_names(values) | snapshot_names([item["value"]])
                values = [json.dumps(sorted(updates), ensure_ascii=False)]
            elif item.get("replace") == "1":
                values = [item["value"]]
            elif item["value"] not in values:
                values.append(item["value"])
            mapping[item["key"]] = values
            state[item["field"]] = mapping
            return state

        update_state(receipt["session_id"], record)
        _delivery_candidates.remove(receipt)


def release_delivery_reservations(response: Mapping[str, Any]) -> None:
    if _output_context["deferred"]:
        return
    text = output_text(response)
    if isinstance(message := response.get("systemMessage"), str):
        text += "\n" + message
    for receipt in delivery_receipts(text):
        if receipt.get("effect") == "progress":
            with contextlib.suppress(Exception):
                from agent_toolkit._hooks import progress_self_check

                progress_self_check.finish_notice(receipt["session_id"], receipt["key"], receipt["value"], delivered=False)
            _delivery_candidates.remove(receipt)


def snapshot_names(previous: object) -> set[str]:
    if not isinstance(previous, list) or not previous or not isinstance(previous[-1], str):
        return set()
    try:
        identities = json.loads(previous[-1])
    except json.JSONDecodeError:
        return set()
    return {item for item in identities if isinstance(item, str)} if isinstance(identities, list) else set()


def model_context_fields(response: Mapping[str, Any]) -> Iterator[tuple[Any, str]]:
    specific = response.get("hookSpecificOutput")
    if isinstance(specific, dict):
        for key in ("additionalContext", "permissionDecisionReason"):
            if isinstance(specific.get(key), str):
                yield specific, key
        decision = specific.get("decision")
        if isinstance(decision, dict) and decision.get("behavior") == "deny" and isinstance(decision.get("message"), str):
            yield decision, "message"
    if response.get("decision") in ("block", "deny", "continue") and isinstance(response.get("reason"), str):
        yield response, "reason"
    steps = response.get("injectSteps")
    if isinstance(steps, list):
        for step in steps:
            if isinstance(step, dict) and isinstance(step.get("ephemeralMessage"), str):
                yield step, "ephemeralMessage"


def output_text(response: Mapping[str, Any]) -> str:
    return "\n\n".join(owner[key] for owner, key in model_context_fields(response))


def emit_response(response: Mapping[str, Any]) -> None:
    try:
        print(json.dumps(response, ensure_ascii=False), flush=True)
    except OSError:
        release_delivery_reservations(response)
        raise
    # 出力後の記録障害を再送すると単一JSONの契約を破る。未記録の通知は次回再通知できる。
    with contextlib.suppress(Exception):
        record_delivery(output_text(response))
        if isinstance(message := response.get("systemMessage"), str):
            record_delivery(message)


def resolve_notice(session_id: str, hook_id: str, cause: str, *, subject: str | None = None) -> None:
    update_state(session_id, lambda state: resolve_notice_in_state(state, hook_id, cause, subject=subject))


def resolve_notice_in_state(state: dict, hook_id: str, cause: str, *, subject: str | None = None) -> dict | None:
    """呼出側の状態更新と同じロック内で、指定した原因の通知を解除する。"""
    key = _notice_key(hook_id, cause)
    marker = f"|{subject}|{hook_id}|"
    changed = False
    for field in ("notice_fingerprints", _REPEAT_FIELD):
        notices = state.get(field)
        if not isinstance(notices, dict):
            continue
        field_key = key if field == "notice_fingerprints" else _notice_key(hook_id, cause.split("|", 1)[0])
        keys = (
            {name for name in notices if name == field_key}
            if subject is None
            else {name for name in notices if marker in name and name.rsplit(marker, 1)[1].split("|", 1)[0] == cause}
        )
        if keys:
            state[field] = {name: value for name, value in notices.items() if name not in keys}
            changed = True
    return state if changed else None


def forget_subject_notices(session_id: str, subject: str) -> None:

    def forget(state: dict) -> dict | None:
        changed = False
        for field in ("notice_fingerprints", _REPEAT_FIELD):
            notices = state.get(field)
            if not isinstance(notices, dict):
                continue
            kept = {name: value for name, value in notices.items() if name.split("|", 2)[1:2] != [subject]}
            if len(kept) != len(notices):
                state[field] = kept
                changed = True
        return state if changed else None

    update_state(session_id, forget)


def set_warning_session_id(session_id: str) -> None:
    _warning_context["session_id"] = session_id
    if not _warning_context.get("cycle"):
        _warning_context["blocks"] = []


@contextlib.contextmanager
def notice_cycle(session_id: str, scope: str, subject: str) -> Generator[None]:
    previous = dict(_warning_context)
    prefix = f"{scope}|{subject}|"
    _warning_context.update(session_id=session_id, cycle=prefix, blocks=[])

    try:
        yield
    finally:
        _warning_context.clear()
        _warning_context.update(previous)


def _notice_key(hook_id: str, cause: str) -> str:
    prefix = _warning_context.get("cycle") or f"{hook_id}|main|"
    return f"{prefix}{hook_id}|{cause}"


def _recorded(state: dict, field: str, key: str) -> list:
    mapping = state.get(field, {})
    values = mapping.get(key, []) if isinstance(mapping, dict) else []
    return values if isinstance(values, list) else []


_TREATED = "treated"
"""処置を観測した印。件数に数えず、直後の再発の注記を分ける。  pyfltr: allow-comment"""


def _with_repeat_note(body: str, values: Sequence[object]) -> str:
    count = sum(value != _TREATED for value in values) + 1
    if count < 2:
        return body
    if values and values[-1] == _TREATED:
        return (
            f"{body}\n同じセッションでこの原因の警告は{count}回目で、前回の警告の後に処置したが、同じ原因の操作が再び起きた。"
        )
    return (
        f"{body}\n同じセッションでこの原因の警告は{count}回目で、前回の警告の後も同じ原因の操作が続いている（処置を確認できない）。"
        "次の操作より先に、下の対処を行ってください。"
    )


def _claim_notice(  # noqa: PLR0913 -- 同じ通知文でも影響する入力を別に識別する
    session_id: str,
    hook_id: str,
    cause: str,
    body: str,
    fix: str | None,
    *,
    tag: str = "",
    fingerprint_input: str | None = None,
    repeat_identity: str | None = None,
    unabridged_body: str | None = None,
    details: str = "",
    count_repeats: bool = False,
    repeat_cause: str | None = None,
) -> str:
    """配送する通知文を返し、同じ通知を配送済みなら空文字列を返す。

    `count_repeats`では、同じ原因の通知の配送済みの件数を数え、2回目以降の本文へ回数と未処置を示す。
    原因に付けた対象の指紋（`|`より後）は数えるときに除き、対象が違っても同じ原因の反復として数える。
    `repeat_cause`を渡すと、その名前で数える（同じ関数が出す別の種類の通知を分ける）。
    pyfltr: allow-comment
    """
    if not session_id:
        return _message_format.llm_notice(_with_fix(body, fix), hook_id, tag=tag, details=details, structured=fix is not None)
    key = _notice_key(hook_id, cause)
    fields = [body if unabridged_body is None else unabridged_body, fix] if repeat_identity is None else [repeat_identity]
    if fingerprint_input is not None:
        fields.append(fingerprint_input)
    if details and repeat_identity is None:
        fields.append(details)
    fingerprint = hashlib.sha256(json.dumps(fields, ensure_ascii=False).encode("utf-8")).hexdigest()
    state = read_state(session_id)
    if fingerprint in _recorded(state, "notice_fingerprints", key):
        return ""
    repeat_key = _notice_key(hook_id, repeat_cause or cause.split("|", 1)[0])
    if count_repeats:
        body = _with_repeat_note(body, _recorded(state, _REPEAT_FIELD, repeat_key))
    text = _message_format.llm_notice(_with_fix(body, fix), hook_id, tag=tag, details=details, structured=fix is not None)
    stage_delivery(text, session_id, "notice_fingerprints", key, fingerprint, replace=repeat_identity is not None)
    if count_repeats:
        stage_delivery(text, session_id, _REPEAT_FIELD, repeat_key, fingerprint)
    return text


def _repeat_key(hook_id: str, cause: str, *, any_scope: bool) -> str:
    return f"{hook_id}|main|{hook_id}|{cause}" if any_scope else _notice_key(hook_id, cause)


def mark_treated(hook_id: str, cause: str, *, session_id: str = "", any_scope: bool = False) -> None:
    """処置を観測した時に、同じ原因の警告へ処置の印を付け、次の再発で未処置と示さないようにする。

    回数は保つ。数え直すと本文が1回目と同じになり、同じ文面を会話で1回に抑える配送側の重複除去で再発が届かなくなる。

    `session_id`を省くと整形中の会話を使う。`any_scope`は`repeat_counted`と同じく、hookの種類によらない鍵を使う。
    pyfltr: allow-comment
    """
    session = session_id or _warning_context.get("session_id")
    if not isinstance(session, str) or not session:
        return
    key = _repeat_key(hook_id, cause, any_scope=any_scope)
    recorded = _recorded(read_state(session), _REPEAT_FIELD, key)
    if not recorded or recorded[-1] == _TREATED:
        return

    def mark(state: dict) -> dict | None:
        mapping = state.get(_REPEAT_FIELD)
        if not isinstance(mapping, dict):
            return None
        values = mapping.get(key)
        if not isinstance(values, list) or not values or values[-1] == _TREATED:
            return None
        state[_REPEAT_FIELD] = {**mapping, key: [*values, _TREATED]}
        return state

    update_state(session, mark)


def repeat_counted(session_id: str, hook_id: str, cause: str, body: str) -> str:
    """配送の確認を経ずに組み立てる警告の本文へ、同じ原因の回数と未処置の注記を加える。

    呼び出しを1回の配送として数える。複数のhookの種類から出るため、hookの種類によらない鍵で数える。
    pyfltr: allow-comment
    """
    if not session_id:
        return body
    previous: list[object] = []

    def record(state: dict) -> dict:
        mapping = state.get(_REPEAT_FIELD)
        mapping = dict(mapping) if isinstance(mapping, dict) else {}
        values = list(_recorded(state, _REPEAT_FIELD, key))
        previous[:] = values
        values.append(str(len(values)))
        mapping[key] = values
        state[_REPEAT_FIELD] = mapping
        return state

    key = _repeat_key(hook_id, cause, any_scope=True)
    update_state(session_id, record)
    return _with_repeat_note(body, previous)


def new_notices(session_id: str, actor: str, scope: str, texts: Sequence[str]) -> list[str]:
    """整形済みの通知も、同じ会話と呼出主体には一度だけ配送する。 pyfltr: allow-comment"""
    unique = list(dict.fromkeys(text for text in texts if text))
    if not session_id:
        return unique
    key = f"{scope}|{actor}|delivery"
    mapping = read_state(session_id).get("notice_fingerprints", {})
    values = mapping.get(key, []) if isinstance(mapping, dict) else []
    delivered = set(value for value in values if isinstance(value, str)) if isinstance(values, list) else set()
    fresh = []
    for text in unique:
        fingerprint = hashlib.sha256(text.encode(errors="surrogatepass")).hexdigest()
        if fingerprint not in delivered:
            fresh.append(text)
            stage_delivery(text, session_id, "notice_fingerprints", key, fingerprint)
    return fresh


def consume_warning_blocks() -> list[str]:
    blocks = _warning_context.get("blocks")
    _warning_context["blocks"] = []
    return list(blocks) if isinstance(blocks, list) else []


def _with_fix(body: str, fix: str | None) -> str:
    return body if fix is None else f"{body}\n{fix}"


def formatter(hook_id: str, *, default_tag: str = "", count_repeats: bool = False) -> Callable[..., str]:
    """`count_repeats`は、同じ原因の2回目以降の本文へ回数と未処置を示す通知元で指定する（呼び出しごとにも指定できる）。

    文面が同じ通知を会話で1回に抑える配送側の重複除去を、注記で別の文面に変えて通すため、
    処置されないまま反復した事例のある通知元に限って指定する。  pyfltr: allow-comment
    """

    def format_notice(  # noqa: PLR0913 -- 通知の種別ごとに必須となる引数をキーワードで受け取る
        body: str | NoticeText,
        *,
        tag: str = default_tag,
        fix: str | None = None,
        removable_cause: bool | None = None,
        escalate_on_repeat: bool = False,
        summary: str | None = None,
        subject: str = "",
        repeat_identity: str | None = None,
        details: str = "",
        count_repeats: bool = count_repeats,
        repeat_cause: str | None = None,
    ) -> str:
        unabridged_body = None
        if isinstance(body, NoticeText):
            body, fix, unabridged_body = body
        frame = inspect.currentframe()
        caller = frame.f_back if frame is not None else None
        cause = caller.f_code.co_name.removeprefix("_check_").removeprefix("_collect_") if caller else "unknown"
        if subject:
            cause += "|" + hashlib.sha256(subject.encode("utf-8")).hexdigest()
        if tag == _WARN_TAG:
            if removable_cause is None:
                raise ValueError("warn通知のremovable_causeは真偽値で指定する必要がある")
            if fix is None:
                raise ValueError("warn通知のfixは空文字列以外で指定する必要がある")
            session_id = _warning_context.get("session_id")
            return warning_formatter(hook_id)(
                body,
                fix=fix,
                cause=cause,
                session_id=session_id if isinstance(session_id, str) else "",
                removable_cause=removable_cause,
                escalate_on_repeat=escalate_on_repeat,
                summary=summary,
                unabridged_body=unabridged_body,
                repeat_identity=repeat_identity,
                details=details,
                count_repeats=count_repeats,
                repeat_cause=repeat_cause,
            )
        session_id = _warning_context.get("session_id")
        if tag == "block":
            return _message_format.llm_notice(
                _with_fix(body, fix), hook_id, tag=tag, details=details, structured=fix is not None
            )
        return _claim_notice(
            session_id if isinstance(session_id, str) else "",
            hook_id,
            cause,
            body,
            fix,
            tag=tag,
            repeat_identity=repeat_identity,
            unabridged_body=unabridged_body,
            details=details,
            count_repeats=count_repeats,
            repeat_cause=repeat_cause,
        )

    return format_notice


def block_formatter(hook_id: str) -> Callable[..., str]:

    def format_block(body: str | NoticeText, *, fix: str | None = None, details: str = "", check: Check | None = None) -> str:
        if isinstance(body, NoticeText):
            body, fix, _ = body
        elif fix is None:
            raise TypeError("block通知にはfixが必要です")
        if fix is None or not fix.strip():
            raise ValueError("block通知のfixは空文字列以外で指定する必要がある")
        if check is not None:
            body = check.explain(body)
        reason = _message_format.llm_notice(_with_fix(body, fix), hook_id, tag="block")
        return f"{reason}\n\n{_message_format.llm_notice(details, hook_id)}" if details else reason

    return format_block


def warning_formatter(hook_id: str) -> Callable[..., str]:

    def format_warning(  # noqa: PLR0913 -- 反復の判定に要する値をキーワードで受け取る
        body: str | NoticeText,
        *,
        fix: str | None = None,
        cause: str,
        session_id: str,
        removable_cause: bool,
        escalate_on_repeat: bool = False,
        summary: str | None = None,
        fingerprint_input: str | None = None,
        unabridged_body: str | None = None,
        repeat_identity: str | None = None,
        details: str = "",
        count_repeats: bool = False,
        repeat_cause: str | None = None,
    ) -> str:
        if isinstance(body, NoticeText):
            body, fix, unabridged_body = body
        elif fix is None:
            raise TypeError("warn通知にはfixが必要です")
        if fix is None or not fix.strip():
            raise ValueError("warn通知のfixは空文字列以外で指定する必要がある")
        del removable_cause, escalate_on_repeat, summary
        return _claim_notice(
            session_id,
            hook_id,
            cause,
            body,
            fix,
            tag=_WARN_TAG,
            fingerprint_input=fingerprint_input,
            repeat_identity=repeat_identity,
            unabridged_body=unabridged_body,
            details=details,
            count_repeats=count_repeats,
            repeat_cause=repeat_cause,
        )

    return format_warning
