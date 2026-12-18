import json
import os
import pathlib
import sys
import tempfile
from collections.abc import Iterator

import pytest

from agent_toolkit import atk
from agent_toolkit._atk import config, config_settings
from agent_toolkit._atk.managed_temp import paths as managed_temp_paths
from agent_toolkit._common import dotfiles_mode, isolated_environment, private_notes, state_paths, storage_locations

pytestmark = pytest.mark.windows

_DIRECTORY_NAMES = (
    *isolated_environment.HOME_ENVIRONMENT_NAMES,
    *isolated_environment.CONFIG_DIRECTORY_ENVIRONMENT_NAMES,
    storage_locations.PRIVATE_NOTES_ENV,
    storage_locations.STORAGE_ROOT_ENV,
)


@pytest.fixture(name="real_home")
def _real_home(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[pathlib.Path]:
    """実ユーザーのホームの判定を試験用のディレクトリへ差し替え、保存先の指定を全て既定へ戻す。  pyfltr: allow-comment

    本物のホームには触れない。Windowsでは既知フォルダーのLocal AppDataと`platformdirs`の解決も同じ位置へ向ける。
    """
    home = tmp_path / "account-home"
    home.mkdir()
    for name in _DIRECTORY_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("USERPROFILE" if sys.platform == "win32" else "HOME", str(home))
    monkeypatch.setattr(storage_locations, "account_home", lambda: home)
    if sys.platform == "win32":
        local = home / "AppData" / "Local"
        monkeypatch.setattr(storage_locations, "known_local_app_data", lambda: local)
        monkeypatch.setenv("LOCALAPPDATA", str(local))
        monkeypatch.setenv("WIN_PD_OVERRIDE_LOCAL_APPDATA", str(local))
    storage_locations.real_user_locations.cache_clear()
    yield home
    storage_locations.real_user_locations.cache_clear()


def _use_normally(monkeypatch: pytest.MonkeyPatch) -> None:
    """試験の外での通常の利用を模す。pytestが本体の開始時に標識を設定し直すため、本体で呼ぶ。  pyfltr: allow-comment"""
    for name in storage_locations.TEST_ENVS:
        monkeypatch.delenv(name)


def _kind_a() -> dict[str, pathlib.Path]:
    return {
        "state": state_paths.state_dir(),
        "lock": state_paths.lock_dir(),
        "config": config_settings.config_dir(),
        "data": storage_locations.data_dir(),
        "cache": storage_locations.cache_dir(),
        "managed-temp": managed_temp_paths.temp_root_path(),
        "private-notes": private_notes.default_private_notes(),
        "implicit-private-notes": private_notes.implicit_private_notes(),
    }


def test_storage_root_relocates_every_own_location(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "storage-root"
    monkeypatch.delenv(storage_locations.PRIVATE_NOTES_ENV)
    monkeypatch.setenv(storage_locations.STORAGE_ROOT_ENV, str(root))
    resolved = _kind_a()
    assert {name: path.is_relative_to(root) for name, path in resolved.items()} == dict.fromkeys(resolved, True)


def test_dotfiles_mode_command_writes_only_under_storage_root(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`launch.py`が`atk.main`より先に処理する`atk config set dotfiles_mode`も、ルートの指定に従う。  pyfltr: allow-comment"""
    root = tmp_path / "storage-root"
    monkeypatch.setenv(storage_locations.STORAGE_ROOT_ENV, str(root))
    monkeypatch.setenv(dotfiles_mode.MODE_ENV, "full")
    monkeypatch.delenv(dotfiles_mode.MODE_ENV)
    assert dotfiles_mode.dispatch_arguments(["config", "set", "dotfiles_mode", "minimal"]) == 0, capsys.readouterr()
    written = [path for path in tmp_path.rglob("config.json") if path.is_file()]
    assert written == [root / "config" / storage_locations.APP_NAME / "config.json"]
    assert json.loads(written[0].read_text(encoding="utf-8")) == {"dotfiles_mode": "minimal"}


def test_dotfiles_mode_command_is_refused_under_test_marker(
    real_home: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(dotfiles_mode.MODE_ENV, "full")
    monkeypatch.delenv(dotfiles_mode.MODE_ENV)
    assert dotfiles_mode.dispatch_arguments(["config", "set", "dotfiles_mode", "minimal"]) == 2
    assert "試験中に実ユーザーの保存先を解決しようとした" in capsys.readouterr().err
    assert not list(real_home.rglob("config.json"))


def test_pytest_without_shared_isolation_is_refused(real_home: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """リポジトリの外に置いてconftestの隔離が掛からない試験も、実ユーザーの設定へ書けない。  pyfltr: allow-comment"""
    monkeypatch.delenv(storage_locations.TEST_ISOLATION_ENV)
    with pytest.raises(storage_locations.UserStorageRefused, match="試験中"):
        config.save_mutable_settings({"claude_credits_env": "ANTHROPIC_API_KEY=synthetic-credits-key\n"})
    assert not list(real_home.rglob("config.json"))


def test_private_notes_variable_overrides_storage_root(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(storage_locations.STORAGE_ROOT_ENV, str(tmp_path / "storage-root"))
    assert private_notes.default_private_notes() == tmp_path / "private-notes"


def test_relative_storage_root_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(storage_locations.STORAGE_ROOT_ENV, "relative")
    with pytest.raises(storage_locations.next_action.ActionableError, match=storage_locations.STORAGE_ROOT_ENV):
        state_paths.state_dir()


def test_test_marker_refuses_every_real_location(real_home: pathlib.Path) -> None:
    del real_home
    for resolve in (
        state_paths.state_dir,
        config_settings.config_dir,
        storage_locations.data_dir,
        storage_locations.cache_dir,
        managed_temp_paths.temp_root_path,
        private_notes.default_private_notes,
    ):
        with pytest.raises(storage_locations.UserStorageRefused, match="試験中"):
            resolve()


@pytest.mark.parametrize(
    "argv",
    [["config", "set", "claude_code_mode", "false"], ["wi", "add", "--body-file", "BODY"]],
    ids=["config-set", "wi-add"],
)
def test_cli_refuses_real_locations_under_test_marker(
    real_home: pathlib.Path, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], argv: list[str]
) -> None:
    body = tmp_path / "body.md"
    body.write_text("本文", encoding="utf-8")
    with pytest.raises(SystemExit) as raised:
        atk.main([str(body) if item == "BODY" else item for item in argv], home=real_home)
    assert raised.value.code != 0
    err = capsys.readouterr().err
    assert "試験中に実ユーザーの保存先を解決しようとした" in err
    assert "scripts/atk_sandbox.py" in err
    assert not (real_home / "private-notes").exists()
    assert not list(real_home.rglob("config.json"))


@pytest.mark.parametrize(
    "argv",
    [["config", "set", "claude_code_mode", "false"], ["wi", "add", "--body-file", "BODY"]],
    ids=["config-set", "wi-add"],
)
@pytest.mark.parametrize("relocated", ["xdg", "state-in-managed-temp"])
def test_cli_refuses_partial_isolation(
    real_home: pathlib.Path,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    relocated: str,
) -> None:
    if sys.platform == "win32":
        pytest.skip("XDGの差し替えはPOSIXの解決規則")
    _use_normally(monkeypatch)
    (real_home / "private-notes").mkdir()
    if relocated == "xdg":
        scratch = pathlib.Path(tempfile.mkdtemp(dir=tmp_path))
        for name in ("XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME"):
            monkeypatch.setenv(name, str(scratch / name.lower()))
    else:
        monkeypatch.setenv("XDG_STATE_HOME", str(real_home / ".cache" / "agent-toolkit" / "managed-temp" / "probe"))
    body = tmp_path / "body.md"
    body.write_text("本文", encoding="utf-8")
    with pytest.raises(SystemExit) as raised:
        atk.main([str(body) if item == "BODY" else item for item in argv], home=real_home)
    assert raised.value.code != 0
    err = capsys.readouterr().err
    assert "保存先の付け替えが一部だけ" in err
    assert "scripts/atk_sandbox.py" in err
    assert not list((real_home / "private-notes").iterdir())


def test_all_default_locations_work_without_test_marker(
    real_home: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _use_normally(monkeypatch)
    with pytest.raises(SystemExit, match="0"):
        atk.main(["config", "set", "claude_code_mode", "false"], home=real_home)
    capsys.readouterr()
    path = config_settings.config_file_path()
    assert path.is_relative_to(real_home)
    assert json.loads(path.read_text(encoding="utf-8"))["claude_code_mode"] in {False, "false"}


def test_permanent_relocation_outside_temporary_area_is_not_partial_isolation(
    real_home: pathlib.Path, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if any(tmp_path.resolve().is_relative_to(path) for path in (pathlib.Path("/tmp"), pathlib.Path("/var/tmp"))):  # noqa: S108
        pytest.skip("試験の一時領域がOSの一時ディレクトリの配下にあり、恒久の場所を作れない")
    _use_normally(monkeypatch)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "system-temp"))
    notes = real_home / "notes"
    monkeypatch.setenv(storage_locations.PRIVATE_NOTES_ENV, str(notes))
    assert state_paths.state_dir().is_relative_to(real_home)
    assert private_notes.default_private_notes() == notes


def test_full_isolation_is_not_refused(tmp_path: pathlib.Path) -> None:
    resolved = _kind_a()
    assert {name: path.is_relative_to(tmp_path) for name, path in resolved.items()} == dict.fromkeys(resolved, True)


def test_allow_variable_lifts_refusal(real_home: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(storage_locations.ALLOW_USER_STORAGE_ENV, "1")
    assert state_paths.state_dir().is_relative_to(real_home)


def test_real_user_locations_use_account_home_not_environment(
    real_home: pathlib.Path, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("USERPROFILE" if sys.platform == "win32" else "HOME", str(tmp_path / "elsewhere"))
    storage_locations.real_user_locations.cache_clear()
    expected = os.path.normcase(os.path.realpath(real_home / "private-notes"))
    assert expected in storage_locations.real_user_locations()


def test_real_user_locations_follow_the_host_while_platform_is_simulated(monkeypatch: pytest.MonkeyPatch) -> None:
    storage_locations.real_user_locations.cache_clear()
    expected = storage_locations.real_user_locations()
    storage_locations.real_user_locations.cache_clear()
    monkeypatch.setattr(sys, "platform", "linux" if sys.platform == "win32" else "win32")
    try:
        assert storage_locations.real_user_locations() == expected
    finally:
        storage_locations.real_user_locations.cache_clear()


def test_storage_root_alone_isolates_from_real_home(
    real_home: pathlib.Path, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use_normally(monkeypatch)
    (real_home / "private-notes").mkdir()
    root = pathlib.Path(tempfile.mkdtemp(dir=tmp_path))
    monkeypatch.setenv(storage_locations.STORAGE_ROOT_ENV, str(root))
    resolved = _kind_a()
    assert {name: path.is_relative_to(root) for name, path in resolved.items()} == dict.fromkeys(resolved, True)
