from __future__ import annotations

import os
import pathlib
import re
from collections.abc import Collection, Mapping

from agent_toolkit._atk.environment import is_agent_environment
from agent_toolkit._atk.wi.constants import NOTICE_CHANGE, QUESTION_TYPE_REPORT, WI_TYPE_UWI
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._common import agents_db, delegated_session, session_state
from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._atk import session_record_format
lazy from agent_toolkit._atk.wi import frontmatter as _frontmatter
lazy from agent_toolkit._atk.wi import uwi_thread as _uwi_thread
lazy from agent_toolkit._common import message_format, session_record_paths, task_documents

REVIEW_KEY = "question_review"
USED_REVIEW_TOKENS_KEY = "ask_user_reviewed_sessions"
_REVIEW_ROLE = "uwi-question-review"
_REVIEW_NEXT_ACTION = (
    f"`atk agents start --role {_REVIEW_ROLE}`で送信前レビューを受け、返った`session_id`を"
    '質問JSONのfrontmatterへ`question_review: {"session": "<session_id>"}`と書くか、'
    "`--review-session <session_id>`で渡す。"
    "判定と理由は`atk`がその担当の記録から取り込む。"
    '担当を起動できない時だけ`{"status": "unavailable", "reason": "<起動できない理由>"}`か'
    "`--review-unavailable-reason <理由>`を指定する。"
    "手順は`agent-toolkit:draft-wi/references/draft-uwi.md`「保存前の送信前レビュー」にある"
)
_VERDICT = re.compile(r"^(?:結果: )?判定: (ask_user|agent_decides|rewrite)[ \t]*\n+理由: (.+)", re.MULTILINE | re.DOTALL)
_ACK_DATETIME = r"(?:\d{4}[-年]\d{1,2}[-月]\d{1,2}日?\s+\d{1,2}:\d{2}に(?:書かれた|登録された|いただいた|届いた))?"
_ACK_SUBJECT = (
    r"(?:(?:\d{1,2}件(?:とも)?|次の)?(?:ご指摘|ご意見|ご相談|ご依頼|ご質問|ご要望|問い|要望|相談|指摘|発話|コメント|連絡|件)を"
    r"|\d{1,2}件(?:とも)?)"
)
_ACK_INVESTIGATE_CORE = (
    r"(?:これから|まず|引き続き)?(?:(?:原因|詳細|内容|状況|対象|影響)を)?"
    r"(?:調べ(?:ます|る)|調査(?:します|を始めます)|確認します|確かめます)"
)
_ACK_RECEIVE_ONLY_RE = re.compile(
    rf"^{_ACK_DATETIME}(?:{_ACK_SUBJECT})?(?:受け取(?:りました|った)|受領(?:しました|した)|承(?:りました|った)|拝受(?:しました|した))$"
)
_ACK_RECEIVE_AND_INVESTIGATE_RE = re.compile(
    rf"^{_ACK_DATETIME}(?:{_ACK_SUBJECT})?(?:受け取り(?:ました)?|受領し(?:ました)?|承り(?:ました)?)[、,\s]*{_ACK_INVESTIGATE_CORE}$"
)
_ACK_INVESTIGATE_ONLY_RE = re.compile(
    rf"^(?:{_ACK_INVESTIGATE_CORE}"
    r"|(?:これから|まず|引き続き)?(?:(?:原因|詳細|内容|状況|対象|影響)を)?"
    r"調べ(?:て|、)[、,\s]*(?:結果を)?(?:この(?:スレッド|項目)(?:で|に)|ここへ)(?:答え(?:ます|る)|書きます|返します|お知らせします|伝えます)"
    r")$"
)
_ACK_RESULT_CHANNEL_RE = re.compile(
    r"^(?:結果は|調査結果は|調べ終えたら|調査後)[、,\s]*(?:この(?:スレッド|項目)(?:で|に)|ここへ)(?:答え(?:ます|る)|書きます|返します|お知らせします|報告します|伝えます)$"
)
_ACK_NO_ACTION_RE = re.compile(r"^(?:今、?していただくことはありません|結果が出るまでお待ちください|少々お待ちください)$")
_PROCEED_SENTENCE_RE = re.compile(
    r"^(?:"
    r"(?:ご回答)?ありがとうございます"
    r"|(?:承知|了解)しました"
    r"|(?:(?:承知しました|了解しました|ご回答ありがとうございます)[、。]?\s*)?"
    r"(?:この方針で|方針どおり|ご指定の方針で|上記の方針で)?(?:進め|着手し)(?:ます|てまいります)"
    r")$"
)
_LIST_ITEM_RE = re.compile(r"^\s*(?:[-*+]|\d+\.)\s+")
_HEADING_RE = re.compile(r"^\s*#{1,6}\s+")
_THREAD_CONTEXT_MARKERS = ("スレッド全文:", "過去の要求:")


def _split_sentences(text: str) -> list[str]:
    sentences: list[str] = []
    for line in text.splitlines():
        for part in re.split(r"[。！？]", line):
            stripped = part.strip()
            if stripped:
                sentences.append(stripped)
    return sentences


def _strip_acknowledgment_scaffolding(body: str) -> tuple[str, bool]:
    text = body
    parsed = _frontmatter.parse_frontmatter(text)
    if parsed is not None:
        text = parsed[1]
    kept: list[str] = []
    has_other_structure = False
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue
        if stripped.startswith("```"):
            has_other_structure = True
            continue
        if stripped.startswith("# ") and not kept:
            continue
        if stripped.startswith(">") or stripped.startswith("発話の元:"):
            continue
        if _LIST_ITEM_RE.match(raw_line) or _HEADING_RE.match(raw_line):
            has_other_structure = True
            kept.append(stripped)
            continue
        kept.append(stripped)
    return "\n".join(kept).strip(), has_other_structure


def is_acknowledgment_only(body: str) -> bool:
    plain, has_other_structure = _strip_acknowledgment_scaffolding(body)
    if has_other_structure or not plain or len(plain) > 200:
        return False
    sentences = _split_sentences(plain)
    if not sentences or len(sentences) > 4:
        return False
    has_receive = False
    has_investigate = False
    for sentence in sentences:
        if _ACK_RECEIVE_AND_INVESTIGATE_RE.fullmatch(sentence):
            has_receive = True
            has_investigate = True
        elif _ACK_RECEIVE_ONLY_RE.fullmatch(sentence):
            has_receive = True
        elif _ACK_INVESTIGATE_ONLY_RE.fullmatch(sentence):
            has_investigate = True
        elif _ACK_RESULT_CHANNEL_RE.fullmatch(sentence) or _ACK_NO_ACTION_RE.fullmatch(sentence):
            continue
        else:
            return False
    return has_receive and has_investigate


def is_choice_only_proceed_reply(thread_text: str | None, reply_body: str) -> bool:
    if not thread_text:
        return False
    plain, has_other_list = _strip_acknowledgment_scaffolding(reply_body)
    if has_other_list or not plain or len(plain) > 80:
        return False
    sentences = _split_sentences(plain)
    if not sentences or len(sentences) > 2:
        return False
    if not all(_PROCEED_SENTENCE_RE.fullmatch(sentence) for sentence in sentences):
        return False
    raw_body = _uwi_thread.body_of(thread_text)
    if not _uwi_thread.is_thread(raw_body):
        return False
    thread = _uwi_thread.parse_or_none(raw_body)
    if thread is None:
        return False
    user_indices = [index for index, post in enumerate(thread.posts) if post.is_user]
    if not user_indices:
        return False
    last_user_idx = user_indices[-1]
    last_user = thread.posts[last_user_idx]
    question = next(
        (
            thread.posts[index]
            for index in range(last_user_idx - 1, -1, -1)
            if thread.posts[index].kind == _uwi_thread.KIND_QUESTION
        ),
        None,
    )
    if question is None or not question.choices:
        return False
    labels = {choice.label.strip() for choice in question.choices if choice.label.strip()}
    return last_user.body.strip() in labels


def review_record_from_args(
    review_session: str | None = None,
    review_unavailable_reason: str | None = None,
) -> dict[str, str] | None:
    if review_session is not None and review_unavailable_reason is not None:
        raise WebInputError(
            Check.MISTAKE.explain("--review-sessionと--review-unavailable-reasonは同時に指定できない"),
            next_action="いずれか一方だけを指定する",
        )
    if review_session is not None:
        session = review_session.strip()
        if not session:
            raise WebInputError(
                Check.MISTAKE.explain("--review-sessionに空文字列は指定できない"),
                next_action=_REVIEW_NEXT_ACTION,
            )
        return {"session": session}
    if review_unavailable_reason is not None:
        reason = review_unavailable_reason.strip()
        if not reason:
            raise WebInputError(
                Check.MISTAKE.explain("--review-unavailable-reasonには空でない理由を指定する"),
                next_action="担当を起動できなかった具体的な理由を指定して再実行する",
            )
        return {"status": "unavailable", "reason": reason}
    return None


def _is_review_launch(text: str) -> bool:
    document = task_documents.launched_task_document(message_format.delegation_delivery_body(text) or text)
    return document is not None and document.name == _REVIEW_ROLE + task_documents.TASK_DOCUMENT_SUFFIX


def _conversations(session_id: str) -> tuple[str, frozenset[str]]:
    if not agents_db.is_agent_id(session_id):
        return session_id, frozenset()
    current = (agents_db.read(session_id) or {}).get("conversation_id") or session_id
    return current, agents_db.with_conversations([session_id]) - {session_id, current}


def _recorded_events(conversation_id: str) -> list[session_record_format.SessionEvent]:
    record = session_record_paths.find_session_record(conversation_id)
    events: list[session_record_format.SessionEvent] = []
    if record is not None:
        for path in record.paths:
            entries, _ = session_record_format.parse_records(path.read_bytes())
            events += session_record_format.record_events(record.engine, entries)
    return events


def _recorded_verdict(session_id: str, *, require_thread_context: bool = False) -> tuple[str, str, int]:
    """判定は`atk agents wait`で受け取ると結果ファイルから消えるため、残るセッションの記録を使う。
    pyfltr: allow-comment(判断の理由)
    """
    current, previous = _conversations(session_id)
    events = _recorded_events(current)
    launches = [event for conversation in previous for event in _recorded_events(conversation)] + events
    launch_texts = [
        event.text
        for event in launches
        if event.kind in ("user", "developer", "injected") and event.text and _is_review_launch(event.text)
    ]
    if not launch_texts:
        raise WebInputError(
            Check.MISTAKE.explain(f"question_reviewのセッションは、{_REVIEW_ROLE}の担当の記録ではありません: {session_id}"),
            next_action=_REVIEW_NEXT_ACTION,
        )
    if require_thread_context:
        combined = "\n".join(event.text for event in launches if event.kind in ("user", "developer", "injected") and event.text)
        missing = [marker.rstrip(":") for marker in _THREAD_CONTEXT_MARKERS if marker not in combined]
        if missing:
            raise WebInputError(
                Check.MISTAKE.explain(f"返信・聞き直しの送信前レビューに{'・'.join(missing)}が渡されていません: {session_id}"),
                next_action=(
                    f"`atk agents start --role {_REVIEW_ROLE}`（または同じ担当への`atk agents send-message`）に"
                    "`--param スレッド全文=<所在>`と`--param 過去の要求=<所在>`を添えて判定を受け直す"
                ),
            )
    replies = [event.text for event in events if event.kind == "assistant" and event.text]
    verdict = _VERDICT.search(replies[-1]) if replies else None
    if verdict is None:
        raise WebInputError(
            Check.MISTAKE.explain(f"{_REVIEW_ROLE}の担当の最後の応答に、判定と理由がありません: {session_id}"),
            next_action=(
                "担当の終了を`atk agents wait`で待ってから投入し直す。終了済みなら、"
                "`atk agents send-message`で判定の形式での返却を頼む"
            ),
        )
    return verdict[1], verdict[2].strip(), len(replies)


def _mark_review_token_used(token: str) -> None:
    current_session = delegated_session.current_conversation_session_id(os.environ)
    if not current_session:
        return
    try:
        session_state.update_state(
            current_session,
            lambda current: {
                **current,
                USED_REVIEW_TOKENS_KEY: [
                    *(item for item in current.get(USED_REVIEW_TOKENS_KEY, []) if isinstance(item, str) and item != token),
                    token,
                ][-50:],
            },
        )
    except OSError:
        return


def _row_is_review_role(row: Mapping[str, object]) -> bool:
    task_role = row.get("task_role")
    if not isinstance(task_role, str) or not task_role.strip():
        return False
    name = pathlib.Path(task_role.strip()).name.removesuffix(task_documents.TASK_DOCUMENT_SUFFIX)
    return name == _REVIEW_ROLE


def _recent_review_agent_ids(owner_session_id: str) -> list[tuple[str, str]]:
    import json  # noqa: PLC0415

    if not agents_db.exists():
        return []
    try:
        with agents_db.connect() as connection:
            found = connection.execute(
                "SELECT id, row, updated_at FROM agents "
                "WHERE parent_id = ? OR (parent_id IS NULL AND launcher = ?) "
                "ORDER BY rowid DESC",
                (owner_session_id, owner_session_id),
            ).fetchall()
    except OSError:
        return []
    matched: list[tuple[str, str]] = []
    for item in found:
        try:
            parsed = json.loads(item["row"])
        except ValueError:
            parsed = {}
        row = parsed if isinstance(parsed, dict) else {}
        if not _row_is_review_role(row):
            continue
        agent_id = str(item["id"])
        updated = str(row.get("updated_at") or item["updated_at"] or row.get("created_at") or "")
        matched.append((agent_id, updated))
    return matched[:20]


def _latest_reply_order(session_id: str, fallback_updated: str) -> tuple[float, int, str]:
    current, _ = _conversations(session_id)
    record = session_record_paths.find_session_record(current)
    mtime = 0.0
    if record is not None:
        for path in record.paths:
            try:
                mtime = max(mtime, path.stat().st_mtime)
            except OSError:
                continue
    return (mtime, 0, fallback_updated)


def find_approved_review_session(
    owner_session_id: str,
    *,
    used_tokens: Collection[str] = (),
) -> tuple[str, str] | None:
    if not owner_session_id:
        return None
    candidates = _recent_review_agent_ids(owner_session_id)
    if not candidates:
        return None
    evaluated: list[tuple[tuple[float, int, str], str, str, str, int]] = []
    for agent_id, updated in candidates:
        try:
            status, reason, reply_count = _recorded_verdict(agent_id)
        except WebInputError as error:
            if "担当の記録ではありません" in error.reason:
                continue
            evaluated.append((_latest_reply_order(agent_id, updated), agent_id, "pending", "", 0))
            continue
        base_mtime, _, fallback = _latest_reply_order(agent_id, updated)
        evaluated.append(((base_mtime, reply_count, fallback), agent_id, status, reason, reply_count))
    if not evaluated:
        return None
    evaluated.sort(key=lambda item: item[0], reverse=True)
    _order, agent_id, status, reason, reply_count = evaluated[0]
    token = f"{agent_id}:{reply_count}"
    if status != "ask_user" or token in set(used_tokens):
        return None
    return token, reason


def _reviewed(record: object, *, require_thread_context: bool = False) -> dict[str, str]:
    if isinstance(record, dict) and set(record) == {"status", "reason"}:
        status, reason = record["status"], record["reason"]
        if status == "unavailable" and isinstance(reason, str) and reason.strip():
            return {"status": status, "reason": reason.strip()}
    if not (isinstance(record, dict) and set(record) == {"session"} and isinstance(record["session"], str)):
        raise WebInputError(
            Check.MISTAKE.explain(f"ユーザー向けのUWIに、{_REVIEW_ROLE}の担当の合格判定（question_review）がありません"),
            next_action=_REVIEW_NEXT_ACTION,
        )
    session_id = record["session"]
    status, reason, reply_count = _recorded_verdict(session_id, require_thread_context=require_thread_context)
    if status == "agent_decides":
        raise WebInputError(
            Check.MISTAKE.explain(
                f"{_REVIEW_ROLE}の担当は、エージェントが決める・実行する事項と判定しました（question_review）: {reason}"
            ),
            next_action="保存せず、理由に沿って自分で決めて作業を続ける",
        )
    if status == "rewrite":
        raise WebInputError(
            Check.MISTAKE.explain(f"{_REVIEW_ROLE}の担当は、修正が必要と判定しました（question_review）: {reason}"),
            next_action="原稿を直し、同じ担当へ`atk agents send-message`で直した原稿の再判定を頼んでから投入し直す",
        )
    _mark_review_token_used(f"{session_id}:{reply_count}")
    return {"status": status, "reason": reason, "session": session_id}


def review_question(
    metadata: Mapping[str, object],
    *,
    entry_type: str,
    question_type: str | None,
    asking_again: bool = False,
    notice: str | None = None,
    body: str = "",
    is_reply: bool = False,
    thread_text: str | None = None,
    override_record: object = None,
) -> dict[str, str] | None:
    if entry_type != WI_TYPE_UWI or not is_agent_environment():
        return None
    if not is_reply and not asking_again and question_type == QUESTION_TYPE_REPORT and notice in (None, NOTICE_CHANGE):
        return None
    if (is_reply or question_type == QUESTION_TYPE_REPORT) and not asking_again and is_acknowledgment_only(body):
        return None
    if is_reply and not asking_again and is_choice_only_proceed_reply(thread_text, body):
        return None
    record = (
        override_record
        if (is_reply or asking_again)
        else (override_record if override_record is not None else metadata.get(REVIEW_KEY))
    )
    return _reviewed(record, require_thread_context=is_reply or asking_again)
