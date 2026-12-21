"""engineの可用性を理由に除外した起動候補の記録（`unavailable-candidates.json`）の読み書き。  pyfltr: allow-comment

記録は起動の種類（`launch_kind`）ごとに分け、種類をまたいで共有しない。
利用上限による除外は記録を介さず、起動時は候補ループが、起動後は`wait`がその場で次の候補へ進めるため、
共有しても起動の往復は減らない（2026-12-01、commit 00ac5c81e4）。
"""

from __future__ import annotations

import datetime
import json
import logging
import pathlib
from collections.abc import Callable, Mapping
from typing import Any, NotRequired, TypedDict

from agent_toolkit._common import model_catalog
from agent_toolkit._common import state_paths as _state_paths
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.file_lock import acquire_lock, release_lock

UNAVAILABLE_CANDIDATES_RETENTION_SECONDS = 1800.0
"""可用性を理由に除外した候補を、最終除外時刻から保持し続ける秒数。

上限の回復を検知する遅れと、枯渇した候補を先頭から試す待機の発生頻度との兼ね合いで選んだ値である。
"""


class _Exclusion(TypedDict):
    model_type: str
    launch_kind: str
    engine: str
    model: str | None
    effort: str | None
    reason: str
    excluded_at: str
    scope: NotRequired[str]
    retain_until: NotRequired[str]


def unavailable_candidates_path(state_root: pathlib.Path | None = None) -> pathlib.Path:
    root = _state_paths.state_dir() if state_root is None else state_root
    return root / "agents-server" / "unavailable-candidates.json"


def _read_unavailable_entries(path: pathlib.Path) -> list[Mapping[str, Any]]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError, OSError, UnicodeError, json.JSONDecodeError:
        return []
    if not isinstance(payload, dict) or payload.get("version") != 1:
        return []
    entries = payload.get("entries")
    if not isinstance(entries, list):
        return []
    return [entry for entry in entries if isinstance(entry, dict)]


def _unavailable_entry_is_live(entry: Mapping[str, Any], now: datetime.datetime) -> bool:
    try:
        excluded_at = datetime.datetime.fromisoformat(str(entry.get("excluded_at")))
    except TypeError, ValueError:
        return False
    if excluded_at.tzinfo is None:
        return False
    retain_until = _retain_until(entry)
    if retain_until is not None and retain_until > excluded_at:
        return now < retain_until
    return (now - excluded_at).total_seconds() < UNAVAILABLE_CANDIDATES_RETENTION_SECONDS


def _retain_until(entry: Mapping[str, Any]) -> datetime.datetime | None:
    value = entry.get("retain_until")
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def load_unavailable_candidates(
    model_type: str,
    launch_kind: str,
    *,
    now: datetime.datetime,
    state_root: pathlib.Path | None = None,
    include_scoped: bool = True,
) -> dict[tuple[str, str | None, str | None], str]:
    result: dict[tuple[str, str | None, str | None], str] = {}
    for entry in _read_unavailable_entries(unavailable_candidates_path(state_root)):
        if entry.get("model_type") != model_type or entry.get("launch_kind") != launch_kind:
            continue
        if not _unavailable_entry_is_live(entry, now):
            continue
        engine = entry.get("engine")
        if not isinstance(engine, str):
            continue
        if "scope" in entry and (not include_scoped or entry["scope"] != model_catalog.scope(engine)):
            continue
        model = entry.get("model")
        effort = entry.get("effort")
        result[(engine, model if isinstance(model, str) else None, effort if isinstance(effort, str) else None)] = str(
            entry.get("reason", "")
        )
    return result


def _update_unavailable_candidates(
    path: pathlib.Path,
    *,
    now: datetime.datetime,
    replace: Callable[[list[Mapping[str, Any]]], list[Mapping[str, Any]]],
) -> None:
    """記録ファイルを排他区間で読み書きし、保持期間を過ぎた項目を取り除く。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.parent / ".unavailable-candidates.lock"
    with lock_path.open("a+b") as lock_file:
        acquire_lock(lock_file, blocking=True)
        try:
            entries = [entry for entry in _read_unavailable_entries(path) if _unavailable_entry_is_live(entry, now)]
            atomic_write(
                path,
                json.dumps({"version": 1, "entries": replace(entries)}, ensure_ascii=False) + "\n",
            )
        finally:
            release_lock(lock_file)


def record_unavailable_candidate(
    model_type: str,
    launch_kind: str,
    candidate: tuple[str, str | None, str | None],
    reason: str,
    *,
    now: datetime.datetime,
    retain_until: datetime.datetime | None = None,
    scope: str | None = None,
    state_root: pathlib.Path | None = None,
) -> None:
    """候補の除外を記録する。`retain_until`を渡すと、既定の保持秒数に代えてその時刻まで保つ。  pyfltr: allow-comment"""
    engine, model, effort = candidate
    if scope is not None:
        retain_until = now + datetime.timedelta(days=1)

    def replace(entries: list[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
        kept = [
            entry for entry in entries if not _matches_candidate(entry, model_type, launch_kind, engine, model, effort, scope)
        ]
        entry: _Exclusion = {
            "model_type": model_type,
            "launch_kind": launch_kind,
            "engine": engine,
            "model": model,
            "effort": effort,
            "reason": reason,
            "excluded_at": now.isoformat(),
        }
        if scope is not None:
            entry["scope"] = scope
        if retain_until is not None and retain_until > now:
            entry["retain_until"] = retain_until.isoformat()
        kept.append(entry)
        return kept

    _update_unavailable_candidates(unavailable_candidates_path(state_root), now=now, replace=replace)


def clear_unavailable_candidate(
    model_type: str,
    launch_kind: str,
    candidate: tuple[str, str | None, str | None],
    *,
    now: datetime.datetime,
    state_root: pathlib.Path | None = None,
) -> None:
    engine, model, effort = candidate
    if candidate not in load_unavailable_candidates(model_type, launch_kind, now=now, state_root=state_root):
        return

    def replace(entries: list[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
        return [entry for entry in entries if not _matches_candidate(entry, model_type, launch_kind, engine, model, effort)]

    _update_unavailable_candidates(unavailable_candidates_path(state_root), now=now, replace=replace)


def _matches_candidate(
    entry: Mapping[str, Any],
    model_type: str,
    launch_kind: str,
    engine: str,
    model: str | None,
    effort: str | None,
    scope: str | None = None,
) -> bool:
    if scope is not None:
        return entry.get("scope") == scope and entry.get("model") == model
    return (
        "scope" not in entry
        and entry.get("model_type") == model_type
        and entry.get("launch_kind") == launch_kind
        and entry.get("engine") == engine
        and entry.get("model") == model
        and entry.get("effort") == effort
    )


_LOG = logging.getLogger("agent-toolkit.agents-server.status-file")


def rejected_models(scope: str) -> set[str]:
    now = datetime.datetime.now(datetime.UTC)
    return {
        model
        for entry in _read_unavailable_entries(unavailable_candidates_path())
        if entry.get("scope") == scope
        and _unavailable_entry_is_live(entry, now)
        and isinstance(model := entry.get("model"), str)
    }


def confirm_models(scope: str, models: model_catalog.Catalog, started: float) -> None:
    if not rejected_models(scope).intersection(models):
        return

    def replace(entries: list[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
        return [
            entry
            for entry in entries
            if not (
                entry.get("scope") == scope
                and entry.get("model") in models
                and datetime.datetime.fromisoformat(entry["excluded_at"]).timestamp() < started
            )
        ]

    _update_unavailable_candidates(unavailable_candidates_path(), now=datetime.datetime.now(datetime.UTC), replace=replace)
