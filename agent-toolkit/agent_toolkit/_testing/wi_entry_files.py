import datetime
import pathlib
import re
from typing import Any

from agent_toolkit._atk.wi import frontmatter, observation_record, partial_record
from agent_toolkit._atk.wi.constants import OBSERVATION_KEY

FIXTURE_UNDATED_DATE = datetime.date(2026, 10, 1)
HELD_LEASE = (
    "lease:\n  id: 0123456789abcdef0123456789abcdef\n  host: fixture-host\n"
    "  acquired: '2026-10-01T00:00:00+00:00'\n  expires: '2999-01-01T00:00:00+00:00'\n"
)


def entry_path(
    private_notes: pathlib.Path,
    filename: str,
    *,
    state: str = "inbox",
    legacy_layout: bool = False,
    fallback_date: datetime.date = FIXTURE_UNDATED_DATE,
) -> pathlib.Path:
    match = re.match(r"(\d{4})(\d{2})\d{2}-", filename)
    year, month = match.groups() if match is not None else (f"{fallback_date.year:04d}", f"{fallback_date.month:02d}")
    directory = private_notes / state if legacy_layout else private_notes / year / month
    directory.mkdir(parents=True, exist_ok=True)
    return directory / filename


def with_observation(text: str, resume: str = observation_record.RESUME_OBSERVE, **fields: Any) -> str:
    """再開記録の値と、値から作った表示を足した内容を返す。  pyfltr: allow-comment"""
    data, body = frontmatter.parse_frontmatter(text) or ({}, text)
    value = observation_record.Observation(resume, partials=partial_record.count(text), **fields)
    stored = {**data, OBSERVATION_KEY: observation_record.to_metadata(value)}
    return frontmatter.serialize_frontmatter(stored, f"{body.rstrip()}\n\n{observation_record.render(value)}")


def append_observation_resume(private_notes: pathlib.Path, filename: str, commit: str, **fields: Any) -> None:
    """延期として統合する`processing`のWIへ、実装commitを指す反映後の観測だけの再開記録を追記する。  pyfltr: allow-comment"""
    path = entry_path(private_notes, filename, state="processing")
    path.write_text(with_observation(path.read_text(encoding="utf-8"), commit=commit, **fields), encoding="utf-8")


def write_uwi(
    private_notes: pathlib.Path,
    filename: str,
    *,
    target_repo: str = "github.com/example/repo",
    question: str = "確認事項",
    answer: str = "",
    source: str | None = None,
    state: str = "inbox",
    legacy_layout: bool = False,
) -> None:
    path = entry_path(private_notes, filename, state=state, legacy_layout=legacy_layout)
    source_line = f"source: {source}\n" if source is not None else ""
    state_line = "" if legacy_layout else f"state: {state}\n"
    path.write_text(
        f"---\ntarget_repo: {target_repo}\ntype: uwi\n{state_line}{source_line}---\n\n"
        f"## 質問\n\n{question}\n\n## 回答\n\n{answer}",
        encoding="utf-8",
    )


def write_awi(
    private_notes: pathlib.Path,
    filename: str,
    *,
    depends_on: tuple[str, ...] = (),
    legacy_dependency: str | None = None,
    plan_file: pathlib.Path | None = None,
    state: str = "inbox",
    target_repo: str = "github.com/example/repo",
    cooldown_until: object | None = None,
    legacy_layout: bool = False,
) -> pathlib.Path:
    path = entry_path(private_notes, filename, state=state, legacy_layout=legacy_layout)
    lines = ["---", f"target_repo: {target_repo}", "type: awi"]
    if not legacy_layout:
        lines.append(f"state: {state}")
    if depends_on:
        lines.extend(("depends_on:", *(f"  - {value}" for value in depends_on)))
    if legacy_dependency is not None:
        lines.extend(("queue_schedule:", "  dependency:", *legacy_dependency.splitlines()))
    if plan_file is not None:
        lines.append(f"plan_file: {plan_file}")
    if cooldown_until is not None:
        if isinstance(cooldown_until, str):
            lines.append(f"cooldown_until: {cooldown_until!r}")
        else:
            lines.append(f"cooldown_until: {cooldown_until!r}".lower())
    lines.extend(("---", "", "本文", ""))
    path.write_text("\n".join(lines), encoding="utf-8")
    return path
