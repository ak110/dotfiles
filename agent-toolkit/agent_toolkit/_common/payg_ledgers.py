from __future__ import annotations

import contextlib
import datetime
import pathlib
import time
from collections.abc import Iterable
from typing import Any, NamedTuple

from agent_toolkit._common import agy_records, agy_usage_models, record_operations, record_rows, session_record_paths
from agent_toolkit._common.agy_usage_models import read_record
lazy from agent_toolkit._common import derived_index, model_pricing, session_cost, state_paths

_CODE_CHARS = 16
_UNUSED_SECONDS = 24 * 3600.0


class Charges(NamedTuple):
    amounts: dict[str, tuple[float, float]]
    complete: bool
    tier_recorded: tuple[str, ...] = ()
    unpriced: tuple[float, ...] = ()


def session_charges(
    engine: str,
    sessions: set[str],
    start: datetime.datetime,
    end: datetime.datetime,
    *,
    claude_home: pathlib.Path | None = None,
    codex_home: pathlib.Path | None = None,
    state_root: pathlib.Path | None = None,
) -> dict[str, Charges]:
    located: dict[str, list[pathlib.Path]] = {}
    for session_id, path in session_record_paths.payg_record_paths(engine, claude_home=claude_home, codex_home=codex_home):
        if session_id in sessions:
            located.setdefault(session_id, []).append(path)
    records = _record_charges(engine, [path for paths in located.values() for path in paths], start, end, state_root)
    found: dict[str, Charges] = {}
    for session_id, paths in located.items():
        amounts: dict[str, tuple[float, float]] = {}
        for path in paths:
            if path in records:
                amounts |= records[path].amounts
        found[session_id] = Charges(
            amounts,
            not all(session_record_paths.is_subagent_record(path) for path in paths)
            and all(path in records and records[path].complete for path in paths),
            tuple(key for path in paths if path in records for key in records[path].tier_recorded),
            tuple(moment for path in paths if path in records for moment in records[path].unpriced),
        )
    return found


def _record_charges(
    engine: str,
    paths: list[pathlib.Path],
    start: datetime.datetime,
    end: datetime.datetime,
    state_root: pathlib.Path | None,
) -> dict[pathlib.Path, Charges]:
    """週の判定は記録の中身の時刻で行い、ファイルの更新時刻を使わない（移動・複製した記録の週内の課金を数えない
    誤りを防ぐ）。
    週をまたぐ仕事の見込みを保つため、単価や使用量が不明な応答は前週以前の時刻も残す。
    索引はコードのバージョンごとに分ける。
    1つにすると、更新をまたいで2つのバージョンが動く間、交互に相手の索引を無効にし、毎回全件を読み直す。
    pyfltr: allow-comment(判断の理由)
    """
    directory = (state_paths.state_dir() if state_root is None else state_root) / "payg-budget"
    code = derived_index.code_version(__name__)
    week = f"{engine}-{int(start.timestamp())}"
    index = directory / f"{week}-{code[:_CODE_CHARS]}.json"
    _discard_unused(directory, engine, week, index)

    def derive(_key: str, path: pathlib.Path) -> Charges | None:
        entries, complete = read_record(path)
        if not entries:
            return None
        current = [entry for entry in entries if _possibly_current(engine, entry, start, end)]
        complete = complete and (
            gemini_usage_models(current) is not None
            if engine == "gemini"
            else all(valid_usage(engine, entry) for entry in current)
        )
        amounts: dict[str, tuple[float, float]] = {}
        tiers = []
        unpriced = []
        for price in session_cost.response_prices(engine, entries):
            if price.moment is None:
                complete = False
            elif price.moment < end:
                if price.usd is None or not valid_usage(engine, entries[price.index]):
                    unpriced.append(price.moment.timestamp())
                    if start <= price.moment:
                        complete = False
                if start <= price.moment and price.usd is not None:
                    amounts[repr(price.identity)] = (price.moment.timestamp(), price.usd)
                    if price.tier_recorded:
                        tiers.append(repr(price.identity))
        return Charges(amounts, complete, tuple(tiers), tuple(unpriced))

    values = derived_index.refreshed(index, code, _listed(paths), derive, list, _decode_charges)
    return {path: values[str(path)] for path in paths if str(path) in values}


def _listed(paths: list[pathlib.Path]) -> list[tuple[str, pathlib.Path, list[int]]]:
    listed = []
    for path in paths:
        with contextlib.suppress(OSError):
            listed.append((str(path), path, derived_index.identity(path.stat())))
    return listed


def gemini_record_models(paths: list[pathlib.Path]) -> dict[pathlib.Path, set[str] | None]:
    """`atk serve`は更新のたびに再起動し、設定画面は表示のたびに全件を照会するため、解析の結果をファイルに残す。
    解析に関係しない変更で捨てないよう、単価を当てる前の名前を残し、解析のモジュールだけで有効性を決める。
    pyfltr: allow-comment(判断の理由)
    """
    directory = state_paths.state_dir() / "payg-budget"
    code = derived_index.code_version(agy_usage_models.__name__)
    kind = "models-gemini"
    index = directory / f"{kind}-{code[:_CODE_CHARS]}.json"
    _discard_unused(directory, kind, kind, index)
    values = derived_index.refreshed(
        index,
        code,
        _listed(paths),
        lambda _key, path: agy_usage_models.record_models(path),
        list,
        lambda fields: agy_usage_models.RecordModels(*fields),
    )
    return {
        path: None if (names := values[str(path)].names) is None else _priced_names(names)
        for path in paths
        if str(path) in values
    }


def _decode_charges(fields: list[Any]) -> Charges:
    amounts, complete, tiers, unpriced = fields
    return Charges(
        {key: (float(moment), float(usd)) for key, (moment, usd) in amounts.items()},
        bool(complete),
        tuple(tiers),
        tuple(unpriced),
    )


def _discard_unused(directory: pathlib.Path, engine: str, week: str, index: pathlib.Path) -> None:
    unused = time.time() - _UNUSED_SECONDS
    for previous in directory.glob(f"{engine}-*.json"):
        with contextlib.suppress(OSError):
            if previous != index and (not previous.name.startswith(f"{week}-") or previous.stat().st_mtime < unused):
                previous.unlink()


def _possibly_current(engine: str, entry: dict[str, Any], start: datetime.datetime, end: datetime.datetime) -> bool:
    try:
        stamp = agy_records.recorded_at(entry) if engine == "gemini" else entry.get("timestamp")
        moment = datetime.datetime.fromisoformat(stamp or "")
    except TypeError, ValueError:
        return True
    return moment.tzinfo is None or start <= moment < end


def valid_usage(engine: str, entry: dict[str, Any]) -> bool:
    if engine == "claude" and entry.get("type") == "assistant":
        message = entry.get("message")
        usage = message.get("usage") if isinstance(message, dict) else None
        keys = model_pricing.TOKEN_COMPONENTS
    elif engine == "codex" and (payload := record_rows.codex_event(entry)) is not None:
        count = record_operations.token_count(payload)
        if count is None or not count.recorded:
            return True
        usage = count.last or count.total
        keys = ("input_tokens", "cached_input_tokens", "cache_write_input_tokens", "output_tokens")
    else:
        return True
    return (
        isinstance(usage, dict)
        and any(key in usage for key in keys)
        and all(type(usage[key]) is int and usage[key] >= 0 for key in keys if key in usage)
    )


def gemini_usage_models(entries: list[dict[str, Any]]) -> set[str] | None:
    models = agy_usage_models.usage_models(entries)
    return None if models is None else _priced_names(models)


def _priced_names(models: Iterable[str]) -> set[str] | None:
    names = {model_pricing.priced_name(model, model_pricing.MODEL_PRICES) for model in models}
    return None if None in names else {name for name in names if name is not None}
