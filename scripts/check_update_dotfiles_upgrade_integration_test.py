from __future__ import annotations

import os
import pathlib
import subprocess
import sys
import tempfile

import check_update_dotfiles_upgrade as upgrade
import pytest
from check_update_dotfiles_upgrade_test import (
    _SCRIPT,
    _chezmoi_bin,
    _FakeRegistry,
    _git_answers,
    _profile_env,
    fake_preflight_probes,
    mock_hosted_runner,
)

pytestmark = pytest.mark.usefixtures("own_process_tree")

__all__ = ["_chezmoi_bin", "fake_preflight_probes", "mock_hosted_runner"]


@pytest.mark.parametrize("retry_status", [0, 23])
def test_initial_apply_retried_once_and_update_verified_only_after_old_version_applied(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], retry_status: int
) -> None:
    uv = tmp_path / "uv"
    uv.write_bytes(b"test-uv")
    monkeypatch.setenv("UV", str(uv))
    calls: list[list[str]] = []
    initial_statuses = iter((23, retry_status))

    def runner(arguments, **_kwargs):
        calls.append(arguments)
        if arguments[0] == "chezmoi":
            attempt = sum(call[0] == "chezmoi" for call in calls)
            status = next(initial_statuses)
            stdout = f"失敗したステップ: 旧バージョンの工程{attempt}\n" if status else ""
            return subprocess.CompletedProcess(arguments, status, stdout=stdout, stderr=f"child-error-{attempt}\n")
        if "--format=%cI" in arguments:
            return subprocess.CompletedProcess(arguments, 0, stdout="1970-01-09T02:26:40+00:00\n", stderr="")
        return _git_answers(arguments)

    def check() -> None:
        upgrade.run_upgrade_check(
            tmp_path, "windows", runner=runner, registry=_FakeRegistry(), profile_env=_profile_env(tmp_path)
        )

    if retry_status == 0:
        check()
    else:
        with pytest.raises(upgrade.UpgradeCheckError, match="終了コード23") as caught:
            check()
        message = str(caught.value)
        assert "更新元の初期適用が1回の再試行でも失敗し、検証対象への更新は未実行である" in message
        assert "old-oid" in message and "1970-01-09T02:26:40+00:00" in message
        assert "current-oid" in message and "修正を含む公開コミット" in message
        assert "同じ更新元が選ばれる" in message
        assert "修正コミット" in message
    stdout, stderr = capsys.readouterr()
    initial_applies = [arguments for arguments in calls if arguments[0] == "chezmoi"]
    assert len(initial_applies) == 2
    assert initial_applies[0] == initial_applies[1]
    assert "失敗したステップ: 旧バージョンの工程1\n" in stdout
    assert "child-error-1\n" in stderr
    assert "更新元コミットold-oidの初期適用に失敗したため、同じコミットで1回だけ再試行する" in stderr
    assert ("失敗したステップ: 旧バージョンの工程2\n" in stdout) == (retry_status != 0)
    assert sum(arguments[0] == "cmd.exe" for arguments in calls) == (retry_status == 0)
    assert ("更新経路を確認した: old-oid -> current-oid" in stdout) == (retry_status == 0)


@pytest.mark.parametrize("phase", ["clone", "update"])
def test_other_upgrade_failures_keep_general_diagnostic(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    uv = tmp_path / "uv"
    uv.write_bytes(b"test-uv")
    monkeypatch.setenv("UV", str(uv))

    def runner(arguments: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if (phase == "clone" and "clone" in arguments) or (phase == "update" and arguments[0] in {"bash", "cmd.exe"}):
            return subprocess.CompletedProcess(arguments, 17, stdout="", stderr="")
        return _git_answers(arguments)

    with pytest.raises(upgrade.UpgradeCheckError) as caught:
        upgrade.run_upgrade_check(tmp_path, "linux", runner=runner, profile_env=_profile_env(tmp_path))
    message = str(caught.value)
    assert "終了コード17" in message
    assert "Git・依存導入・chezmoi適用の問題を解消して検証を再実行する。" in message
    assert "更新元コミットold-oidの初期適用に失敗" not in message


@pytest.mark.parametrize("update_exit", [0, 17])
def test_linux_initial_apply_evidence_is_separate_from_update(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, update_exit: int
) -> None:
    uv = tmp_path / "uv"
    uv.touch()
    monkeypatch.setenv("UV", str(uv))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))

    def runner(arguments, **kwargs):
        if arguments[0] == "chezmoi":
            home = pathlib.Path(kwargs["env"]["HOME"])
            state = home / ".local" / "state" / "agent-toolkit"
            state.mkdir(parents=True, exist_ok=True)
            (state / "update-dotfiles.log.lock").write_bytes(b"\xff")
            (state / "update-dotfiles.log.1").touch()
            (state / "update-dotfiles.log").write_text(
                "run=old WARNING 初期適用だけの警告 token=example-log-value\n", encoding="utf-8"
            )
            return subprocess.CompletedProcess(
                arguments, 0, stdout="旧バージョンで適用したファイル\n", stderr="Authorization: Bearer example-output-value\n"
            )
        if arguments[0] == "bash":
            home = pathlib.Path(kwargs["env"]["HOME"])
            (lock,) = home.rglob("update-dotfiles.log*")
            assert lock.name == "update-dotfiles.log.lock"
            if update_exit:
                return subprocess.CompletedProcess(arguments, update_exit, stdout="", stderr="候補更新の失敗\n")
        return _git_answers(arguments)

    if update_exit:
        with pytest.raises(upgrade.UpgradeCheckError, match="終了コード17"):
            upgrade.run_upgrade_check(
                tmp_path, "linux", runner=runner, keep_verification_root=True, profile_env=_profile_env(tmp_path)
            )
    else:
        upgrade.run_upgrade_check(
            tmp_path, "linux", runner=runner, keep_verification_root=True, profile_env=_profile_env(tmp_path)
        )
    (initial,) = tmp_path.glob("update-dotfiles-upgrade-*/initial-apply")
    commits = (initial / "commits.log").read_text(encoding="utf-8")
    assert commits == "旧バージョン=old-oid\n更新先=current-oid\n"
    apply_output = (initial / "attempt-1/apply.log").read_text(encoding="utf-8")
    assert "所要=" in apply_output and "終了状態=0" in apply_output
    assert "旧バージョンで適用したファイル" in apply_output
    assert "[REDACTED]" in apply_output and "example-output-value" not in apply_output
    assert not (initial / "attempt-1/update-dotfiles.log.lock").exists()
    assert (initial / "attempt-1/update-dotfiles.log.1").exists()
    old_log = (initial / "attempt-1/update-dotfiles.log").read_text(encoding="utf-8")
    assert "初期適用だけの警告" in old_log
    assert "[REDACTED]" in old_log and "example-log-value" not in old_log


@pytest.mark.parametrize(("old_pin", "expected"), [("3.13\n", "3.13"), (None, None)])
def test_initial_apply_pins_old_python_version(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, old_pin: str | None, expected: str | None
) -> None:
    uv = tmp_path / "uv"
    uv.write_bytes(b"test-uv")
    monkeypatch.setenv("UV", str(uv))
    monkeypatch.delenv("UV_PYTHON", raising=False)
    child_envs: dict[str, dict[str, str]] = {}

    def runner(arguments, **kwargs):
        if "ls-tree" in arguments:
            return subprocess.CompletedProcess(arguments, 0, stdout=".python-version\n" if old_pin else "", stderr="")
        if "old-oid:.python-version" in arguments:
            assert old_pin is not None
            return subprocess.CompletedProcess(arguments, 0, stdout=old_pin, stderr="")
        if arguments[0] == "chezmoi":
            child_envs["initial"] = kwargs["env"]
        elif arguments[0] in {"bash", "cmd.exe"}:
            child_envs["upgrade"] = kwargs["env"]
        return _git_answers(arguments)

    upgrade.run_upgrade_check(tmp_path, "linux", runner=runner, profile_env=_profile_env(tmp_path))

    assert child_envs["initial"].get("UV_PYTHON") == expected
    assert child_envs["upgrade"]["UV_PYTHON"] == str(pathlib.Path(child_envs["upgrade"]["UV_PYTHON_INSTALL_DIR"]) / "python")


@pytest.mark.parametrize("install_exit", [0, 17])
def test_windows_provisions_managed_python_inside_verification_home(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, install_exit: int
) -> None:
    uv = tmp_path / "uv"
    uv.write_bytes(b"test-uv")
    monkeypatch.setenv("UV", str(uv))
    stages: list[str] = []

    def runner(arguments, **kwargs):
        if arguments[0] == "chezmoi":
            stages.append("initial")
        elif arguments[1:3] == ["python", "install"]:
            stages.append("install")
            env = kwargs["env"]
            assert arguments[3:] == ["--no-bin", "--no-registry", "--", ">=3.15"]
            assert pathlib.Path(arguments[0]) == pathlib.Path(env["UV_TOOL_BIN_DIR"]) / "uv.exe"
            assert pathlib.Path(env["UV_PYTHON_INSTALL_DIR"]).is_relative_to(pathlib.Path(env["USERPROFILE"]))
            assert env["UV_MANAGED_PYTHON"] == "1"
            assert "UV_PYTHON" not in env
            return subprocess.CompletedProcess(arguments, install_exit, stdout="", stderr="")
        elif arguments[0] == "cmd.exe":
            stages.append("upgrade")
        return _git_answers(arguments)

    def check() -> None:
        upgrade.run_upgrade_check(
            tmp_path, "windows", runner=runner, registry=_FakeRegistry(), profile_env=_profile_env(tmp_path)
        )

    if install_exit:
        with pytest.raises(upgrade.UpgradeCheckError, match="終了コード17"):
            check()
        assert stages == ["initial", "install"]
    else:
        check()
        assert stages == ["initial", "install", "upgrade"]


def test_verify_updated_oid_rejects_mismatch() -> None:
    with pytest.raises(upgrade.UpgradeCheckError, match="expected=current actual=other"):
        upgrade.verify_updated_oid("other", "current")


def test_create_local_remote_can_advance_checkout(tmp_path: pathlib.Path) -> None:
    def git(*arguments: str | pathlib.Path) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["git", *map(str, arguments)], check=True, capture_output=True, text=True, encoding="utf-8")

    source_repo = tmp_path / "source"
    bare_repo = tmp_path / "remote.git"
    checkout = tmp_path / "checkout"
    git("init", source_repo)
    git("-C", source_repo, "config", "user.name", "upgrade-check-test")
    git("-C", source_repo, "config", "user.email", "upgrade-check-test@example.invalid")
    tracked = source_repo / "tracked.txt"
    tracked.write_text("old\n", encoding="utf-8")
    git("-C", source_repo, "add", "tracked.txt")
    git("-C", source_repo, "commit", "-m", "old")
    old_oid = git("-C", source_repo, "rev-parse", "HEAD").stdout.strip()
    tracked.write_text("current\n", encoding="utf-8")
    git("-C", source_repo, "commit", "-am", "current")
    current_oid = git("-C", source_repo, "rev-parse", "HEAD").stdout.strip()

    upgrade.create_local_remote(source_repo, bare_repo, old_oid)
    git("clone", "--branch", "upgrade-check", bare_repo, checkout)
    assert git("-C", checkout, "rev-parse", "HEAD").stdout.strip() == old_oid

    git("--git-dir", bare_repo, "update-ref", "refs/heads/upgrade-check", current_oid)
    git("-C", checkout, "pull", "--ff-only")
    assert git("-C", checkout, "rev-parse", "HEAD").stdout.strip() == current_oid


_REG_SZ = 1
_REG_EXPAND_SZ = 2


def _registry_writing_runner(registry: _FakeRegistry, *, fail: bool):
    def runner(arguments: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if arguments[0] == "cmd.exe":
            registry.values["LIBARCHIVE"] = ("C:\\temp\\home\\libarchive.dll", _REG_SZ)
            registry.values["Path"] = ("%USERPROFILE%\\bin;C:\\temp\\home\\.herdr", _REG_EXPAND_SZ)
            del registry.values["MSYS"]
            if fail:
                return subprocess.CompletedProcess(arguments, 9, stdout="", stderr="")
        return _git_answers(arguments)

    return runner


@pytest.mark.parametrize("fail", [False, True])
def test_windows_registry_restored(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fail: bool,
) -> None:
    monkeypatch.setenv("UV", str(tmp_path / "uv"))
    (tmp_path / "uv").write_bytes(b"uv")
    saved: dict[str, tuple[object, int]] = {
        "Path": ("%USERPROFILE%\\bin", _REG_EXPAND_SZ),
        "MSYS": ("winsymlinks:nativestrict", _REG_SZ),
    }
    registry = _FakeRegistry(saved)

    runner = _registry_writing_runner(registry, fail=fail)
    if fail:
        with pytest.raises(upgrade.UpgradeCheckError, match="終了コード9"):
            upgrade.run_upgrade_check(tmp_path, "windows", runner=runner, registry=registry, profile_env=_profile_env(tmp_path))
    else:
        upgrade.run_upgrade_check(tmp_path, "windows", runner=runner, registry=registry, profile_env=_profile_env(tmp_path))

    assert registry.values == saved
    stdout = capsys.readouterr().out
    for name in ("LIBARCHIVE", "MSYS", "Path"):
        assert f"検証前の値へ戻したユーザー環境変数: {name}" in stdout


def test_linux_does_not_touch_registry(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("UV", str(tmp_path / "uv"))
    (tmp_path / "uv").write_bytes(b"uv")
    registry = _FakeRegistry({"Path": ("x", _REG_SZ)})

    upgrade.run_upgrade_check(
        tmp_path,
        "linux",
        runner=lambda arguments, **_kwargs: _git_answers(arguments),
        registry=registry,
        profile_env=_profile_env(tmp_path),
    )

    assert not registry.operations


@pytest.mark.parametrize(
    ("platform_name", "relative"),
    [
        ("linux", ".local/bin/codex"),
        ("windows", "AppData/Local/Programs/Herdr"),
        ("windows", "AppData/Roaming/leaked"),
    ],
)
def test_profile_leak_fails_check(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, platform_name: str, relative: str
) -> None:
    monkeypatch.setenv("UV", str(tmp_path / "uv"))
    (tmp_path / "uv").write_bytes(b"uv")
    env = _profile_env(tmp_path)
    leaked = pathlib.Path(env["HOME"]) / relative

    def runner(arguments: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if arguments[0] in ("cmd.exe", "bash"):
            leaked.mkdir(parents=True)
        return _git_answers(arguments)

    with pytest.raises(upgrade.UpgradeCheckError) as exc_info:
        upgrade.run_upgrade_check(tmp_path, platform_name, runner=runner, registry=_FakeRegistry(), profile_env=env)

    message = str(exc_info.value)
    assert str(leaked) in message
    assert "isolated_environment" in message
    assert "予約タスク" in message
    assert "update-dotfiles-upgrade-windows" in message


def test_profile_file_update_and_crash_dump_pass(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("UV", str(tmp_path / "uv"))
    (tmp_path / "uv").write_bytes(b"uv")
    env = _profile_env(tmp_path)
    existing = pathlib.Path(env["HOME"]) / ".bashrc"
    existing.write_text("before\n", encoding="utf-8")
    crash_dumps = pathlib.Path(env["LOCALAPPDATA"]) / "CrashDumps"

    def runner(arguments: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if arguments[0] == "cmd.exe":
            existing.write_text("after\n", encoding="utf-8")
            crash_dumps.mkdir(parents=True)
            (crash_dumps / "tool.exe.123.dmp").write_bytes(b"private dump")
        return _git_answers(arguments)

    upgrade.run_upgrade_check(tmp_path, "windows", runner=runner, registry=_FakeRegistry(), profile_env=env)

    output = capsys.readouterr().out
    assert "tool.exe.123.dmp" in output
    assert "private dump" not in output


def test_profile_leak_reported_with_original_failure(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("UV", str(tmp_path / "uv"))
    (tmp_path / "uv").write_bytes(b"uv")
    env = _profile_env(tmp_path)
    leaked = pathlib.Path(env["HOME"]) / ".local" / "share" / "uv"

    def runner(arguments: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if arguments[0] == "bash":
            leaked.mkdir(parents=True)
            return subprocess.CompletedProcess(arguments, 5, stdout="", stderr="")
        return _git_answers(arguments)

    with pytest.raises(upgrade.UpgradeCheckError, match="終了コード5"):
        upgrade.run_upgrade_check(tmp_path, "linux", runner=runner, registry=None, profile_env=env)

    assert str(leaked) in capsys.readouterr().err


def _fake_mise_shim(mise_dir: pathlib.Path) -> pathlib.Path:
    shims = mise_dir / "shims"
    shims.mkdir(parents=True)
    shim = shims / "uv"
    shim.write_text("#!/bin/sh\necho fake-mise-shim\n", encoding="utf-8")
    shim.chmod(0o755)
    (mise_dir / "installs" / "uv" / "1.0.0" / "bin").mkdir(parents=True)
    return shims


@pytest.mark.parametrize("location", ["MISE_DATA_DIR", "XDG_DATA_HOME", "HOME", "LOCALAPPDATA"])
def test_upgrade_check_ignores_parent_mise_shims(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, location: str, chezmoi_bin: pathlib.Path
) -> None:
    profile_env = _profile_env(tmp_path)
    parent = tmp_path / "parent"
    for name in ("MISE_DATA_DIR", "XDG_DATA_HOME"):
        monkeypatch.delenv(name, raising=False)
    if location == "MISE_DATA_DIR":
        mise_dir = parent / "custom-mise"
        monkeypatch.setenv("MISE_DATA_DIR", str(mise_dir))
    elif location == "XDG_DATA_HOME":
        mise_dir = parent / "xdg-data" / "mise"
        monkeypatch.setenv("XDG_DATA_HOME", str(mise_dir.parent))
    elif location == "HOME":
        mise_dir = parent / "home" / ".local" / "share" / "mise"
        monkeypatch.setenv("HOME", str(parent / "home"))
    else:
        mise_dir = parent / "local-app-data" / "mise"
        monkeypatch.setenv("LOCALAPPDATA", str(mise_dir.parent))
    platform_name = "windows" if location == "LOCALAPPDATA" else "linux"
    shims = _fake_mise_shim(mise_dir)
    installs_bin = mise_dir / "installs" / "uv" / "1.0.0" / "bin"
    native_bin = tmp_path / "native-bin"
    native_bin.mkdir()
    monkeypatch.setenv("PATH", os.pathsep.join((str(shims), str(installs_bin), str(native_bin), str(chezmoi_bin))))
    real_uv = tmp_path / "real-uv"
    real_uv.write_bytes(b"real-uv-binary")
    monkeypatch.setenv("UV", str(real_uv))
    child_envs: list[dict[str, str]] = []

    def runner(arguments: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        env = kwargs.get("env")
        if isinstance(env, dict):
            uv_name = "uv.exe" if platform_name == "windows" else "uv"
            assert (pathlib.Path(env["HOME"]) / ".local" / "bin" / uv_name).read_bytes() == b"real-uv-binary"
            child_envs.append(env)
        return _git_answers(arguments)

    upgrade.run_upgrade_check(tmp_path, platform_name, runner=runner, registry=_FakeRegistry(), profile_env=profile_env)

    assert len(child_envs) == (3 if platform_name == "windows" else 2)
    for env in child_envs:
        entries = [pathlib.Path(entry) for entry in env["PATH"].split(os.pathsep) if entry]
        assert not any(entry.is_relative_to(mise_dir) for entry in entries), entries
        assert native_bin in entries


def test_cli_without_uv_variable_asks_to_restart_with_uv_run(tmp_path: pathlib.Path) -> None:
    env = {name: value for name, value in os.environ.items() if name != "UV"}

    result = subprocess.run(
        [sys.executable, str(_SCRIPT), "--platform", "linux", "--repo", str(tmp_path)],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=60,
    )

    assert result.returncode == 1
    assert result.stdout == ""
    assert len(result.stderr.splitlines()) == 1
    assert "uv run --no-cache --script" in result.stderr


@pytest.mark.parametrize("platform_name", ["linux", "windows"])
def test_upgrade_check_cuts_routes_to_real_home(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, platform_name: str
) -> None:
    real_home = tmp_path / "real-home"
    home_bin = real_home / ".local" / "bin"
    home_bin.mkdir(parents=True)
    (home_bin / "chezmoi").write_bytes(b"real-home-chezmoi")
    (home_bin / "chezmoi").chmod(0o755)
    nvm_bin = real_home / ".nvm" / "versions" / "node" / "v1" / "bin"
    nvm_bin.mkdir(parents=True)
    system_bin = tmp_path / "system-bin"
    system_bin.mkdir()
    for name in ("MISE_DATA_DIR", "XDG_DATA_HOME"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(real_home))
    monkeypatch.setenv("USERPROFILE", str(real_home))
    monkeypatch.setenv("NVM_DIR", str(real_home / ".nvm"))
    monkeypatch.setenv("MISE_CEILING_PATHS", str(real_home))
    windows_apps = real_home / "AppData" / "Local" / "Microsoft" / "WindowsApps"
    monkeypatch.setenv("LOCALAPPDATA", str(real_home / "AppData" / "Local"))
    monkeypatch.setenv("PATH", os.pathsep.join((str(home_bin), str(nvm_bin), str(windows_apps), str(system_bin))))
    uv_dir = tmp_path / "uv-dist"
    uv_dir.mkdir()
    uv_suffix = ".exe" if platform_name == "windows" else ""
    (uv_dir / f"uv{uv_suffix}").write_bytes(b"uv")
    (uv_dir / f"uvx{uv_suffix}").write_bytes(b"uvx")
    monkeypatch.setenv("UV", str(uv_dir / f"uv{uv_suffix}"))
    monkeypatch.setenv("NPM_CONFIG_PREFIX", str(real_home / ".nvm" / "versions" / "node" / "v1"))
    monkeypatch.setenv("UV_CACHE_DIR", str(real_home / ".cache" / "uv"))
    monkeypatch.setenv("UV_PYTHON_INSTALL_DIR", str(real_home / ".local" / "share" / "uv" / "python"))
    monkeypatch.setenv("UV_PYTHON_BIN_DIR", str(home_bin))
    monkeypatch.setenv("XDG_BIN_HOME", str(home_bin))
    child_envs: list[dict[str, str]] = []

    def runner(arguments: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        env = kwargs.get("env")
        if isinstance(env, dict):
            child_envs.append(dict(env))
            shared_bin = pathlib.Path(env["HOME"]) / ".local" / "bin"
            assert (shared_bin / "chezmoi").read_bytes() == b"real-home-chezmoi"
            assert (shared_bin / f"uvx{uv_suffix}").read_bytes() == b"uvx"
        return _git_answers(arguments)

    upgrade.run_upgrade_check(
        tmp_path, platform_name, runner=runner, registry=_FakeRegistry(), profile_env=_profile_env(tmp_path)
    )

    assert len(child_envs) == (3 if platform_name == "windows" else 2)
    for env in child_envs:
        verification_home = pathlib.Path(env["HOME"])
        ceiling = pathlib.Path(env["MISE_CEILING_PATHS"])
        assert verification_home.is_relative_to(ceiling)
        assert not ceiling.is_relative_to(real_home)
        entries = [pathlib.Path(entry) for entry in env["PATH"].split(os.pathsep) if entry]
        assert system_bin in entries
        assert "NVM_DIR" not in env
        assert pathlib.Path(env["UV_CACHE_DIR"]).is_relative_to(verification_home)
        assert pathlib.Path(env["UV_PYTHON_INSTALL_DIR"]).is_relative_to(verification_home)
        assert pathlib.Path(env["UV_PYTHON_BIN_DIR"]) == verification_home / ".local" / "bin"
        assert pathlib.Path(env["XDG_BIN_HOME"]) == verification_home / ".local" / "bin"
        if platform_name == "linux":
            assert not any(entry.is_relative_to(real_home) for entry in entries), entries
            assert env["NPM_CONFIG_PREFIX"] == str(verification_home / ".local")
        else:
            assert [entry for entry in entries if entry.is_relative_to(real_home)] == [windows_apps]
            npm_prefix = pathlib.Path(env["APPDATA"]) / "npm"
            assert npm_prefix.is_relative_to(verification_home)
            assert env["NPM_CONFIG_PREFIX"] == str(npm_prefix)
            assert npm_prefix in entries


def test_upgrade_check_reports_missing_chezmoi(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    empty_bin = tmp_path / "empty-bin"
    empty_bin.mkdir()
    monkeypatch.setenv("PATH", str(empty_bin))
    uv = tmp_path / "uv-binary"
    uv.write_bytes(b"uv")
    monkeypatch.setenv("UV", str(uv))

    def runner(arguments: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return _git_answers(arguments)

    with pytest.raises(upgrade.UpgradeCheckError, match="chezmoiが見つからない"):
        upgrade.run_upgrade_check(tmp_path, "linux", runner=runner, registry=None, profile_env=_profile_env(tmp_path))


@pytest.mark.parametrize("keep", [False, True])
def test_verification_root_is_kept_only_when_requested(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, *, keep: bool
) -> None:
    monkeypatch.setenv("UV", str(tmp_path / "uv"))
    (tmp_path / "uv").write_bytes(b"uv")
    temp_root = tmp_path / "temp"
    temp_root.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temp_root))
    applied: list[pathlib.Path] = []

    def runner(arguments, **kwargs):
        if arguments[0] == "chezmoi":
            applied.append(pathlib.Path(kwargs["cwd"]))
        return _git_answers(arguments)

    upgrade.run_upgrade_check(
        tmp_path,
        "linux",
        runner=runner,
        profile_env=_profile_env(tmp_path),
        keep_verification_root=keep,
    )

    assert len(applied) == 1
    checkout = applied[0]
    verification_root = checkout.parents[1]
    assert verification_root.parent == temp_root
    assert verification_root.is_dir() == keep
