from __future__ import annotations

import contextlib
import dataclasses
import datetime
import json
import os
import pathlib
import sys
import time
import typing
from collections.abc import Generator

lazy import psutil

from agent_toolkit._atk import outcome, prepare_outputs
from agent_toolkit._common import atomic_file, file_lock, state_paths
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.rejection import Check


def lanes_root(state_root: pathlib.Path | None = None) -> pathlib.Path:
    return (state_paths.state_dir() if state_root is None else state_root) / "lanes"


class LaneLock:
    def __init__(self) -> None:
        self.retired = False

    def retire(self) -> None:
        self.retired = True


def _same_file(stream: typing.IO[str], path: pathlib.Path) -> bool:
    try:
        return os.path.samestat(os.fstat(stream.fileno()), path.stat())
    except FileNotFoundError:
        return False


SUBMITTING = "`atk lane submit`"
"""検証とCIの完了まで数分から30分ほどロックを持つ操作。終わりを待つ側は、待たずに断る。 pyfltr: allow-comment(判断の理由)"""

_WAIT_SECONDS = 60.0
_POLL_SECONDS = 0.1


def _write_holder(stream: typing.IO[str], operation: str | None) -> None:
    """Windowsはロックした先頭の1バイトをほかのプロセスから読めないため、2バイト目から書く。
    使用者の表示だけに使うため、書けなくても操作は続ける。 pyfltr: allow-comment(外部制約)
    """
    with contextlib.suppress(OSError):
        stream.seek(0)
        stream.truncate()
        if operation is not None:
            started = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
            stream.write(" " + json.dumps({"operation": operation, "pid": os.getpid(), "started": started}))
        stream.flush()


@dataclasses.dataclass(frozen=True)
class _Holder:
    description: str = "ほかの操作"
    submitting_since: str | None = None
    pid: int | None = None


def _read_holder(record_path: pathlib.Path) -> _Holder:
    try:
        with record_path.with_suffix(".lock").open("rb") as stream:
            stream.seek(1)
            holder = json.loads(stream.read())
        operation, started = holder["operation"], str(holder["started"])
        description = f"{operation}（PID {holder['pid']}、{started}に開始）"
        return _Holder(description, started if operation == SUBMITTING else None, int(holder["pid"]))
    except OSError, ValueError, KeyError, TypeError:
        return _Holder()


def submitting_since(record_path: pathlib.Path) -> str | None:
    """強制終了した操作の記録は残るため、記録したプロセスが今も動いているかを確かめる。
    ロックを試しに取ると、同時に始まった別の操作を断らせる。 pyfltr: allow-comment(判断の理由)
    """
    holder = _read_holder(record_path)
    if holder.submitting_since is None or holder.pid is None:
        return None
    # 記録の開始時刻は秒未満を切り捨てている。 pyfltr: allow-comment(判断の理由)
    latest = datetime.datetime.fromisoformat(holder.submitting_since).timestamp() + 1
    try:
        return holder.submitting_since if psutil.Process(holder.pid).create_time() < latest else None
    except psutil.NoSuchProcess:
        return None


class _LaneBusy(ValueError):
    def __init__(self, reason: str) -> None:
        super().__init__(Check.OWNER.explain(f"{reason}。その終了後に同じ操作を再実行する"))
        self.reason = reason


def _acquire(stream: typing.IO[str], record_path: pathlib.Path, *, blocking: bool) -> None:
    deadline = None
    while True:
        try:
            file_lock.acquire_lock(stream, blocking=False)
            return
        except (BlockingIOError, PermissionError) as error:
            holder = _read_holder(record_path)
            reason = f"レーン{record_path.stem}を{holder.description}が使っている"
            if not blocking:
                raise _LaneBusy(reason) from error
            now = time.monotonic()
            if holder.submitting_since is not None or (deadline is not None and now >= deadline):
                raise ActionableError(
                    Check.OWNER.explain(f"{reason}ため、何も変えずに終えた"),
                    next_action="その操作の終了後に、同じコマンドを再実行する。"
                    f"{SUBMITTING}は検証とCIを待つ間もレーンを使い、30分ほどかかる場合があるため、先にほかの作業を進める",
                ) from error
            if deadline is None:
                deadline = now + _WAIT_SECONDS
                print(f"{outcome.INFO_PREFIX}{reason}。終了を最長{_WAIT_SECONDS:.0f}秒待つ", file=sys.stderr, flush=True)
        time.sleep(_POLL_SECONDS)


@contextlib.contextmanager
def lane_locked(record_path: pathlib.Path, *, operation: str = "ほかの操作", blocking: bool = True) -> Generator[LaneLock]:
    """回収した登録のロックは消すため、取得後にパスと開いたファイルが同じ実体かを確かめ、違えば取り直す。
    pyfltr: allow-comment(判断の理由)
    """
    lock_path = record_path.with_suffix(".lock")
    while True:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            stream = lock_path.open("a+", encoding="utf-8")
        except FileNotFoundError:
            continue
        handle = LaneLock()
        with stream:
            _acquire(stream, record_path, blocking=blocking)
            try:
                if not _same_file(stream, lock_path):
                    continue
                _write_holder(stream, operation)
                yield handle
                if handle.retired and os.name != "nt":
                    lock_path.unlink(missing_ok=True)
            finally:
                _write_holder(stream, None)
                file_lock.release_lock(stream)
        if handle.retired:
            if os.name == "nt":
                with contextlib.suppress(OSError):
                    lock_path.unlink(missing_ok=True)
            with contextlib.suppress(OSError):
                lock_path.parent.rmdir()
        return


def save(path: pathlib.Path, record: dict[str, typing.Any]) -> None:
    prepare_outputs.compact(record)
    atomic_file.atomic_write(path, json.dumps(record, ensure_ascii=False) + "\n")


SETTLED_TREATMENTS = frozenset({"adopt", "reject", "return", "done"})


def allocation(record: dict[str, typing.Any]) -> dict[str, typing.Any]:
    """処置を終えたWIは、着手し直した後に`atk lane create`で割り当て直すと扱いを外す（`lane_create._reopen`）。
    WIの状態だけでは、このレーンが着手し直したのか、別のレーンが引き取ったのかを区別できないためである。
    pyfltr: allow-comment(判断の理由)
    """
    legacy = record.pop("selection", None)
    processed = record.pop("processed_wis", [])
    if isinstance(legacy, dict) and "wis" not in record:
        record["wis"] = list(legacy.get("lane_wis", []))
        processed = [*processed, *legacy.get("processed_wis", [])]
    if processed:
        record["treatments"] = dict.fromkeys(processed, "done") | record.get("treatments", {})
    treatments = record.get("treatments", {})
    finalized = (record.get("integration") or {}).get("phase") == "finalized"
    wis = sorted(record.get("wis", []))
    remaining = [name for name in wis if treatments.get(name) not in SETTLED_TREATMENTS]
    return {"lane_wis": wis, "remaining_wis": remaining, "integrated": finalized and not remaining}


RETURNED_KEY = "returned_wis"


def returned_at(record: dict[str, typing.Any]) -> dict[str, float]:
    return {
        str(entry["wi"]): float(entry["at"])
        for entry in record.get(RETURNED_KEY, [])
        if isinstance(entry, dict) and isinstance(entry.get("wi"), str) and isinstance(entry.get("at"), (int, float))
    }


def held_wis(record: dict[str, typing.Any]) -> set[str]:
    # 回収には再着手の履歴の確認も要るため、返却の印だけで取り込み済みにはしない。 pyfltr: allow-comment(判断の理由)
    return set(allocation(dict(record))["remaining_wis"]) - returned_at(record).keys()


def record_returns(names: set[str], at: float) -> list[str]:
    failures: list[str] = []
    recorded: list[str] = []
    for row in list_resources()["records"]:
        matched = names & set(allocation(dict(row["record"]))["lane_wis"])
        if not matched:
            continue
        path = pathlib.Path(row["record_path"])
        try:
            with lane_locked(path, operation="WIの差し戻しの記録", blocking=False):
                record = json.loads(path.read_text(encoding="utf-8"))
                returned = names & set(allocation(dict(record))["lane_wis"])
                if not returned:
                    continue
                kept = [entry for entry in record.get(RETURNED_KEY, []) if entry.get("wi") not in returned]
                record[RETURNED_KEY] = [*kept, *({"wi": name, "at": at} for name in sorted(returned))]
                save(path, record)
            recorded.append(str(record.get("lane")))
        except _LaneBusy as error:
            failures.append(f"{error.reason}（{'、'.join(sorted(matched))}）")
        except (OSError, ValueError) as error:
            failures.append(f"{path.stem}（{', '.join(sorted(matched))}）: {error}")
    if failures:
        raise ValueError("、".join(failures))
    return recorded


def list_resources() -> dict[str, typing.Any]:
    root = lanes_root()
    records: list[dict[str, typing.Any]] = []
    errors: list[dict[str, typing.Any]] = []
    for directory in sorted(root.iterdir()) if root.is_dir() else []:
        if not directory.is_dir():
            continue
        for path in sorted((*directory.glob("lane-*.json"), *directory.glob("improvement-lane-*.json"))):
            try:
                value = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(value, dict):
                    raise ValueError(Check.MISTAKE.explain("登録はJSONオブジェクトである必要がある"))
                prepare_outputs.compact(value)
                records.append({"record_path": str(path), "record": value})
            except FileNotFoundError:
                continue
            except (OSError, UnicodeError, ValueError) as error:
                errors.append({"record_path": str(path), "reason": str(error)})
    return {"records": records, "errors": errors}


def is_surplus(record: dict[str, typing.Any]) -> bool:
    return record.get("subscription_only") is not None


def remaining_wis(*, surplus_only: bool = False) -> frozenset[str]:
    """読める登録の全部（準備の途中を含む）で、まだ処置していないWI。 pyfltr: allow-comment(判断の理由)"""
    return frozenset(
        name
        for row in list_resources()["records"]
        if not surplus_only or is_surplus(row["record"])
        for name in held_wis(row["record"])
    )


def lane_wis() -> dict[str, frozenset[str]] | None:
    """準備を終えたレーンごとの、まだ処置していないWI。差し戻したWIは、別のレーンへ割り当てられるように含めない。
    pyfltr: allow-comment(判断の理由)
    """
    try:
        registrations = list_resources()
        if registrations["errors"]:
            return None
        return {
            f"{row['record_path']}:{row['record'].get('created_at', '')}": frozenset(held_wis(row["record"]))
            for row in registrations["records"]
            if row["record"].get("ready") is True and not allocation(dict(row["record"]))["integrated"]
        }
    except OSError, ValueError, AttributeError, TypeError:
        return None
