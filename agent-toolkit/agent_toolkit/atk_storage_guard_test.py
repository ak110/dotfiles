import json
import os
import pathlib
import subprocess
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
    """pytestが本体の開始時に標識を設定し直すため、本体で呼ぶ。 pyfltr: allow-comment(外部制約)"""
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


_RESOLVE_ALL = """
from agent_toolkit._common import storage_locations as s
for resolve in (s.state_dir, s.config_dir, s.data_dir, s.managed_temp_dir, s.private_notes_dir):
    try:
        print(resolve())
    except s.UserStorageRefused:
        print("拒否")
"""


@pytest.mark.linux_vm
@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="ユーザー名前空間はLinuxだけにある")
@pytest.mark.parametrize("prefix", [["-Urm"], ["-rn"], ["-Ur", "unshare", "-Urm"]], ids=["mount", "network", "nested"])
def test_user_namespaces_do_not_hide_the_real_account(prefix: list[str], tmp_path: pathlib.Path) -> None:
    environment = {name: value for name, value in os.environ.items() if name not in _DIRECTORY_NAMES}
    command = ["unshare", *prefix]
    try:
        available = subprocess.run([*command, "true"], capture_output=True, check=False).returncode == 0
    except OSError:
        available = False
    if not available:
        pytest.skip("この環境では非特権のユーザー名前空間を作れない")
    home = storage_locations.account_home()
    if home.stat().st_uid != os.getuid():
        pytest.skip("アカウントのホームの持ち主が違う環境では、起動元を見分けられない")
    probe = [*command, sys.executable, "-c", _RESOLVE_ALL]

    def resolved(**changed: str) -> list[str]:
        result = subprocess.run(
            probe,
            env={**environment, "HOME": str(home), "PYTHONPATH": str(pathlib.Path(atk.__file__).parents[1]), **changed},
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )
        return result.stdout.splitlines()

    assert resolved() == ["拒否"] * 5
    for name in storage_locations.TEST_ENVS:
        environment.pop(name, None)
    relocated = resolved(XDG_STATE_HOME=str(tmp_path))
    assert relocated == [str(tmp_path / storage_locations.APP_NAME), *["拒否"] * 4]


def test_storage_root_alone_isolates_from_real_home(
    real_home: pathlib.Path, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use_normally(monkeypatch)
    (real_home / "private-notes").mkdir()
    root = pathlib.Path(tempfile.mkdtemp(dir=tmp_path))
    monkeypatch.setenv(storage_locations.STORAGE_ROOT_ENV, str(root))
    resolved = _kind_a()
    assert {name: path.is_relative_to(root) for name, path in resolved.items()} == dict.fromkeys(resolved, True)


_ONE_OFF = """
import io, json, os, pathlib, runpy, sys
from agent_toolkit._common import storage_locations as s
home = pathlib.Path(os.environ["FAKE_ACCOUNT"])
s.account_home = lambda: home
s.known_local_app_data = lambda: home / "AppData" / "Local"
SESSION = "11111111-2222-3333-4444-555555555555"
PAYLOAD = {"hook_event_name": "PostToolUse", "session_id": SESSION, "tool_name": "Skill", "tool_use_id": "one",
           "tool_input": {"skill": "agent-toolkit:process-wi"}, "tool_response": {"success": True}, "cwd": str(home)}
"""
_RECORD = "from agent_toolkit._hooks import permission_denial_notice as p\np.record({'tool_use_id': 'one'}, SESSION, 'Bash')\n"
_POSTTOOLUSE = "from agent_toolkit._hooks import posttooluse as p\np.main(json.dumps(PAYLOAD))\n"
_READ = "from agent_toolkit._common import session_state as p\nassert p.read_state(SESSION) == {}\n"
_REGISTERED = (
    "sys.stdin = io.TextIOWrapper(io.BytesIO(json.dumps(PAYLOAD).encode()))\n"
    "sys.argv = ['hook.py', 'posttooluse']\n"
    f"runpy.run_path({str(pathlib.Path(atk.__file__).with_name('hook.py'))!r}, run_name='__main__')\n"
)


def _run_one_off(home: pathlib.Path, code: str, *, launch: str = "command", **changed: str) -> subprocess.CompletedProcess[str]:
    removed = {*_DIRECTORY_NAMES, *storage_locations.TEST_ENVS, storage_locations.STORAGE_ROOT_ENV}
    environment = {name: value for name, value in os.environ.items() if name not in removed}
    environment |= {
        "FAKE_ACCOUNT": str(home),
        "HOME": str(home),
        "USERPROFILE": str(home),
        "LOCALAPPDATA": str(home / "AppData" / "Local"),
        "PYTHONPATH": str(pathlib.Path(atk.__file__).parents[1]),
        **changed,
    }
    script = home / "try.py"
    script.write_text(_ONE_OFF + code, encoding="utf-8")
    arguments = {"command": ["-c", _ONE_OFF + code], "stdin": ["-"], "temporary": [str(script)]}[launch]
    return subprocess.run(
        [sys.executable, *arguments],
        input=_ONE_OFF + code if launch == "stdin" else "",
        env=environment,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=60,
    )


def _saved_sessions(root: pathlib.Path) -> list[str]:
    return sorted(path.name for path in root.rglob("hook-sessions/claude-agent-toolkit-*"))


@pytest.mark.parametrize(
    ("code", "launch"),
    [(_RECORD, "command"), (_RECORD, "stdin"), (_RECORD, "temporary"), (_POSTTOOLUSE, "command")],
    ids=["record", "stdin", "temporary-script", "posttooluse"],
)
def test_one_off_python_cannot_write_real_session_state(code: str, launch: str, tmp_path: pathlib.Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    refused = _run_one_off(home, code, launch=launch)
    assert refused.returncode != 0
    assert "UserStorageRefused" in refused.stderr
    assert refused.stderr.count("次の操作: ") == 1 and storage_locations.STORAGE_ROOT_ENV in refused.stderr
    assert not list(home.rglob("hook-sessions"))

    relocated = _run_one_off(home, code, launch=launch, AGENT_TOOLKIT_STORAGE_ROOT=str(tmp_path / "trial"))
    assert relocated.returncode == 0, relocated.stderr
    assert _saved_sessions(tmp_path / "trial")
    assert not list(home.rglob("hook-sessions"))


def test_one_off_python_reads_and_registered_hook_writes(tmp_path: pathlib.Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    read = _run_one_off(home, _READ)
    assert read.returncode == 0, read.stderr
    hook = _run_one_off(home, _REGISTERED)
    assert hook.returncode == 0, hook.stderr
    assert _saved_sessions(home)


def test_one_off_refusal_shows_the_isolating_command(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    monkeypatch.setattr(storage_locations, "real_user_locations", lambda: frozenset({storage_locations._key(tmp_path)}))
    monkeypatch.delattr(sys.modules["__main__"], "__file__", raising=False)
    with pytest.raises(storage_locations.UserStorageRefused) as refused:
        storage_locations.refuse_one_off_write(tmp_path)
    assert storage_locations.STORAGE_ROOT_ENV in refused.value.next_action
