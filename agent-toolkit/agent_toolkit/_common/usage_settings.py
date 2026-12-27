from __future__ import annotations

import datetime
import hashlib
import json
import logging
import os
import pathlib
import time
from typing import Any, TypedDict

from agent_toolkit._common import next_action, state_paths, storage_locations, usage_observation
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.file_lock import acquire_lock, release_lock


def context_id() -> str:
    values = [
        os.environ.get("CODEX_HOME"),
        os.environ.get("CLAUDE_CONFIG_DIR"),
        storage_locations.environment_directory("HOME", os.environ),
        storage_locations.environment_directory("USERPROFILE", os.environ),
    ]
    return hashlib.sha256(json.dumps(values).encode()).hexdigest()


def read_metadata(engine: str) -> dict[str, Any]:
    key = f"{context_id()}:{engine}"
    if engine == "codex":
        return usage_observation.read_codex_metadata(key)
    return read_settings().get("metadata", {}).get(key, {})


def settings_path() -> pathlib.Path:
    return state_paths.state_dir() / "usage-settings.json"


def _broken_settings() -> next_action.ActionableError:
    return next_action.ActionableError(
        "利用枠の一時設定を読めない", next_action=f"`{settings_path()}`をUTF-8のJSONのオブジェクトに直す"
    )


def read_settings() -> dict[str, Any]:
    try:
        value = json.loads(settings_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except ValueError as error:
        raise _broken_settings() from error
    if not isinstance(value, dict):
        raise _broken_settings()
    value.pop("decisions", None)
    return value


def deadline(value: str) -> float:
    parsed = datetime.datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("期限はタイムゾーンを含む日時で指定する")
    return parsed.timestamp()


MODEL_TYPES = ("orchestrate", "execute", "review", "review_fast", "chores", "chores_fast", "write")
STAGE_MODEL_KEYS = tuple(f"{stage}_models" for stage in MODEL_TYPES)


CLAUDE_RESERVE_KEY = "claude_weekly_reserve"
CLAUDE_RESERVE_UNTIL = "claude_weekly_reserve_until"
TEMPORARY_KEYS = frozenset(
    {
        *STAGE_MODEL_KEYS,
        "claude_payg_weekly_budget_usd",
        "codex_payg_weekly_budget_usd",
        "gemini_payg_weekly_budget_usd",
        "claude_code_mode",
        CLAUDE_RESERVE_KEY,
    }
)


class ReserveRelease(TypedDict):
    account: str | None
    until: str | None


def claude_reserve_release(state: dict[str, Any]) -> ReserveRelease | None:
    """`values`に解除を含む保存値は、期限を1つで共有していたバージョンが書いたものなので、共有の期限を解除の期限として読む。
    今のバージョンは期限だけを`values`の外へ置く。
    更新前のバージョンが、他の一時指定の期限まで解除が続くと読まないためである。 pyfltr: allow-comment(判断の理由)
    """
    account = state.get("reserve_account")
    if CLAUDE_RESERVE_KEY in _saved_values(state):
        return {"until": state.get("until"), "account": account}
    until = state.get(CLAUDE_RESERVE_UNTIL)
    return {"until": until, "account": account} if until and account else None


def _saved_values(state: dict[str, Any], *, only: str | None = None) -> dict[str, str]:
    values = state.get("values", {})
    if only is not None and isinstance(values, dict):
        values = {only: values[only]} if only in values else {}
    if not isinstance(values, dict) or any(
        not isinstance(key, str) or not isinstance(value, str) for key, value in values.items()
    ):
        raise next_action.ActionableError(
            "利用枠の一時設定を読めない", next_action=f"`{settings_path()}`の`values`を、キーと値が文字列のオブジェクトに直す"
        )
    return {key: value for key, value in values.items() if key in TEMPORARY_KEYS}


def temporary_values(state: dict[str, Any]) -> dict[str, str]:
    values = _saved_values(state)
    if claude_reserve_release(state) is not None:
        values[CLAUDE_RESERVE_KEY] = "off"
    return values


def temporary_deadlines(state: dict[str, Any]) -> tuple[Any, Any]:
    shared = state.get("until") if temporary_values(state).keys() - {CLAUDE_RESERVE_KEY} else None
    release = claude_reserve_release(state)
    return shared, None if release is None else release.get("until")


def expired(until: object) -> bool:
    return until is not None and (not isinstance(until, str) or deadline(until) <= time.time())


def temporary_for_key(key: str) -> dict[str, str]:
    if key == CLAUDE_RESERVE_KEY:
        return temporary_settings()
    if key not in TEMPORARY_KEYS:
        return {}
    state = read_settings()
    values = _saved_values(state, only=key)
    if key not in values or expired(state.get("until")):
        return {}
    return {key: values[key]}


def temporary_settings(state: dict[str, Any] | None = None) -> dict[str, str]:
    if state is None:
        state = read_settings()
    values = temporary_values(state)
    values.pop(CLAUDE_RESERVE_KEY, None)
    if expired(state.get("until")):
        values = {}
    release = claude_reserve_release(state)
    if release is not None and release.get("until") and not expired(release["until"]):
        account = state.get("metadata", {}).get(f"{context_id()}:claude", {}).get("account")
        if account and account == release.get("account"):
            values[CLAUDE_RESERVE_KEY] = "off"
    return values


def record_metadata(
    engine: str, metadata: dict[str, Any], *, identified_account: str = "", observed_at: float | None = None
) -> None:
    try:
        _save_metadata(engine, metadata, identified_account=identified_account, observed_at=observed_at)
    except (OSError, ValueError, KeyError, TypeError) as error:
        logging.getLogger("agent-toolkit.usage").warning(
            "利用枠の付随情報を保存できません。保存先%sの権限と空き容量を確認してください: %s",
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
