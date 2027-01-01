import ctypes
import json
import os
import pathlib
import signal
import subprocess
import sys
import threading
import tomllib

import pytest
from agent_toolkit._common import antigravity_cli, context_policy

import _test_helpers

REPO_ROOT = pathlib.Path(__file__).resolve().parent
CLEAR_PARENT_DEATH_SIGNAL = REPO_ROOT / ".chezmoi-source/dot_codex/clear_parent_death_signal.bash"
PR_SET_PDEATHSIG = 1


def _render_config(content: str) -> str:
    return _test_helpers.render_chezmoi_modify_template(
        REPO_ROOT / ".chezmoi-source/dot_codex/modify_private_config.toml", content
    )


def test_config_template_merges_commit_hook_with_existing_shell_environment() -> None:
    original = (
        "[shell_environment_policy]\n"
        'include_only = ["PATH", "OTHER"]\n'
        'exclude = ["UNRELATED_*"]\n'
        "[shell_environment_policy.set]\n"
        'OTHER = "retained"\n'
        "GIT_CONFIG_PARAMETERS = \"'color.ui'='never'\"\n"
    )
    first = _render_config(original)
    policy = tomllib.loads(first)["shell_environment_policy"]
    assert policy["exclude"] == ["UNRELATED_*"]
    grep = ["GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_0", "GIT_CONFIG_VALUE_0"]
    added = ["BASH_ENV"] if sys.platform == "linux" else []
    assert policy["include_only"] == ["PATH", "OTHER", "AGENT_TOOLKIT_COMMIT_HOOKS", "GIT_CONFIG_PARAMETERS", *grep, *added]
    settings = policy["set"]
    assert settings["OTHER"] == "retained"
    assert settings["GIT_CONFIG_PARAMETERS"].startswith("'color.ui'='never' 'core.hooksPath'=")
    assert settings["GIT_CONFIG_PARAMETERS"].count("core.hooksPath") == 1
    assert tomllib.loads(_render_config(first))["shell_environment_policy"] == policy


def test_config_template_keeps_users_git_config() -> None:
    own = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "color.ui", "GIT_CONFIG_VALUE_0": "never"}
    content = "[shell_environment_policy.set]\n" + "".join(f'{name} = "{value}"\n' for name, value in own.items())
    settings = tomllib.loads(_render_config(content))["shell_environment_policy"]["set"]
    assert {name: settings[name] for name in own} == own


def test_config_template_allows_grep_settings_when_the_filter_is_added_later() -> None:
    applied = tomllib.loads(_render_config(""))["shell_environment_policy"]["set"]
    grep = {
        name: value for name, value in applied.items() if name.startswith("GIT_CONFIG_") and name != "GIT_CONFIG_PARAMETERS"
    }
    content = '[shell_environment_policy]\ninclude_only = ["PATH"]\n[shell_environment_policy.set]\n'
    content += "".join(f'{name} = "{value}"\n' for name, value in grep.items())
    policy = tomllib.loads(_render_config(content))["shell_environment_policy"]
    assert grep.keys() <= set(policy["include_only"])


def _agent_git_environment(agent: str) -> dict[str, str]:
    if agent == "claude":
        managed = json.loads((REPO_ROOT / "share/claude_settings_json_managed.json").read_text(encoding="utf-8"))
        values = managed["env"]
    elif agent == "codex":
        values = tomllib.loads(_render_config(""))["shell_environment_policy"]["set"]
    else:
        values = antigravity_cli.launch_environment({})
    return {name: value for name, value in values.items() if name.startswith("GIT_CONFIG_") and name != "GIT_CONFIG_PARAMETERS"}


@pytest.mark.parametrize("agent", ["claude", "codex", "agy"])
def test_agents_git_grep_reads_unmarked_patterns_as_basic(tmp_path: pathlib.Path, agent: str) -> None:
    # test-copy-contract: 配布する設定を読んだ実際の`git grep`の検索結果を確かめる
    (tmp_path / "sample.txt").write_text("alpha\nbeta\ncall f(x)\n", encoding="utf-8")
    base = {name: value for name, value in os.environ.items() if not name.startswith("GIT_CONFIG")}
    environment = {
        **base,
        "GIT_CONFIG_GLOBAL": str(REPO_ROOT / ".chezmoi-source/dot_config/git/config"),
        "GIT_CONFIG_SYSTEM": os.devnull,
    }

    def grep(*pattern: str, env: dict[str, str]) -> list[str]:
        result = subprocess.run(
            ["git", "grep", "--no-index", "-h", "--no-line-number", *pattern, "--", "."],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        return result.stdout.splitlines()

    assert grep(r"alpha\|beta", env=environment) == []
    agents = {**environment, **_agent_git_environment(agent)}
    assert grep(r"alpha\|beta", env=agents) == ["alpha", "beta"]
    assert grep("f(", env=agents) == ["call f(x)"]
    for flag, pattern in (("-E", "alpha|beta"), ("-P", r"\w+ha|beta"), ("-F", "f(")):
        assert grep(flag, pattern, env=agents) == grep(flag, pattern, env=environment) != []


@pytest.mark.skipif(sys.platform != "linux", reason="親の終了で届く信号はLinuxだけの機能")
def test_config_template_keeps_users_bash_env() -> None:
    policy = tomllib.loads(_render_config(""))["shell_environment_policy"]
    assert pathlib.Path(policy["set"]["BASH_ENV"]).parts[-2:] == (".codex", CLEAR_PARENT_DEATH_SIGNAL.name)
    assert "include_only" not in policy
    content = _render_config('[shell_environment_policy.set]\nBASH_ENV = "/users/own"\n')
    assert tomllib.loads(content)["shell_environment_policy"]["set"]["BASH_ENV"] == "/users/own"


@pytest.mark.skipif(sys.platform != "linux", reason="親の終了で届く信号はLinuxだけの機能")
@pytest.mark.parametrize("option", ["-c", "-lc"])
@pytest.mark.parametrize(("cleared", "returncode"), [(False, -signal.SIGTERM), (True, 7)])
def test_command_survives_retirement_of_spawning_thread(
    tmp_path: pathlib.Path, option: str, cleared: bool, returncode: int
) -> None:
    libc = ctypes.CDLL(None)
    environment = {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"}
    if cleared:
        environment["BASH_ENV"] = str(CLEAR_PARENT_DEATH_SIGNAL)
    started: list[subprocess.Popen[str]] = []

    def spawn() -> None:
        process = subprocess.Popen(
            ["/bin/bash", option, 'echo "ready:$1:${BASH_ENV-unset}"; read -r _; exit 7', "name", "argument"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            env=environment,
            preexec_fn=lambda: libc.prctl(PR_SET_PDEATHSIG, signal.SIGTERM),
        )
        started.append(process)
        assert process.stdout is not None
        assert process.stdout.readline() == "ready:argument:unset\n"

    thread = threading.Thread(target=spawn)
    thread.start()
    thread.join()
    with started[0] as process:
        if not cleared:
            assert process.wait() == returncode
            return
        process.communicate("\n")
        assert process.returncode == returncode


@pytest.mark.parametrize("enabled", [False, True, None])
def test_config_template_preserves_explicit_plugin_enabled_state(enabled: bool | None) -> None:
    plugin_id = "agent-toolkit@ak110-dotfiles"
    content = f'[plugins."{plugin_id}"]\ncustom = "keep"\n'
    if enabled is not None:
        content += f"enabled = {str(enabled).lower()}\n"
    for _ in range(2):
        content = _render_config(content)
        plugin = tomllib.loads(content)["plugins"][plugin_id]
        assert plugin["custom"] == "keep"
        if enabled is None:
            assert "enabled" not in plugin
        else:
            assert plugin["enabled"] is enabled


def test_config_template_removes_only_toolkit_pyfltr_settings() -> None:
    original = (
        '[plugins."agent-toolkit@ak110-dotfiles".mcp_servers.pyfltr]\n'
        'default_tools_approval_mode = "approve"\n'
        '[mcp_servers.pyfltr]\ncommand = "user-pyfltr"\n'
    )
    rendered = tomllib.loads(_render_config(original))

    assert set(rendered["plugins"]["agent-toolkit@ak110-dotfiles"]["mcp_servers"]) == {"agents_server"}
    assert rendered["mcp_servers"]["pyfltr"] == {"command": "user-pyfltr"}


@pytest.mark.parametrize("existing", ["", 'personality = "friendly"\n', 'personality = "pragmatic"\n'])
def test_config_template_disables_personality_and_reapplies(existing: str) -> None:
    content = existing + 'model = "custom-model"\n[mcp_servers.custom]\ncommand = "custom-command"\n'
    for _ in range(2):
        content = _render_config(content)
        rendered = tomllib.loads(content)
        assert rendered["personality"] == "none"
        assert "model" not in rendered
        assert rendered["mcp_servers"]["custom"]["command"] == "custom-command"


def test_config_template_keeps_effort_and_profile_model() -> None:
    content = 'model_reasoning_effort = "high"\n[profiles.x]\nmodel = "profile-model"\n'
    rendered = tomllib.loads(_render_config(content))
    assert rendered["model_reasoning_effort"] == "high"
    assert rendered["profiles"]["x"]["model"] == "profile-model"


def test_config_template_applies_shared_limits_and_preserves_existing_values() -> None:
    template = REPO_ROOT / ".chezmoi-source/dot_codex/modify_private_config.toml"
    result = subprocess.run(
        [
            "chezmoi",
            "execute-template",
            "--file",
            str(template),
            "--with-stdin",
            "--working-tree",
            str(REPO_ROOT),
        ],
        input=('model = "gpt-test"\nproject_doc_max_bytes = 1\ntool_output_token_limit = 2\n[features]\nuser_feature = true\n'),
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    rendered = tomllib.loads(result.stdout)
    assert rendered["project_doc_max_bytes"] == 262144
    assert rendered["tool_output_token_limit"] == 20000
    assert rendered["suppress_unstable_features_warning"] is True
    assert "model" not in rendered
    assert rendered["features"]["reasoning_effort_override"] is True
    assert rendered["features"]["user_feature"] is True


@pytest.mark.parametrize(
    "context_config",
    [
        "",
        "model_context_window = 1000000\nmodel_auto_compact_token_limit = 400000\n",
        "model_context_window = 1000000\nmodel_auto_compact_token_limit = 900000\n",
        "model_context_window = 200000\nmodel_auto_compact_token_limit = 180000\n",
    ],
    ids=["absent", "old-400k", "old-900k", "different"],
)
def test_config_template_applies_context_overrides(context_config: str) -> None:
    template = REPO_ROOT / ".chezmoi-source/dot_codex/modify_private_config.toml"
    result = subprocess.run(
        ["chezmoi", "execute-template", "--file", str(template), "--with-stdin", "--working-tree", str(REPO_ROOT)],
        input=context_config + 'model = "gpt-test"\n[features]\nuser_feature = true\n',
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    rendered = tomllib.loads(result.stdout)
    assert isinstance(rendered["model_context_window"], int)
    assert rendered["model_context_window"] == 1000000
    assert isinstance(rendered["model_auto_compact_token_limit"], int)
    assert rendered["model_auto_compact_token_limit"] == context_policy.CODEX_FALLBACK_TOKENS
    assert "model" not in rendered
    assert rendered["features"]["user_feature"] is True


@pytest.mark.parametrize(
    "reasoning_config",
    [
        "",
        'model_reasoning_summary = "auto"\nhide_agent_reasoning = false\n',
        'model_reasoning_summary = "none"\nhide_agent_reasoning = true\n',
    ],
)
def test_config_template_removes_reasoning_overrides(reasoning_config: str) -> None:
    template = REPO_ROOT / ".chezmoi-source/dot_codex/modify_private_config.toml"
    result = subprocess.run(
        ["chezmoi", "execute-template", "--file", str(template), "--with-stdin", "--working-tree", str(REPO_ROOT)],
        input=reasoning_config + 'model = "gpt-test"\n[features]\nuser_feature = true\n',
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    rendered = tomllib.loads(result.stdout)
    assert "model_reasoning_summary" not in rendered
    assert "hide_agent_reasoning" not in rendered
    assert "model" not in rendered
    assert rendered["features"]["user_feature"] is True


@pytest.mark.parametrize("existing", ["", "[tui]\nmouse_scroll_speed = 1.0\nstatus_line_use_colors = true\n"])
def test_config_template_sets_mouse_scroll_speed_and_keeps_tui_keys(existing: str) -> None:
    content = existing
    for _ in range(2):
        content = _render_config(content)
        tui = tomllib.loads(content)["tui"]
        assert tui["mouse_scroll_speed"] == 5.0
        assert isinstance(tui["mouse_scroll_speed"], float)
        if existing:
            assert tui["status_line_use_colors"] is True


@pytest.mark.parametrize(
    "existing",
    [
        "",
        "[features.context_management]\nexperimental_mode = true\n",
        "[features.context_management]\nexperimental_mode = false\nother = 1\n",
    ],
    ids=["absent", "enabled", "disabled"],
)
def test_config_template_disables_experimental_context_management(existing: str) -> None:
    content = existing if existing else existing + "[features]\nuser_feature = true\n"
    for _ in range(2):
        content = _render_config(content)
        features = tomllib.loads(content)["features"]
        assert features["context_management"]["experimental_mode"] is False
        assert features["reasoning_effort_override"] is True
        if "other" in existing:
            assert features["context_management"]["other"] == 1
        if not existing:
            assert features["user_feature"] is True


@pytest.mark.skipif(sys.platform != "linux", reason="親の終了で届く信号はLinuxだけの機能")
# `-u`のログインシェルは、`/etc/profile`が未設定の変数を使うホストでは、bashが`BASH_ENV`を読まずに続けるため、組から除く。
# pyfltr: allow-comment(外部制約)
@pytest.mark.parametrize(
    ("option", "flags", "command"),
    [
        *(
            (option, flags, command)
            for option in ("-c", "-lc")
            for flags, command in (
                (["-e"], "false; echo continued"),
                (["-o", "pipefail"], "false | true"),
                (["-O", "failglob"], 'echo "$HOME"/*.missing'),
                (["+B"], '[[ "{a,b}" != "$(echo {a,b})" ]]'),
                (["-eo", "pipefail"], """bash -c '[[ $- == *e* || -o pipefail || -v BASH_ENV ]]'"""),
            )
        ),
        ("-c", ["-u"], 'echo "$missing"'),
        ("-c", ["-eu", "-o", "pipefail"], """bash -c '[[ $- == *e* || $- == *u* || -o pipefail || -v BASH_ENV ]]'"""),
    ],
)
def test_clearing_parent_death_signal_preserves_bash_options(
    tmp_path: pathlib.Path, option: str, flags: list[str], command: str
) -> None:
    args = ["/bin/bash", *flags, option, 'echo "$0:$1:${BASH_ENV-unset}"; ' + command, "name", "argument"]
    environment = {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"}
    direct = subprocess.run(args, env=environment, capture_output=True, check=False)
    environment["BASH_ENV"] = str(CLEAR_PARENT_DEATH_SIGNAL)
    result = subprocess.run(args, env=environment, capture_output=True, check=False)
    assert result.stdout == direct.stdout == b"name:argument:unset\n"
    assert result.returncode == direct.returncode != 0
