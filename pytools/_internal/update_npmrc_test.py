import logging
import subprocess
from pathlib import Path

import pytest

from pytools._internal import update_npmrc
from pytools._internal.update_npmrc import run


@pytest.fixture(name="pnpm_calls", autouse=True)
def _pnpm_calls(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    monkeypatch.setattr(update_npmrc.shutil, "which", _which_none)
    return []


def _which_none(name: str, **kwargs: object) -> None:
    del name, kwargs


def _install_pnpm(monkeypatch: pytest.MonkeyPatch, calls: list[list[str]], current: str) -> None:

    def which(name: str, **kwargs: object) -> str | None:
        del kwargs
        return "/opt/pnpm/bin/pnpm" if name == "pnpm" else None

    def run_subprocess(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        del kwargs
        calls.append(cmd)
        stdout = f"{current}\n" if cmd[1:3] == ["config", "get"] else ""
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

    monkeypatch.setattr(update_npmrc.shutil, "which", which)
    monkeypatch.setattr(update_npmrc.common, "run_subprocess", run_subprocess)


class TestUpdateNpmrc:
    def test_new_file_is_created(self, tmp_path: Path):
        path = tmp_path / ".npmrc"
        assert run(path).changed is True
        assert path.read_text(encoding="utf-8") == "min-release-age=1\n"

    def test_legacy_pnpm_key_is_replaced_by_npm_key(self, tmp_path: Path):
        path = tmp_path / ".npmrc"
        path.write_text("registry=https://example.com/\r\nminimum-release-age=1440\r\n", encoding="utf-8", newline="")
        assert run(path).changed is True
        assert path.read_text(encoding="utf-8") == "registry=https://example.com/\nmin-release-age=1\n"

    def test_existing_npm_value_is_replaced(self, tmp_path: Path):
        path = tmp_path / ".npmrc"
        path.write_text("min-release-age=7\nregistry=https://example.com/\n", encoding="utf-8")
        assert run(path).changed is True
        assert path.read_text(encoding="utf-8") == "min-release-age=1\nregistry=https://example.com/\n"

    def test_matching_line_is_noop(self, tmp_path: Path):
        path = tmp_path / ".npmrc"
        path.write_text("min-release-age=1\n", encoding="utf-8")
        mtime_before = path.stat().st_mtime_ns
        assert run(path).changed is False
        assert path.stat().st_mtime_ns == mtime_before

    def test_create_log_names_file_as_object(self, tmp_path: Path, caplog: pytest.LogCaptureFixture):
        path = tmp_path / ".npmrc"
        with caplog.at_level(logging.INFO, logger=update_npmrc.__name__):
            run(path)
        assert f"    {path} を作成し min-release-age=1 を設定しました" in caplog.messages

    def test_update_log_keeps_status_format(self, tmp_path: Path, caplog: pytest.LogCaptureFixture):
        path = tmp_path / ".npmrc"
        path.write_text("min-release-age=7\n", encoding="utf-8")
        with caplog.at_level(logging.INFO, logger=update_npmrc.__name__):
            run(path)
        assert f"    {path}: min-release-age=1 を設定しました" in caplog.messages
        assert not any("作成" in message for message in caplog.messages)

    def test_missing_trailing_newline(self, tmp_path: Path):
        path = tmp_path / ".npmrc"
        path.write_text("registry=https://example.com/", encoding="utf-8")
        assert run(path).changed is True
        assert path.read_text(encoding="utf-8").splitlines() == ["registry=https://example.com/", "min-release-age=1"]


class TestUpdatePnpmGlobal:
    def test_pnpm_unset_value_is_set(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pnpm_calls: list[list[str]]):
        path = tmp_path / ".npmrc"
        path.write_text("min-release-age=1\n", encoding="utf-8")
        _install_pnpm(monkeypatch, pnpm_calls, "undefined")
        assert update_npmrc.configure_pnpm().changed is True
        assert pnpm_calls[-1] == ["/opt/pnpm/bin/pnpm", "config", "set", "--location", "global", "minimum-release-age", "1440"]

    def test_pnpm_configured_value_is_noop(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pnpm_calls: list[list[str]]):
        path = tmp_path / ".npmrc"
        path.write_text("min-release-age=1\n", encoding="utf-8")
        _install_pnpm(monkeypatch, pnpm_calls, "1440")
        assert update_npmrc.configure_pnpm().changed is False
        assert [cmd[1:3] for cmd in pnpm_calls] == [["config", "get"]]


def test_npm_setup_does_not_use_pnpm_before_mise(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[list[str]] = []
    _install_pnpm(monkeypatch, calls, "undefined")

    result = run(tmp_path / ".npmrc")

    assert result.failure is None
    assert not calls


def test_mise_shim_without_node_is_treated_as_not_installed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(update_npmrc.shutil, "which", lambda _name: "/mise/shims/pnpm")
    monkeypatch.setattr(
        update_npmrc.common,
        "run_subprocess",
        lambda *_args, **_kwargs: subprocess.CompletedProcess([], 1, "", "mise ERROR No version is set for shim: pnpm"),
    )
    assert update_npmrc.configure_pnpm().failure is None


def test_npmrc_io_failure(tmp_path: Path) -> None:
    directory = tmp_path / ".npmrc"
    directory.mkdir()
    result = run(directory)
    assert not result.changed
    assert result.failure and ".npmrc" in result.failure
    assert result.next_action and "update-dotfiles" in result.next_action


@pytest.mark.parametrize("operation", ["get", "set"])
def test_pnpm_error_includes_both_streams(monkeypatch: pytest.MonkeyPatch, operation: str) -> None:
    monkeypatch.setattr(update_npmrc.shutil, "which", lambda _name: "pnpm")

    def fail(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, int(cmd[2] == operation), "details", "failed")

    monkeypatch.setattr(update_npmrc.common, "run_subprocess", fail)
    result = update_npmrc.configure_pnpm()
    assert result.failure and "stderr: failed / stdout: details" in result.failure


@pytest.mark.parametrize("initial, concurrent", [(None, b""), (b"", None), (b"fund=true\r\n", b"fund=true\n")])
def test_file_changed_after_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, initial: bytes | None, concurrent: bytes | None
) -> None:
    target = tmp_path / ".npmrc"
    if initial is not None:
        target.write_bytes(initial)
    read = update_npmrc.common.read_settings_text

    def read_then_edit(path: Path, *, newline: str | None = None) -> str | None:
        source = read(path, newline=newline)
        if concurrent is None:
            path.unlink()
        else:
            path.write_bytes(concurrent)
        return source

    monkeypatch.setattr(update_npmrc.common, "read_settings_text", read_then_edit)
    assert run(target).failure
    assert (target.read_bytes() if target.exists() else None) == concurrent
