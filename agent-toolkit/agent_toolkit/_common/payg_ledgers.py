"""従量課金の記録を1件ずつ明細にし、重なりを除いて週の使用額へ合わせる。  pyfltr: allow-comment"""

from __future__ import annotations

import contextlib
import dataclasses
import datetime
import json
import math
import pathlib
import time
from collections.abc import Iterator
from typing import Any, NamedTuple

from agent_toolkit._common import display_time, session_record_paths
lazy from agent_toolkit._common import derived_index, model_pricing, session_cost, session_cost_records, state_paths

_CODE_CHARS = 16
_UNUSED_SECONDS = 24 * 3600.0
"""今週の別の版の索引を、最後の書き込みから残す時間。過ぎても使う版があれば、1回だけ作り直す。  pyfltr: allow-comment"""


def read_record(path: pathlib.Path) -> tuple[list[dict[str, Any]], bool]:
    complete = True
    entries: list[dict[str, Any]] = []
    try:
        with path.open(encoding="utf-8") as handle:
            for line in handle:
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    complete = False
                    continue
                if isinstance(item, dict):
                    entries.append(item)
                else:
                    complete = False
    except OSError, UnicodeError:
        return [], False
    return entries, complete


FileKey = tuple[int, int] | pathlib.Path


@dataclasses.dataclass
class PaygFiles:
    paths: dict[FileKey, pathlib.Path] = dataclasses.field(default_factory=dict)
    aliases: dict[pathlib.Path, FileKey] = dataclasses.field(default_factory=dict)
    mtimes: dict[FileKey, float] = dataclasses.field(default_factory=dict)
    by_session: dict[str, set[FileKey]] = dataclasses.field(default_factory=dict)
    sessions: dict[FileKey, set[str]] = dataclasses.field(default_factory=dict)
    nested: set[FileKey] = dataclasses.field(default_factory=set)
    """サブエージェントの記録。  pyfltr: allow-comment"""

    def add(self, session_id: str, path: pathlib.Path) -> None:
        try:
            resolved = path.resolve()
            condition = resolved.stat()
        except OSError:
            return
        key: FileKey = (condition.st_dev, condition.st_ino) if condition.st_ino else resolved
        if session_record_paths.is_subagent_record(path):
            self.nested.add(key)
        self.paths[key] = min(resolved, self.paths.get(key, resolved))
        self.aliases[resolved] = key
        self.mtimes[key] = max(condition.st_mtime, self.mtimes.get(key, condition.st_mtime))
        self.by_session.setdefault(session_id, set()).add(key)
        self.sessions.setdefault(key, set()).add(session_id)

    def located(self) -> set[str]:
        """会話自身の記録があるsessionを返す。サブエージェントの記録だけでは全額が分からない。  pyfltr: allow-comment"""
        return {session_id for session_id, keys in self.by_session.items() if keys - self.nested}

    def groups(self) -> Iterator[tuple[set[str], set[FileKey]]]:
        remaining = set(self.by_session)
        while remaining:
            first = remaining.pop()
            sources = {first}
            pending = [first]
            keys: set[FileKey] = set()
            while pending:
                for key in self.by_session[pending.pop()] - keys:
                    keys.add(key)
                    connected = self.sessions[key] & remaining
                    sources.update(connected)
                    remaining.difference_update(connected)
                    pending.extend(connected)
            yield sources, keys


def legacy_files(
    files: PaygFiles,
    sessions: set[str],
    locator: session_record_paths.RecordLocator,
    engine: str,
    start_ts: float,
    unknown: set[FileKey],
) -> set[FileKey]:
    legacy: set[FileKey] = set()
    if not unknown:
        return legacy
    for session_id in sessions:
        found = locator.find(session_id)
        if found is None or found.engine != engine:
            continue
        for path in found.paths:
            try:
                key = files.aliases.get(path.resolve())
            except OSError:
                continue
            if key is not None and key in unknown and files.mtimes[key] >= start_ts:
                legacy.add(key)
    return legacy


class _RecordLedgers(NamedTuple):
    weekly: session_cost.ChargeLedger
    legacy: session_cost.ChargeLedger | None
    """週次の明細を分けられない記録（`weekly.unseparated`）だけが持つ、旧方式の推定の明細。  pyfltr: allow-comment"""
    complete: bool
    itemized: session_cost.ChargeLedger | None
    """累計額（`cost-state`）を持つ記録だけが持つ、応答ごとの明細。  pyfltr: allow-comment"""
    readable: bool
    """壊れた行や使用量を読めない応答がなく、累計か明細で今の全額を出せるか。  pyfltr: allow-comment"""


def record_ledgers(
    engine: str,
    paths: dict[FileKey, pathlib.Path],
    start: datetime.datetime,
    end: datetime.datetime,
    state_root: pathlib.Path | None,
) -> dict[FileKey, _RecordLedgers]:
    """記録ごとの週次の明細を、変わらない記録は解析し直さずに返す。

    週の判定は記録の中身の時刻で行い、ファイルの更新時刻を使わない（移動・複製した記録の週内の課金を数えない誤りを防ぐ）。
    明細は記録の内容と週の範囲だけで決まるため、エンジンと週の開始ごとの索引へ保存し、別のプロセスの集計も再利用する。
    索引はコードの版ごとに分ける。1つにすると、更新をまたいで2つの版が動く間、交互に相手の索引を無効にし、毎回全件を読み直す。
    pyfltr: allow-comment
    """
    directory = (state_paths.state_dir() if state_root is None else state_root) / "payg-budget"
    code = derived_index.code_version(__name__)
    week = f"{engine}-{int(start.timestamp())}"
    index = directory / f"{week}-{code[:_CODE_CHARS]}.json"
    _discard_unused(directory, engine, week, index)
    listed = []
    for path in dict.fromkeys(paths.values()):
        try:
            listed.append((str(path), path, derived_index.identity(path.stat())))
        except OSError:
            continue

    def derive(_key: str, path: pathlib.Path) -> _RecordLedgers | None:
        entries, complete = read_record(path)
        if not entries:
            return None
        record = session_cost.CostRecord(str(path), engine, entries)
        weekly = session_cost.weekly_record_ledger(record, start, end)
        itemized = session_cost.weekly_record_ledger(record, start, end, itemize_untimed=True) if weekly.unseparated else None
        legacy = session_cost_records.legacy_payg_ledger(engine, path, entries) if weekly.unseparated else None
        current = [entry for entry in entries if _possibly_current(entry, start, end)]
        valid = all(valid_usage(engine, entry) for entry in current)
        if engine == "gemini":
            valid = gemini_usage_models(current) is not None
        readable = complete and valid
        return _RecordLedgers(weekly, legacy, readable and not weekly.unseparated, itemized, readable)

    values = derived_index.refreshed(index, code, listed, derive, _encode_ledgers, _decode_ledgers)
    return {key: values[str(path)] for key, path in paths.items() if str(path) in values}


def _discard_unused(directory: pathlib.Path, engine: str, week: str, index: pathlib.Path) -> None:
    """別の週の索引と、使われなくなった版の索引を消す。  pyfltr: allow-comment"""
    unused = time.time() - _UNUSED_SECONDS
    for previous in directory.glob(f"{engine}-*.json"):
        with contextlib.suppress(OSError):
            if previous != index and (not previous.name.startswith(f"{week}-") or previous.stat().st_mtime < unused):
                previous.unlink()


def _encode_value(value: object) -> object:
    if isinstance(value, datetime.datetime):
        return {"d": value.isoformat()}
    if isinstance(value, tuple):
        return {"t": [_encode_value(item) for item in value]}
    return value


def _decode_value(value: object) -> object:
    if isinstance(value, dict):
        if "d" in value:
            return datetime.datetime.fromisoformat(value["d"])
        return tuple(_decode_value(item) for item in value["t"])
    return value


def _encode_ledger(ledger: session_cost.ChargeLedger) -> list[Any]:
    return [
        [[_encode_value(key), _encode_value(moment), amount] for key, (moment, amount) in ledger.charges.items()],
        [_encode_value(key) for key in ledger.covered],
        _encode_value(ledger.snapshot),
        ledger.unseparated,
        _encode_value(ledger.covered_until),
    ]


def _decode_identity(value: object) -> tuple[object, ...]:
    decoded = _decode_value(value)
    if not isinstance(decoded, tuple):
        raise ValueError(f"明細の識別子が組ではない: {value!r}")
    return decoded


def _moment(value: object) -> datetime.datetime | None:
    if value is not None and not isinstance(value, datetime.datetime):
        raise ValueError(f"明細の時刻が日時ではない: {value!r}")
    return value


def _decode_snapshot(value: object) -> tuple[datetime.datetime | None, float] | None:
    if value is None:
        return None
    moment, amount = _decode_identity(value)
    if not isinstance(amount, int | float):
        raise ValueError(f"明細の金額が数ではない: {value!r}")
    return _moment(moment), float(amount)


def _decode_ledger(fields: list[Any]) -> session_cost.ChargeLedger:
    charges, covered, snapshot, unseparated, covered_until = fields
    return session_cost.ChargeLedger(
        {_decode_identity(key): (_moment(_decode_value(when)), float(value)) for key, when, value in charges},
        {_decode_identity(key) for key in covered},
        _decode_snapshot(snapshot),
        bool(unseparated),
        _moment(_decode_value(covered_until)),
    )


def _encode_ledgers(ledgers: _RecordLedgers) -> list[Any]:
    return [
        _encode_ledger(ledgers.weekly),
        None if ledgers.legacy is None else _encode_ledger(ledgers.legacy),
        ledgers.complete,
        None if ledgers.itemized is None else _encode_ledger(ledgers.itemized),
        ledgers.readable,
    ]


def _decode_ledgers(fields: list[Any]) -> _RecordLedgers:
    weekly, legacy, complete, itemized, readable = fields
    return _RecordLedgers(
        _decode_ledger(weekly),
        None if legacy is None else _decode_ledger(legacy),
        complete,
        None if itemized is None else _decode_ledger(itemized),
        readable,
    )


def weekly_group_amount(
    weekly: list[session_cost.ChargeLedger],
    legacy: list[session_cost.ChargeLedger],
    nested: list[session_cost.ChargeLedger],
) -> float:
    """会話の組の使用額を返す。`nested`（サブエージェントの明細）は、親の累計が含む時刻までを重ねて数えない。

    pyfltr: allow-comment
    """
    selected = {ledger.snapshot for ledger in legacy if ledger.snapshot is not None}
    if not selected:
        newest = max(
            (ledger.snapshot for ledger in weekly if ledger.snapshot is not None and ledger.snapshot[0] is not None),
            key=lambda snapshot: (snapshot[0] or datetime.datetime.min.replace(tzinfo=datetime.UTC), snapshot[1]),
            default=None,
        )
        if newest is not None:
            selected.add(newest)

    covered = {key for ledger in [*legacy, *weekly] if ledger.snapshot in selected for key in ledger.covered}
    until = max(
        (ledger.covered_until for ledger in [*legacy, *weekly] if ledger.snapshot in selected and ledger.covered_until),
        default=None,
    )
    weekly = [
        *weekly,
        *(
            dataclasses.replace(
                ledger,
                charges={
                    key: (moment, amount)
                    for key, (moment, amount) in ledger.charges.items()
                    if until is None or moment is None or moment > until
                },
            )
            for ledger in nested
        ),
    ]
    legacy_charges: dict[tuple[object, ...], float] = {}
    for ledger in legacy:
        for key, (_, amount) in ledger.charges.items():
            legacy_charges[key] = max(legacy_charges.get(key, amount), amount)
    weekly_charges: dict[tuple[object, ...], tuple[datetime.datetime, float]] = {}
    for ledger in weekly:
        for key, (moment, amount) in ledger.charges.items():
            if moment is not None and (key not in weekly_charges or (moment, amount) > weekly_charges[key]):
                weekly_charges[key] = (moment, amount)
    individual = {key: amount for key, (_, amount) in weekly_charges.items()} | legacy_charges
    return math.fsum(
        [*(amount for _, amount in selected), *(amount for key, amount in individual.items() if key not in covered)]
    )


type Window = tuple[datetime.datetime, datetime.datetime | None]


def outside_windows(ledger: session_cost.ChargeLedger, windows: tuple[Window, ...]) -> session_cost.ChargeLedger:
    if not windows:
        return ledger
    return dataclasses.replace(
        ledger,
        charges={
            key: (moment, amount)
            for key, (moment, amount) in ledger.charges.items()
            if moment is None or not any(start <= moment and (end is None or moment < end) for start, end in windows)
        },
    )


def _possibly_current(entry: dict[str, Any], start: datetime.datetime, end: datetime.datetime) -> bool:
    try:
        moment = datetime.datetime.fromisoformat(entry.get("timestamp", ""))
    except TypeError, ValueError:
        return True
    return moment.tzinfo is None or start <= moment < end


def valid_usage(engine: str, entry: dict[str, Any]) -> bool:
    if engine == "claude" and entry.get("type") == "assistant":
        message = entry.get("message")
        usage = message.get("usage") if isinstance(message, dict) else None
        keys = model_pricing.TOKEN_COMPONENTS
    elif engine == "codex" and entry.get("type") == "event_msg":
        payload = entry.get("payload")
        if not isinstance(payload, dict) or payload.get("type") != "token_count":
            return True
        info = payload.get("info")
        if not isinstance(info, dict):
            return True
        usage = info.get("last_token_usage") or info.get("total_token_usage")
        keys = ("input_tokens", "cached_input_tokens", "cache_write_input_tokens", "output_tokens")
    else:
        return True
    return (
        isinstance(usage, dict)
        and any(key in usage for key in keys)
        and all(type(usage[key]) is int and usage[key] >= 0 for key in keys if key in usage)
    )


def codex_measured_zero(entry: dict[str, Any]) -> datetime.datetime | None:
    payload = entry.get("payload")
    if entry.get("type") != "event_msg" or not isinstance(payload, dict) or payload.get("type") != "token_count":
        return None
    info = payload.get("info")
    usage = info.get("last_token_usage") if isinstance(info, dict) else None
    if (
        not isinstance(usage, dict)
        or not {"input_tokens", "output_tokens"} <= usage.keys()
        or any(type(n) is not int or n != 0 for n in usage.values())
    ):
        return None
    return display_time.parse_aware(entry.get("timestamp"))


def gemini_usage_models(entries: list[dict[str, Any]]) -> set[str] | None:
    """応答のモデルを、起動の候補と比べられるよう推論強度を外した名前で返す。

    応答が無ければ空、使用量・時刻・単価を読めない応答があればNoneを返す。 pyfltr: allow-comment
    """
    models: set[str] = set()
    for entry in entries:
        body = entry.get("step_update", entry)
        if not isinstance(body, dict) or body.get("type", body.get("step_type")) not in ("agent_response", "PLANNER_RESPONSE"):
            continue
        model = body.get("model")
        usage = body.get("usage", body)
        if (
            not isinstance(model, str)
            or not model.startswith("gemini-")
            or (name := model_pricing.priced_name(model, model_pricing.MODEL_PRICES)) is None
            or not isinstance(usage, dict)
            or not all(type(usage.get(key)) is int and usage[key] >= 0 for key in ("input_tokens", "output_tokens"))
            or type(usage.get("cache_read_tokens", 0)) is not int
            or usage.get("cache_read_tokens", 0) < 0
            or not isinstance(entry.get("timestamp"), str)
        ):
            return None
        try:
            datetime.datetime.fromisoformat(entry["timestamp"])
        except ValueError:
            return None
        models.add(name)
    return models
