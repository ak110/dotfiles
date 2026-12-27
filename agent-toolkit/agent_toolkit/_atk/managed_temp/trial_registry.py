from __future__ import annotations

import dataclasses
import datetime
import json
import pathlib
import re
import stat
import typing

from agent_toolkit._atk.managed_temp import paths
from agent_toolkit._common import atomic_file, process_identity
from agent_toolkit._common.rejection import Check

ID = re.compile(r"[0-9a-f]{32}")
OID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
REF_PREFIX = "refs/heads/atk-trial/"


@dataclasses.dataclass(frozen=True)
class Trial:
    id: str
    path: pathlib.Path
    ref: str | None


@dataclasses.dataclass(frozen=True)
class Record:
    trial: Trial
    common: pathlib.Path
    initial: str
    owner: process_identity.ProcessIdentity | None
    consumers: tuple[process_identity.ProcessIdentity, ...]
    hold: bool
    phase: typing.Literal["creating", "ready", "removing"] = "creating"
    snapshot: tuple[str, str] | None = None
    discard: bool = False
    inactive_since: int | None = None
    directory: tuple[int, int] | None = None
    contents: frozenset[str] | None = None


def exists(path: pathlib.Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def regular(path: pathlib.Path) -> bool:
    metadata = path.lstat()
    return stat.S_ISREG(metadata.st_mode) and not paths.is_link(metadata)


def oid(value: str) -> str:
    if not OID.fullmatch(value):
        raise ValueError(Check.MISTAKE.explain("Git OIDが不正"))
    return value


def directory(state: pathlib.Path) -> pathlib.Path:
    return state / ".sweep" / "trial-worktrees"


def record_file(state: pathlib.Path, trial_id: str) -> pathlib.Path:
    if not ID.fullmatch(trial_id):
        raise ValueError(Check.MISTAKE.explain("試行IDが不正"))
    return directory(state) / f"{trial_id}.json"


def find_by_path(state: pathlib.Path, target: pathlib.Path) -> pathlib.Path | None:
    for file in files(state):
        try:
            record = load(file)
        except OSError, ValueError:
            continue
        if record.trial.path == target:
            return file
    return None


def save(file: pathlib.Path, record: Record) -> None:
    value = {
        "version": 1,
        "path": str(record.trial.path),
        "ref": record.trial.ref,
        "common": str(record.common),
        "initial": record.initial,
        "owner": record.owner.payload() if record.owner else None,
        "consumers": [consumer.payload() for consumer in record.consumers],
        "hold": record.hold,
        "phase": record.phase,
        "snapshot": record.snapshot,
        "discard": record.discard,
        "inactive_since": record.inactive_since,
        "directory": record.directory,
        "contents": sorted(record.contents) if record.contents is not None else None,
    }
    atomic_file.atomic_write(file, json.dumps(value) + "\n", fsync=True)


def load(file: pathlib.Path) -> Record:
    if not ID.fullmatch(file.stem) or not regular(file):
        raise ValueError("試行登録が通常ファイルではない")
    value = json.loads(file.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("試行登録がJSONオブジェクトではない")
    version = value.get("version")
    if not isinstance(version, int) or isinstance(version, bool) or version != 1:
        raise ValueError("未知の試行登録形式")
    path = paths.contained_target(value["path"])
    common = pathlib.Path(value["common"])
    ref, hold, phase, snapshot = (value[key] for key in ("ref", "hold", "phase", "snapshot"))
    discard = value.get("discard", False)
    if (
        not isinstance(discard, bool)
        or not common.is_absolute()
        or ref not in (None, REF_PREFIX + file.stem)
        or not isinstance(hold, bool)
        or phase not in ("creating", "ready", "removing")
        or not isinstance(value["consumers"], list)
    ):
        raise ValueError("試行登録の内容が不正")
    if snapshot is not None:
        if not isinstance(snapshot, list) or len(snapshot) != 2 or not re.fullmatch(r"[0-9a-f]{64}", snapshot[1]):
            raise ValueError("処分状態の記録が不正")
        snapshot = (oid(snapshot[0]), snapshot[1])
    owner = process_identity.ProcessIdentity.parse(value["owner"]) if value["owner"] is not None else None
    inactive_since = value.get("inactive_since")
    if inactive_since is not None and (type(inactive_since) is not int or inactive_since <= 0):
        raise ValueError("試行の終了確認時刻が不正")
    directory_id = value.get("directory")
    if directory_id is not None:
        if not isinstance(directory_id, list) or len(directory_id) != 2 or any(type(item) is not int for item in directory_id):
            raise ValueError("回収中のディレクトリの記録が不正")
        directory_id = (directory_id[0], directory_id[1])
    contents = value.get("contents")
    if contents is not None:
        if not isinstance(contents, list) or any(not re.fullmatch(r"[0-9a-f]{64}", item) for item in contents):
            raise ValueError("処分対象の指紋が不正")
        contents = frozenset(contents)
    if (phase == "creating" and (owner is None or snapshot is not None)) or (
        phase == "removing" and (hold or owner is not None or snapshot is None)
    ):
        raise ValueError("試行登録の工程と処分条件が一致しない")
    return Record(
        Trial(file.stem, path, ref),
        common,
        oid(value["initial"]),
        owner,
        tuple(process_identity.ProcessIdentity.parse(item) for item in value["consumers"]),
        hold,
        phase,
        snapshot,
        discard,
        inactive_since,
        directory_id,
        contents,
    )


def files(state: pathlib.Path) -> list[pathlib.Path]:
    location = directory(state)
    try:
        metadata = location.lstat()
    except FileNotFoundError:
        return []
    if paths.is_link(metadata) or not stat.S_ISDIR(metadata.st_mode):
        raise ValueError(Check.DATA.explain("試行登録の保存先が通常ディレクトリではない"))
    return sorted(file for file in location.iterdir() if file.suffix == ".json")


def protected_paths(state_root: pathlib.Path) -> set[pathlib.Path]:
    root = paths.temp_root_path()
    protected: set[pathlib.Path] = set()
    for file in files(state_root):
        try:
            target = load(file).trial.path
        except (OSError, ValueError, TypeError, KeyError) as error:
            raise ValueError(Check.DATA.explain(f"試行登録から保護対象を確認できない: {file}: {error}")) from error
        protected.update(path for path in (target, *target.parents) if path != root and path.is_relative_to(root))
    return protected


def save_sweep(state_root: pathlib.Path, retained: dict[str, str]) -> None:
    report = {"at": datetime.datetime.now().astimezone().isoformat(), "retained": retained}
    atomic_file.atomic_write(state_root / ".sweep" / "last-trial-sweep.json", json.dumps(report, ensure_ascii=False))


def sweep_trials(
    state_root: pathlib.Path,
    retry: typing.Callable[[pathlib.Path], list[pathlib.Path]] | None,
    deleted: list[pathlib.Path],
    failed: list[tuple[pathlib.Path, str]],
) -> frozenset[pathlib.Path] | None:
    try:
        if retry is not None:
            deleted.extend(retry(state_root))
        return frozenset(protected_paths(state_root))
    except (OSError, ValueError) as error:
        failed.append((directory(state_root), str(error)))
        return None
