import os
import subprocess
import typing
from pathlib import Path

import httpx
import pytest

from pytools._internal import setup_mise as _setup_mise
from pytools._internal import setup_mise_binary, setup_mise_common, setup_mise_tools
from pytools._internal.setup_mise_test_helpers import (
    _EXPECTED_ENV_OVERRIDES,
    _GCLOUD_PLUGIN_INSTALL,
    _WINGET_MISE,
    _WINGET_UPGRADE_ARGS,
    _CallRecord,
    _ls_response,
    _MiseSubprocessStub,
    _version_response,
)
from pytools._internal.setup_mise_test_helpers import _mise_stub as _mise_stub
from pytools._internal.setup_mise_test_helpers import _windows_env as _windows_env


class TestFindMiseBinary:
    def test_returns_path_entry_as_absolute_path(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
        mise_path = tmp_path / "bin" / "mise"
        monkeypatch.setattr(setup_mise_binary.shutil, "which", lambda _name: str(mise_path))

        assert setup_mise_binary.find_mise_binary() == mise_path

    def test_returns_linux_known_path(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
        mise_path = tmp_path / ".local" / "bin" / "mise"
        mise_path.parent.mkdir(parents=True)
        mise_path.write_bytes(b"mise")
        monkeypatch.setattr(setup_mise_binary.shutil, "which", lambda _name: None)
        monkeypatch.setattr(setup_mise_common, "is_windows", lambda: False)
        monkeypatch.setattr(_setup_mise.Path, "home", lambda: tmp_path)

        assert setup_mise_binary.find_mise_binary() == mise_path

    def test_returns_windows_known_path(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
        localappdata = tmp_path / "AppData" / "Local"
        mise_path = localappdata / "Microsoft" / "WinGet" / "Links" / "mise.exe"
        mise_path.parent.mkdir(parents=True)
        mise_path.write_bytes(b"mise")
        monkeypatch.setattr(setup_mise_binary.shutil, "which", lambda _name: None)
        monkeypatch.setattr(setup_mise_common, "is_windows", lambda: True)
        monkeypatch.setenv("LOCALAPPDATA", str(localappdata))

        assert setup_mise_binary.find_mise_binary() == mise_path

    def test_returns_none_when_not_found(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
        monkeypatch.setattr(setup_mise_binary.shutil, "which", lambda _name: None)
        monkeypatch.setattr(setup_mise_common, "is_windows", lambda: False)
        monkeypatch.setattr(_setup_mise.Path, "home", lambda: tmp_path)

        assert setup_mise_binary.find_mise_binary() is None


class TestRunMiseInstallation:
    def test_run_installs_mise_then_continues(self, monkeypatch: pytest.MonkeyPatch, mise_stub: _MiseSubprocessStub):
        binaries = iter((None, Path("/fake/mise")))
        monkeypatch.setattr(_setup_mise, "find_mise_binary", lambda: next(binaries))
        installs: list[bool] = []

        def install() -> bool:
            installs.append(True)
            return True

        monkeypatch.setattr(setup_mise_binary, "ensure_mise_installed", install)

        mise_stub.handlers[("ls", "--current", "--json")] = _ls_response({"node": [{"version": "24", "installed": False}]})

        assert _setup_mise.run().changed is True
        assert installs == [True]
        assert mise_stub.calls_for("install")

    def test_run_skips_when_install_does_not_resolve(
        self, monkeypatch: pytest.MonkeyPatch, mise_stub: _MiseSubprocessStub
    ) -> None:
        monkeypatch.setattr(_setup_mise, "find_mise_binary", lambda: None)
        installs: list[bool] = []

        def install() -> bool:
            installs.append(True)
            return False

        monkeypatch.setattr(setup_mise_binary, "ensure_mise_installed", install)

        assert _setup_mise.run().changed is False
        assert installs == [True]
        assert not mise_stub.records

    def test_run_does_not_install_when_mise_is_resolved(
        self, monkeypatch: pytest.MonkeyPatch, mise_stub: _MiseSubprocessStub
    ) -> None:
        monkeypatch.setattr(
            setup_mise_binary,
            "ensure_mise_installed",
            lambda: pytest.fail("導入済み環境でインストーラーを呼んだ"),
        )
        mise_stub.handlers[("ls", "--global", "--json")] = _ls_response({"node": [{}]})
        assert _setup_mise.run().changed is False
        assert not mise_stub.calls_for("install")

    def test_run_skips_when_installer_download_fails(
        self, monkeypatch: pytest.MonkeyPatch, mise_stub: _MiseSubprocessStub
    ) -> None:
        monkeypatch.setattr(_setup_mise, "find_mise_binary", lambda: None)

        class _FailingClient:
            def __enter__(self) -> typing.Self:
                return self

            def __exit__(self, *_error: object) -> None:
                self.close()

            def get(self, _url: str) -> typing.NoReturn:
                raise httpx.ConnectError("offline")

            def close(self) -> None:
                return None

        monkeypatch.setattr(setup_mise_binary.httpx, "Client", lambda **_kwargs: _FailingClient())
        assert _setup_mise.run().changed is False
        assert not mise_stub.records

    def test_run_installs_mise_with_winget_on_windows(
        self, monkeypatch: pytest.MonkeyPatch, mise_stub: _MiseSubprocessStub
    ) -> None:
        binaries = iter((None, Path("/fake/mise")))
        monkeypatch.setattr(_setup_mise, "find_mise_binary", lambda: next(binaries))
        monkeypatch.setattr(setup_mise_common, "is_windows", lambda: True)
        monkeypatch.delenv("LOCALAPPDATA", raising=False)

        assert _setup_mise.run().changed is True
        assert [record["cmd"] for record in mise_stub.records].count(
            [
                "winget",
                "install",
                "--accept-package-agreements",
                "--accept-source-agreements",
                "--disable-interactivity",
                "jdx.mise",
            ]
        ) == 1
        assert mise_stub.calls_for("install")


def test_gcloud_code_invalidates_maintenance_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mise_stub: _MiseSubprocessStub
) -> None:
    mise_stub.handlers[("config", "ls", "--json")] = _ls_response([])
    mise_stub.handlers[("ls", "--json")] = _ls_response({})
    module = tmp_path / "setup_mise_gcloud.py"
    monkeypatch.setattr(_setup_mise.setup_mise_gcloud, "__file__", str(module))
    module.write_text("a", encoding="utf-8")
    binary = tmp_path / "mise"
    before = _setup_mise._maintenance_key(binary)
    assert before is not None and before == _setup_mise._maintenance_key(binary)
    module.write_text("b", encoding="utf-8")
    after = _setup_mise._maintenance_key(binary)
    assert after is not None and before != after


class TestEnsureMiseUpToDate:
    @pytest.mark.parametrize(("version", "changed"), [("2026.10.19", False), ("2026.10.22", True)])
    def test_compares_versions(self, mise_stub: _MiseSubprocessStub, version: str, changed: bool) -> None:
        versions = iter(["2026.10.19", version])
        mise_stub.handlers[("--version",)] = lambda _cmd: _version_response(next(versions))
        assert setup_mise_binary.ensure_mise_up_to_date(Path("/fake/mise")) is changed
        assert mise_stub.calls_for("self-update", "-y")

    def test_self_update_invoked(self, mise_stub: _MiseSubprocessStub):
        mise_stub.handlers[("ls", "--global", "--json")] = _ls_response({"node": [{"version": "24"}]})

        assert _setup_mise.update().changed is True

        self_update_calls = mise_stub.calls_for("self-update")
        assert self_update_calls and self_update_calls[0]["args"] == ["self-update", "-y"]
        assert self_update_calls[0]["env_overrides"] == _EXPECTED_ENV_OVERRIDES

    def test_self_update_failure_does_not_block_install(self, mise_stub: _MiseSubprocessStub, caplog: pytest.LogCaptureFixture):
        mise_stub.handlers[("self-update", "-y")] = subprocess.CompletedProcess(
            args=[], returncode=1, stdout="", stderr="mise ERROR not available via package manager"
        )
        mise_stub.handlers[("ls", "--global", "--json")] = _ls_response({"node": [{}]})

        with caplog.at_level("WARNING"):
            _setup_mise.update()

        assert any("self-update" in record.getMessage() for record in caplog.records if record.levelname == "WARNING")
        assert mise_stub.calls_for("install")

    def test_self_update_none_result_does_not_block_install(self, mise_stub: _MiseSubprocessStub):
        mise_stub.handlers[("self-update", "-y")] = None
        mise_stub.handlers[("ls", "--global", "--json")] = _ls_response({"node": [{}]})

        _setup_mise.update()

        assert mise_stub.calls_for("install")


class TestUpgradeWingetManagedMise:
    @pytest.fixture(autouse=True)
    def _windows_winget_mise(self, monkeypatch: pytest.MonkeyPatch, mise_stub: _MiseSubprocessStub) -> None:
        monkeypatch.setattr(_setup_mise, "find_mise_binary", lambda: _WINGET_MISE)
        monkeypatch.setattr(setup_mise_common, "is_windows", lambda: True)
        monkeypatch.delenv("LOCALAPPDATA", raising=False)
        mise_stub.handlers[("ls", "--global", "--json")] = _ls_response({"node": [{}]})

    def _winget_upgrades(self, mise_stub: _MiseSubprocessStub) -> list[_CallRecord]:
        return [record for record in mise_stub.records if record["cmd"] == ["winget", *_WINGET_UPGRADE_ARGS]]

    def test_winget_upgrade_replaces_self_update(self, mise_stub: _MiseSubprocessStub) -> None:
        _setup_mise.update()

        assert len(self._winget_upgrades(mise_stub)) == 1
        assert not mise_stub.calls_for("self-update")
        assert mise_stub.calls_for("install")

    @pytest.mark.parametrize("returncode", [0x8A15002B, 0x8A15002B - (1 << 32)])
    def test_update_not_applicable_is_not_warned(
        self, mise_stub: _MiseSubprocessStub, caplog: pytest.LogCaptureFixture, returncode: int
    ) -> None:
        mise_stub.handlers[tuple(_WINGET_UPGRADE_ARGS)] = subprocess.CompletedProcess(
            args=[], returncode=returncode, stdout="No applicable update found.", stderr=""
        )

        with caplog.at_level("WARNING"):
            _setup_mise.update()

        assert not [record for record in caplog.records if record.levelname == "WARNING"]
        assert mise_stub.calls_for("install")

    def test_upgrade_failure_warns_and_continues(
        self, mise_stub: _MiseSubprocessStub, caplog: pytest.LogCaptureFixture
    ) -> None:
        mise_stub.handlers[tuple(_WINGET_UPGRADE_ARGS)] = subprocess.CompletedProcess(
            args=[], returncode=1, stdout="", stderr="network error"
        )

        with caplog.at_level("WARNING"):
            _setup_mise.update()

        assert any("winget upgrade" in record.getMessage() for record in caplog.records if record.levelname == "WARNING")
        assert mise_stub.calls_for("install")

    def test_mise_outside_winget_uses_self_update(
        self, monkeypatch: pytest.MonkeyPatch, mise_stub: _MiseSubprocessStub
    ) -> None:
        monkeypatch.setattr(_setup_mise, "find_mise_binary", lambda: Path(r"C:\Users\user\AppData\Local\mise\bin\mise.exe"))

        _setup_mise.update()

        assert not self._winget_upgrades(mise_stub)
        assert mise_stub.calls_for("self-update")

    @pytest.mark.parametrize(
        "path",
        [
            r"C:\Users\winget\AppData\Local\mise\bin\mise.exe",
            r"C:\tools\winget\mise.exe",
        ],
    )
    def test_unrelated_winget_directory_is_not_winget_managed(
        self, monkeypatch: pytest.MonkeyPatch, mise_stub: _MiseSubprocessStub, path: str
    ) -> None:
        monkeypatch.setattr(_setup_mise, "find_mise_binary", lambda: Path(path))

        _setup_mise.update()

        assert not self._winget_upgrades(mise_stub)
        assert mise_stub.calls_for("self-update")

    def test_winget_packages_directory_is_winget_managed(
        self, monkeypatch: pytest.MonkeyPatch, mise_stub: _MiseSubprocessStub
    ) -> None:
        monkeypatch.setattr(
            setup_mise_binary,
            "find_mise_binary",
            lambda: Path(r"C:\Users\user\AppData\Local\Microsoft\WinGet\Packages\jdx.mise_Microsoft.Winget.Source\mise.exe"),
        )

        _setup_mise.update()

        assert len(self._winget_upgrades(mise_stub)) == 1
        assert not mise_stub.calls_for("self-update")

    def test_new_winget_install_is_updated_with_winget(
        self, monkeypatch: pytest.MonkeyPatch, mise_stub: _MiseSubprocessStub
    ) -> None:
        binaries = iter((None,))
        monkeypatch.setattr(_setup_mise, "find_mise_binary", lambda: next(binaries, _WINGET_MISE))
        monkeypatch.setattr(setup_mise_tools, "ensure_windows_user_path_has_shims", lambda: False)

        _setup_mise.run()
        _setup_mise.update()

        commands = [record["cmd"][:2] for record in mise_stub.records]
        assert commands.index(["winget", "install"]) < commands.index(["winget", "upgrade"])
        assert not mise_stub.calls_for("self-update")
        assert mise_stub.calls_for("install")


class TestEnsureGcloudPluginUsable:
    @pytest.fixture(autouse=True)
    def _global_node(self, mise_stub: _MiseSubprocessStub) -> None:
        mise_stub.handlers[("ls", "--global", "--json")] = _ls_response({"node": [{}]})

    @pytest.mark.parametrize("version", ["2026.10.20", "2026.10.21"])
    def test_broken_version_installs_git_plugin_before_install(self, mise_stub: _MiseSubprocessStub, version: str) -> None:
        mise_stub.handlers[("--version",)] = _version_response(version)

        assert _setup_mise.update().changed is True

        args = [record["args"] for record in mise_stub.records]
        assert list(_GCLOUD_PLUGIN_INSTALL) in args
        assert args.index(list(_GCLOUD_PLUGIN_INSTALL)) < args.index(["install"])

    @pytest.mark.parametrize("version", ["2026.10.12", "2026.10.22"])
    def test_unaffected_version_keeps_embedded_plugin(self, mise_stub: _MiseSubprocessStub, version: str) -> None:
        mise_stub.handlers[("--version",)] = _version_response(version)

        _setup_mise.update()

        assert not mise_stub.calls_for("plugins")

    def test_installed_git_plugin_is_not_reinstalled(self, mise_stub: _MiseSubprocessStub) -> None:
        mise_stub.handlers[("--version",)] = _version_response("2026.10.20")
        mise_stub.handlers[("plugins", "ls", "--urls")] = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="gcloud  https://github.com/jdx/vfox-gcloud  HEAD 3144d84\n", stderr=""
        )

        _setup_mise.update()

        assert not mise_stub.calls_for(*_GCLOUD_PLUGIN_INSTALL)

    def test_plugin_install_failure_warns_and_continues(
        self, mise_stub: _MiseSubprocessStub, caplog: pytest.LogCaptureFixture
    ) -> None:
        mise_stub.handlers[("--version",)] = _version_response("2026.10.20")
        mise_stub.handlers[_GCLOUD_PLUGIN_INSTALL] = subprocess.CompletedProcess(
            args=[], returncode=1, stdout="", stderr="mise ERROR git clone failed"
        )

        with caplog.at_level("WARNING"):
            _setup_mise.update()

        assert any("gcloud" in record.getMessage() for record in caplog.records if record.levelname == "WARNING")
        assert mise_stub.calls_for("install")

    def test_minimal_mode_skips_plugin(self, monkeypatch: pytest.MonkeyPatch, mise_stub: _MiseSubprocessStub) -> None:
        monkeypatch.setattr(_setup_mise.dotfiles_mode, "is_minimal", lambda: True)
        mise_stub.handlers[("--version",)] = _version_response("2026.10.20")

        _setup_mise.update()

        assert not mise_stub.calls_for("plugins")


@pytest.mark.parametrize("windows", [True, False])
@pytest.mark.parametrize("raises", [True, False])
def test_install_failure_warns_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, windows: bool, raises: bool
) -> None:
    monkeypatch.setattr(setup_mise_common, "is_windows", lambda: windows)
    calls: list[list[str]] = []

    def run(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(command)
        if raises:
            raise OSError("起動失敗")
        return subprocess.CompletedProcess(command, 1, "", "導入失敗")

    monkeypatch.setattr(setup_mise_binary.common, "run_subprocess", run)
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200))) as client:
        assert setup_mise_binary.ensure_mise_installed(client) is False
    (command,) = calls
    assert command[0] == ("winget" if windows else "sh")
    if not windows:
        assert not Path(command[1]).exists()
    (warning,) = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    reason = "起動失敗" if raises else "stderr: 導入失敗"
    assert f"本体の導入に失敗: {reason}。https://mise.jdx.dev/getting-started.html の手順でmiseを手動導入する" in warning


@pytest.mark.parametrize("failure", [503, httpx.ConnectError])
def test_official_installer_download_retries_transient_failure(
    monkeypatch: pytest.MonkeyPatch, failure: int | type[httpx.TransportError]
) -> None:
    monkeypatch.setattr(setup_mise_common, "is_windows", lambda: False)
    monkeypatch.setattr(setup_mise_binary.http_retry.time, "sleep", lambda _seconds: None)
    requests: list[str] = []
    commands: list[list[str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        if len(requests) == 1:
            if isinstance(failure, int):
                return httpx.Response(failure)
            raise failure("一時的な通信障害", request=request)
        return httpx.Response(200, content=b"#!/bin/sh\n")

    def run(command: list[str], **_kwargs: typing.Any) -> subprocess.CompletedProcess[str]:
        commands.append(command)
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(setup_mise_binary.common, "run_subprocess", run)
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        assert setup_mise_binary.ensure_mise_installed(client) is True
    assert requests == ["https://mise.run"] * 2
    assert [command[0] for command in commands] == ["sh"]


class TestFastUnixMiseUpdate:
    _NOW = 1_800_000_000.0
    _INDEX = f"v2026.12.20\t{int(_NOW) - 3600}\nv2026.12.19\t{int(_NOW) - 90000}\nv2026.12.18\t{int(_NOW) - 180000}\n"

    def _client(self, *, index_text: str | None = None, installer_status: int = 200) -> httpx.Client:
        text = self._INDEX if index_text is None else index_text

        def handler(request: httpx.Request) -> httpx.Response:
            if str(request.url) == setup_mise_binary._MISE_RELEASES_INDEX_URL:
                return httpx.Response(200, text=text)
            if str(request.url) == setup_mise_binary._MISE_INSTALLER_URL:
                return httpx.Response(installer_status, content=b"#!/bin/sh\n")
            return httpx.Response(404)

        return httpx.Client(transport=httpx.MockTransport(handler))

    def test_skips_when_already_at_mature_release(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mise_stub: _MiseSubprocessStub
    ) -> None:
        monkeypatch.setattr(setup_mise_common, "is_windows", lambda: False)
        monkeypatch.setattr(setup_mise_binary.time, "time", lambda: self._NOW)
        mise_bin = tmp_path / "mise"
        mise_bin.write_bytes(b"old-binary")
        mise_stub.handlers[("--version",)] = _version_response("2026.12.19")

        with self._client() as client:
            assert setup_mise_binary.ensure_mise_up_to_date(mise_bin, client=client) is False

        assert not mise_stub.calls_for("self-update")
        assert not [r for r in mise_stub.records if r["cmd"][0] == "sh"]
        assert mise_bin.read_bytes() == b"old-binary"

    @pytest.mark.parametrize(("require_latest", "expected_version"), [(False, "2026.12.19"), (True, "2026.12.20")])
    def test_updates_atomically_via_official_installer_and_updates_plugins(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        mise_stub: _MiseSubprocessStub,
        require_latest: bool,
        expected_version: str,
    ) -> None:
        monkeypatch.setattr(setup_mise_common, "is_windows", lambda: False)
        monkeypatch.setattr(setup_mise_binary.time, "time", lambda: self._NOW)
        mise_bin = tmp_path / "mise"
        mise_bin.write_bytes(b"old-binary")
        installer_envs: list[dict[str, str]] = []

        orig_run = setup_mise_common.common.run_subprocess

        def run_sub(cmd: list[str], **kwargs: typing.Any) -> subprocess.CompletedProcess[str] | None:
            if cmd[0] == "sh":
                env = dict(kwargs.get("env_overrides") or {})
                installer_envs.append(env)
                Path(env["MISE_INSTALL_PATH"]).write_bytes(f"new-{env['MISE_VERSION']}".encode())
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if cmd[1:] == ["--version"]:
                if Path(cmd[0]) == mise_bin:
                    return _version_response("2026.12.18")
                return _version_response(expected_version)
            return orig_run(cmd, **kwargs)

        monkeypatch.setattr(setup_mise_binary.common, "run_subprocess", run_sub)
        monkeypatch.setattr(setup_mise_common.common, "run_subprocess", run_sub)

        with self._client() as client:
            changed = setup_mise_binary.ensure_mise_up_to_date(mise_bin, require_latest=require_latest, client=client)

        assert changed is True
        assert len(installer_envs) == 1
        assert installer_envs[0]["MISE_VERSION"] == expected_version
        assert installer_envs[0]["MISE_INSTALL_HELP"] == "0"
        staged_path = Path(installer_envs[0]["MISE_INSTALL_PATH"])
        assert staged_path.parent == tmp_path
        assert staged_path.name.startswith("mise-")
        assert not staged_path.exists()
        assert mise_bin.read_bytes() == f"new-{expected_version}".encode()
        assert mise_stub.calls_for("plugins", "update", "-y")
        assert not mise_stub.calls_for("self-update")

    @pytest.mark.parametrize("failure_mode", ["installer_nonzero", "staged_version_fail"])
    def test_preserves_existing_binary_on_failure(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        mise_stub: _MiseSubprocessStub,
        caplog: pytest.LogCaptureFixture,
        failure_mode: str,
    ) -> None:
        monkeypatch.setattr(setup_mise_common, "is_windows", lambda: False)
        monkeypatch.setattr(setup_mise_binary.time, "time", lambda: self._NOW)
        mise_bin = tmp_path / "mise"
        mise_bin.write_bytes(b"original-binary")
        staging_paths: list[Path] = []

        orig_run = setup_mise_common.common.run_subprocess

        def run_sub(cmd: list[str], **kwargs: typing.Any) -> subprocess.CompletedProcess[str] | None:
            if cmd[0] == "sh":
                staging = Path((kwargs.get("env_overrides") or {})["MISE_INSTALL_PATH"])
                staging_paths.append(staging)
                if failure_mode == "installer_nonzero":
                    return subprocess.CompletedProcess(cmd, 1, "", "checksum mismatch")
                staging.write_bytes(b"corrupt")
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if cmd[1:] == ["--version"]:
                if Path(cmd[0]) == mise_bin:
                    return _version_response("2026.12.18")
                return subprocess.CompletedProcess(cmd, 1, "", "exec format error")
            return orig_run(cmd, **kwargs)

        monkeypatch.setattr(setup_mise_binary.common, "run_subprocess", run_sub)
        monkeypatch.setattr(setup_mise_common.common, "run_subprocess", run_sub)

        with caplog.at_level("WARNING"), self._client() as client:
            assert setup_mise_binary.ensure_mise_up_to_date(mise_bin, client=client) is False

        assert mise_bin.read_bytes() == b"original-binary"
        assert staging_paths and not staging_paths[0].exists()
        assert any(record.levelname == "WARNING" for record in caplog.records)

    @pytest.mark.skipif(os.name == "nt", reason="POSIXシンボリックリンクの分岐を検証する")
    def test_symlink_falls_back_to_self_update(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mise_stub: _MiseSubprocessStub
    ) -> None:
        monkeypatch.setattr(setup_mise_common, "is_windows", lambda: False)
        target = tmp_path / "real-mise"
        target.write_bytes(b"real")
        link = tmp_path / "mise"
        link.symlink_to(target)
        mise_stub.handlers[("--version",)] = _version_response("2026.12.18")

        setup_mise_binary.ensure_mise_up_to_date(link)

        assert mise_stub.calls_for("self-update", "-y")
