from __future__ import annotations

import datetime
import hashlib
import json
import logging
import os
import pathlib
import time
from collections.abc import Callable
from typing import Any

from agent_toolkit._common import state_paths, storage_locations, usage_observation
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.file_lock import acquire_lock, release_lock


def context_id() -> str:
    """認証内容を複製せず、同じホスト設定の観測だけを再利用する。"""
    values = [
        os.environ.get("CODEX_HOME"),
        os.environ.get("CLAUDE_CONFIG_DIR"),
        storage_locations.environment_directory("HOME", os.environ),
        storage_locations.environment_directory("USERPROFILE", os.environ),
    ]
    return hashlib.sha256(json.dumps(values).encode()).hexdigest()


def read_metadata(engine: str) -> dict[str, Any]:
    key = f"{context_id()}:{engine}"
    if engine == "codex" and (metadata := usage_observation.read_codex_metadata(key)) is not None:
        return metadata
    return read_settings().get("metadata", {}).get(key, {})


def settings_path() -> pathlib.Path:
    return state_paths.state_dir() / "usage-settings.json"


def read_settings() -> dict[str, Any]:
    try:
        value = json.loads(settings_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(value, dict):
        raise ValueError("利用枠の一時設定はJSONオブジェクトで保存する")
    value.pop("decisions", None)
    return value


def deadline(value: str) -> float:
    parsed = datetime.datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("期限はタイムゾーンを含む日時で指定する")
    return parsed.timestamp()


def temporary_settings() -> dict[str, str]:
    """期限切れは現在の通常設定へ戻し、過去の保存値を書き戻さない。"""
    state = read_settings()
    until = state.get("until")
    if until is not None and (not isinstance(until, str) or deadline(until) <= time.time()):
        return {}
    values = state.get("values", {})
    if not isinstance(values, dict) or any(
        not isinstance(key, str) or not isinstance(value, str) for key, value in values.items()
    ):
        raise ValueError("一時設定のキーと値は文字列で保存する")
    return values


def record_metadata(
    engine: str, metadata: dict[str, Any], *, identified_account: str = "", observed_at: float | None = None
) -> None:
    """契約から読めた課金・reset情報を残量と分けて表示する。"""
    try:
        _save_metadata(engine, metadata, identified_account=identified_account, observed_at=observed_at)
    except (OSError, ValueError, KeyError, TypeError) as error:
        logging.getLogger("agent-toolkit.usage").warning(
            "利用枠の付随情報を保存できません。保存先%sの権限と空き容量を確認し、"
            "atk config usage --refreshで再取得してください: %s",
            settings_path(),
            error,
        )


def _save_metadata(engine: str, metadata: dict[str, Any], *, identified_account: str, observed_at: float | None) -> None:
    key = f"{context_id()}:{engine}"
    stamp = time.time() if observed_at is None else observed_at
    if engine == "codex":

        def update(previous: dict[str, Any]) -> dict[str, Any]:
            if (recorded := previous.get("observed_at")) is not None and recorded > stamp:
                return previous
            if (
                metadata.get("permission_account") == ""
                and identified_account
                and identified_account == metadata.get("account") == previous.get("account")
                and isinstance(saved := previous.get("permission_account"), str)
            ):
                return {**previous, **metadata, "permission_account": saved, "observed_at": stamp}
            return {**previous, **metadata, "observed_at": stamp}

        usage_observation.update_codex_metadata(key, update)
        return
    path = settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a+", encoding="utf-8") as lock:
        acquire_lock(lock)
        try:
            state = read_settings()
            entries = state.setdefault("metadata", {})
            previous = entries.get(key, {})
            entries[key] = {**previous, **metadata, "observed_at": stamp}
            if len(entries) > 256:
                state["metadata"] = dict(sorted(entries.items(), key=lambda item: item[1]["observed_at"])[-256:])
            atomic_write(path, json.dumps(state, ensure_ascii=False, allow_nan=False) + "\n")
        finally:
            release_lock(lock)


def record_claude_report_fetch(account: str, at: float, windows: list[list[str]]) -> None:
    path = settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a+", encoding="utf-8") as lock:
        acquire_lock(lock)
        try:
            state = read_settings()
            fetches = state.get("claude_report_fetches")
            fetches = dict(fetches) if isinstance(fetches, dict) else {}
            current = fetches.get(account)
            if isinstance(current, dict) and isinstance(current.get("at"), (int, float)) and current["at"] >= at:
                return
            fetches[account] = {"at": at, "windows": windows}
            latest = sorted(fetches.items(), key=lambda item: item[1].get("at", 0) if isinstance(item[1], dict) else 0)
            state["claude_report_fetches"] = dict(latest[-16:])
            atomic_write(path, json.dumps(state, ensure_ascii=False, allow_nan=False) + "\n")
        finally:
            release_lock(lock)


def validate_permissions(value: str) -> None:
    entries = json.loads(value)
    if not isinstance(entries, list):
        raise ValueError("reset許可は期間・対象・回数を持つJSON配列で指定する")
    identifiers = set()
    for entry in entries:
        if not isinstance(entry, dict) or entry.get("engine") not in {"claude", "codex"}:
            raise ValueError("reset許可にはengineを指定する")
        for field in ("id", "account", "scope"):
            if not isinstance(entry.get(field), str) or not entry[field]:
                raise ValueError(f"reset許可には{field}を指定する")
        if entry["id"] in identifiers:
            raise ValueError("reset許可のidは重複させない")
        identifiers.add(entry["id"])
        count = entry.get("count")
        if not isinstance(count, int) or isinstance(count, bool) or count < 0:
            raise ValueError("reset許可のcountは0以上の整数で指定する")
        if not isinstance(entry.get("from"), str) or not isinstance(entry.get("until"), str):
            raise ValueError("reset許可にはfromとuntilの日時を指定する")
        if deadline(entry["from"]) >= deadline(entry["until"]):
            raise ValueError("reset許可の期間はfromよりuntilを後にする")


def update_claude_reset_inventory(update: Callable[[list[dict[str, Any]]], list[dict[str, Any]]]) -> None:
    path = settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a+", encoding="utf-8") as lock:
        acquire_lock(lock)
        try:
            state = read_settings()
            inventory = update(list(state.get("claude_reset_inventory", [])))
            value = json.dumps(inventory, ensure_ascii=False, allow_nan=False)
            validate_permissions(value)
            state["claude_reset_inventory"] = inventory
            atomic_write(path, json.dumps(state, ensure_ascii=False, allow_nan=False) + "\n")
        finally:
            release_lock(lock)


def save_claude_reset_inventory(value: str, *, migrate: bool = False) -> None:
    path = settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a+", encoding="utf-8") as lock:
        acquire_lock(lock)
        try:
            state = read_settings()
            key = "claude_reset_inventory"
            if migrate and key in state:
                return
            validate_permissions(value)
            inventory = json.loads(value)
            if any(entry["engine"] != "claude" for entry in inventory):
                raise ValueError("Claudeのreset在庫にはengine: claudeだけを指定する")
            state[key] = inventory
            atomic_write(path, json.dumps(state, ensure_ascii=False, allow_nan=False) + "\n")
        finally:
            release_lock(lock)
