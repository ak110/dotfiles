"""終了を確かめた会話の領域を、日次の掃引が最終更新から1日で回収する判定の試験。  pyfltr: allow-comment"""

from __future__ import annotations

import datetime
import json
import os
import pathlib
import subprocess
import sys
from types import SimpleNamespace

import pytest

from agent_toolkit._atk import managed_temp
from agent_toolkit._atk.managed_temp import finished_sessions, resources, sweep
from agent_toolkit._atk.managed_temp.sweep_test_support import _NOW, _age
from agent_toolkit._atk.managed_temp.sweep_test_support import _default_free_ratio as _default_free_ratio
from agent_toolkit._atk.wi import frontmatter as wi_frontmatter
from agent_toolkit._atk.wi import lease as wi_lease
from agent_toolkit._common import process_identity, registry_index, session_registry
from agent_toolkit._testing.git_repository import init_repository, run_git

pytestmark = pytest.mark.windows


@pytest.fixture(name="dead_token")
def _dead_token() -> str:
    with subprocess.Popen([sys.executable, "-c", "pass"]) as process:
        process.wait(timeout=10)
    return str(process.pid)


@pytest.fixture(autouse=True)
def _quiet_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sweep, "_disk_usage", lambda _root: SimpleNamespace(total=100, free=90))
    monkeypatch.setattr(resources, "process_references", lambda: [])


def _session(session_id: str, *, owner: str | None) -> pathlib.Path:
    area = managed_temp.resolve_session_temp(session_id)
    if owner is not None:
        (area / sweep.OWNER_FILE).write_text(owner, encoding="ascii")
    (area / "work").mkdir()
    (area / "work" / "copy.bin").write_text("x", encoding="utf-8")
    (area / "bundle.git").write_text("x", encoding="utf-8")
    return area


def _register(session_id: str, *, state: str, launcher: str | None = None) -> None:
    payload: dict[str, object] = {"session_id": session_id, "updated_at": "2026-10-20T00:00:00+00:00"}
    if state == "released":
        payload.update(version=3, released_reason="retention_expired")
    else:
        identity = process_identity.ProcessIdentity.of(os.getpid())
        assert identity is not None
        payload.update(
            version=2,
            terminal=state == "terminal",
            engine="codex",
            cwd=os.getcwd(),
            model=None,
            effort=None,
            model_type=None,
            launch_kind="delegate",
            turn_seq=1,
            status="completed" if state == "terminal" else "running",
            processes=[session_registry.process_payload(identity)],
        )
    if launcher is not None:
        payload[session_registry.LAUNCHER_KEY] = launcher
    directory = session_registry.registry_directory()
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{session_id}.json").write_text(json.dumps(payload), encoding="utf-8")
    expected = {
        "terminal": session_registry.Resolution.TERMINAL,
        "released": session_registry.Resolution.RELEASED,
        "running": session_registry.Resolution.RUNNING,
    }[state]
    assert session_registry.resolve(session_id).state is expected


def _lease(session_id: str, *, legacy: bool = False) -> None:
    notes = pathlib.Path(os.environ["AGENT_TOOLKIT_PRIVATE_NOTES"])
    entry = notes / "2026" / "10" / "20261025-000000-001.md"
    entry.parent.mkdir(parents=True, exist_ok=True)
    acquired = _NOW - datetime.timedelta(hours=1)
    if legacy:
        held = wi_lease.Lease("lease-id", "host", session_id, True, True, acquired, acquired + wi_lease.LEGACY_TTL)
        metadata = {"type": "awi", "state": "processing", wi_lease.LEGACY_KEY: held.to_frontmatter()}
    else:
        owner = wi_lease.Owner("owner-id", "host", wi_lease.Kind.DELEGATE, session_id, None, acquired)
        metadata = {"type": "awi", "state": "processing", wi_lease.KEY: owner.to_frontmatter()}
    entry.write_text(wi_frontmatter.serialize_frontmatter(metadata, "# 処理中\n"), encoding="utf-8")
    assert finished_sessions.processing_sessions(notes) == {session_id}


def _sweep() -> list[pathlib.Path]:
    result = managed_temp.sweep_managed_temp(now=_NOW, force=True)
    assert not result.failed
    return result.deleted


@pytest.mark.parametrize("case", ["owner-exited", "terminal", "released", "terminal-live-owner", "unconfirmed-ancestor"])
def test_finished_session_is_reclaimed_after_one_day(case: str, dead_token: str) -> None:
    owner = {"owner-exited": dead_token, "terminal-live-owner": sweep.owner_token()}.get(case)
    area = _session("finished", owner=owner)
    if case in {"terminal", "terminal-live-owner", "unconfirmed-ancestor"}:
        _register("finished", state="terminal", launcher="parent" if case == "unconfirmed-ancestor" else None)
    elif case == "released":
        _register("finished", state="released")
    if case == "unconfirmed-ancestor":
        _register("parent", state="released")
    _age(area, 2)

    assert area in _sweep()
    assert not area.exists()


@pytest.mark.parametrize(
    "case",
    ["live-owner", "recent", "pending", "live-ancestor", "leased", "legacy-leased", "registry-running", "undetermined"],
)
def test_session_outside_early_reclaim_is_kept(case: str, dead_token: str, monkeypatch: pytest.MonkeyPatch) -> None:
    owner = {"live-owner": sweep.owner_token(), "undetermined": None}.get(case, dead_token)
    area = _session("kept", owner=owner)
    if case == "pending":
        monkeypatch.setattr(registry_index, "pending_session_ids", lambda: {"kept"})
    elif case == "live-ancestor":
        _register("kept", state="terminal", launcher="parent")
        # 委譲元の登録簿は解放済みでも、領域の`.owner-process`で生存を確かめられる。  # pyfltr: allow-comment
        _register("parent", state="released")
        _session("parent", owner=sweep.owner_token())
    elif case in {"leased", "legacy-leased"}:
        _lease("kept", legacy=case == "legacy-leased")
    elif case == "registry-running":
        _register("kept", state="running")
    _age(area, 0.5 if case == "recent" else 2)
    if case == "live-ancestor":
        _age(managed_temp.resolve_session_temp("parent"), 0.5)

    assert area not in _sweep()
    assert (area / "work" / "copy.bin").is_file()


def test_undetermined_session_is_reclaimed_after_seven_days() -> None:
    area = _session("undetermined", owner=None)
    _age(area, 8)

    assert area in _sweep()


def test_finished_session_keeps_registered_worktree_and_reclaims_siblings(tmp_path: pathlib.Path, dead_token: str) -> None:
    repo = init_repository(tmp_path / "repo", initial_branch="main", commit_message="base")
    area = _session("finished-worktree", owner=dead_token)
    worktree = area / "trial"
    run_git(repo, "worktree", "add", "--detach", str(worktree))
    (worktree / "dirty").write_text("keep", encoding="utf-8")
    _age(area, 2)

    deleted = _sweep()

    assert area / "work" in deleted and area / "bundle.git" in deleted
    assert (worktree / "dirty").is_file()
