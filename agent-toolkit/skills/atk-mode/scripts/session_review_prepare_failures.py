from __future__ import annotations

import collections
import contextlib
import contextvars
import datetime
import json
from collections.abc import Generator
from typing import Any

import session_evidence_candidates
from agent_toolkit._common import atomic_file, file_lock, session_review_preparation
from agent_toolkit._common import state_paths as _state_paths
from agent_toolkit._common.json_lines import split_lines
from session_review_prepare_candidates import _FAILURE_KINDS, _FAILURE_LEDGER_DAYS


class _FailureLedger:
    def __init__(self, text: str, skipped: int) -> None:
        self.lines = split_lines(text)
        self.skipped = skipped
        self.records: dict[tuple[str, str], tuple[datetime.datetime, dict[str, Any]]] = {}
        self.new_keys: set[tuple[str, str]] = set()

    def _read_records(self, cutoff: datetime.datetime) -> None:
        lines, self.lines = self.lines, []
        for line in lines:
            try:
                item = json.loads(line)
                if not isinstance(item, dict):
                    raise ValueError("記録がobjectではない")
                fields = (item["failure_signature"], item["session_id"], item["observed_at"], item["failure_summary"])
                if not all(isinstance(value, str) and value for value in fields):
                    raise ValueError("記録欄が不正")
                timestamp = datetime.datetime.fromisoformat(item["observed_at"].replace("Z", "+00:00"))
                if timestamp.tzinfo is None:
                    raise ValueError("時刻のtimezoneが無い")
                item["observed_at"] = timestamp.astimezone().isoformat()
                if timestamp >= cutoff and (judged := _rejudge_failure_record(item)) is not None:
                    self.records.setdefault((judged["failure_signature"], item["session_id"]), (timestamp, judged))
            except KeyError, ValueError, TypeError:
                self.skipped += 1

    def _rejudge_new(self, cutoff: datetime.datetime) -> None:
        unjudged = [(key, self.records.pop(key)) for key in sorted(self.new_keys) if key in self.records]
        replacements = {}
        for key, (timestamp, item) in unjudged:
            if not key[0] or not key[1] or not item["failure_summary"]:
                self.skipped += 1
                continue
            if timestamp < cutoff:
                continue
            try:
                judged = _rejudge_failure_record(item)
            except ValueError:
                self.skipped += 1
                continue
            if judged is None:
                continue
            replacement = judged["failure_signature"], key[1]
            replacements.setdefault(replacement, (key, timestamp, judged))
        for replacement, (key, timestamp, judged) in replacements.items():
            if replacement not in self.records or self.records[replacement][0] < cutoff or key < replacement:
                self.records[replacement] = timestamp, judged
        self.new_keys.clear()

    def record(self, candidates: list[dict[str, Any]], session_id: str, now: datetime.datetime) -> tuple[dict[str, int], int]:
        now = now.astimezone(datetime.UTC)
        cutoff = now - datetime.timedelta(days=_FAILURE_LEDGER_DAYS)
        self._read_records(cutoff)
        self._rejudge_new(cutoff)
        self.records = {key: value for key, value in self.records.items() if value[0] >= cutoff}
        for candidate in candidates:
            signature = candidate.get("failure_signature")
            if not isinstance(signature, str) or (key := (signature, session_id)) in self.records:
                continue
            record = {
                "failure_signature": signature,
                "session_id": session_id,
                "observed_at": now.astimezone().isoformat(),
                "failure_summary": str(candidate.get("failure_summary", "診断なし")),
            }
            if isinstance(candidate.get("failure_event"), dict):
                record["candidate_kind"] = str(candidate.get("candidate_kind", ""))
                record["failure_event"] = candidate["failure_event"]
            self.records[key] = now, record
            self.new_keys.add(key)
        skipped, self.skipped = self.skipped, 0
        return dict(collections.Counter(signature for signature, _ in self.records)), skipped


_active_ledger: contextvars.ContextVar[_FailureLedger | None] = contextvars.ContextVar("active_failure_ledger", default=None)


@contextlib.contextmanager
def _locked_ledger() -> Generator[_FailureLedger]:
    path = _state_paths.state_dir() / "session-review" / "failure-signatures.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_name(path.name + ".lock").open("a+", encoding="utf-8") as lock:
        file_lock.acquire_lock(lock)
        try:
            try:
                ledger = _FailureLedger(path.read_text(encoding="utf-8"), 0)
            except FileNotFoundError:
                ledger = _FailureLedger("", 0)
            except OSError, UnicodeError:
                ledger = _FailureLedger("", 1)
            token = _active_ledger.set(ledger)
            try:
                yield ledger
            finally:
                _active_ledger.reset(token)
            payload = "".join(json.dumps(ledger.records[key][1], ensure_ascii=False) + "\n" for key in sorted(ledger.records))
            try:
                atomic_file.atomic_write(path, payload)
            except OSError as error:
                raise session_review_preparation.LedgerSaveError(str(error)) from error
        finally:
            file_lock.release_lock(lock)


def _failure_ledger(candidates: list[dict[str, Any]], session_id: str, now: datetime.datetime) -> tuple[dict[str, int], int]:
    """既存の判定・期限を各対象に適用し、batchでは管理表の読込と原子的な保存を1回にまとめる。  pyfltr: allow-comment"""
    if (ledger := _active_ledger.get()) is not None:
        return ledger.record(candidates, session_id, now)
    try:
        if (resources := session_review_preparation.resources.get()) is not None:
            return resources.enter_context(_locked_ledger()).record(candidates, session_id, now)
        with _locked_ledger() as ledger:
            return ledger.record(candidates, session_id, now)
    except OSError:
        return {}, 1


def _rejudge_failure_record(item: dict[str, Any]) -> dict[str, Any] | None:
    """管理表の1記録を現在の判定で判定し直し、数える記録を返す。現在の判定が除く記録は`None`を返す。  pyfltr: allow-comment

    記録時の判定の結論だけを保持すると、除外規則を後から広げても30日の期限まで反復の計数に残るため、
    判定に使う欄を保持する記録は抽出と同じ関数で判定し直す。形式が不正な記録は`ValueError`を送出する。
    """
    event = item.get("failure_event")
    if event is None:
        signature = session_evidence_candidates.recalculate_failure_signature(
            item["failure_signature"], item["failure_summary"]
        )
        return {**item, "failure_signature": signature}
    candidate_kind = item.get("candidate_kind")
    if not isinstance(event, dict) or candidate_kind not in session_evidence_candidates.FAILURE_CANDIDATE_KINDS:
        raise ValueError("判定に使う欄が不正")
    exclusion, hook_event = session_evidence_candidates.classify_failure_candidate(candidate_kind, event)
    if exclusion is not None or hook_event is not None:
        return None
    signature, summary = session_evidence_candidates.failure_signature(candidate_kind, event)
    return {**item, "failure_signature": signature, "failure_summary": summary}


def _select_repeated_failures(
    candidates: list[dict[str, Any]], summary: dict[str, Any], session_id: str, now: datetime.datetime
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any], int]:
    """`atk run-script session-review-evidence`が検出した失敗候補を別セッションの反復と単発へ分ける。"""
    failures = [item for item in candidates if item.get("candidate_kind") in _FAILURE_KINDS]
    session_counts, skipped = _failure_ledger(failures, session_id, now)
    retained: list[dict[str, Any]] = []
    singles: list[dict[str, Any]] = []
    excluded = collections.Counter(summary.get("excluded", {}))
    for candidate in candidates:
        if candidate.get("candidate_kind") not in _FAILURE_KINDS:
            retained.append(candidate)
            continue
        count = session_counts.get(str(candidate.get("failure_signature", "")), 1)
        if count >= 2:
            candidate["failure_session_count"] = count
            retained.append(candidate)
        else:
            singles.append(candidate)
            excluded["single-session-failure"] += int(candidate.get("occurrence_count", candidate.get("count", 1)))
    return retained, singles, {**summary, "excluded": dict(sorted(excluded.items()))}, skipped
