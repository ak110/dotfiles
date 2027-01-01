"""会話の終了を契機に1日1回動く、期限を過ぎた記録の回収。

agents_serverは担当の会話を閉じる時に`claude`の子孫を全て止めるため、数秒かかる回収をフックの中で動かすと、
着手の記録だけを残して途中で止まる。
そこで、会話のプロセスの子孫でない独立したプロセスで動かす。
切り離す途中に子孫として数えられると止められることがあり、その時は1時間後からの会話の終了でやり直す。 pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import pathlib
import re
import sys
import time
from collections.abc import Callable, Generator
from typing import NamedTuple

lazy import filelock

from agent_toolkit._common import file_lock, host_homes, json_file, state_paths
from agent_toolkit._common.atomic_file import atomic_write
lazy from agent_toolkit._agents_server import logging_config, shared_roots, shared_sweep, steward
lazy from agent_toolkit._atk import agents_exit_session, ci_expiry, git_sync_lock, lane_worker_locks, plans_checkout
lazy from agent_toolkit._atk.managed_temp import finished_sessions
lazy from agent_toolkit._common import session_activity, session_state, unused_locks

_LOG = logging.getLogger("agent-toolkit.agents-server.expiry-sweep")
INTERVAL_SECONDS = 24 * 60 * 60
RETRY_SECONDS = 60 * 60
_RUNNING_SECONDS = 5 * 60


class Record(NamedTuple):
    started: float
    finished: bool
    unfinished_since: float
    error: str


def _path() -> pathlib.Path:
    return state_paths.state_dir() / "sweeps" / "session-end.json"


def read() -> Record | None:
    value = json_file.read_object(_path())
    try:
        return None if value is None else Record(**value)
    except TypeError:
        return None


def _write(record: Record) -> None:
    atomic_write(_path(), json.dumps(record._asdict(), ensure_ascii=False) + "\n")


@contextlib.contextmanager
def _locked() -> Generator[None]:
    path = _path().with_suffix(".lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        file_lock.acquire_lock(handle)
        try:
            yield
        finally:
            file_lock.release_lock(handle)


def launch(session_id: str | None) -> bool:
    """同時に終わった会話がそろって始めないよう、始める前に記録する。 pyfltr: allow-comment(判断の理由)"""
    with _locked():
        now = time.time()
        previous = read()
        if previous is not None:
            interval = INTERVAL_SECONDS if previous.finished else RETRY_SECONDS
            if 0 <= now - previous.started < interval:
                return False
        since = now if previous is None or previous.finished else previous.unfinished_since
        _write(Record(now, False, since, ""))
    environment = {
        name: value for name in (host_homes.CLAUDE_CONFIG_DIR_ENV, host_homes.CODEX_HOME_ENV) if (value := os.environ.get(name))
    }
    steward.spawn("expiry_sweep", *([session_id] if session_id else []), extra_environment=environment)
    return True


def overdue(now: float) -> Record | None:
    """中断は1時間ごとにやり直すため、1日たっても終わらない時だけ返す。 pyfltr: allow-comment(判断の理由)"""
    record = read()
    if record is None or record.finished or now - record.unfinished_since < INTERVAL_SECONDS:
        return None
    return record if record.error or now - record.started >= _RUNNING_SECONDS else None


def sweep(session_id: str | None) -> bool:
    own = read()
    steps: tuple[Callable[[], object], ...] = (
        lambda: shared_sweep.sweep_stale_shared_state(
            keep_root_session_id=shared_roots.resolve_conversation_root_session_id({"CLAUDE_CODE_SESSION_ID": session_id})
            if session_id
            else None
        ),
        lambda: session_state.sweep_stale_states(
            keep_session_id=session_id, protected_sessions=finished_sessions.protected_state_sessions
        ),
        session_activity.sweep_exited_records,
        lambda: agents_exit_session.sweep_function_hook_files(keep_session_id=session_id),
        lambda: _sweep_nested_launch_caches(time.time()),
        lambda: _sweep_review_locks(time.time() - shared_sweep.STALE_SHARED_STATE_SECONDS),
        lambda: lane_worker_locks.sweep(time.time() - shared_sweep.STALE_SHARED_STATE_SECONDS),
        lambda: git_sync_lock.sweep(time.time() - shared_sweep.STALE_SHARED_STATE_SECONDS),
        lambda: plans_checkout.sweep_checkouts(time.time() - shared_sweep.STALE_SHARED_STATE_SECONDS),
        lambda: ci_expiry.sweep(time.time()),
    )
    errors = []
    for step in steps:
        try:
            step()
        except filelock.Timeout as error:
            _LOG.info("ほかのプロセスが使用中の記録の回収を見送った。1時間たった後の会話の終了でやり直す: %s", error)
            errors.append(f"{type(error).__name__}: {error}")
        except Exception as error:  # noqa: BLE001 -- 1つの失敗で残りの回収を止めない
            _LOG.exception("期限を過ぎた記録の回収の一部が失敗した。次の会話の終了でやり直す")
            errors.append(f"{type(error).__name__}: {error}")
    with _locked():
        if own is not None and read() == own:
            _write(own._replace(finished=not errors, error="; ".join(errors)))
    return not errors


def _sweep_nested_launch_caches(now: float) -> None:
    cutoff = now - session_state.STALE_STATE_MAX_AGE_SECONDS
    for path in state_paths.nested_launch_cache_directory().glob("*.json"):
        with contextlib.suppress(OSError):
            if path.stat().st_mtime < cutoff:
                path.unlink()


def _sweep_review_locks(cutoff: float) -> None:
    root = state_paths.lock_dir() / "review-table"
    if root.is_symlink() or root.is_junction():
        return
    for lock in root.glob("*.lock"):
        with contextlib.suppress(OSError):
            if re.fullmatch(r"[0-9a-f]{32}\.lock", lock.name) and lock.stat().st_mtime < cutoff:
                unused_locks.remove_if_unused(lock, unused=lambda lock=lock: lock.stat().st_mtime < cutoff)


def main() -> int:
    logging_config.configure_logging()
    return 0 if sweep(sys.argv[1] if len(sys.argv) > 1 else None) else 1


if __name__ == "__main__":
    sys.exit(main())
