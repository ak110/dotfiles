from __future__ import annotations

import hashlib
import json
import os
import pathlib
import stat

import pytest

from agent_toolkit._atk import managed_temp
from agent_toolkit._atk.managed_temp import paths, sweep, work_dir

pytestmark = pytest.mark.windows


def _legacy_reference(session_id: str, target: pathlib.Path) -> pathlib.Path:
    reference = paths.state_root() / ".sessions" / hashlib.sha256(session_id.encode()).hexdigest()
    reference.parent.mkdir(mode=0o700, exist_ok=True)
    reference.write_text(json.dumps({"path": str(target), "session_id": session_id}), encoding="utf-8")
    return reference


def _tree(root: pathlib.Path) -> list[str]:
    return sorted(str(path.relative_to(root)) for path in root.rglob("*")) if root.exists() else []


def test_new_session_resolves_deterministic_area_without_legacy_state() -> None:
    """同じ会話は同じ決定的パスへ解決し、登録簿・marker・参照・ロックを作成しない。"""
    assert managed_temp.find_session_temp("session-a") is None
    first = managed_temp.resolve_session_temp("session-a")
    digest = hashlib.sha256(b"session-a").hexdigest()[:16]
    assert first == managed_temp.temp_root_path() / f"session-{digest}"
    assert managed_temp.resolve_session_temp("session-a") == first
    assert managed_temp.find_session_temp("session-a") == first
    assert managed_temp.session_temp_path("session-a") == first
    assert managed_temp.resolve_session_temp("session-b") != first
    if os.name == "posix":
        assert stat.S_IMODE(first.stat().st_mode) == 0o700
    assert not list(first.iterdir())
    assert _tree(paths.state_root_path()) == []


def test_legacy_reference_is_reused_read_only() -> None:
    legacy = managed_temp.temp_root_path() / "session-legacyab"
    paths.temp_root()
    legacy.mkdir(mode=0o700)
    reference = _legacy_reference("old-session", legacy)
    before = reference.read_bytes()
    assert managed_temp.resolve_session_temp("old-session") == legacy
    assert managed_temp.find_session_temp("old-session") == legacy
    assert reference.read_bytes() == before
    assert not managed_temp.session_temp_path("old-session").exists()


@pytest.mark.parametrize("kind", ["missing", "outside", "nested", "link"])
def test_unusable_legacy_reference_falls_back_to_deterministic_area(kind: str, tmp_path: pathlib.Path) -> None:
    root = paths.temp_root()
    target = {
        "missing": root / "session-missing1",
        "outside": tmp_path / "outside",
        "nested": root / "parent" / "child",
        "link": root / "session-link0001",
    }[kind]
    if kind == "outside":
        target.mkdir()
    elif kind == "nested":
        target.mkdir(parents=True)
    elif kind == "link":
        (tmp_path / "linked").mkdir()
        target.symlink_to(tmp_path / "linked", target_is_directory=True)
    _legacy_reference("fallback-session", target)
    assert managed_temp.resolve_session_temp("fallback-session") == managed_temp.session_temp_path("fallback-session")


def test_output_temp_is_child_of_session_area(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "output-session")
    child = managed_temp.create_output_temp("atk-output")
    assert child.parent == managed_temp.session_temp_path("output-session")
    assert child.name.startswith("atk-output-")
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
    standalone = managed_temp.create_output_temp("atk-output")
    assert standalone.parent == managed_temp.temp_root_path()


def test_create_rejects_invalid_prefix_and_outside_session_root(tmp_path: pathlib.Path) -> None:
    with pytest.raises(managed_temp.ManagedTempError, match="prefix"):
        managed_temp.create_managed_temp("Bad_Prefix")
    with pytest.raises(managed_temp.ManagedTempError, match="一時rootの配下ではない"):
        managed_temp.create_session_temp("work", tmp_path)
    created = managed_temp.create_managed_temp("work")
    assert created.parent == managed_temp.temp_root_path()
    assert not list(created.iterdir())


@pytest.mark.parametrize("target", ["outside", "nonempty", "link", "output", "experiment", "pytest", "handoff"])
def test_work_dir_rejects_other_directories_and_evidence(
    target: str, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.setenv("CODEX_THREAD_ID", "work-dir")
    session = managed_temp.resolve_session_temp("work-dir")
    other = tmp_path / "other"
    other.mkdir(mode=0o700)
    directory = {
        "outside": other,
        "nonempty": session / "work",
        "link": session / "link",
        "output": session / "ATK-output-proof",
        "experiment": session / "quality-experiment",
        "pytest": session / "pytest-verification-proof",
        "handoff": session / "handoff-copy",
    }[target]
    if target == "link":
        directory.symlink_to(other, target_is_directory=True)
    elif target != "outside":
        directory.mkdir(mode=0o700)
    if target == "nonempty":
        (directory / "keep.txt").write_text("keep", encoding="ascii")
    with pytest.raises(SystemExit) as failure:
        work_dir.main([str(directory), "--owner-pid", str(os.getppid())])
    assert failure.value.code == 2
    assert "作業用ディレクトリをマークできない" in capsys.readouterr().err
    assert not (directory / sweep.WORK_OWNER_FILE).exists()
