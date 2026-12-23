import subprocess

from agent_toolkit._git import environment


def test_settings_keep_hooks_and_ownership_but_not_the_callers_remote(monkeypatch) -> None:
    hooks = "'core.hooksPath'='/tmp/it'\\''s hooks'"
    monkeypatch.setenv("GIT_CONFIG_PARAMETERS", f"{hooks} 'Remote.origin.url'='x' 'core.worktree=/x' 'core.barely'='1'")
    for index, (key, value) in enumerate((("branch.main.remote", "x"), ("safe.directory", "*"), ("core.bare", "true"))):
        monkeypatch.setenv(f"GIT_CONFIG_KEY_{index}", key)
        monkeypatch.setenv(f"GIT_CONFIG_VALUE_{index}", value)
    monkeypatch.setenv("GIT_CONFIG_COUNT", "3")

    result = environment.repository_environment(GIT_EDITOR="true")

    assert result["GIT_CONFIG_PARAMETERS"] == f"{hooks} 'core.barely'='1'"
    counted = {
        name: value
        for name, value in result.items()
        if name.startswith(("GIT_CONFIG_COUNT", "GIT_CONFIG_KEY", "GIT_CONFIG_VALUE"))
    }
    assert counted == {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "safe.directory", "GIT_CONFIG_VALUE_0": "*"}
    assert result["GIT_EDITOR"] == "true"


def test_names_cover_every_variable_git_clears_for_another_repository() -> None:
    listed = subprocess.run(["git", "rev-parse", "--local-env-vars"], capture_output=True, text=True, check=True).stdout
    # 上位のリポジトリの表示だけに使う名前で、Git 2.41より前だけが示す。  # pyfltr: allow-comment
    assert set(listed.split()) - {"GIT_INTERNAL_SUPER_PREFIX"} <= environment.LOCAL_NAMES
