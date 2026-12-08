import dataclasses
import json
import pathlib
import subprocess
import sys

import psutil
import pytest

from agent_toolkit._common import released_leftovers, session_registry
from agent_toolkit._common.process_identity import ProcessIdentity

pytestmark = pytest.mark.usefixtures("own_process_tree")


@pytest.fixture(name="spawn")
def _spawn():
    children: list[subprocess.Popen] = []

    def start() -> tuple[subprocess.Popen, ProcessIdentity]:
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
        children.append(child)
        return child, ProcessIdentity.capture(psutil.Process(child.pid))

    yield start
    for child in children:
        if child.poll() is None:
            child.kill()
        child.wait(10)


def _owner() -> ProcessIdentity:
    owner = session_registry.owner_process()
    assert owner is not None
    return owner


def _publish(session_id: str, cwd: pathlib.Path, cli: ProcessIdentity, state_root: pathlib.Path) -> None:
    session_registry.publish(
        session_id,
        state=session_registry.PublicationState.RESULT_COMPLETED,
        cwd=str(cwd),
        processes=(_owner(), cli),
        state_root=state_root,
    )


def _found(state_root: pathlib.Path) -> dict[str, list[released_leftovers.Leftover]]:
    result: dict[str, list[released_leftovers.Leftover]] = {}
    for leftover in released_leftovers.released_leftovers(state_root):
        result.setdefault(leftover.session_id, []).append(leftover)
    return result


_INSTANCE = "20261207T132949303460Z-1263174-fb907121"


def test_live_cli_of_explicitly_stopped_registry_is_not_reported(tmp_path, monkeypatch, spawn) -> None:
    monkeypatch.setattr(session_registry, "_OWNER_SERVER_INSTANCE", _INSTANCE)
    child, cli = spawn()
    _publish("expired", tmp_path, cli, tmp_path)
    assert session_registry.release("expired", reason="retention_expired", state_root=tmp_path)
    _publish("stopped", tmp_path, cli, tmp_path)
    assert session_registry.release("stopped", reason="stopped", state_root=tmp_path)
    assert set(_found(tmp_path)) == {"expired"}
    child.kill()
    child.wait(10)


@pytest.mark.parametrize("resume_info", [True, False])
def test_live_cli_of_released_registry_is_reported_with_its_location(tmp_path, monkeypatch, spawn, resume_info) -> None:
    """解放した登録の生きたCLIのpid・session・cwd・所有世代が出る。再開・引継ぎ情報が無くても同じ。  pyfltr: allow-comment"""
    monkeypatch.setattr(session_registry, "_OWNER_SERVER_INSTANCE", _INSTANCE)
    if not resume_info:
        original = session_registry.resolve

        def without_resume_info(*args, **kwargs):
            return dataclasses.replace(original(*args, **kwargs), resume_info=None, handoff_info=None)

        monkeypatch.setattr(session_registry, "resolve", without_resume_info)
    child, cli = spawn()
    workdir = tmp_path / "work"
    workdir.mkdir()
    _publish("released", workdir, cli, tmp_path)
    assert session_registry.release("released", reason="retention_expired", state_root=tmp_path)
    payload = json.loads((session_registry.registry_directory(tmp_path) / "released.json").read_text(encoding="utf-8"))
    assert not {"processes", "cwd"} & payload.keys()
    if not resume_info:
        assert not {"handoff_info", "claude_resume_info", "codex_resume_info", "resume_info"} & payload.keys()

    [leftover] = _found(tmp_path)["released"]
    assert (leftover.pid, leftover.cwd, leftover.server_instance, leftover.released_reason) == (
        child.pid,
        str(workdir),
        _INSTANCE,
        "retention_expired",
    )

    child.kill()
    child.wait(10)
    assert "released" not in _found(tmp_path)


def test_old_release_keeps_identity_only_in_resume_info(tmp_path, spawn) -> None:
    """識別情報の欄を持たない古い解放の登録も、再開情報に残る元の登録から照合する。  pyfltr: allow-comment"""
    child, cli = spawn()
    original = {
        "version": 2,
        "session_id": "old",
        "engine": "claude",
        "cwd": "/work/old",
        "processes": [_owner().payload(), cli.payload()],
    }
    path = session_registry.registry_directory(tmp_path) / "old.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "version": 3,
                "session_id": "old",
                "released_reason": "retention_expired",
                "updated_at": "2026-12-07T14:27:43+00:00",
                "server_instance": "20261207T132949303460Z-1263174-fb907121",
                "claude_resume_info": original,
            }
        ),
        encoding="utf-8",
    )
    [leftover] = _found(tmp_path)["old"]
    assert (leftover.pid, leftover.cwd, leftover.server_instance, leftover.released_at) == (
        child.pid,
        "/work/old",
        "20261207T132949303460Z-1263174-fb907121",
        "2026-12-07T14:27:43+00:00",
    )


def test_unreleased_reused_and_in_use_processes_are_not_reported(tmp_path, spawn) -> None:
    """完了だけの会話、pidが再利用された別プロセス、解放していない登録が使うプロセスは残りとしない。  pyfltr: allow-comment"""
    _completed_child, completed_cli = spawn()
    _publish("completed", tmp_path, completed_cli, tmp_path)

    _other_child, other = spawn()
    # 同じ親（このプロセス）が起動した別の子へpidが再利用された状態を、起動時刻と起動識別の違いで作る。  # pyfltr: allow-comment
    reused = ProcessIdentity(other.pid, other.create_time - 100.0, None if other.start_id is None else other.start_id + "0")
    _publish("reused", tmp_path, reused, tmp_path)
    assert session_registry.release("reused", reason="retention_expired", state_root=tmp_path)

    # 所有が別の世代へ移った実行中の委譲先が、同じCLIを解放していない登録で使い続ける。  # pyfltr: allow-comment
    _moved_child, moved_cli = spawn()
    _publish("released-before-move", tmp_path, moved_cli, tmp_path)
    assert session_registry.release("released-before-move", reason="retention_expired", state_root=tmp_path)
    session_registry.publish(
        "running",
        state=session_registry.PublicationState.PENDING_RUNNING,
        cwd=str(tmp_path),
        processes=(_owner(), moved_cli),
        state_root=tmp_path,
    )

    assert _found(tmp_path) == {}
