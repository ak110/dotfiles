import dataclasses
import datetime
import json
import os
import re
import time
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from agent_toolkit._common import file_times
from agent_toolkit._common.next_action import ActionableError, for_error
from agent_toolkit._common.wi_layout import DATED_NAME, WI_TYPES

_OID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


@dataclasses.dataclass(frozen=True, slots=True)
class Record:
    path: str
    commit: str
    blob: str
    metadata: dict[str, Any]
    answered: bool
    closed_at: str | None
    evidence: str
    extra_fields: dict[str, Any] = dataclasses.field(default_factory=dict, init=False, compare=False, repr=False)


_FIELDS = frozenset(field.name for field in dataclasses.fields(Record) if field.init)


def ledger_path(notes: Path, month: str) -> Path:
    if not re.fullmatch(r"[0-9]{4}(?:0[1-9]|1[0-2])", month):
        raise ValueError(f"Gitの履歴へ移したWIの月が不正: {month}")
    return notes / "wi-archive" / f"{month}.json"


def _validate(name: str, month: str, record: Record) -> None:
    if (
        not DATED_NAME.fullmatch(name)
        or name[:6] != month
        or record.path != f"{month[:4]}/{month[4:]}/{name}"
        or not _OID.fullmatch(record.commit)
        or not _OID.fullmatch(record.blob)
        or not isinstance(record.metadata, dict)
        or record.metadata.get("state") not in ("adopted", "rejected")
        or record.metadata.get("type") not in WI_TYPES
        or not isinstance(record.metadata.get("target_repo"), str)
        or not record.metadata["target_repo"]
        or not isinstance(record.answered, bool)
        or not isinstance(record.evidence, str)
    ):
        raise ValueError(f"Gitの履歴へ移したWIの台帳の項目が不正: {name}")
    datetime.date.fromisoformat(name[:8])
    if record.closed_at is not None and datetime.datetime.fromisoformat(record.closed_at).tzinfo is None:
        raise ValueError(f"処理日時の時間帯がありません: {name}")


def encode(items: dict[str, Record]) -> bytes:
    if items:
        month = next(iter(items))[:6]
        for name, record in items.items():
            _validate(name, month, record)
    data = {name: record.extra_fields | {key: getattr(record, key) for key in _FIELDS} for name, record in items.items()}
    return (json.dumps(data, ensure_ascii=False, sort_keys=True, indent=1) + "\n").encode()


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(pairs)
    if len(pairs) != len(obj):
        raise ValueError("台帳のキーが重複しています")
    return obj


def decode(raw: bytes, month: str, wanted: set[str] | None = None) -> dict[str, Record]:
    data = json.loads(raw, object_pairs_hook=_unique)
    if not isinstance(data, dict):
        raise ValueError("Gitの履歴へ移したWIの台帳の形式が不正です")
    result = {}
    for name, fields in sorted(data.items()):
        if wanted is None or name in wanted:
            if not isinstance(fields, dict):
                raise ValueError(f"Gitの履歴へ移したWIの台帳の項目の形式が不正: {name}")
            result[name] = Record(**{key: value for key, value in fields.items() if key in _FIELDS})
            result[name].extra_fields.update({key: value for key, value in fields.items() if key not in _FIELDS})
            _validate(name, month, result[name])
    return result


@dataclasses.dataclass(frozen=True, slots=True)
class _Ledger:
    stamp: tuple[int, int, int]
    records: dict[str, Record]


_ledgers: dict[Path, _Ledger] = {}


def _month_records(path: Path, wanted: set[str] | None) -> dict[str, Record]:
    if wanted is not None:
        return decode(path.read_bytes(), path.stem, wanted)
    started = time.time_ns()
    with path.open("rb") as stream:
        info = os.fstat(stream.fileno())
        stamp = info.st_mtime_ns, info.st_size, info.st_ctime_ns
        saved = _ledgers.get(path)
        if saved is not None and saved.stamp == stamp:
            return saved.records
        raw = stream.read()
    result = decode(raw, path.stem)
    if file_times.settled(info.st_mtime_ns, info.st_ctime_ns, read_started_ns=started):
        _ledgers[path] = _Ledger(stamp, result)
    return result


def records(notes: Path, names: Iterable[str] | None = None) -> dict[str, Record]:
    wanted = None if names is None else set(names)
    root = notes / "wi-archive"
    result: dict[str, Record] = {}
    path = root
    try:
        if wanted is None:
            try:
                paths = sorted(file for file in root.iterdir() if file.suffix == ".json")
            except FileNotFoundError:
                return {}
        else:
            paths = [ledger_path(notes, month) for month in sorted({n[:6] for n in wanted if DATED_NAME.fullmatch(n)})]
        for path in paths:
            try:
                found = _month_records(path, wanted)
            except FileNotFoundError:
                if wanted is not None and not path.is_symlink():
                    continue
                raise
            if path != ledger_path(notes, path.stem):
                raise ValueError("Gitの履歴へ移したWIの台帳の形式が不正です")
            result.update(found)
    except (OSError, ValueError, TypeError, RecursionError) as error:
        raise ActionableError(
            f"Gitの履歴へ移したWIの台帳を読み取れません: {path}: {error}",
            next_action=for_error(error, hint="private-notesのGit履歴と台帳を比較し、破損した月の台帳を復旧してください"),
        ) from error
    return result
