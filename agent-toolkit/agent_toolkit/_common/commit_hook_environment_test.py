import pathlib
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
