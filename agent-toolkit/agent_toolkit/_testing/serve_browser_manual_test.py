from pathlib import Path

import pytest

from agent_toolkit import atk
from agent_toolkit._atk import config_settings
from agent_toolkit._testing import serve_browser_manual


def test_manual_atk_requires_cli_directory(tmp_path: Path) -> None:
    root = tmp_path / "empty"
    root.mkdir()
    argv = ["atk", str(root), "--", "wi", "list"]
    with pytest.raises(SystemExit, match="2"):
        serve_browser_manual._manual_browser_main(argv)
    assert not list(root.iterdir())
    (root / ".manual-cli").touch()
    with pytest.raises(SystemExit, match="2"):
        serve_browser_manual._manual_browser_main(argv)
    assert not (root / "private-notes").exists()


def test_another_checkout_is_not_served_as_the_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """作業ツリーと別の版（導入済みの版など）を、作業ツリーの画面として配信しない。  pyfltr: allow-comment"""
    (tmp_path / "agent-toolkit" / "agent_toolkit").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    (root := tmp_path / "empty").mkdir()
    with pytest.raises(SystemExit, match="2"):
        serve_browser_manual._manual_browser_main(["fixture", str(root)])
    assert "env -u PYTHONPATH" in capsys.readouterr().err
    assert not list(root.iterdir())


def test_manual_cli_registers_repositories_and_reuses_notes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(atk, "main", calls.append)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    child = [str(tmp_path), "--isolated-child"]
    assert serve_browser_manual._manual_browser_main(["cli", *child]) == 0
    assert calls[0][0] == "serve"
    notes = tmp_path / "private-notes" / "2026" / "10"
    repo = "example.test/team/alpha"
    assert repo in config_settings.repository_settings(check_paths=True)
    assert f"target_repo: {repo}" in (notes / "awi.md").read_text(encoding="utf-8")
    (notes / "unknown.md").unlink()
    command = ["wi", "list", "--state=processable", "--selection-candidates", "--configured-repos", "--skip-pull"]
    assert serve_browser_manual._manual_browser_main(["atk", *child, "--", *command]) == 0
    assert calls[1] == command
    assert not (notes / "unknown.md").exists()
    assert (notes / "invalid.md").is_file()
