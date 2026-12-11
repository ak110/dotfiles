import os
import pathlib
import shlex
import subprocess
import sys
import tomllib

import pytest

from agent_toolkit._common import commit_hook_environment, mcp_environment
from agent_toolkit._testing.git_repository import init_repository


def test_merge_codex_config_preserves_other_settings_and_is_idempotent(tmp_path: pathlib.Path) -> None:
    config = tmp_path / "config.toml"
    config.write_text(
        'model = "example"\n'
        "[shell_environment_policy]\n"
        'include_only = ["PATH", "OTHER"]\n'
        'exclude = ["UNRELATED_*"]\n'
        "[shell_environment_policy.set]\n"
        'OTHER = "retained" # 既存の説明\n'
        "GIT_CONFIG_PARAMETERS = \"'color.ui'='never'\"\n",
        encoding="utf-8",
    )
    hooks = tmp_path / "hooks"
    assert commit_hook_environment.merge_codex_config(config, hooks)
    text = config.read_text(encoding="utf-8")
    settings = tomllib.loads(text)
    assert settings["model"] == "example"
    policy = settings["shell_environment_policy"]
    assert policy["exclude"] == ["UNRELATED_*"]
    assert policy["include_only"] == ["PATH", "OTHER", commit_hook_environment.HOOKS_ENV, "GIT_CONFIG_PARAMETERS"]
    assert policy["set"]["OTHER"] == "retained"
    assert policy["set"]["GIT_CONFIG_PARAMETERS"] == "'color.ui'='never' " + commit_hook_environment.config_parameter(hooks)
    assert "既存の説明" in text
    assert not commit_hook_environment.merge_codex_config(config, hooks)
    assert config.read_text(encoding="utf-8") == text
    assert commit_hook_environment.merge_codex_config(config, None)
    settings = tomllib.loads(config.read_text(encoding="utf-8"))
    assert settings["shell_environment_policy"]["set"] == {
        "OTHER": "retained",
        "GIT_CONFIG_PARAMETERS": "'color.ui'='never'",
    }
    assert not commit_hook_environment.merge_codex_config(config, None)


def test_merge_codex_config_in_empty_home(tmp_path: pathlib.Path) -> None:
    config = tmp_path / "other-home" / "config.toml"
    hooks = tmp_path / "hooks"
    assert commit_hook_environment.merge_codex_config(config, hooks)
    settings = tomllib.loads(config.read_text(encoding="utf-8"))["shell_environment_policy"]["set"]
    assert settings["GIT_CONFIG_PARAMETERS"] == commit_hook_environment.config_parameter(hooks)


def test_only_registered_git_scripts_retain_fixed_hooks(tmp_path: pathlib.Path) -> None:
    hooks = tmp_path / "hooks"
    environment = {
        commit_hook_environment.HOOKS_ENV: str(hooks),
        "GIT_CONFIG_PARAMETERS": "'color.ui'='never' " + commit_hook_environment.config_parameter(hooks),
    }
    assert commit_hook_environment.atk_environment(["run-script", "commit-with-timeout", "--"], environment) == environment
    assert (
        commit_hook_environment.atk_environment(
            ["run-script", "commit-with-timeout", "--", "-C", "/repo", "--timeout", "30", "--", "-m", "件名"], environment
        )
        == environment
    ), "commit先の指定を足しても専用起動と判定する"
    for name in ("verification", "materialize-review-history", "plan-check"):
        assert commit_hook_environment.atk_environment(["run-script", name], environment) == {
            "GIT_CONFIG_PARAMETERS": "'color.ui'='never'",
        }


def _logged_hooks(tmp_path: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path, dict[str, str]]:
    directory = tmp_path / "session hooks"
    log = tmp_path / "launched.log"
    runner = shlex.join(["sh", "-c", 'printf "%s %s\\n" "$0" "${2-}" >> "$HOOK_LOG"'])
    commit_hook_environment._install(directory, runner)  # noqa: SLF001  # pylint: disable=protected-access
    environment = {
        **os.environ,
        "HOOK_LOG": str(log),
        "GIT_CONFIG_PARAMETERS": commit_hook_environment.config_parameter(directory),
    }
    return directory, log, environment


def _git_operations(repository: pathlib.Path, environment: dict[str, str]) -> None:
    commit = ("-c", "user.name=T", "-c", "user.email=t@example.invalid", "commit", "-q", "--allow-empty", "-m")
    for arguments in (
        ("init", "--quiet", "--initial-branch=main", str(repository)),
        ("-C", str(repository), *commit, "a"),
        ("-C", str(repository), "checkout", "-q", "-b", "topic"),
        ("-C", str(repository), *commit, "b"),
    ):
        subprocess.run(["git", *arguments], env=environment, check=True, capture_output=True)  # noqa: S603, S607


def _launched(log: pathlib.Path) -> set[str]:
    return set(log.read_text(encoding="utf-8").splitlines()) if log.exists() else set()


def test_forward_only_hooks_skip_launch_without_existing_hooks(tmp_path: pathlib.Path) -> None:
    _directory, log, environment = _logged_hooks(tmp_path)

    _git_operations(tmp_path / "repository", environment)

    assert {line.split(" ")[0] for line in _launched(log)} == {"commit-msg"}


@pytest.mark.parametrize("configured", ("hooks", "hooks-path"))
def test_existing_hooks_are_still_launched_for_forwarding(tmp_path: pathlib.Path, configured: str) -> None:
    _directory, log, environment = _logged_hooks(tmp_path)
    repository = tmp_path / "repository"
    init_repository(repository)
    hooks = repository / ".git" / "hooks" if configured == "hooks" else repository / "own-hooks"
    hooks.mkdir(exist_ok=True)
    if configured == "hooks-path":
        subprocess.run(["git", "-C", str(repository), "config", "core.hooksPath", "own-hooks"], check=True)  # noqa: S603, S607
    (hooks / "post-commit").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (hooks / "post-commit").chmod(0o755)

    _git_operations(repository, environment)

    assert "post-commit " in _launched(log)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIXのshで動くhookで確かめる")
@pytest.mark.parametrize("filtered_by", ["atk", "shared-service"])
def test_session_hooks_are_dropped_with_their_variables(tmp_path: pathlib.Path, filtered_by: str) -> None:
    hooks = commit_hook_environment.claude_directory(pathlib.Path.home())
    hooks.mkdir(parents=True, exist_ok=True)
    hook = hooks / "reference-transaction"
    hook.write_text('#!/bin/sh\nexec "${AGENT_TOOLKIT_COMMIT_CLAUDE_UV:?}" "$@"\n', encoding="utf-8")
    hook.chmod(0o755)
    repo = init_repository(tmp_path / "notes", initial_branch="main", commit_message="base")
    inherited = {
        **os.environ,
        "GIT_CONFIG_PARAMETERS": "'color.ui'='never' " + commit_hook_environment.config_parameter(hooks),
    }
    for name in [name for name in inherited if name.startswith("AGENT_TOOLKIT_COMMIT_")]:
        del inherited[name]
    command = ["git", "-C", str(repo), "commit", "--allow-empty", "-m", "sync"]
    assert subprocess.run(command, env=inherited, capture_output=True, check=False).returncode != 0

    if filtered_by == "atk":
        environment = commit_hook_environment.atk_environment(["wi", "pull"], inherited)
    else:
        environment = mcp_environment.shared_service_environment(inherited, retained=())

    assert environment.get("GIT_CONFIG_PARAMETERS") == "'color.ui'='never'"
    subprocess.run(command, env=environment, capture_output=True, check=True)


def test_runnable_session_hooks_are_kept() -> None:
    hooks = commit_hook_environment.claude_directory(pathlib.Path.home())
    environment = {
        "GIT_CONFIG_PARAMETERS": commit_hook_environment.config_parameter(hooks),
        "AGENT_TOOLKIT_COMMIT_CLAUDE_ROOT": "/root",
        "AGENT_TOOLKIT_COMMIT_CLAUDE_UV": "/uv",
    }
    assert commit_hook_environment.without_unrunnable_session_hooks(environment) == environment
