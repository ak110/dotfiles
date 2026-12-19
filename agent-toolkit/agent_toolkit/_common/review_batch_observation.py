import dataclasses
import datetime
import json
import pathlib
import re
from collections.abc import Mapping
from typing import Literal, TypedDict

ANSWER_TRANSITIONS = "manage-wi/SKILL.md"
BATCH_PLAYBOOK = "review-session/references/batch.md"
REPORT_PLAYBOOK = "report-to-user/SKILL.md"
AGGREGATES = {"review-adoption": "採否集計", "review-second-round": "2回目の合格率"}
AGGREGATE_ROWS = (*AGGREGATES.values(), "CI履歴", "MCP", "hookの所要")
AGGREGATE_STATES = {
    "未着手": (True, "まだ集計していない"),
    "起動済み": (True, "`起動済み（<実行識別子>）`。複数回は実行ごとに記録し、終了を確かめて結果を回収する"),
    "確定": (False, "`確定: <結果>`。結果が無い時は`確定: 結果なし（<経過と観測>）`で、再実行しない"),
}
"""分析記録の横断の集計欄の状態。値は（今回の実行で集計を見込むか、意味）。  pyfltr: allow-comment"""
TARGET_STATES = {"未着手": (False, "まだ読んでいない"), "途中": (False, "読み終えていない"), "完了": (True, "指摘なしも完了")}
"""分析記録の対象の表の状態。値は（完了とみなすか、意味）。  pyfltr: allow-comment"""
_STATE_END = r"(?:$|[ ：:（(])"


def aggregate_expected(status: str) -> bool | None:
    """横断の集計欄の値から、今回の実行で集計を見込むかを返す。定義にない値は判定しない。  pyfltr: allow-comment"""
    for state, (expected, _meaning) in AGGREGATE_STATES.items():
        if re.match(rf"^{re.escape(state)}{_STATE_END}", status):
            return expected
    return None


def states_guide(states: Mapping[str, tuple[bool, str]]) -> str:
    return "状態の値: " + "、".join(f"`{state}`（{meaning}）" for state, (_expected, meaning) in states.items())


REPORT = "報告用UWI"
ITEMS = (ANSWER_TRANSITIONS, BATCH_PLAYBOOK, *AGGREGATES, REPORT_PLAYBOOK, REPORT)
LOG_PREFIX = "[batch-observation] "

Verdict = Literal["実施を確認", "対象外", "未観測", "明確な未達"]
Evidence = Literal["success", "failure", "unknown"]
VERDICTS: tuple[Verdict, ...] = ("実施を確認", "対象外", "未観測", "明確な未達")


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


class ObservationSummary(TypedDict):
    intervals: int
    malformed_rows: int
    counts: dict[Verdict, int]
    expected: int
    confirmed_ratio: float | None
    unobserved_ratio: float | None


def summarize(log_root: pathlib.Path, since: datetime.datetime, until: datetime.datetime) -> ObservationSummary:
    counts: dict[Verdict, int] = dict.fromkeys(VERDICTS, 0)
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
