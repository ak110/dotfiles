from __future__ import annotations

import datetime
import logging
import os
import pathlib
import shutil
import tempfile
from collections.abc import Callable

from agent_toolkit._agents_server import compaction_metrics, logging_config
from agent_toolkit._agents_server.shared_layout import (
    RESERVED_DIRECTORY_NAMES,
    aliases_directory,
    result_session_id,
    status_directory,
    valid_session_id,
)
from agent_toolkit._common import json_file, registry_index, session_registry, unused_locks
from agent_toolkit._common import state_paths as _state_paths
lazy from agent_toolkit._atk import lane_records

STALE_SHARED_STATE_SECONDS = 7 * 24 * 60 * 60


def sweep_stale_shared_state(
    *,
    keep_root_session_id: str | None,
    state_root: pathlib.Path | None = None,
    now: float | None = None,
    instance_max_bytes: int = logging_config.INSTANCE_DIRECTORY_MAX_BYTES,
) -> None:
    root = _state_paths.state_dir() if state_root is None else state_root
    cutoff = datetime.datetime.now(datetime.UTC).timestamp() if now is None else now
    cutoff -= STALE_SHARED_STATE_SECONDS
    base = root / "agents-server"
    pending: set[str] | None = None
    try:
        entries = tuple(base.iterdir())
    except OSError:
        entries = ()
    for directory in entries:
        if (
            not directory.is_dir()
            or directory.name in RESERVED_DIRECTORY_NAMES
            or directory.name == keep_root_session_id
            or not valid_session_id(directory.name)
        ):
            continue
        try:
            files = files_under(directory)
            if any(
                path.parent == directory / "results"
                and (result_session_id(path) is not None or _result_lock_session_id(path.name) is not None)
                for path in files
            ):
                continue
            latest = max((path.stat().st_mtime for path in files), default=directory.stat().st_mtime)
            if latest < cutoff:
                if pending is None:
                    pending = registry_index.pending_session_ids(root)
                if any(
                    session_registry.resolve(identifier, state_root=root).owner_root_session_id == directory.name
                    for identifier in pending
                ):
                    continue
                shutil.rmtree(directory)
        except OSError as exc:
            _LOG.warning(
                "古いルートの状態を回収できませんでした: path=%s error=%s。"
                "次の操作: ルート状態の使用状況と書込権限を確認し、使用中なら保持する。"
                "次の掃引でも再試行するため、解消できなくても作業を続けてよい。",
                directory,
                exc,
            )
    for path in session_registry.registry_directory(root).glob("*.json"):
        if not valid_session_id(path.stem):
            continue
        try:
            with session_registry.registry_lock(path.stem, state_root=root):
                if path.is_file() and path.stat().st_mtime < cutoff:
                    if pending is None:
                        pending = registry_index.pending_session_ids(root)
                    if path.stem not in pending:
                        path.unlink()
        except OSError as exc:
            _LOG.warning(
                "期限切れ登録簿を回収できませんでした: path=%s error=%s。"
                "次の操作: 対象の使用状況と書込権限を確認し、使用中なら保持する。"
                "次の掃引でも再試行するため、解消できなくても作業を続けてよい。",
                path,
                exc,
            )
    _sweep_unused_registry_locks(root, cutoff)
    _sweep_unused_result_locks(base, root, cutoff)
    _sweep_dangling_aliases(root)
    _sweep_stale_files(
        session_registry.registry_directory(root),
        cutoff,
        keep=lambda path: path.suffix == ".json" and valid_session_id(path.stem),
    )
    # 2026年12月まで、起動のたびに一時領域へ作り、ランチャーが強制終了されると残したファイル。
    # pyfltr: allow-comment(判断の理由)
    _sweep_stale_files(
        pathlib.Path(tempfile.gettempdir()),
        cutoff,
        keep=lambda path: not path.match("agent-toolkit-agents-server-launch-*.json"),
    )
    _sweep_stale_compaction(compaction_metrics.record_directory(root), cutoff)
    referenced = registry_index.recorded_server_instances(root) | _result_server_instances(base)
    logging_config.sweep_instance_diagnostics(
        state_root=root, cutoff=cutoff, referenced=referenced, max_total_bytes=instance_max_bytes
    )
    lane_records.sweep(root)


def _older_than(path: pathlib.Path, cutoff: float) -> bool:
    return path.stat().st_mtime < cutoff


def _sweep_unused_registry_locks(state_root: pathlib.Path, cutoff: float) -> None:
    """登録簿のない7日超の会話のロックを、待たずに取得できたときだけ消す。

    `wait-locks/`と`hosts/`は登録簿の有無で書き手の生存を判定できないため、この掃引の対象にしない。
    pyfltr: allow-comment(判断の理由)
    """
    registry = session_registry.registry_directory(state_root)
    try:
        locks = tuple((registry / ".locks").iterdir())
    except OSError:
        return
    for lock in locks:
        session_id = lock.name.removesuffix(".lock")
        if lock.name == session_id or not valid_session_id(session_id):
            continue
        record = registry / f"{session_id}.json"
        try:
            if _older_than(lock, cutoff) and not record.exists():
                unused_locks.remove_if_unused(
                    lock, unused=lambda record=record, lock=lock: _older_than(lock, cutoff) and not record.exists()
                )
        except OSError as exc:
            _log_unremovable_lock(lock, exc)


def _sweep_unused_result_locks(base: pathlib.Path, state_root: pathlib.Path, cutoff: float) -> None:
    """結果のロックは会話のディレクトリが動いていてもファイルごとに消す。

    結果の取り出しと公開は登録簿のロックで直列化しないため、結果も登録簿もないことを両方が起きない根拠とする。
    pyfltr: allow-comment(判断の理由)
    """
    registry = session_registry.registry_directory(state_root)
    try:
        roots = tuple(base.iterdir())
    except OSError:
        return
    for root in roots:
        if root.name in RESERVED_DIRECTORY_NAMES or not valid_session_id(root.name):
            continue
        results = root / "results"
        try:
            locks = tuple(results.iterdir()) if results.is_dir() else ()
        except OSError:
            continue
        for lock in locks:
            session_id = _result_lock_session_id(lock.name)
            if session_id is None:
                continue
            result = results / f"{session_id}.json"
            record = registry / f"{session_id}.json"

            def unused(result: pathlib.Path = result, record: pathlib.Path = record, lock: pathlib.Path = lock) -> bool:
                return _older_than(lock, cutoff) and not result.exists() and not record.exists()

            try:
                if lock.is_file() and unused():
                    unused_locks.remove_if_unused(lock, unused=unused)
            except OSError as exc:
                _log_unremovable_lock(lock, exc)


def _result_lock_session_id(name: str) -> str | None:
    if name.startswith(".") and name.endswith(".claim.lock"):
        identifier = name[1:].removesuffix(".claim.lock")
    elif name.endswith(".publish.lock") and not name.startswith("."):
        identifier = name.removesuffix(".publish.lock")
    else:
        return None
    return identifier if valid_session_id(identifier) else None


def _log_unremovable_lock(lock: pathlib.Path, exc: OSError) -> None:
    _LOG.warning(
        "使い終えたロックを回収できませんでした: path=%s error=%s。"
        "次の操作: ロックの使用状況と書込権限を確認し、使用中なら保持する。"
        "次の掃引でも再試行するため、解消できなくても作業を続けてよい。",
        lock,
        exc,
    )


def files_under(directory: pathlib.Path) -> tuple[pathlib.Path, ...]:
    """`Path.glob`・`Path.rglob`と既定の`os.walk`は列挙の権限エラーを空の結果にするため、保持の判定には使わない。
    pyfltr: allow-comment(外部制約)
    """

    def fail(error: OSError) -> None:
        if not isinstance(error, FileNotFoundError):
            raise error

    return tuple(
        pathlib.Path(parent, name) for parent, _directories, names in os.walk(directory, onerror=fail) for name in names
    )


def _sweep_dangling_aliases(state_root: pathlib.Path) -> None:
    try:
        paths = tuple(aliases_directory(state_root).glob("*.json"))
    except OSError:
        return
    for path in paths:
        try:
            target = (json_file.read_object(path) or {}).get("root_session_id")
            if isinstance(target, str) and valid_session_id(target) and not status_directory(target, state_root).is_dir():
                path.unlink(missing_ok=True)
        except OSError as exc:
            _LOG.warning(
                "参照先のない別名を回収できませんでした: path=%s error=%s。"
                "次の操作: ファイルの使用状況と書込権限を確認する。次回の回収でも削除を試みる。",
                path,
                exc,
            )


def _result_server_instances(base: pathlib.Path) -> set[str]:
    instances: set[str] = set()
    try:
        paths = tuple(base.glob("*/results/*.json"))
    except OSError:
        return instances
    for path in paths:
        error = (json_file.read_object(path) or {}).get("error")
        diagnostics = error.get("diagnostics") if isinstance(error, dict) else None
        instance = diagnostics.get("server_instance") if isinstance(diagnostics, dict) else None
        if isinstance(instance, str) and instance:
            instances.add(instance)
    return instances


def _sweep_stale_files(directory: pathlib.Path, cutoff: float, *, keep: Callable[[pathlib.Path], bool] | None = None) -> None:
    try:
        paths = tuple(directory.iterdir())
    except OSError:
        return
    for path in paths:
        try:
            if path.is_file() and path.stat().st_mtime < cutoff and (keep is None or not keep(path)):
                path.unlink()
        except OSError as exc:
            _LOG.warning(
                "期限切れ共有状態を回収できませんでした: path=%s error=%s。"
                "次の操作: 共有状態ファイルの使用状況と書込権限を確認し、使用中なら保持する。"
                "次の掃引でも再試行するため、解消できなくても作業を続けてよい。",
                path,
                exc,
            )


def _sweep_stale_compaction(directory: pathlib.Path, cutoff: float) -> None:
    try:
        paths = tuple(directory.iterdir())
    except OSError:
        return
    records = {
        path.with_name(path.name.removesuffix(".lock")) if path.name.endswith(".jsonl.lock") else path
        for path in paths
        if path.name.endswith((".jsonl", ".jsonl.lock"))
    }
    for record in records:
        lock = record.with_name(f"{record.name}.lock")
        try:
            members = [path for path in (record, lock) if path.exists()]
            if members and max(path.stat().st_mtime for path in members) < cutoff:
                if lock not in members:
                    lock.touch(exist_ok=False)

                def retire(
                    record: pathlib.Path = record, lock: pathlib.Path = lock, created: bool = lock not in members
                ) -> bool:
                    if not created and not _older_than(lock, cutoff):
                        return False
                    try:
                        if not _older_than(record, cutoff):
                            return False
                        record.unlink()
                    except FileNotFoundError:
                        pass
                    return True

                unused_locks.remove_if_unused(lock, unused=retire)
        except OSError as exc:
            _LOG.warning(
                "期限切れコンパクション記録を回収できませんでした: path=%s error=%s。"
                "次の操作: コンパクション記録と対応するロックの使用状況と書込権限を確認し、使用中なら保持する。"
                "次の掃引でも再試行するため、解消できなくても作業を続けてよい。",
                record,
                exc,
            )


_LOG = logging.getLogger("agent-toolkit.agents-server.status-file")
