"""回答待ちと確定した事実の信号（`_common/decision_signals.py`）で質問と編集を前に止める。  pyfltr: allow-comment

どちらも担当が登録した明示の結び付きだけを判定し、登録のない質問・編集は通す。
遮断は表示・反映の前に働く必要がある（`PreToolUse`の警告はツールの結果と一緒に届き、質問の表示や編集の後になる）。

- 質問: `AskUserQuestion`の問いの`確認区分`の対象が確定した事実として登録済みで、
  区分が認可でも方針の認識合わせでもない問いだけを示して拒否する。
- 編集: Claude Codeのファイル編集ツールの対象が、未回答の回答待ちの適用先に当たるときに拒否する。
  項目の文字列を登録した回答待ちは、その文字列を含む行が編集の前後で変わるときだけ当たるとみなす。
  回答の逐語はセッション記録の人間の入力で確かめる。セッション記録を持たないCodexとAntigravityでは判定しない。
"""

from __future__ import annotations

import datetime
import json

from agent_toolkit._common import decision_signals
from agent_toolkit._common.rejection import Check
from agent_toolkit._hooks import tool_input as _hook_tool_input
from agent_toolkit._hooks.pretooluse.notices import _block_notice
lazy from agent_toolkit._atk import decision_signal as _decision_signal
lazy from agent_toolkit._common import transcript
lazy from agent_toolkit._common.claude_turn import human_prompt_text
lazy from agent_toolkit._hooks.notice_render import decision_fact_question, decision_pending_edit


def question_fact_block(session_id: str, tool_input: dict) -> str | None:
    questions = tool_input.get("questions")
    if not session_id or not isinstance(questions, list):
        return None
    registered = decision_signals.facts(session_id)
    if not registered:
        return None
    notices = []
    for index, question in enumerate(questions, 1):
        text = question.get("question") if isinstance(question, dict) else None
        for category, subject in decision_signals.confirmation_lines(text) if isinstance(text, str) else ():
            fact = registered.get(decision_signals.normalize_subject(subject))
            if fact is None or category in decision_signals.USER_DECISIONS:
                continue
            notices.append(
                _block_notice(
                    decision_fact_question(index=index, subject=fact.subject, value=fact.value, source=fact.source),
                    check=Check.MISTAKE,
                )
            )
            break
    return "\n\n".join(notices) if notices else None


def pending_edit_block(payload: dict, tool_name: str, tool_input: dict, cwd: str, session_id: str) -> str | None:
    if not session_id:
        return None
    entries = [entry for entry in decision_signals.pending_entries(session_id) if entry.targets]
    if not entries:
        return None
    operations = _hook_tool_input.parse_operations(tool_name, tool_input, cwd)
    if not operations:
        return None
    prompts: list[tuple[float | None, str]] | None = None
    for operation in operations:
        paths = [path for path in (operation.path, operation.source_path) if path]
        for entry in entries:
            if not any(decision_signals.path_matches(target, path) for target in entry.targets for path in paths):
                continue
            if entry.items and not _changes_item(operation, entry.items):
                continue
            if entry.answer is not None and entry.answer.get("kind") != "quote":
                continue
            if entry.uwi is not None and _decision_signal.uwi_answered(entry.uwi):
                continue
            if entry.answer is not None:
                if prompts is None:
                    prompts = _human_prompts(payload)
                if _quote_confirmed(entry, prompts):
                    continue
            return _block_notice(
                decision_pending_edit(
                    path=operation.display_path or operation.path,
                    subject=entry.subject,
                    unverified_quote=entry.answer is not None,
                ),
                check=Check.MISTAKE,
            )
    return None


def _changes_item(operation: _hook_tool_input.EditOperation, items: tuple[str, ...]) -> bool:
    image = _hook_tool_input.materialize(operation)
    if image is not None:
        return any(decision_signals.item_changed(item, image.before_image, image.after_image) for item in items)
    # 変更前の全文を復元できないときは、断片のどちらかが項目を含めば当たるとみなす。  pyfltr: allow-comment
    return any(item in fragment.before or item in fragment.after for fragment in operation.fragments for item in items)


def _human_prompts(payload: dict) -> list[tuple[float | None, str]]:
    path = payload.get("transcript_path")
    lines = transcript.read_transcript_lines(path) if isinstance(path, str) and path else None
    found = []
    for line in lines or ():
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(entry, dict) or (text := human_prompt_text(entry)) is None:
            continue
        found.append((_timestamp(entry.get("timestamp")), text))
    return found


def _timestamp(value: object) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.datetime.fromisoformat(value).timestamp()
    except ValueError:
        return None


def _quote_confirmed(entry: decision_signals.Pending, prompts: list[tuple[float | None, str]]) -> bool:
    quote = entry.answer.get("quote") if entry.answer is not None else None
    if not isinstance(quote, str) or not quote.strip():
        return False
    needle = decision_signals.normalize_subject(quote)
    return any(
        at is not None and at >= entry.registered_at and needle in decision_signals.normalize_subject(text)
        for at, text in prompts
    )
