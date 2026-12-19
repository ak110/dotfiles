from __future__ import annotations

import datetime
import json
import re
import statistics
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Literal, NotRequired, TypedDict

type Purpose = Literal["work", "procedure", "external", "unknown"]
type Event = Mapping[str, object]
type Phase = Literal[
    "selection",
    "lane-start",
    "planning",
    "implementation",
    "verification",
    "review",
    "integration",
    "publication",
    "publication-wait",
]


class CostGroup(TypedDict):
    samples: int
    work_samples: int
    work_median_seconds: float | None
    classified_seconds: float
    procedure_seconds: float
    procedure_ratio: float | None
    procedure_samples: int
    unclassified_seconds: float
    external_seconds: float


class PhaseCosts(CostGroup):
    reference_samples: int
    reference_median_seconds: float | None
    exceeded_samples: int
    review: bool


class Observation(TypedDict):
    source: str
    phase: Phase
    unit: str
    seconds: float


class OpenPhase(TypedDict):
    handoff: str
    phase: Phase
    unit: str
    elapsed_seconds: float | None
    reference_median_seconds: float | None
    needs_check: bool


class Measurement(TypedDict):
    samples: int
    median_seconds: float
    reference_samples: int
    reference_median_seconds: float | None
    review: bool


class HandoffReport(TypedDict):
    files: int
    unit: Literal["recorded-phase"]
    union_seconds: float
    by_phase: dict[Phase, Measurement]
    observations: list[Observation]
    missing_phases: list[Phase]
    unpaired: dict[Phase, int]
    open: list[OpenPhase]


class Report(TypedDict):
    kind: Literal["stats-wi-phase-operations"]
    unit: Literal["matched-call"]
    costs: CostGroup
    missing_phases: list[Phase]
    unobserved_calls: dict[Phase, int]
    by_phase: dict[Phase, PhaseCosts]
    phase_intervals: NotRequired[HandoffReport]


_PHASE_COMMANDS: tuple[tuple[Phase, str], ...] = (
    ("lane-start", r"\batk lane create\b"),
    ("planning", r"\batk run-script (?:wi-processing-list|plan)-(?:create|check)\b|\batk wi edit\b[^;\n]*--detail"),
    ("implementation", r"\bgit commit\b"),
    ("verification", r"\batk run-script verify-command\b"),
    ("review", r"\batk run-script review-table-(?:create|check)\b"),
    ("integration", r"\batk lane integrate\b"),
    ("publication", r"\bgit push\b|\bgh pr merge\b|\bgh release create\b"),
)
_PHASES: tuple[Phase, ...] = ("selection", *(name for name, _ in _PHASE_COMMANDS))
_WAIT = re.compile(r"\b(?:gh (?:run watch|pr checks)|atk wait-ci)\b")
_SELECTION = re.compile(r"\batk run-script pick-wi-check\b")
_SUCCESS = re.compile(r'(?:"exit_code"\s*:\s*0\b|exited with code 0\b|成功:)')
_FORMAT_DIAGNOSTIC = re.compile(r"(?:YAML構文が不正|未知の欄|型が不正|形式が不正|必須の欄)")
_HANDOFF_ROWS = re.compile(r"^(\d{4}-\d{2}-\d{2}T\S+) ([^:\n]+): ([^\n]*)", re.MULTILINE)
_HANDOFF_START = re.compile(r"^開始: (\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2}))", re.MULTILINE)
_REVIEW_SESSION = re.compile(r"\bsession ([0-9a-f-]{36})\b")
_BOUNDARIES: dict[str, tuple[Phase, bool]] = {
    "レーン起動開始": ("lane-start", True),
    "レーン起動完了": ("lane-start", False),
    "計画開始": ("planning", True),
    "計画検査完了": ("planning", False),
    "実装開始": ("implementation", True),
    "実装終了": ("implementation", False),
    "実装完了": ("implementation", False),
    "実装commit": ("implementation", False),
    "変更範囲の検証開始": ("verification", True),
    "変更範囲の検証完了": ("verification", False),
    "実行レビュー起動": ("review", True),
    "実行レビュー開始": ("review", True),
    "実行レビュー返却": ("review", False),
    "実行レビュー受理": ("review", False),
    "統合開始": ("integration", True),
    "統合最終化": ("integration", False),
    "統合完了": ("integration", False),
    "公開開始": ("publication", True),
    "公開完了": ("publication", False),
}


@dataclass(frozen=True)
class Span:
    phase: Phase
    start: datetime.datetime
    end: datetime.datetime
    purpose: Purpose
    unit: str = ""

    @property
    def seconds(self) -> float:
        return (self.end - self.start).total_seconds()


def _timestamp(value: object) -> datetime.datetime | None:
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.datetime.fromisoformat(value)
    except ValueError:
        return None
    return stamp if stamp.tzinfo is not None else None


def _command(event: Event) -> str:
    text = str(event.get("text", ""))
    try:
        data = json.loads(text)
    except ValueError:
        return text
    if not isinstance(data, dict):
        return ""
    return str(data.get("cmd") or data.get("command") or "")


def _purpose(phase: Phase, result: str) -> Purpose:
    if phase == "publication-wait":
        return "external"
    if phase == "selection" and _FORMAT_DIAGNOSTIC.search(result):
        return "procedure"
    return "work" if _SUCCESS.search(result) else "unknown"


def _phase(command: str) -> Phase | None:
    if _WAIT.search(command):
        return "publication-wait"
    if _SELECTION.search(command):
        return "selection"
    return next((phase for phase, pattern in _PHASE_COMMANDS if re.search(pattern, command)), None)


def observed_operations(events: Iterable[Event]) -> tuple[list[Span], Counter[Phase]]:
    pending: dict[tuple[object, int], tuple[datetime.datetime | None, Phase]] = {}
    spans: list[Span] = []
    gaps: Counter[Phase] = Counter()
    for event in events:
        kind = event.get("kind")
        line = event.get("line") if kind == "tool-call" else event.get("input_line")
        if not isinstance(line, int) or not isinstance(record := event.get("record"), str):
            continue
        key = (record, line)
        stamp = _timestamp(event.get("timestamp"))
        if kind == "tool-call":
            if phase := _phase(_command(event)):
                pending[key] = (stamp, phase)
        elif kind in ("tool-result", "tool-failure") and key in pending:
            start, phase = pending.pop(key)
            if start is None or stamp is None or stamp < start or event.get("text_truncated"):
                gaps[phase] += 1
                continue
            purpose = _purpose(phase, str(event.get("text", "")))
            spans.append(Span(phase, start, stamp, "unknown" if kind == "tool-failure" and purpose == "work" else purpose))
    gaps.update(phase for _, phase in pending.values())
    return spans, gaps


def _union_seconds(spans: Iterable[Span]) -> float:
    seconds = 0.0
    end: datetime.datetime | None = None
    for span in sorted(spans, key=lambda item: (item.start, item.end)):
        start = span.start if end is None else max(span.start, end)
        if span.end > start:
            seconds += (span.end - start).total_seconds()
            end = span.end
    return seconds


def _cost_group(spans: list[Span]) -> CostGroup:
    work = [item for item in spans if item.purpose == "work"]
    procedure = [item for item in spans if item.purpose == "procedure"]
    known = _union_seconds((*work, *procedure))
    procedure_seconds = known - _union_seconds(work)
    return {
        "samples": len(spans),
        "work_samples": len(work),
        "work_median_seconds": statistics.median(item.seconds for item in work) if work else None,
        "classified_seconds": known,
        "procedure_seconds": procedure_seconds,
        "procedure_ratio": procedure_seconds / known if known else None,
        "procedure_samples": len(procedure),
        "unclassified_seconds": _union_seconds(item for item in spans if item.purpose == "unknown"),
        "external_seconds": _union_seconds(item for item in spans if item.purpose == "external"),
    }


def _phase_costs(group: list[Span], reference: list[Span]) -> PhaseCosts:
    baselines = [span.seconds for span in reference if span.purpose == "work" and span.seconds > 0]
    median = statistics.median(baselines) if len(baselines) >= 3 else None
    exceeded = sum(span.seconds >= median * 2 for span in group if span.purpose == "work") if median else 0
    procedures = sum(span.purpose == "procedure" for span in group)
    return {
        **_cost_group(group),
        "reference_samples": len(baselines),
        "reference_median_seconds": median,
        "exceeded_samples": exceeded,
        "review": exceeded >= 2 or procedures >= 2,
    }


def report(current: Iterable[Event], *, reference: Iterable[Event] = ()) -> Report:
    spans, gaps = observed_operations(current)
    reference_spans, _ = observed_operations(reference)
    current_by_phase: dict[Phase, list[Span]] = defaultdict(list)
    reference_by_phase: dict[Phase, list[Span]] = defaultdict(list)
    for span in spans:
        current_by_phase[span.phase].append(span)
    for span in reference_spans:
        reference_by_phase[span.phase].append(span)
    return {
        "kind": "stats-wi-phase-operations",
        "unit": "matched-call",
        "costs": _cost_group(spans),
        "missing_phases": [phase for phase in _PHASES if phase not in current_by_phase],
        "unobserved_calls": dict(gaps),
        "by_phase": {
            phase: _phase_costs(group, reference_by_phase[phase]) for phase, group in sorted(current_by_phase.items())
        },
    }


def _handoff_interval(
    text: str,
) -> tuple[list[Span], dict[tuple[Phase, str], datetime.datetime], Counter[Phase]]:
    started: dict[tuple[Phase, str], datetime.datetime] = {}
    complete: list[Span] = []
    missing: Counter[Phase] = Counter()
    if (initial := _HANDOFF_START.search(text)) and (stamp := _timestamp(initial[1])):
        started["planning", ""] = stamp
    for when, label, details in _HANDOFF_ROWS.findall(text):
        label, _, unit = label.rstrip("]").partition(" [")
        marker = _BOUNDARIES.get(label)
        if marker is None:
            continue
        phase, is_start = marker
        if phase == "review" and not unit and (session := _REVIEW_SESSION.search(details)):
            unit = session[1]
        key: tuple[Phase, str] = phase, unit
        stamp = _timestamp(when)
        if stamp is None:
            missing[phase] += 1
        elif is_start:
            if key in started:
                missing[phase] += 1
            started[key] = stamp
        elif (start := started.pop(key, None)) is not None and stamp >= start:
            complete.append(Span(phase, start, stamp, "unknown", unit))
        else:
            missing[phase] += 1
    return complete, started, missing


def _review_span(run: Mapping[str, object]) -> Span | None:
    turn = run.get("turn_seq")
    session = run.get("session_id")
    if (
        run.get("status") != "completed"
        or not isinstance(turn, int)
        or isinstance(turn, bool)
        or turn < 1
        or not isinstance(session, str)
        or not session
    ):
        return None
    start = _timestamp(run.get("started_at"))
    end = _timestamp(run.get("updated_at"))
    if start is None or end is None or start > end:
        return None
    unit = session if turn == 1 else f"{session} turn {turn}"
    return Span("review", start, end, "work", unit)


def handoff_report(
    handoffs: Mapping[str, str],
    reference: Iterable[str],
    *,
    observed_at: datetime.datetime,
    recorded_runs: Mapping[str, Mapping[str, object]] | None = None,
) -> HandoffReport:
    baselines: dict[Phase, list[float]] = defaultdict(list)
    for text in reference:
        closed, _, _ = _handoff_interval(text)
        for span in closed:
            if span.seconds > 0:
                baselines[span.phase].append(span.seconds)
    by_phase: dict[Phase, list[Span]] = defaultdict(list)
    gaps: Counter[Phase] = Counter()
    unfinished: list[OpenPhase] = []
    observations: list[Observation] = []
    for name, text in handoffs.items():
        closed, started, missing = _handoff_interval(text)
        gaps.update(missing)
        for span in closed:
            by_phase[span.phase].append(span)
            observations.append({"source": name, "phase": span.phase, "unit": span.unit, "seconds": span.seconds})
        for (phase, unit), start in started.items():
            age = (observed_at - start).total_seconds()
            values = baselines[phase]
            baseline = statistics.median(values) if len(values) >= 3 else None
            unfinished.append(
                {
                    "handoff": name,
                    "phase": phase,
                    "unit": unit,
                    "elapsed_seconds": age if age >= 0 else None,
                    "reference_median_seconds": baseline,
                    "needs_check": baseline is not None and age > baseline * 2,
                }
            )
    for source, run in (recorded_runs or {}).items():
        if run.get("model_type") == "review":
            if (review := _review_span(run)) is None:
                gaps["review"] += 1
                continue
            if any(span.unit == review.unit for span in by_phase["review"]):
                continue
            by_phase["review"].append(review)
            unfinished = [row for row in unfinished if (row["phase"], row["unit"]) != ("review", review.unit)]
            observations.append({"source": source, "phase": "review", "unit": review.unit, "seconds": review.seconds})
            continue
        timing = run.get("timing") or {}
        if not isinstance(timing, dict):
            gaps["verification"] += 1
            continue
        start = _timestamp(timing.get("command_started_at"))
        end = _timestamp(timing.get("command_finished_at"))
        if start is None or end is None or end < start:
            gaps["verification"] += 1
            continue
        span = Span("verification", start, end, "work" if run.get("wrapper_exit_code") == 0 else "unknown")
        by_phase[span.phase].append(span)
        observations.append({"source": source, "phase": span.phase, "unit": "実行記録", "seconds": span.seconds})
    measured: dict[Phase, Measurement] = {}
    for phase, spans in by_phase.items():
        observed = [span.seconds for span in spans]
        values = baselines[phase]
        baseline = statistics.median(values) if len(values) >= 3 else None
        measured[phase] = {
            "samples": len(observed),
            "median_seconds": statistics.median(observed),
            "reference_samples": len(values),
            "reference_median_seconds": baseline,
            "review": baseline is not None and sum(value > baseline * 2 for value in observed) >= 2,
        }
    return {
        "files": len(handoffs) + len(recorded_runs or {}),
        "unit": "recorded-phase",
        "union_seconds": _union_seconds(span for spans in by_phase.values() for span in spans),
        "by_phase": measured,
        "observations": observations,
        "missing_phases": [name for name in _PHASES if name not in by_phase],
        "unpaired": dict(gaps),
        "open": unfinished,
    }
