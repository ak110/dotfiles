from __future__ import annotations

import pathlib
import tomllib
import typing

import selection_contract
from agent_toolkit._common import next_action as _next_action
from agent_toolkit._plan import selection as _selection

_LANE_NONE = "なし"


_IMPLEMENTATION_SECONDS_KEY = "実装秒数"


_INTEGRATION_SECONDS_KEY = "統合秒数"


_LEGACY_SECONDS_KEYS = {"implementation_seconds": _IMPLEMENTATION_SECONDS_KEY, "integration_seconds": _INTEGRATION_SECONDS_KEY}


_CONFIG_TABLE = ("tool", "agent-toolkit", "pick-wi-check")


_TARGET_SECONDS_KEY = "target-seconds"


_FIX_PATHS = "位置引数へメインが保存した選定結果YAMLの絶対パスを、`--work-dir`へ対象リポジトリの絶対パスを渡して再実行する"


_FIX_PRIVATE_NOTES = "`atk config get private_notes`が返す場所が実在し読み取れることを確かめてから、同じコマンドを再実行する"


_FIX_CONTENT = (
    "選定結果の該当する欄を`agent-toolkit:process-wi/references/process-wi-selection-format.md`「選定結果の書式」の"
    "欄名と型へ直してから、同じコマンドを再実行する"
)


class InputError(_next_action.ActionableError):
    pass


Violation = _next_action.ActionableError


def _is_integrated(decision: dict[str, object], integrated_lanes: set[str]) -> bool:
    return (
        decision.get(_selection.INTEGRATION_STATE_KEY) == _selection.INTEGRATED
        or decision[_selection.LANE_KEY] in integrated_lanes
    )


def _string_list(decision: dict[str, object], key: str) -> list[str]:
    return typing.cast(list[str], decision.get(key, []))


def _load_check_table(work_dir: pathlib.Path) -> dict[str, object] | None:
    config = work_dir / "pyproject.toml"
    if not config.is_file():
        return None
    try:
        data = tomllib.loads(config.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError) as error:
        raise InputError(f"条件の設定を読み込めない: {config}: {error}", next_action=_FIX_PATHS) from error
    except tomllib.TOMLDecodeError as error:
        raise InputError(
            f"条件の設定のTOML構文が不正: {config}: {error}",
            next_action=f"{config}のTOML構文を直してから、同じコマンドを再実行する",
        ) from error
    table: object = data
    for key in _CONFIG_TABLE:
        table = table.get(key) if isinstance(table, dict) else None
    if table is None:
        return None
    if not isinstance(table, dict):
        raise InputError(
            f"{config}の[{'.'.join(_CONFIG_TABLE)}]が表ではない",
            next_action=f"{config}の[{'.'.join(_CONFIG_TABLE)}]を表へ直してから、同じコマンドを再実行する",
        )
    return table


def load_target_seconds(work_dir: pathlib.Path) -> float | None:
    table = _load_check_table(work_dir)
    if table is None or _TARGET_SECONDS_KEY not in table:
        return None
    value = table[_TARGET_SECONDS_KEY]
    if not selection_contract.is_non_negative_number(value) or value == 0:
        location = f"{work_dir / 'pyproject.toml'}の[{'.'.join(_CONFIG_TABLE)}]"
        raise InputError(
            f"{location}の`{_TARGET_SECONDS_KEY}`がbool以外の正の有限数ではない: {value!r}",
            next_action=f"{location}の`{_TARGET_SECONDS_KEY}`を正の秒数へ直すか削除してから、同じコマンドを再実行する",
        )
    return typing.cast(float, value)
