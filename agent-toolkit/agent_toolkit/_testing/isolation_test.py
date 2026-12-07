import asyncio
import inspect
import json
import os
import pathlib
import shlex
import shutil
import socket
import subprocess
import sys
import textwrap
import typing
import venv
from datetime import UTC, datetime

import psutil
import pytest
from platformdirs import windows

from agent_toolkit._agents_server import codex_weekly_reserve, manager_start
from agent_toolkit._atk import config, usage_refresh
from agent_toolkit._atk.managed_temp import auto_sweep
from agent_toolkit._atk.wi import background_sync
from agent_toolkit._common import codex_models, runtime_environment, state_paths, usage_observation
from agent_toolkit._hooks import plugin_resources
from agent_toolkit._testing import isolation
from agent_toolkit._testing.loop_isolation_support import assert_loop_scope_isolation


def _external_venv_sentinel(path: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    """uvの同期先を誤指定した場合に削除される外部venvの識別物を作成する。"""
    venv.EnvBuilder(with_pip=False).create(path)
    python = path / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    location = subprocess.run(
        [str(python), "-c", "import sysconfig; print(sysconfig.get_paths()['purelib'])"],
        capture_output=True,
        text=True,
        check=True,
    )
    package = pathlib.Path(location.stdout.strip()) / "isolation_sentinel"
    package.mkdir()
    (package / "__init__.py").write_text("VALUE = 'preserved'\n", encoding="utf-8")
    distribution = package.parent / "isolation_sentinel-0.0.dist-info"
    distribution.mkdir()
    (distribution / "METADATA").write_text("Name: isolation-sentinel\nVersion: 0.0\n", encoding="utf-8")
    (distribution / "RECORD").write_text(
        "isolation_sentinel/__init__.py,,\nisolation_sentinel-0.0.dist-info/METADATA,,\n"
        "isolation_sentinel-0.0.dist-info/RECORD,,\n",
        encoding="utf-8",
    )
    marker = path / "sentinel.txt"
    marker.write_text("external\n", encoding="utf-8")
    return python, marker


def _assert_sentinel_preserved(python: pathlib.Path, marker: pathlib.Path) -> None:
    assert marker.read_text(encoding="utf-8") == "external\n"
    result = subprocess.run(
        [str(python), "-c", "import isolation_sentinel; print(isolation_sentinel.VALUE)"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "preserved"


def test_development_state_isolated_by_default(tmp_path: pathlib.Path) -> None:
    isolation.assert_development_state_isolated(tmp_path)


@pytest.mark.windows
@pytest.mark.parametrize("request_sweep", [False, True])
def test_cli_child_schedules_sweep_only_on_explicit_opt_in(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, request_sweep: bool
) -> None:
    if request_sweep:
        isolation.allow_automatic_sweep(monkeypatch)
    package_root = pathlib.Path(isolation.__file__).resolve().parents[2]
    monkeypatch.setenv("PYTHONPATH", str(package_root))
    code = textwrap.dedent("""
        from agent_toolkit import atk
        from agent_toolkit._atk.managed_temp import auto_sweep, paths, sweep

        paths.temp_root_path().mkdir(parents=True, exist_ok=True)
        sweep.automatic_sweep_status = lambda now: (True, False)
        auto_sweep._start_worker = lambda: print("worker requested", flush=True)
        atk.main(["config", "set", "claude_payg_env", "ANTHROPIC_DEFAULT_OPUS_MODEL=synthetic-model"])
        """)
    result = subprocess.run(
        [sys.executable, "-c", code], cwd=tmp_path, check=False, timeout=15, capture_output=True, text=True, encoding="utf-8"
    )
    assert result.returncode == 0, result.stderr
    assert ("worker requested" in result.stdout.splitlines()) is request_sweep


@pytest.mark.parametrize(
    ("name", "excluded"),
    (
        ("AGENT_TOOLKIT_LANE_INTERLEAVINGS", False),
        ("AGENT_TOOLKIT_LANE_INTERLEAVINGS_MUTANT", False),
        ("AGENT_TOOLKIT_GIT_SYNC_INTERLEAVINGS", False),
        ("AGENT_TOOLKIT_INTERLEAVINGS", True),
        ("AGENT_TOOLKIT_LANE_INTERLEAVINGS_EXTRA", True),
    ),
)
def test_interleaving_switches_reach_the_checks(name: str, excluded: bool) -> None:
    assert isolation.is_development_session_name(name) is excluded


@pytest.mark.parametrize(
    "name", ("AGENT_TOOLKIT_DELEGATED_PLUGIN_ROOT", "AGENT_TOOLKIT_COMMIT_HOOKS", "AGENT_TOOLKIT_RUN_SKILL_ID")
)
def test_import_time_home_omits_parent_session_environment_and_restores_it(tmp_path, monkeypatch, name):
    value = str(tmp_path / "parent-plugin")
    monkeypatch.setenv(name, value)
    with isolation.import_time_home(tmp_path / "collection"):
        assert name not in os.environ
        assert plugin_resources.plugin_root() == pathlib.Path(__file__).resolve().parents[2]
    assert os.environ[name] == value


@pytest.mark.parametrize("scope", [None, "session"])
def test_function_loop_scope_prevents_environment_leak_between_tests(tmp_path: pathlib.Path, scope: str | None) -> None:
    root = pathlib.Path(__file__).resolve().parents[3]
    assert_loop_scope_isolation(tmp_path, configuration=root / "pyproject.toml", scope=scope)


def test_windows_known_folders_use_isolated_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    """共通fixtureはWindowsの実リゾルバーへ公開overrideを渡し、KnownFolder APIへ到達させない。"""
    root = pathlib.PureWindowsPath("C:/isolated-test")

    def reject_host_folder(_name: str) -> str:
        raise AssertionError("ホストのKnownFolder APIへ到達した")

    monkeypatch.setattr(windows, "_RESOLVE_WIN_FOLDER", reject_host_folder)
    with pytest.MonkeyPatch.context() as scoped:
        apply_fixture = typing.cast(
            typing.Callable[[pathlib.PurePath, pytest.MonkeyPatch, str], None],
            inspect.unwrap(isolation.isolate_development_state),
        )
        apply_fixture(root, scoped, "")
        directories = windows.Windows("probe", appauthor=False)
        for name in ("user_config_dir", "user_data_dir", "user_state_dir", "user_cache_dir", "site_data_dir"):
            assert pathlib.PureWindowsPath(getattr(directories, name)).is_relative_to(root), name


def test_commit_hook_context_does_not_escape_nested_test_repository(tmp_path: pathlib.Path) -> None:
    environment = dict(os.environ)
    environment.pop("PYTEST_ADDOPTS", None)
    names = subprocess.run(
        ["git", "rev-parse", "--local-env-vars"],
        capture_output=True,
        text=True,
        check=True,
        encoding="utf-8",
        errors="replace",
    ).stdout.splitlines()
    for name in names:
        environment.pop(name, None)

    def git(*arguments: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *arguments],
            env=environment,
            capture_output=True,
            text=True,
            check=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )

    main = tmp_path / "main"
    worktree = tmp_path / "worktree"
    git("init", "-q", "--initial-branch=main", str(main))
    (main / "kept.txt").write_text("元repoの内容\n", encoding="utf-8")
    git("-C", str(main), "add", ".")
    git("-C", str(main), "commit", "-q", "-m", "base")
    git("-C", str(main), "worktree", "add", "-q", "--detach", str(worktree), "HEAD")
    original_config = (main / ".git/config").read_bytes()
    original_tree = git("-C", str(worktree), "write-tree").stdout.strip()
    test_file = tmp_path / "nested_test.py"
    test_file.write_text(
        "import pathlib, subprocess\n"
        "def test_nested_repository(tmp_path):\n"
        "    inner = tmp_path / 'inner'\n"
        "    subprocess.run(['git', 'init', '-q', str(inner)], check=True)\n"
        "    (inner / 'probe.txt').write_text('nested\\n', encoding='utf-8')\n"
        "    subprocess.run(['git', '-C', str(inner), 'add', '.'], check=True)\n"
        "    result = subprocess.run(['git', '-C', str(inner), 'ls-files'], capture_output=True, text=True, check=True)\n"
        "    assert result.stdout.strip() == 'probe.txt'\n",
        encoding="utf-8",
    )
    command = [
        sys.executable,
        "-m",
        "pytest",
        "-p",
        "agent_toolkit._testing.isolation",
        "-p",
        "no:cacheprovider",
        "-p",
        "no:xdist",
        "-q",
        str(test_file),
    ]
    hook = main / ".git/hooks/pre-commit"
    result_file = tmp_path / "nested-result.json"
    runner = tmp_path / "hook_runner.py"
    runner.write_text(
        "import json, pathlib, subprocess\n"
        f"result = subprocess.run({command!r}, capture_output=True, text=True, "
        "encoding='utf-8', errors='replace', timeout=30)\n"
        f"pathlib.Path({str(result_file)!r}).write_text(json.dumps("
        "{'rc': result.returncode, 'stdout': result.stdout, 'stderr': result.stderr}), encoding='utf-8')\n"
        "raise SystemExit(1)\n",
        encoding="utf-8",
    )
    hook.write_text("#!/bin/sh\nexec " + shlex.join([sys.executable, str(runner)]) + "\n", encoding="utf-8")
    hook.chmod(0o700)
    aborted = subprocess.run(
        ["git", "-C", str(worktree), "commit", "--allow-empty", "-m", "hook probe"],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
        encoding="utf-8",
        errors="replace",
        timeout=45,
    )
    assert aborted.returncode == 1, aborted.stderr
    nested = json.loads(result_file.read_text(encoding="utf-8"))
    assert nested["rc"] == 0, nested
    assert (main / ".git/config").read_bytes() == original_config
    assert git("-C", str(worktree), "write-tree").stdout.strip() == original_tree


@pytest.mark.parametrize(
    ("platform", "environ", "expected"),
    [
        pytest.param(
            "linux",
            {"HOME": "/h"},
            {
                "npm_config_cache_dir": "/h/.cache/pnpm",
                "npm_config_store_dir": "/h/.local/share/pnpm/store",
                "pnpm_config_cache_dir": "/h/.cache/pnpm",
                "pnpm_config_store_dir": "/h/.local/share/pnpm/store",
                "COREPACK_HOME": "/h/.cache/node/corepack",
            },
            id="linux-home-only",
        ),
        pytest.param(
            "linux",
            {"HOME": "/h", "XDG_CACHE_HOME": "/c", "XDG_DATA_HOME": "/d"},
            {
                "npm_config_cache_dir": "/c/pnpm",
                "npm_config_store_dir": "/d/pnpm/store",
                "pnpm_config_cache_dir": "/c/pnpm",
                "pnpm_config_store_dir": "/d/pnpm/store",
                "COREPACK_HOME": "/c/node/corepack",
            },
            id="linux-xdg",
        ),
        pytest.param(
            "linux",
            {"HOME": "/h", "PNPM_HOME": "/p", "XDG_DATA_HOME": "/d"},
            {
                "npm_config_cache_dir": "/h/.cache/pnpm",
                "npm_config_store_dir": "/p/store",
                "pnpm_config_cache_dir": "/h/.cache/pnpm",
                "pnpm_config_store_dir": "/p/store",
                "COREPACK_HOME": "/h/.cache/node/corepack",
            },
            id="linux-pnpm-home",
        ),
        pytest.param(
            "linux",
            {"HOME": "/h", "npm_config_cache_dir": "/x", "npm_config_store_dir": "/y", "COREPACK_HOME": "/z"},
            {
                "npm_config_cache_dir": "/x",
                "npm_config_store_dir": "/y",
                "pnpm_config_cache_dir": "/x",
                "pnpm_config_store_dir": "/y",
                "COREPACK_HOME": "/z",
            },
            id="explicit-values",
        ),
        pytest.param(
            "linux",
            {"HOME": "/h", "pnpm_config_cache_dir": "/x", "pnpm_config_store_dir": "/y"},
            {
                "npm_config_cache_dir": "/x",
                "npm_config_store_dir": "/y",
                "pnpm_config_cache_dir": "/x",
                "pnpm_config_store_dir": "/y",
                "COREPACK_HOME": "/h/.cache/node/corepack",
            },
            id="pnpm11-explicit-values",
        ),
        pytest.param(
            "darwin",
            {"HOME": "/Users/u"},
            {
                "npm_config_cache_dir": "/Users/u/Library/Caches/pnpm",
                "npm_config_store_dir": "/Users/u/Library/pnpm/store",
                "pnpm_config_cache_dir": "/Users/u/Library/Caches/pnpm",
                "pnpm_config_store_dir": "/Users/u/Library/pnpm/store",
                "COREPACK_HOME": "/Users/u/.cache/node/corepack",
            },
            id="darwin",
        ),
        pytest.param(
            "win32",
            {"USERPROFILE": r"C:\Users\u", "LOCALAPPDATA": r"C:\Users\u\AppData\Local"},
            {
                "npm_config_cache_dir": r"C:\Users\u\AppData\Local\pnpm-cache",
                "npm_config_store_dir": r"C:\Users\u\AppData\Local\pnpm\store",
                "pnpm_config_cache_dir": r"C:\Users\u\AppData\Local\pnpm-cache",
                "pnpm_config_store_dir": r"C:\Users\u\AppData\Local\pnpm\store",
                "COREPACK_HOME": r"C:\Users\u\AppData\Local\node\corepack",
            },
            id="win32",
        ),
    ],
)
def test_package_cache_environ_follows_tool_rules(platform: str, environ: dict[str, str], expected: dict[str, str]) -> None:
    """pnpmの公式資料とcorepackの実装が定める保存先の規則どおりに、ホストの位置を求める。"""
    assert isolation.package_cache_environ(environ, platform) == expected


@pytest.mark.parametrize("explicit", [False, True], ids=["uv-default", "uv-explicit"])
def test_uv_cache_is_resolved_before_state_isolation(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, host_environ, explicit: bool
) -> None:
    captured = {name: value for name, value in host_environ().items() if name in isolation.PACKAGE_CACHE_ENVIRONMENT_NAMES}
    captured.pop("UV_CACHE_DIR", None)
    if explicit:
        captured["UV_CACHE_DIR"] = str(tmp_path / "download-cache")
    monkeypatch.setattr(isolation, "_HOST_PACKAGE_CACHE_ENVIRON", captured)
    environ = host_environ()
    environ.pop("UV_CACHE_DIR", None)
    environ.update(captured)
    expected = subprocess.run(["uv", "cache", "dir"], env=environ, capture_output=True, text=True, check=True).stdout.strip()
    isolation.host_package_cache_environ.cache_clear()
    try:
        assert isolation.host_package_cache_environ()["UV_CACHE_DIR"] == expected
        assert expected != str(pathlib.Path(os.environ["XDG_CACHE_HOME"]) / "uv")
        isolation.assert_development_state_isolated(tmp_path)
    finally:
        isolation.host_package_cache_environ.cache_clear()


@pytest.mark.usefixtures("share_package_caches")
def test_shared_cache_child_keeps_development_state_isolated(tmp_path: pathlib.Path) -> None:
    result = subprocess.run(
        [sys.executable, "-c", "import json, os; print(json.dumps(dict(os.environ)))"],
        capture_output=True,
        text=True,
        check=True,
    )
    observed = json.loads(result.stdout)
    assert observed["UV_CACHE_DIR"] == isolation.host_package_cache_environ()["UV_CACHE_DIR"]
    assert pathlib.Path(observed["HOME"]).is_relative_to(tmp_path)
    assert pathlib.Path(observed["XDG_CONFIG_HOME"]).is_relative_to(tmp_path)
    assert pathlib.Path(observed["XDG_CACHE_HOME"]).is_relative_to(tmp_path)
    assert pathlib.Path(observed["AGENT_TOOLKIT_PRIVATE_NOTES"]).is_relative_to(tmp_path)
    assert observed["MISE_CEILING_PATHS"] == str(tmp_path)
    for name in ("WIN_PD_OVERRIDE_APPDATA", "WIN_PD_OVERRIDE_LOCAL_APPDATA", "WIN_PD_OVERRIDE_COMMON_APPDATA"):
        assert pathlib.Path(observed[name]).is_relative_to(tmp_path)
    isolation.assert_development_state_isolated(tmp_path)


def test_child_platformdirs_resolves_inside_isolation(tmp_path: pathlib.Path) -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import json, platformdirs; d=platformdirs.PlatformDirs('probe', appauthor=False); "
            "print(json.dumps([getattr(d, name) for name in "
            "('user_config_dir','user_data_dir','user_state_dir','user_cache_dir')]))",
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    assert all(pathlib.Path(value).is_relative_to(tmp_path) for value in json.loads(result.stdout))


@pytest.mark.skipif(sys.platform == "win32", reason="最低版Gitの差し替えはPOSIXのCIで使う")
def test_test_git_directory_resolves_specified_executable(tmp_path: pathlib.Path) -> None:
    fake = tmp_path / "bin" / "git-2.34.1"
    fake.parent.mkdir()
    fake.write_text('#!/bin/sh\necho "git version 2.34.1"\n', encoding="utf-8")
    fake.chmod(0o755)
    directory = isolation.build_test_git_directory(str(fake), tmp_path / "test-git")
    result = subprocess.run(
        ["git", "--version"],
        capture_output=True,
        text=True,
        check=True,
        env={**os.environ, "PATH": os.pathsep.join((str(directory), os.environ["PATH"]))},
    )
    assert result.stdout.strip() == "git version 2.34.1"

    broken = tmp_path / "bin" / "broken"
    broken.write_text("#!/bin/sh\nexit 3\n", encoding="utf-8")
    broken.chmod(0o755)
    for value in ("git", str(tmp_path / "missing"), str(broken)):
        with pytest.raises(pytest.UsageError, match=isolation.TEST_GIT_ENVIRONMENT_NAME):
            isolation.build_test_git_directory(value, tmp_path / f"rejected-{len(value)}")


def test_parent_update_and_config_override_environment_removed(tmp_path: pathlib.Path) -> None:
    """親の`update-dotfiles`の実行状態と設定上書きを継承した子pytestでも、試験はそれらを持たない状態で始まる。

    `update-dotfiles`はCodex daemonの再起動を経て、エージェントのシェルへこれらの変数を残す。
    継承されると単独の公開操作を試すテストが更新処理配下の分岐へ入るため、共通隔離で除く。
    """
    probe = tmp_path / "probe_test.py"
    probe.write_text(
        textwrap.dedent("""\
            import os, pathlib
            from agent_toolkit._testing import isolation

            def test_probe(tmp_path):
                isolation.assert_development_state_isolated(tmp_path)
                for name in ("UPDATE_DOTFILES_RUN_ID", "DOTFILES_PRUNE", "DOTFILES_CODEX_DAEMON_AUTO_RESTART",
                             "DOTFILES_PRUNE_READY_FILE", "DOTFILES_PRUNE_OUTSIDE_UV", "DOTFILES_PYTOOLS_INSTALL_STATE",
                             "AGENT_TOOLKIT_CONFIG_DOTFILES_MODE", "AGENT_TOOLKIT_CONFIG_EXAMPLE",
                             "UV_PROJECT_ENVIRONMENT", "VIRTUAL_ENV", "AGENT_TOOLKIT_RUNTIME_ENVIRONMENT",
                             "AGENT_TOOLKIT_CALLER_UV_PROJECT_ENVIRONMENT", "AGENT_TOOLKIT_LAUNCH_RESTORE"):
                    assert name not in os.environ, name
                session_names = (
                    "CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID", "CODEX_SESSION_ID", "CLAUDE_ENV_FILE",
                    "AGENT_TOOLKIT_COMMIT_HOOKS", "AGENT_TOOLKIT_RUN_SKILL_ID",
                    "AGENT_TOOLKIT_COMMIT_CLAUDE_ROOT", "AGENT_TOOLKIT_COMMIT_CLAUDE_UV",
                    "AGENT_TOOLKIT_UNKNOWN_FOR_TEST", "CLAUDE_UNKNOWN_FOR_TEST", "HERDR_UNKNOWN_FOR_TEST",
                    "AGENT_TOOLKIT_STORAGE_ROOT", "AGENT_TOOLKIT_ALLOW_USER_STORAGE",
                )
                leaked = [name for name in session_names if name in os.environ]
                assert not leaked, leaked
                assert str(pathlib.Path(os.environ["PARENT_VENV_BIN"])) not in os.environ["PATH"].split(os.pathsep)
        """),
        encoding="utf-8",
    )
    environment = {
        **os.environ,
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        "UPDATE_DOTFILES_RUN_ID": "parent-run",
        "DOTFILES_PRUNE": "1",
        "DOTFILES_CODEX_DAEMON_AUTO_RESTART": "1",
        "DOTFILES_PRUNE_READY_FILE": str(tmp_path / "parent-prune-ready"),
        "DOTFILES_PRUNE_OUTSIDE_UV": "1",
        "DOTFILES_PYTOOLS_INSTALL_STATE": "failed",
        "AGENT_TOOLKIT_CONFIG_DOTFILES_MODE": "minimal",
        "AGENT_TOOLKIT_CONFIG_EXAMPLE": "parent",
        "UV_PROJECT_ENVIRONMENT": str(tmp_path / "parent-venv"),
        "VIRTUAL_ENV": str(tmp_path / "parent-venv"),
        "AGENT_TOOLKIT_RUNTIME_ENVIRONMENT": "parent-runtime",
        "AGENT_TOOLKIT_CALLER_UV_PROJECT_ENVIRONMENT": "parent-caller-venv",
        "AGENT_TOOLKIT_LAUNCH_RESTORE": "parent-restore",
        "AGENT_TOOLKIT_SESSION_START_INPUT": "parent-startup-input",
        "CLAUDE_CODE_SESSION_ID": "parent-claude",
        "CODEX_THREAD_ID": "parent-thread",
        "CODEX_SESSION_ID": "parent-codex",
        "CLAUDE_ENV_FILE": str(tmp_path / "parent-env.sh"),
        "AGENT_TOOLKIT_COMMIT_HOOKS": str(tmp_path / "parent-hooks"),
        "AGENT_TOOLKIT_COMMIT_CLAUDE_ROOT": str(tmp_path / "parent-plugin-root"),
        "AGENT_TOOLKIT_COMMIT_CLAUDE_UV": str(tmp_path / "parent-uv"),
        "AGENT_TOOLKIT_RUN_SKILL_ID": "parent-run",
        "AGENT_TOOLKIT_UNKNOWN_FOR_TEST": "parent",
        "CLAUDE_UNKNOWN_FOR_TEST": "parent",
        "HERDR_UNKNOWN_FOR_TEST": "parent",
        "AGENT_TOOLKIT_STORAGE_ROOT": str(tmp_path / "parent-storage"),
        "AGENT_TOOLKIT_ALLOW_USER_STORAGE": "1",
        "PARENT_VENV_BIN": str(tmp_path / "parent-venv" / "bin"),
    }
    environment["PATH"] = os.pathsep.join((environment["PARENT_VENV_BIN"], environment["PATH"]))
    environment.pop("PYTEST_ADDOPTS", None)
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-o", "addopts=", "-p", isolation.__name__, str(probe)],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_host_environ_excludes_parent_venv_operation_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """ホスト環境の復元処理でも、親の仮想環境同期先を除外する。"""
    names = (
        "UV_PROJECT_ENVIRONMENT",
        "VIRTUAL_ENV",
        "AGENT_TOOLKIT_RUNTIME_ENVIRONMENT",
        "AGENT_TOOLKIT_CALLER_UV_PROJECT_ENVIRONMENT",
        "AGENT_TOOLKIT_LAUNCH_RESTORE",
    )
    for name in names:
        monkeypatch.setenv(name, "parent-venv")
    assert all(name not in isolation.build_host_environ() for name in names)


def test_host_environ_excludes_parent_venv_bin_from_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(isolation, "_HOST_VENV_BINARIES", ("/parent/bin", "C:/parent/Scripts"))
    monkeypatch.setitem(isolation._HOST_ENVIRON, "PATH", "/keep:/parent/bin:/other")  # pylint: disable=protected-access
    assert "/parent/bin" not in isolation.build_host_environ()["PATH"].split(os.pathsep)


def test_restore_host_environment_excludes_parent_venv_operation_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(isolation, "_HOST_VENV_BINARIES", ("/parent/bin",))
    monkeypatch.setitem(isolation._HOST_ENVIRON, "PATH", "/keep:/parent/bin:/other")  # pylint: disable=protected-access
    for name in isolation._VENV_ENVIRONMENT_NAMES:  # pylint: disable=protected-access
        monkeypatch.setenv(name, "parent-venv")

    isolation.restore_host_environment(monkeypatch)

    assert all(name not in os.environ for name in isolation._VENV_ENVIRONMENT_NAMES)  # pylint: disable=protected-access
    assert "/parent/bin" not in os.environ["PATH"].split(os.pathsep)


@pytest.mark.cpu_limit(
    1.75,
    reason=(
        "子pytestと実uvを最小projectで起動し、親venv指定を含む環境でも外部venvのsentinelが保持される境界を検証する。"
        "Linux CPU合計0.634秒。"
    ),
)
def test_child_uv_uses_test_project_after_fixture_isolation(
    tmp_path: pathlib.Path, host_environ: typing.Callable[[], dict[str, str]]
) -> None:
    external = tmp_path / "external"
    sentinel_python, marker = _external_venv_sentinel(external)
    executable = "uv.exe" if os.name == "nt" else "uv"
    uv = next(
        candidate
        for directory in host_environ()["PATH"].split(os.pathsep)
        if (candidate := pathlib.Path(directory) / executable).is_file() and candidate.resolve().stem != "mise"
    )
    probe = tmp_path / "uv_probe_test.py"
    probe.write_text(
        textwrap.dedent("""\
            import os, subprocess, sys

            import pytest

            @pytest.mark.real_host
            def test_uv(tmp_path):
                environment = dict(os.environ)
                project = tmp_path / "project"
                project.mkdir()
                (project / "pyproject.toml").write_text(
                    '[project]\\nname = "probe"\\nversion = "0"\\nrequires-python = ">=3.15"\\n',
                    encoding="utf-8",
                )
                result = subprocess.run(
                    [os.environ["ISOLATION_PROBE_UV"], "sync", "--offline", "--no-install-project",
                     "--project", str(project), "--python", sys.executable],
                    # 新規fixtureにはlockが無い。CIの凍結条件をこの初期同期だけ解除する。
                    cwd=project, env={**environment, "UV_FROZEN": "0"},
                    capture_output=True, text=True, check=False, timeout=60,
                )
                assert result.returncode == 0, result.stderr
                assert (project / ".venv" / "pyvenv.cfg").is_file()
        """),
        encoding="utf-8",
    )
    environment = {
        **os.environ,
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        "UV_FROZEN": "1",
        "ISOLATION_PROBE_UV": str(uv),
        **dict.fromkeys(isolation._VENV_ENVIRONMENT_NAMES, str(external)),  # pylint: disable=protected-access
    }
    parent_bin = external / ("Scripts" if os.name == "nt" else "bin")
    environment["PATH"] = str(parent_bin) + os.pathsep + environment["PATH"]
    environment.pop("PYTEST_ADDOPTS", None)
    pytest_options = ["-v", "-p", "no:cacheprovider", "-o", "addopts=", "-p", isolation.__name__]
    command = [sys.executable, "-m", "pytest", *pytest_options, str(probe)]
    result = subprocess.run(
        command,
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=90,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    _assert_sentinel_preserved(sentinel_python, marker)


@pytest.mark.parametrize("os_name", ["posix", "nt"])
def test_live_agents_restore_preserves_isolated_state(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, os_name: str
) -> None:
    host_home = tmp_path / "host"
    host_state = host_home / "state"
    for name, value in {"HOME": host_home, "XDG_STATE_HOME": host_state, "LOCALAPPDATA": host_state}.items():
        monkeypatch.setitem(isolation._HOST_ENVIRON, name, str(value))  # pylint: disable=protected-access

    state_base = tmp_path / "agents-state"
    isolation.restore_live_agents_environment(monkeypatch, state_base)

    assert os.environ["HOME"] == str(host_home)
    with runtime_environment.bind(runtime_environment.CallerContext(dict(os.environ), tmp_path)):
        assert state_paths.state_dir(os_name=os_name) == state_base / "agent-toolkit"


def test_own_process_tree_lists_only_descendants_without_reading_other_processes(
    own_process_tree: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse_host_table(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("ホスト全体のプロセス表を読んだ")

    monkeypatch.setattr(isolation, "unrestricted_process_iter", refuse_host_table)
    with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE) as child:
        try:
            own = {os.getpid(), *(process.pid for process in psutil.Process().children(recursive=True))}
            listed = {process.pid: process.info for process in psutil.process_iter(["pid"])}
            assert {os.getpid(), child.pid} <= set(listed) <= own
            assert listed[child.pid] == {"pid": child.pid}
            assert {os.getpid(), child.pid} <= set(psutil.pids()) <= own
        finally:
            assert child.stdin is not None
            child.stdin.close()
            child.wait(timeout=10)


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["ssh", "host", "true"], "SSH"),
        (["ssh", "-F", "config", "-G", "--", "host"], None),
        (["/usr/bin/uv", "tool", "install", "x"], "実インストーラー"),
        (["chezmoi", "apply"], "実インストーラー"),
        ([sys.executable, "-m", "pip", "install", "x"], "実インストーラー"),
        (["chezmoi", "execute-template"], None),
        (["uv", "run", "python"], None),
        (["git", "status"], None),
        (["ps", "-e", "-o", "pid=,pgid=,stat="], "実OSのプロセス走査"),
        (["/usr/bin/pgrep", "-f", "agent"], "実OSのプロセス走査"),
        ("pidof codex", "実OSのプロセス走査"),
        ([r"C:\Windows\System32\tasklist.exe", "/NH"], "実OSのプロセス走査"),
    ],
)
def test_real_host_operation_classifies_child_commands(argv: list[str], expected: str | None) -> None:
    assert isolation.real_host_operation(argv) == expected


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("/proc", True),
        ("/proc/", True),
        (b"/proc", True),
        (pathlib.PurePosixPath("/proc"), True),
        ("/proc/self/task", False),
        ("/proc/1", False),
        ("/process", False),
        (".", False),
        (3, False),
    ],
)
def test_lists_procfs_matches_only_the_process_table(path: object, expected: bool) -> None:
    assert isolation.lists_procfs(path) is expected


def test_unmarked_test_is_refused_real_host_operations(request: pytest.FixtureRequest) -> None:
    with pytest.raises(AssertionError, match="実OSのプロセス走査"):
        list(psutil.process_iter())
    with pytest.raises(AssertionError, match="実OSのプロセス走査"):
        psutil.pids()
    with pytest.raises(AssertionError, match="SSH"):
        subprocess.run(["ssh", "-V"], check=False)
    with pytest.raises(AssertionError, match="実インストーラー"):
        subprocess.run(["uv", "tool", "install", "probe"], check=False)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe, pytest.raises(AssertionError, match="実ネットワーク"):
        probe.connect(("192.0.2.1", 9))
    with pytest.raises(AssertionError, match="実OSのプロセス走査"):
        subprocess.run(["ps", "-e"], check=False)
    with pytest.raises(AssertionError, match="実OSのプロセス走査"):
        os.listdir("/proc")
    with pytest.raises(AssertionError, match="実OSのプロセス走査"):
        os.scandir("/proc")
    with pytest.raises(AssertionError, match="実OSのプロセス走査"):
        list(pathlib.Path("/proc").iterdir())
    with pytest.raises(AssertionError, match="実OSのプロセス走査"):
        next(os.walk("/proc"))
    refused = request.node.stash[isolation.REFUSED_OPERATIONS]
    assert len(refused) == 10
    # 試験の終了時の失敗は、意図して起こした拒否では起こさない。  # pyfltr: allow-comment
    refused.clear()


@pytest.mark.skipif(sys.platform == "win32", reason="偽のコマンドをPOSIXのシェルスクリプトで作る")
def test_fake_command_created_by_the_test_is_not_refused(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_ssh = bin_dir / "ssh"
    fake_ssh.write_text("#!/bin/sh\nexit 7\n", encoding="utf-8")
    fake_ssh.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    assert subprocess.run(["ssh", "-V"], check=False).returncode == 7
    assert subprocess.run([str(fake_ssh)], check=False).returncode == 7
    environment = {**os.environ, "PATH": os.environ["PATH"].split(os.pathsep, 1)[1]}
    with pytest.raises(AssertionError, match="SSH"):
        subprocess.run(["ssh", "-V"], env=environment, check=False)
    linked = tmp_path / "linked"
    linked.mkdir()
    (linked / "ssh").symlink_to("/bin/true")
    with pytest.raises(AssertionError, match="SSH"):
        subprocess.run([str(linked / "ssh")], check=False)
    copied = tmp_path / "copied"
    copied.mkdir()
    shutil.copy("/bin/true", copied / "ssh")
    with pytest.raises(AssertionError, match="SSH"):
        subprocess.run([str(copied / "ssh")], check=False)
    assert subprocess.run(["ssh", "-V"], executable=fake_ssh, env=environment, check=False).returncode == 7
    with pytest.raises(AssertionError, match="SSH"):
        subprocess.run([str(fake_ssh)], executable="/bin/true", check=False)
    with pytest.raises(AssertionError, match="SSH"):
        subprocess.run(["ssh", "-V"], env={"HOME": str(tmp_path)}, check=False)
    request.node.stash[isolation.REFUSED_OPERATIONS].clear()


def test_children_of_the_test_process_are_listed_by_psutil_itself() -> None:
    with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE) as child:
        try:
            assert child.pid in [process.pid for process in psutil.Process().children()]
        finally:
            assert child.stdin is not None
            child.stdin.close()
            child.wait(timeout=10)


def test_loopback_connections_are_not_refused() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        with socket.create_connection(server.getsockname(), timeout=5):
            pass


@pytest.mark.real_host
def test_marked_test_keeps_real_host_operations() -> None:
    assert os.getpid() in psutil.pids()


def test_background_work_is_not_started_under_common_isolation(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    started: list[str] = []
    popen_init = typing.cast(typing.Callable[..., None], subprocess.Popen.__init__)

    def recording_popen(self: object, args: object, *rest: object, **kwargs: object) -> None:
        started.append(f"子プロセス: {args!r}")
        popen_init(self, args, *rest, **kwargs)

    async def recording_app_server(*_args: object, **_kwargs: object) -> object:
        started.append("Codexの利用枠の取得")
        raise RuntimeError("試験では取得しない")

    def recording_identity(*_args: object, **_kwargs: object) -> object:
        started.append("Claudeの利用枠の取得")
        raise ValueError("試験では取得しない")

    def recording(label: str) -> typing.Callable[..., typing.Never]:
        def record(*_args: object, **_kwargs: object) -> typing.Never:
            started.append(label)
            raise AssertionError(label)

        return record

    monkeypatch.setattr(subprocess.Popen, "__init__", recording_popen)
    monkeypatch.setattr(background_sync.sync, "has_remote", recording("裏同期の判定"))
    monkeypatch.setattr(auto_sweep, "_start_worker", recording("掃引の起動"))
    monkeypatch.setattr(codex_models, "with_app_server", recording_app_server)
    monkeypatch.setattr(usage_refresh, "_claude_identity", recording_identity)
    notes = tmp_path / "private-notes"
    config.resolve_mutable_setting("session_review_auto_start")
    background_sync.schedule_if_stale(notes)
    background_sync.schedule(notes, wait_for_worker=True)
    auto_sweep.schedule(datetime(2026, 12, 3, tzinfo=UTC))
    assert usage_refresh.refresh(quiet=True) == []
    usage_refresh.ensure_fresh(force=True)
    usage_refresh.refresh_for_display(force=True)
    assert usage_refresh.read_antigravity_usage() == []
    assert usage_refresh.refresh_claude(typing.cast(typing.Any, None), None) == []
    asyncio.run(codex_weekly_reserve.refresh())
    manager_start._refresh_claude_quota("delegate")  # pylint: disable=protected-access
    assert usage_observation.state_dir().is_relative_to(tmp_path)
    usage_observation.snapshot()
    assert started == []

    isolation.allow_usage_refresh(monkeypatch)
    errors = usage_refresh.refresh(quiet=True)
    assert started[:1] == ["Codexの利用枠の取得"]
    assert errors and errors[0].startswith("Codex: RuntimeError")
    started.clear()
    asyncio.run(codex_weekly_reserve.refresh())
    assert started == ["Codexの利用枠の取得"]
