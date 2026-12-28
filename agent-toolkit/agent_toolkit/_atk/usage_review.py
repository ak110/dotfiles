from __future__ import annotations

import datetime
import json
import logging
from pathlib import Path

from agent_toolkit._atk import config_resolution, usage_control, usage_materials
from agent_toolkit._common import agents_generation_index, atomic_file, usage_forecast, usage_observation, usage_settings

_CHECKED_NAME = "allocation-reset-check.json"
_LOG = logging.getLogger(__name__)


def reset_choice() -> tuple[str, float, bool] | None:
    account = config_resolution.current_account("codex")
    if account is None or not config_resolution.codex_auto_reset_enabled():
        return None
    count = usage_settings.read_metadata("codex").get("reset_available_count")
    if isinstance(count, int | float) and not isinstance(count, bool) and count <= 0:
        return None
    identity = account.removeprefix("codex:")
    end = usage_materials.codex_weekly_end(identity)
    if end is None:
        return None
    return identity, end, usage_control.reset_held(identity, end)


def same_choice(first: tuple[str, float, bool] | None, second: tuple[str, float, bool] | None) -> bool:
    return (
        first is not None
        and second is not None
        and first[0] == second[0]
        and first[2] == second[2]
        and usage_forecast.same_window(first[1], second[1])
    )


def _checked_path() -> Path:
    return usage_observation.state_dir() / _CHECKED_NAME


def checked() -> tuple[str, float, bool] | None:
    try:
        saved = json.loads(_checked_path().read_text(encoding="utf-8"))
        return str(saved["account"]), float(saved["window_end"]), bool(saved["held"])
    except OSError, ValueError, KeyError, TypeError:
        return None


def record_checked(choice: tuple[str, float, bool] | None) -> None:
    if choice is None:
        return
    account, window_end, held = choice
    try:
        atomic_file.atomic_write(_checked_path(), json.dumps({"account": account, "window_end": window_end, "held": held}))
    except OSError as error:
        _LOG.warning("リセット権の判断の確認を記録できません: %s", type(error).__name__)


def outstanding() -> list[tuple[float, str]]:
    store = usage_control.local_store()
    state = store.review_state().observed(agents_generation_index.generation_process_alive)
    issues = []
    if failed := state.failure:
        status = "見直し中" if state.process else "解決待ち"
        issues.append((failed.at, f"利用枠の配分を保存できません。{failed.reason}（{status}）"))
    if state.reset_window and (state.process is None or state.reset_failure or not state.saved):
        account, end = state.reset_window
        choice = reset_choice()
        if (
            choice
            and choice[0] == account
            and usage_forecast.same_window(choice[1], end)
            and not same_choice(choice, checked())
        ):
            saved = store.snapshot().last_decision
            if saved:
                failed = state.reset_failure
                reason = failed.reason if failed else "確認済みの記録がありません"
                status = "見直し中" if state.process else "解決待ち"
                issues.append(
                    (failed.at if failed else saved.updated_at, f"リセット権の判断が未確認です。{reason}（{status}）")
                )
    return issues


def display_issues() -> list[str]:
    try:
        return [
            f"{datetime.datetime.fromtimestamp(at).astimezone():%Y-%m-%d %H:%M %Z}　{message}" for at, message in outstanding()
        ]
    except Exception as error:  # noqa: BLE001 -- 配分の記録障害で通常担当の表示を止めない
        return [f"利用枠の配分の状態を取得できません（{type(error).__name__}）"]
