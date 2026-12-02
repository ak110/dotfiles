import dataclasses
import datetime
import json
import pathlib
from collections.abc import Mapping
from typing import Any, Literal

ANSWER_TRANSITIONS = "manage-wi/references/answer-transitions.md"
BATCH_PLAYBOOK = "review-session/references/review-session-batch.md"
ANALYSIS_PLAYBOOK = "review-session/references/review-session-analysis.md"
REPORT_PLAYBOOK = "report-to-user/SKILL.md"
AGGREGATES = {"review-adoption": "採否集計", "review-second-round": "2回目の合格率"}
REPORT = "報告用UWI"
ITEMS = (ANSWER_TRANSITIONS, BATCH_PLAYBOOK, ANALYSIS_PLAYBOOK, *AGGREGATES, REPORT_PLAYBOOK, REPORT)
LOG_PREFIX = "[batch-observation] "
VERDICTS = ("実施を確認", "対象外", "未観測", "明確な未達")

Verdict = Literal["実施を確認", "対象外", "未観測", "明確な未達"]
Evidence = Literal["success", "failure", "unknown"]


@dataclasses.dataclass(frozen=True)
class Finding:
    item: str
    verdict: Verdict
    reason: str


def classify(expected: Mapping[str, bool | None], evidence: Mapping[str, Evidence], *, complete: bool) -> tuple[Finding, ...]:
    findings = []
    for item in ITEMS:
        required = expected.get(item)
        observed = evidence.get(item)
        if required is False:
            finding = Finding(item, "対象外", "この起動区間で実施する工程ではない")
        elif required is None or observed == "unknown":
            finding = Finding(item, "未観測", "実施の契機か成功の証拠を確定できない")
        elif observed == "success":
            finding = Finding(item, "実施を確認", "対象と成功の証拠が一致した")
        elif not complete:
            finding = Finding(item, "未観測", "起動区間の記録が完結していない")
        else:
            finding = Finding(item, "明確な未達", "対象の工程に成功の証拠がない")
        findings.append(finding)
    return tuple(findings)


def summarize(log_root: pathlib.Path, since: datetime.datetime, until: datetime.datetime) -> dict[str, Any]:
    counts = dict.fromkeys(VERDICTS, 0)
    intervals = malformed = 0
    for path in sorted(log_root.glob("*-agent-toolkit_review-session_batch-*.log")):
        if path.stat().st_mtime < since.timestamp():
            continue
        offsets: set[int] = set()
        with path.open(encoding="utf-8") as log:
            for line in log:
                if not line.startswith(LOG_PREFIX):
                    continue
                try:
                    row = json.loads(line.removeprefix(LOG_PREFIX))
                    started = datetime.datetime.fromisoformat(row["started_at"])
                    offset = row["log_offset"]
                    items = row["items"]
                    if (
                        started.tzinfo is None
                        or not isinstance(offset, int)
                        or isinstance(offset, bool)
                        or len(items) != len(ITEMS)
                        or {item["item"] for item in items} != set(ITEMS)
                        or any(item["verdict"] not in counts for item in items)
                    ):
                        raise ValueError
                except KeyError, TypeError, ValueError:
                    malformed += 1
                    continue
                if not since <= started < until or offset in offsets:
                    continue
                offsets.add(offset)
                intervals += 1
                for item in items:
                    counts[item["verdict"]] += 1
    expected = sum(counts.values()) - counts["対象外"]
    return {
        "intervals": intervals,
        "malformed_rows": malformed,
        "counts": counts,
        "expected": expected,
        "confirmed_ratio": counts["実施を確認"] / expected if expected else None,
        "unobserved_ratio": counts["未観測"] / expected if expected else None,
    }
