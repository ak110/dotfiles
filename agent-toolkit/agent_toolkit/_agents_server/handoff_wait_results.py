from __future__ import annotations

import dataclasses
import json
import pathlib
from typing import Any, NotRequired, TypedDict, cast

from agent_toolkit._agents_server import retained_results, shared_layout
from agent_toolkit._common.atomic_file import atomic_write


@dataclasses.dataclass(frozen=True)
class Candidate:
    path: pathlib.Path
    payload: dict[str, Any]
    received: bool = False
    inbox: bool = False
    previous_key: str | None = None
    received_by: str | None = None

    @property
    def key(self) -> str:
        if self.previous_key is not None:
            return self.previous_key
        end = retained_results.result_end(self.payload)
        return json.dumps(end if end is not None else str(self.path), ensure_ascii=False)


@dataclasses.dataclass(frozen=True)
class ResultReceipt:
    end: retained_results.ResultEnd
    owner: str | None


def snapshot_path(stash: pathlib.Path, identifier: str) -> pathlib.Path:
    return stash / "handoff-results" / f"{identifier}.json"


def _receipt_path(root: str, identifier: str, state_root: pathlib.Path | None) -> pathlib.Path:
    return shared_layout.results_directory(root, state_root) / "handoff-receipts" / f"{identifier}.json"


def confirmed_receipt(root: str, identifier: str, state_root: pathlib.Path | None) -> ResultReceipt | None:
    path = _receipt_path(root, identifier, state_root)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if not isinstance(payload, dict) or (end := retained_results.result_end(payload)) is None:
        raise ValueError(f"引き継いだ受領記録を読めません: {path}")
    owner = payload.get("received_by")
    if owner is not None and not isinstance(owner, str):
        raise ValueError(f"引き継いだ受領主体を読めません: {path}")
    return ResultReceipt(end, owner)


class _Entry(TypedDict):
    payload: dict[str, Any]
    received: bool
    received_by: NotRequired[str]


def _read_snapshot(path: pathlib.Path) -> dict[str, _Entry]:
    entries = json.loads(path.read_text(encoding="utf-8"))
    if (
        not isinstance(entries, dict)
        or not entries
        or any(
            not isinstance(entry, dict)
            or not isinstance(entry.get("payload"), dict)
            or not isinstance(entry.get("received"), bool)
            or ("received_by" in entry and not isinstance(entry["received_by"], str))
            for entry in entries.values()
        )
    ):
        raise ValueError(f"移譲した結果の退避形式を読めません: {path}")
    return cast(dict[str, _Entry], entries)


def read_prior_snapshot(path: pathlib.Path, *, received: bool, received_by: str | None = None) -> list[Candidate]:
    try:
        indexed = _read_snapshot(path)
    except FileNotFoundError:
        return []
    latest_key = _latest_key(indexed) if received else None
    return [
        Candidate(
            path,
            entry["payload"],
            received=entry["received"] or key == latest_key,
            previous_key=key,
            received_by=entry.get("received_by") or (received_by if key == latest_key else None),
        )
        for key, entry in indexed.items()
    ]


def _index(candidates: list[Candidate]) -> dict[str, _Entry]:
    entries: dict[str, _Entry] = {}
    for candidate in candidates:
        entry = entries.setdefault(candidate.key, {"payload": candidate.payload, "received": False})
        entry["received"] |= candidate.received
        if candidate.received_by is not None:
            entry.setdefault("received_by", candidate.received_by)
    return entries


def _latest_key(entries: dict[str, _Entry]) -> str:
    return max(entries, key=lambda key: retained_results.result_end(entries[key]["payload"]) or (-1, ""))


def _record_receipt(path: pathlib.Path, entries: dict[str, _Entry], prior: ResultReceipt | None) -> ResultReceipt | None:
    verified = [
        ResultReceipt(end, entry.get("received_by"))
        for entry in entries.values()
        if entry["received"] and (end := retained_results.result_end(entry["payload"])) is not None
    ]
    latest = max(verified, key=lambda receipt: receipt.end, default=None)
    if latest is None or (prior is not None and prior.end >= latest.end):
        return prior
    # 次の通知でも受領を確かめられるよう、本文を退役させる前に確定済みの受領だけを残す。  # pyfltr: allow-comment
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(
        path,
        json.dumps({"turn_seq": latest.end[0], "finalized_at": latest.end[1], "received_by": latest.owner}),
        fsync=True,
    )
    return latest


def collect(
    *,
    stash: pathlib.Path,
    identifier: str,
    root: str,
    owner: str,
    state_root: pathlib.Path | None,
    pinned: list[Candidate],
) -> tuple[dict[str, Any] | None, list[dict[str, Any]], ResultReceipt | None]:
    snapshot = snapshot_path(stash, identifier)
    with retained_results.handoff_inbox(root, identifier, owner, state_root) as inbox:
        receipt = confirmed_receipt(root, identifier, state_root)
        candidates = [*pinned, *(Candidate(path, payload, inbox=True) for path, payload in inbox)]
        if snapshot.is_file():
            indexed = _read_snapshot(snapshot)
        else:
            if not candidates:
                return None, [], receipt
            indexed = _index(candidates)
            if receipt is not None:
                for entry in indexed.values():
                    if retained_results.result_end(entry["payload"]) == receipt.end:
                        entry["received"] = True
                        if receipt.owner is not None:
                            entry.setdefault("received_by", receipt.owner)
            snapshot.parent.mkdir(parents=True, exist_ok=True)
            # 元の保管先を変える前に、選定に使う全候補を同じ待機runに確保する。  # pyfltr: allow-comment
            atomic_write(snapshot, json.dumps(indexed, ensure_ascii=False), fsync=True)
        receipt = _record_receipt(_receipt_path(root, identifier, state_root), indexed, receipt)
        deferred_paths = {candidate.path for candidate in candidates if candidate.key not in indexed}
        for candidate in candidates:
            if candidate.path in deferred_paths:
                continue
            if candidate.inbox:
                retained_results.retire_handoff_inbox_result(root, identifier, state_root, candidate.path, candidate.payload)
            else:
                candidate.path.unlink(missing_ok=True)

    latest = indexed[_latest_key(indexed)]
    result = None if latest["received"] else latest["payload"]
    history = [
        {
            "session_id": identifier,
            "turn_seq": payload.get("turn_seq"),
            "finalized_at": payload.get("finalized_at"),
            "status": payload.get("status"),
            "agent_message": payload.get("agent_message"),
        }
        for entry in indexed.values()
        if entry is not latest and not entry["received"] and (payload := entry["payload"])
    ]
    if result is None and not history:
        snapshot.unlink()
    return result, history, receipt
