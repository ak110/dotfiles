import pathlib

from agent_toolkit._agents_server import agents_wait, shared_layout
from agent_toolkit._common.file_lock import acquire_lock, release_lock
from agent_toolkit._testing.agents_wait_support import _write_own_status


def _wait_lock_path(tmp_path: pathlib.Path) -> pathlib.Path:
    return shared_layout.status_directory("root-session", tmp_path) / "wait-locks" / "root.json.lock"


def _wait_while_owner_is_locked(tmp_path: pathlib.Path, own_session_id: str) -> int:
    """別実行が同じ書込主体の待機所有権を保持する状態で待機を発行する。"""
    _write_own_status(shared_layout.results_directory("root-session", tmp_path), [{"session_id": own_session_id}])
    lock_path = _wait_lock_path(tmp_path)
    lock_path.parent.mkdir(parents=True)
    with lock_path.open("a+b") as lock_file:
        acquire_lock(lock_file, blocking=False)
        try:
            return agents_wait.wait_for_result(
                environment={"CLAUDE_CODE_SESSION_ID": "root-session"},
                state_root=tmp_path,
            )
        finally:
            release_lock(lock_file)
