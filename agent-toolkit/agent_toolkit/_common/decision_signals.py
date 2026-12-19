"""確認の回答待ちと調査で確定した事実を、判断対象ごとに結び付ける会話単位の信号。  pyfltr: allow-comment

ユーザーが決める要件を回答前に成果物へ反映する誤りと、調査で確定した事実をユーザーへ再び尋ねる誤りを、
文面の意味の推測ではなく、担当が明示した結び付きだけで判定する。
判断対象は`AskUserQuestion`の質問本文の`確認区分: <区分>: <対象>`行の対象と同じ文字列で表し、
NFKC正規化・空白の除去・`casefold`の後の一致で同じ対象とみなす。

- 回答待ち（`pending`）: 判断対象と、回答を要する変更単位（ファイルかディレクトリと、任意の項目の文字列）の対応。
  回答の出所は、登録後の`AskUserQuestion`で同じ対象を尋ねた問いへの回答、登録時に結び付けたUWIへの回答、
  登録後のユーザーの発話にある逐語のいずれかで、どれも登録より後のものだけを数える。
  同じ対象を登録し直すと（訂正・対象変更）、それまでの回答は数えない。
- 確定した事実（`fact`）: 判断対象と、調査で得た値と出所の対応。
  同じ対象を認可と方針の認識合わせ以外の区分で尋ねる問いを、送信の前に止める根拠になる。ユーザーの認可と意向は事実で代用しない。

登録のない編集・質問と、Bashなどファイル編集ツール以外による書き込みは判定しない（未判定）。
回答の内容が問いに答えているかの意味は判定しない。
"""

from __future__ import annotations

import collections
import dataclasses
import os
import pathlib
import re
import time
import unicodedata
from collections.abc import Iterable, Mapping

from agent_toolkit._common.session_state import read_state, update_state

STATE_KEY = "decision_signals"
CONFIRMATION_PREFIX = "確認区分:"
USER_DECISIONS = frozenset({"認可", "方針の認識合わせ"})
CONFIRMATION_CATEGORIES = USER_DECISIONS | {"目的", "要件", "選好", "ユーザー固有の値"}

_SPACES = re.compile(r"\s+")


def normalize_subject(text: str) -> str:
    return _SPACES.sub("", unicodedata.normalize("NFKC", text)).casefold()


def confirmation_lines(text: str) -> list[tuple[str, str]]:
    found = []
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith(CONFIRMATION_PREFIX):
            continue
        category, _, subject = line.removeprefix(CONFIRMATION_PREFIX).partition(":")
        if category.strip() in CONFIRMATION_CATEGORIES and subject.strip():
            found.append((category.strip(), subject.strip()))
    return found


@dataclasses.dataclass(frozen=True)
class Target:
    path: str
    directory: bool


@dataclasses.dataclass(frozen=True)
class Pending:
    subject: str
    targets: tuple[Target, ...]
    items: tuple[str, ...]
    uwi: str | None
    registered_at: float
    answer: Mapping[str, object] | None


@dataclasses.dataclass(frozen=True)
class Fact:
    subject: str
    value: str
    source: str


def _state(session_id: str) -> dict:
    value = read_state(session_id).get(STATE_KEY)
    return value if isinstance(value, dict) else {}


def _section(state: Mapping[str, object], name: str) -> dict:
    value = state.get(name)
    return value if isinstance(value, dict) else {}


def pending_entries(session_id: str) -> list[Pending]:
    entries = []
    for record in _section(_state(session_id), "pending").values():
        if not isinstance(record, dict) or not isinstance(subject := record.get("subject"), str):
            continue
        targets = tuple(
            Target(path=target["path"], directory=target.get("directory") is True)
            for target in record.get("targets") or ()
            if isinstance(target, dict) and isinstance(target.get("path"), str)
        )
        items = tuple(item for item in record.get("items") or () if isinstance(item, str) and item)
        uwi = record.get("uwi")
        registered_at = record.get("registered_at")
        answer = record.get("answer")
        entries.append(
            Pending(
                subject=subject,
                targets=targets,
                items=items,
                uwi=uwi if isinstance(uwi, str) else None,
                registered_at=float(registered_at) if isinstance(registered_at, (int, float)) else 0.0,
                answer=answer if isinstance(answer, dict) else None,
            )
        )
    return entries


def facts(session_id: str) -> dict[str, Fact]:
    found = {}
    for key, record in _section(_state(session_id), "facts").items():
        if isinstance(record, dict) and all(isinstance(record.get(name), str) for name in ("subject", "value", "source")):
            found[key] = Fact(subject=record["subject"], value=record["value"], source=record["source"])
    return found


def _update(session_id: str, section: str, change) -> bool:
    def _mutate(state: dict) -> dict | None:
        signals = state.get(STATE_KEY)
        signals = dict(signals) if isinstance(signals, dict) else {}
        records = signals.get(section)
        records = dict(records) if isinstance(records, dict) else {}
        if change(records) is False:
            return None
        signals[section] = records
        state[STATE_KEY] = signals
        return state

    return update_state(session_id, _mutate)


def resolve_target(raw: str, cwd: str) -> Target:
    path = pathlib.Path(os.path.abspath(os.path.join(cwd, os.path.expanduser(raw))))
    return Target(path=str(path), directory=path.is_dir())


def register_pending(
    session_id: str, *, subject: str, targets: Iterable[Target], items: Iterable[str], uwi: str | None
) -> bool:
    record = {
        "subject": subject.strip(),
        "targets": [dataclasses.asdict(target) for target in targets],
        "items": [item for item in items if item],
        "uwi": uwi,
        "registered_at": time.time(),
        "answer": None,
    }

    def _set(records: dict) -> None:
        records[normalize_subject(subject)] = record

    return _update(session_id, "pending", _set)


def register_fact(session_id: str, *, subject: str, value: str, source: str) -> bool:
    def _set(records: dict) -> None:
        records[normalize_subject(subject)] = {"subject": subject.strip(), "value": value, "source": source}

    return _update(session_id, "facts", _set)


def remove(session_id: str, section: str, subject: str) -> bool:
    key = normalize_subject(subject)

    def _remove(records: dict) -> bool:
        return records.pop(key, None) is not None

    return _update(session_id, section, _remove)


def record_answer(session_id: str, subject: str, answer: Mapping[str, object]) -> bool:
    key = normalize_subject(subject)

    def _set(records: dict) -> bool:
        record = records.get(key)
        if not isinstance(record, dict) or isinstance(record.get("answer"), dict):
            return False
        records[key] = record | {"answer": dict(answer) | {"at": time.time()}}
        return True

    return _update(session_id, "pending", _set)


def record_question_answers(session_id: str, tool_input: object, tool_response: object, tool_use_id: object) -> None:
    if not isinstance(tool_input, dict) or not isinstance(tool_response, dict):
        return
    if tool_response.get("afkTimeoutMs") is not None:
        return
    answers = tool_response.get("answers")
    if not isinstance(answers, dict):
        return
    questions = tool_input.get("questions")
    pending = {normalize_subject(entry.subject) for entry in pending_entries(session_id) if entry.answer is None}
    if not pending:
        return
    for question in questions if isinstance(questions, list) else ():
        text = question.get("question") if isinstance(question, dict) else None
        answer = answers.get(text) if isinstance(text, str) else None
        if not isinstance(answer, str) or not answer.strip():
            continue
        for _category, subject in confirmation_lines(text) if isinstance(text, str) else ():
            if normalize_subject(subject) in pending:
                record_answer(
                    session_id,
                    subject,
                    {"kind": "question", "source": f"AskUserQuestion {tool_use_id}", "text": answer},
                )


def path_matches(target: Target, path: str) -> bool:
    candidate = os.path.normcase(os.path.abspath(path))
    base = os.path.normcase(target.path)
    if target.directory:
        return candidate == base or candidate.startswith(base.rstrip(os.sep) + os.sep)
    return candidate == base


def item_changed(item: str, before: str, after: str) -> bool:

    def _lines(text: str) -> collections.Counter[str]:
        return collections.Counter(line for line in text.splitlines() if item in line)

    return _lines(before) != _lines(after)
