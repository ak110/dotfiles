import hashlib
import json
from pathlib import Path

import ci_copy_diagnostic
import pytest


def _log(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("stage=install token=example-install-value", encoding="utf-8")


def _assert_logs(directory: Path, expected: set[str]) -> None:
    assert {file.relative_to(directory).as_posix() for file in directory.rglob("*") if file.is_file()} == expected
    for relative in expected:
        saved = (directory / relative).read_text(encoding="utf-8")
        assert "stage=install" in saved and "[REDACTED]" in saved and "example-install-value" not in saved


@pytest.mark.parametrize("windows", [False, True])
def test_runner_and_upgrade_diagnostics(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, windows: bool) -> None:
    local = tmp_path / "local"
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    linux = Path.home() / ".local/state/agent-toolkit"
    for state in (linux, local / "agent-toolkit"):
        for name in (
            "install.log.1",
            "sync-report.json",
            "services/agents-server/a.log",
            "services/agents-server-2/b.log",
            "data.json",
        ):
            _log(state / name)
    root = tmp_path / "update-dotfiles-upgrade-1"
    for name in ("first.log", "first.log.1", "attempt-2/last.log.2", "other/run.log"):
        _log(root / "initial-apply" / name)
    logs = {"install.log", "services/agents-server-1/stderr.log.1", "sync-report.json"}
    states = ("home/AppData/Local/agent-toolkit", "home/.local/state/agent-toolkit")
    for relative in states:
        for log in logs | {"other.json", "services/other/log.log"}:
            _log(root / relative / log)
    downloads = ("home/AppData/Local/mise/downloads", "home/.local/share/mise/downloads")
    data = bytes(range(256)) + b"tail"
    for relative in downloads:
        source = root / relative / "tool/archive"
        source.parent.mkdir(parents=True)
        source.write_bytes(data)

    ci_copy_diagnostic.collect(tmp_path, windows=windows)

    if windows:
        assert not (tmp_path / "linux-diagnostics").exists()
        _assert_logs(
            tmp_path / "windows-diagnostics",
            {"install.log.1", "sync-report.json", "services/agents-server/a.log", "services/agents-server-2/b.log"},
        )
    else:
        assert not (tmp_path / "windows-diagnostics").exists()
        _assert_logs(
            tmp_path / "linux-diagnostics",
            {
                "install-state/install.log.1",
                "install-services/a.log",
                f"{root.name}/initial-apply/first.log",
                f"{root.name}/initial-apply/attempt-2/last.log.2",
            },
        )
    upgrade = tmp_path / "upgrade-diagnostics" / root.name
    for relative in states:
        _assert_logs(upgrade / relative, logs)
    expected = {"path": str(Path("tool/archive")), "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
    if windows:
        expected["head_hex"] = data[:256].hex()
    for relative in downloads:
        report = upgrade / relative / "mise-downloads.jsonl"
        assert json.loads(report.read_text(encoding="utf-8")) == expected
        assert list(report.parent.iterdir()) == [report]


def test_skips_links_and_continues_after_copy_error(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    state = Path.home() / ".local/state/agent-toolkit"
    _log(state / "blocked.log")
    (tmp_path / "linux-diagnostics/install-state/blocked.log").mkdir(parents=True)
    services = state / "services/agents-server"
    _log(services / "kept.log")
    (services / "link.log").symlink_to(state / "blocked.log")
    root = tmp_path / "update-dotfiles-upgrade-1"
    root.mkdir()
    (root / "initial-apply").symlink_to(services, target_is_directory=True)
    downloads = root / "home/.local/share/mise/downloads"
    downloads.mkdir(parents=True)
    (downloads / "linked").symlink_to(services, target_is_directory=True)
    (downloads / "archive").symlink_to(state / "blocked.log")

    ci_copy_diagnostic.collect(tmp_path, windows=False)

    warnings = capsys.readouterr().out
    assert "::warning::" in warnings and "blocked.log" in warnings
    _assert_logs(tmp_path / "linux-diagnostics", {"install-services/kept.log"})
    assert not (tmp_path / "upgrade-diagnostics").exists()
