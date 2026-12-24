from __future__ import annotations

import contextlib
import hashlib
import json
import pathlib
import re
from collections.abc import Generator, Iterable, Mapping
from typing import Any, NamedTuple, NotRequired, TypedDict

import filelock

from agent_toolkit._common import atomic_file, markdown_headings, runtime_inserted
from agent_toolkit._common.session_review_storage import directory
from agent_toolkit._common.wi_layout import DATED_NAME

HEADING = "## 改善点と振り返り候補の行"
STATUSES = {
    "採用": "登録したWI名を理由に書く",
    "見送り": "登録の基準に当たらない理由を書く",
    "処置済み": "直したcommitか、扱うWI・受付の名前を理由に書く",
}
_MARKERS = (runtime_inserted.IMPROVEMENT_MARKER, runtime_inserted.REFLECTION_CANDIDATE_MARKER)
_SHOWN_LIMIT = 10
_RETENTION_SECONDS = 30 * 24 * 60 * 60


class Decision(TypedDict):
    status: str
    reason: str


class Line(TypedDict):
    text: str
    origin: str
    found_at: float
    decision: NotRequired[Decision]
    decided_at: NotRequired[float]


class Failure(TypedDict):
    key: str
    version: str | None
    reported: bool


class Ledger(TypedDict):
    version: int
    lines: dict[str, Line]
    positions: dict[str, int]
    roots: list[str]
    collected_at: NotRequired[float]
    notice_id: NotRequired[int]
    imported: NotRequired[bool]
    failure: NotRequired[Failure]


class Found(NamedTuple):
    text: str
    origin: str


def path() -> pathlib.Path:
    return directory() / "lines.json"


def load() -> Ledger:
    try:
        value = json.loads(path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"version": 1, "lines": {}, "positions": {}, "roots": []}
    if not isinstance(value, dict) or value.get("version") != 1:
        raise ValueError(f"行の台帳を読めない: {path()}")
    return value  # type: ignore[return-value]


@contextlib.contextmanager
def edit() -> Generator[Ledger]:
    directory().mkdir(parents=True, exist_ok=True)
    with filelock.FileLock(path().with_suffix(".lock"), timeout=30):
        ledger = load()
        yield ledger
        atomic_file.atomic_write(path(), json.dumps(ledger, ensure_ascii=False) + "\n")


def comparable(text: str) -> str:
    for marker in _MARKERS:
        text = text.removeprefix(marker)
    return re.sub(r"[\s`]+", "", text)


def key(text: str) -> str:
    return hashlib.sha256(comparable(text).encode()).hexdigest()[:12]


def reported(text: str) -> list[str]:
    lines = runtime_inserted.reported_improvement_lines(text)
    for _, line in runtime_inserted.reflection_candidate_lines(text):
        if runtime_inserted.has_content(line.removeprefix(runtime_inserted.REFLECTION_CANDIDATE_MARKER)):
            lines.append(line)
    return lines


def add(ledger: Ledger, found: Iterable[Found], *, now: float) -> list[str]:
    ids = []
    for text, origin in found:
        for line in reported(text):
            identifier = key(line)
            ledger["lines"].setdefault(identifier, {"text": line, "origin": origin, "found_at": now})
            ids.append(identifier)
    return list(dict.fromkeys(ids))


def undecided(ledger: Ledger) -> list[str]:
    return [identifier for identifier, line in ledger["lines"].items() if "decision" not in line]


def decide(ledger: Ledger, identifier: str, status: str, reason: str, *, now: float) -> None:
    line = ledger["lines"].get(identifier)
    if line is not None and "decision" not in line:
        line["decision"] = {"status": status, "reason": reason}
        line["decided_at"] = now


def prune(ledger: Ledger, *, now: float) -> None:
    for identifier, line in list(ledger["lines"].items()):
        if now - line.get("decided_at", now) > _RETENTION_SECONDS:
            del ledger["lines"][identifier]


def _cell(value: str) -> str:
    return " ".join(value.split()).replace("|", "&#124;")


def table(ids: list[str]) -> list[str]:
    ledger = load()
    rows = [
        HEADING,
        "",
        "全行に採否と理由を書く。採否の値: "
        + "、".join(f"`{status}`（{meaning}）" for status, meaning in STATUSES.items())
        + "。書いてある行はそのまま残す。",
        "",
        "| 行ID | 採否 | 理由 | 出所の会話 | 本文 |",
        "| --- | --- | --- | --- | --- |",
    ]
    for identifier in ids:
        line = ledger["lines"][identifier]
        decision = line.get("decision", {"status": "", "reason": ""})
        cells = (identifier, decision["status"], decision["reason"], line["origin"], line["text"])
        rows.append("| " + " | ".join(_cell(cell) for cell in cells) + " |")
    return [*rows, ""] if ids else []


def _written(analysis: pathlib.Path) -> dict[str, Decision]:
    text = markdown_headings.without_literal_blocks(analysis.read_text(encoding="utf-8"))
    found: dict[str, Decision] = {}
    for row in text.partition(f"{HEADING}\n")[2].splitlines():
        if row.startswith("## "):
            break
        cells = [cell.strip() for cell in row.split("|")]
        if len(cells) >= 6 and re.fullmatch(r"[0-9a-f]{12}", cells[1]):
            found[cells[1]] = {"status": cells[2].strip("`"), "reason": cells[3]}
    return found


def _problem(decision: Decision | None) -> str | None:
    if decision is None:
        return "表に行がない"
    if decision["status"] not in STATUSES:
        return f"採否が空か、{'・'.join(STATUSES)}のどれでもない"
    if not runtime_inserted.has_content(decision["reason"]):
        return "理由がない"
    if decision["status"] == "採用" and DATED_NAME.search(decision["reason"]) is None:
        return "採用の理由に、登録したWI名がない"
    return None


def unfinished(analysis: pathlib.Path, ids: Iterable[str]) -> list[str]:
    written = _written(analysis)
    missing = [f"行{identifier}（{problem}）" for identifier in ids if (problem := _problem(written.get(identifier)))]
    rest = [f"ほか{len(missing) - _SHOWN_LIMIT}行"] if len(missing) > _SHOWN_LIMIT else []
    return [*missing[:_SHOWN_LIMIT], *rest]


def settle(analysis: pathlib.Path, ids: Iterable[str], *, now: float) -> None:
    written = _written(analysis)
    with edit() as ledger:
        for identifier in ids:
            decision = written.get(identifier)
            if decision is not None and _problem(decision) is None:
                decide(ledger, identifier, decision["status"], decision["reason"], now=now)


def clear_failure() -> None:
    with edit() as ledger:
        ledger.pop("failure", None)


def undecided_in(analysis: pathlib.Path, ids: list[str]) -> list[str]:
    if not analysis.is_file() or not _written(analysis).keys() >= set(ids):
        atomic_file.atomic_write(analysis, "\n".join(table(ids)))
    return unfinished(analysis, ids)


def record_failure(failure: Failure) -> None:
    with edit() as ledger:
        ledger["failure"] = failure


def ids_of(manifest: Mapping[str, Any]) -> list[str]:
    return list(manifest.get("line_ids") or ())
