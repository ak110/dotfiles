"""本文にだけある旧形式の再開記録を、frontmatterの値へ変換する。

private-notesのクローンごとに1回だけ動く。更新前の版のホストが書いた記録は、そのホストが更新した後の1回で値になる。
全てのホストで動いた後は、このモジュールと呼び出しを撤去する。  pyfltr: allow-comment
"""

from __future__ import annotations

import dataclasses
import datetime
import json
import pathlib
import re

from agent_toolkit._atk.wi import entries, frontmatter, observation_record, sync
from agent_toolkit._atk.wi.constants import (
    OBSERVATION_KEY,
    PARTIAL_INTEGRATION_HEADING,
    WI_ACTIVE_STATES,
    WI_TYPE_AWI,
)
from agent_toolkit._common import atomic_file
from agent_toolkit._common.markdown_headings import normalize_newlines

_TIME = re.compile(r"\d{4}-\d{2}-\d{2}T[\d:.]+(?:Z|[+-]\d{2}:\d{2})")
_MARKER = "atk-observation-values"


def _parse_reflection(raw: str | None, now: float) -> observation_record.Reflection | None:
    try:
        data = json.loads(raw) if raw is not None else None
    except ValueError:
        return None
    fields = [data.get(name) for name in ("公開HEAD", "反映確認時刻", "結果")] if isinstance(data, dict) else []
    if not fields or not all(isinstance(value, str) for value in fields):
        return None
    reflection = observation_record.Reflection(*fields)
    return None if observation_record.reflection_problems(reflection, now) else reflection


def _latest_lines(text: str) -> list[str]:
    records = observation_record.records(text)
    if not records or len(records[-1].boundaries) > 1:
        return []
    latest = records[-1]
    stop = latest.boundaries[0] if latest.boundaries else latest.stop
    return "\n".join(normalize_newlines(text).split("\n")[latest.body_start : stop]).strip("\n").split("\n")


def parse(text: str, now: float) -> observation_record.Observation | None:
    """本文の最後の再開記録から値を作る。値にできない行と値に付いた補足は、残る条件の文に残す。  pyfltr: allow-comment"""
    lines = _latest_lines(text)
    if not lines:
        return None
    sections = observation_record.sections(text)
    latest = observation_record.records(text)[-1]
    label = lines[0].strip().removeprefix("- 再開区分: ")
    resume = next((key for key, value in observation_record.RESUME_LABELS.items() if value == label), None)
    if resume is None:
        return None
    used: set[int] = {0}

    def single(name: str) -> tuple[int, str] | None:
        found = [
            (number, line.partition(": ")[2].strip()) for number, line in enumerate(lines) if line.startswith(f"- {name}: ")
        ]
        return found[0] if len(found) == 1 else None

    def take(name: str, pattern: re.Pattern[str]) -> str | None:
        row = single(name)
        match = pattern.match(row[1]) if row is not None else None
        if row is None or match is None:
            return None
        if match.end() == len(row[1]):
            used.add(row[0])
        return match[0]

    commit = take("実装commit", re.compile(r"(?:[0-9a-f]{64}|[0-9a-f]{40})(?![0-9a-f])"))
    observing = resume == observation_record.RESUME_OBSERVE
    earliest = take("観測できる最も早い時刻", _TIME) if observing else None
    if earliest is None and observing:
        take("観測できる最も早い時刻", re.compile("不明"))
    deadline = take("確認期限", _TIME) if observing else None
    if observing and deadline is None:
        take("確認期限", re.compile("不明"))
    plan = take("計画", re.compile(r"[^（]+"))
    waiting = take("観測待機", re.compile(r"なし"))
    raw = single("観測先への反映")
    reflection = _parse_reflection(raw[1] if raw is not None else None, now)
    if raw is not None and reflection is not None:
        used.add(raw[0])
    rest = [line for number, line in enumerate(lines) if number not in used]
    remaining = "\n".join(rest).strip("\n")
    if remaining.startswith("- 残る条件: ") and "\n" not in remaining:
        remaining = remaining.removeprefix("- 残る条件: ")
    elif remaining.startswith("- 残る条件:\n") and all(not row or row.startswith("  ") for row in rest[1:]):
        remaining = "\n".join(row.removeprefix("  ") for row in rest[1:]).strip("\n")
    return observation_record.Observation(
        resume,
        commit=commit,
        remaining=remaining or None,
        earliest=earliest,
        deadline=deadline,
        plan=plan.strip().strip("`") if plan else None,
        reflection=reflection,
        waiting=observation_record.WAITING_NONE if waiting else None,
        partials=sum(section.heading == PARTIAL_INTEGRATION_HEADING for section in sections if section.start < latest.start),
    )


def _converted(text: str, now: float) -> str | None:
    """変換した内容を返す。値があり、本文がその表示のままなら`None`を返す。  pyfltr: allow-comment"""
    parsed = frontmatter.parse_frontmatter(text)
    written = parse(text, now)
    if parsed is None or written is None:
        return None
    data, body = parsed
    saved = observation_record.of(data)
    if saved is not None:
        # 更新前の版のホストが、値の後に本文だけを書き換えた時は、本文が新しい。  pyfltr: allow-comment
        written = _with_missing_rows(written, saved, _latest_lines(text))
        if _values(saved) == _values(written):
            return None
    return frontmatter.serialize_frontmatter({**data, OBSERVATION_KEY: observation_record.to_metadata(written)}, body)


_ROWS = {
    "commit": "実装commit",
    "earliest": "観測できる最も早い時刻",
    "deadline": "確認期限",
    "plan": "計画",
    "reflection": "観測先への反映",
    "waiting": "観測待機",
}


def _with_missing_rows(
    written: observation_record.Observation, saved: observation_record.Observation, lines: list[str]
) -> observation_record.Observation:
    """項目名を直した行は値として読めないので、本文に行がない項目は保存済みの値を使う。  pyfltr: allow-comment

    区分かcommitが変わった記録は別の観測なので、前の値で補わない。
    """
    missing = [name for name, label in _ROWS.items() if not any(line.startswith(f"- {label}: ") for line in lines)]
    if written.resume != saved.resume or ("commit" not in missing and written.commit != saved.commit):
        return written
    return dataclasses.replace(written, **{name: getattr(saved, name) for name in missing})


def _values(value: observation_record.Observation) -> tuple[object, ...]:
    return value.resume, value.commit, value.earliest, value.deadline, value.plan, value.reflection, value.waiting


def run_once(private_notes: pathlib.Path) -> int:
    """未変換のクローンなら、終了していないAWIを1回のcommitで変換し、件数を返す。  pyfltr: allow-comment"""
    git = private_notes / ".git"
    marker = git / _MARKER
    if marker.exists() or not git.is_dir():
        return 0
    now = datetime.datetime.now(datetime.UTC).timestamp()
    changed: list[str] = []
    with sync.DEFAULT_STORAGE.mutation(private_notes) as mutation:
        for path, _, text, _, _ in entries.iter_entries(private_notes, WI_ACTIVE_STATES, None, WI_TYPE_AWI):
            if (updated := _converted(text, now)) is None:
                continue
            frontmatter.write_entry_text(path, updated)
            changed.append(str(path.relative_to(private_notes)))
        if changed:
            mutation.commit(f"chore: store observation values ({len(changed)})", changed)
        atomic_file.atomic_write(marker, "1\n")
    return len(changed)
