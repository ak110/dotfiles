import os
import pathlib
import shlex
import subprocess
import tomllib

import pytest

from agent_toolkit._common import commit_hook_environment, fixture_commit_scope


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
    for name in ("commit-with-timeout", "verification", "materialize-review-history"):
        assert commit_hook_environment.atk_environment(["run-script", name, "--"], environment) == environment
    assert commit_hook_environment.atk_environment(["run-script", "plan-check"], environment) == {
        "GIT_CONFIG_PARAMETERS": "'color.ui'='never'",
    }


@pytest.mark.parametrize("workspace", ("pytest", fixture_commit_scope.REVIEW_HISTORY))
@pytest.mark.parametrize("active", (False, True))
@pytest.mark.parametrize("independent_objects", (False, True))
@pytest.mark.parametrize("observed_init", (False, True))
@pytest.mark.parametrize("same_session", (False, True))
def test_fixture_repository_requires_all_boundary_conditions(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    workspace: fixture_commit_scope.Workspace,
    active: bool,
    independent_objects: bool,
    observed_init: bool,
    same_session: bool,
) -> None:
    root = tmp_path.resolve()
    repository = root / "pytest" / "fixture" if workspace == "pytest" else root / fixture_commit_scope.REVIEW_HISTORY
    git_dir = repository / ".git"
    git_dir.mkdir(parents=True)
    session_id = "owner"
    fixture_commit_scope.start(root, session_id, workspace=workspace)
    try:
        monkeypatch.setattr(fixture_commit_scope, "process_scope", lambda _environment: root)
        if observed_init:
            fixture_commit_scope.observe_initialization(git_dir, repository, {"CODEX_THREAD_ID": session_id})
        (git_dir / "objects").mkdir()
        objects = git_dir / "objects" if independent_objects else root / "external-objects"
        if not active:
            fixture_commit_scope.end(root)

        accepted = fixture_commit_scope.initialized_repository(
            root, repository, git_dir, git_dir, objects, session_id if same_session else "other", {}
        )
        assert accepted is (active and independent_objects and observed_init and same_session)
    finally:
        fixture_commit_scope.end(root)


def _logged_hooks(tmp_path: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path, dict[str, str]]:
    """フック名と引数を記録する起動先で全フック名を配置し、注入した環境を返す。"""
    directory = tmp_path / "session hooks"
    log = tmp_path / "launched.log"
    runner = shlex.join(["sh", "-c", 'printf "%s %s\\n" "$0" "${2-}" >> "$HOOK_LOG"'])
    commit_hook_environment._install(directory, runner)  # noqa: SLF001  # pylint: disable=protected-access
    environment = {
        **os.environ,
        "HOOK_LOG": str(log),
        "GIT_CONFIG_PARAMETERS": commit_hook_environment.config_parameter(directory),
    }
    environment.pop(fixture_commit_scope.SCOPE_ENV, None)
    return directory, log, environment


def _git_operations(repository: pathlib.Path, environment: dict[str, str]) -> None:
    for arguments in (
        ("init", "--quiet", "--initial-branch=main", str(repository)),
        ("-C", str(repository), "-c", "user.name=T", "-c", "user.email=t@example.invalid", "commit", "-q", "--allow-empty", "-m", "a"),
        ("-C", str(repository), "checkout", "-q", "-b", "topic"),
        ("-C", str(repository), "-c", "user.name=T", "-c", "user.email=t@example.invalid", "commit", "-q", "--allow-empty", "-m", "b"),
    ):
        subprocess.run(["git", *arguments], env=environment, check=True, capture_output=True)  # noqa: S603, S607


def _launched(log: pathlib.Path) -> set[str]:
    return set(log.read_text(encoding="utf-8").splitlines()) if log.exists() else set()


@pytest.mark.parametrize("scope", (False, True))
def test_forward_only_hooks_skip_launch_without_existing_hooks(tmp_path: pathlib.Path, scope: bool) -> None:
    _directory, log, environment = _logged_hooks(tmp_path)
    if scope:
        environment[fixture_commit_scope.SCOPE_ENV] = str(tmp_path)

    _git_operations(tmp_path / "repository", environment)

    launched = _launched(log)
    assert {line.split(" ")[0] for line in launched} == {"commit-msg", *(("reference-transaction",) if scope else ())}
    assert {line for line in launched if line.startswith("reference-transaction")} <= {"reference-transaction committed"}


@pytest.mark.parametrize("configured", ("hooks", "hooks-path"))
def test_existing_hooks_are_still_launched_for_forwarding(tmp_path: pathlib.Path, configured: str) -> None:
    _directory, log, environment = _logged_hooks(tmp_path)
    repository = tmp_path / "repository"
    subprocess.run(["git", "init", "--quiet", str(repository)], env=environment, check=True)  # noqa: S603, S607
    hooks = repository / ".git" / "hooks" if configured == "hooks" else repository / "own-hooks"
    hooks.mkdir(exist_ok=True)
    if configured == "hooks-path":
        subprocess.run(["git", "-C", str(repository), "config", "core.hooksPath", "own-hooks"], check=True)  # noqa: S603, S607
    (hooks / "post-commit").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (hooks / "post-commit").chmod(0o755)

    _git_operations(repository, environment)

    assert "post-commit " in _launched(log)
