"""再開記録の値を引数で受けて保存する`atk wi record-observation`。  pyfltr: allow-comment"""

from __future__ import annotations

import argparse
import datetime
import pathlib
import sys

from agent_toolkit._atk import outcome as _outcome
from agent_toolkit._atk.wi import constants as _constants
from agent_toolkit._atk.wi import frontmatter as _frontmatter
from agent_toolkit._atk.wi import observation_record as _record
from agent_toolkit._atk.wi import partial_record as _partial_record
from agent_toolkit._atk.wi.mutations import content as _content
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._common.rejection import Check

UNKNOWN = "unknown"
_USAGE = "`atk wi record-observation --help`の例のとおり指定し直す"


def _rejected(reason: str, next_action: str = _USAGE) -> WebInputError:
    return WebInputError(Check.MISTAKE.explain(reason), next_action=next_action)


def _timestamp(option: str, value: str) -> str:
    try:
        parsed = datetime.datetime.fromisoformat(value)
    except ValueError:
        parsed = None
    if parsed is None or parsed.tzinfo is None:
        raise _rejected(f"{option}はタイムゾーン付きISO 8601日時で指定する: {value}")
    return parsed.isoformat()


def _reflection(args: argparse.Namespace, now: datetime.datetime) -> _record.Reflection | None:
    values = (args.reflected_head, args.reflected_at, args.reflected_result)
    if all(value is None for value in values):
        return None
    if None in values:
        raise _rejected("--reflected-head・--reflected-at・--reflected-resultは3つとも指定する")
    reflection = _record.Reflection(*values)
    if problems := _record.reflection_problems(reflection, now.timestamp()):
        raise _rejected(f"反映の記録が誤っている: {'、'.join(problems)}")
    return reflection


def updated(
    previous: _record.Observation | None, args: argparse.Namespace, *, partials: int, now: datetime.datetime
) -> _record.Observation:
    """保存済みの値へ指定された項目だけを重ねる。  pyfltr: allow-comment

    区分かcommitが変われば、前の区分かcommitに属する値は引き継がない。
    観測の値だけを渡されたら、再実装を終えて観測へ戻す記録とする。
    """
    schedule = args.earliest or args.deadline or args.no_wait or args.reflected_head
    resume = args.resume or (previous.resume if previous is not None and not schedule else _record.RESUME_OBSERVE)
    observing = resume == _record.RESUME_OBSERVE
    commit = args.commit or (previous.commit if previous is not None else None)
    if commit is not None and not _record.is_oid(commit):
        raise _rejected(f"--commitは完全OID（40桁か64桁の小文字16進）で指定する: {commit}")
    same_resume = previous if previous is not None and previous.resume == resume else None
    same_commit = same_resume if same_resume is not None and same_resume.commit == commit else None
    if not observing and schedule:
        raise _rejected("再実装へ戻す記録には、観測の時刻・反映・待機を指定しない")
    remaining = args.remaining if args.remaining is not None else (same_resume.remaining if same_resume else None)
    plan = args.plan or (previous.plan if previous is not None else None)
    deadline = _timestamp("--deadline", args.deadline) if args.deadline else (same_resume.deadline if same_resume else None)
    if args.earliest is None:
        earliest = same_resume.earliest if same_resume else None
    else:
        earliest = None if args.earliest == UNKNOWN else _timestamp("--earliest", args.earliest)
    missing = [
        option
        for option, absent in (
            ("--commit", observing and not commit),
            ("--remaining-file", not (remaining or "").strip()),
            ("--earliest", observing and args.earliest is None and same_resume is None),
            ("--deadline", observing and not deadline),
            ("--plan", not plan),
        )
        if absent
    ]
    if missing:
        raise _rejected(f"必要な値が無い: {'・'.join(missing)}")
    return _record.Observation(
        resume,
        commit=commit,
        remaining=(remaining or "").strip(),
        earliest=earliest,
        deadline=deadline,
        plan=plan,
        reflection=_reflection(args, now) or (same_commit.reflection if same_commit else None),
        waiting=_record.WAITING_NONE if args.no_wait else (same_commit.waiting if same_commit else None),
        recorded_at=now.astimezone().isoformat(timespec="seconds"),
        partials=partials,
    )


def cmd_record_observation(args: argparse.Namespace, private_notes: pathlib.Path, now: datetime.datetime) -> None:
    args.remaining = None
    if args.remaining_file is not None:
        try:
            args.remaining = _frontmatter.normalize_newlines(args.remaining_file.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeError) as error:
            _outcome.report_failure(
                f"--remaining-fileを読み込めない: {args.remaining_file}: {error}",
                next_action="UTF-8のファイルの絶対パスを指定して再実行する",
            )
            sys.exit(1)

    def prepare(original: str) -> tuple[str, str]:
        parsed = _frontmatter.parse_frontmatter(_frontmatter.normalize_newlines(original))
        if parsed is None or parsed[0].get("type") != _constants.WI_TYPE_AWI:
            raise _rejected(f"再開記録はfrontmatterを読めるAWIにだけ保存する: {args.filename}")
        data, body = parsed
        value = updated(_record.of(data), args, partials=_partial_record.count(original), now=now)
        return (
            _frontmatter.serialize_frontmatter({**data, _constants.OBSERVATION_KEY: _record.to_metadata(value)}, body),
            _record.render(value),
        )

    _content.cmd_append(args, private_notes, "", prepare=prepare)
