import json
import os
import pathlib
import secrets
import subprocess
from collections.abc import Callable
from typing import NoReturn

import pytest
from agent_toolkit._atk import config
from agent_toolkit._common.completion_exit import LAUNCH_ENV
from agent_toolkit._testing.config_support import observe_stopping_subscriptions

from pytools import agent_launcher, codex_launcher
from pytools._internal import agent_launcher_arguments

type Entrypoint = Callable[..., NoReturn]


@pytest.mark.parametrize("completion", [False, True])
def test_claude_reclaims_owned_settings_when_child_cannot_start(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], completion: bool
) -> None:
    paths: list[pathlib.Path] = []
    marker = secrets.token_hex()

    def fail_launch(command: list[str], _env: dict[str, str]) -> int:
        if any(marker in value for value in command):
            pytest.fail("合成値が引数にある", pytrace=False)
        path = pathlib.Path(next(value.partition("=")[2] for value in command if value.startswith("--settings=")))
        assert path.is_file()
        paths.append(path)
        raise FileNotFoundError

    monkeypatch.setattr(agent_launcher, "_wait_for_claude", fail_launch)
    with pytest.raises(SystemExit) as exc:
        agent_launcher.main_sonnet(
            ["--settings", json.dumps({"env": {"CUSTOM_TEST_VALUE": marker}}), "--resume", "session-a"],
            resolve=lambda *_: tmp_path / "missing",
            home=tmp_path,
            isatty=lambda _: completion,
        )
    assert exc.value.code == 127
    assert "claudeコマンドが見つかりません" in capsys.readouterr().err
    assert len(paths) == 1 and not paths[0].exists()


@pytest.mark.parametrize("system", ["posix", "nt"])
@pytest.mark.parametrize("entrypoint", [agent_launcher.main_opus, agent_launcher.main_sonnet, agent_launcher.main_fable])
@pytest.mark.usefixtures("subscription_only_backend")
def test_selected_claude_subscription_reaches_child_and_preserves_prompt(monkeypatch, tmp_path, system, entrypoint):
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "synthetic-subscription")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "synthetic-other-account")
    monkeypatch.delenv(agent_launcher.connection_limit.ENV, raising=False)
    calls = []
    monkeypatch.setattr(agent_launcher, "_wait_for_claude", lambda argv, env: calls.append((argv, env)) or 0)

    with pytest.raises(SystemExit, match="^0$"):
        entrypoint(
            ["--subscription", "-p", "--", "--payg"],
            os_name=system,
            home=tmp_path,
            resolve=lambda *_args: tmp_path / "claude",
            isatty=lambda _fd: False,
        )

    argv, environment = calls[0]
    assert argv[-2:] == ["--", "--payg"]
    assert "--subscription" not in argv
    assert environment[agent_launcher.connection_limit.ENV] == "claude:subscription"
    assert "ANTHROPIC_API_KEY" not in environment


@pytest.mark.parametrize("system", ["posix", "nt"])
@pytest.mark.usefixtures("subscription_only_backend")
def test_selected_codex_subscription_uses_process_local_mcp_environment(monkeypatch, tmp_path, system):
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-other-account")
    monkeypatch.delenv(agent_launcher.connection_limit.ENV, raising=False)
    calls = []

    def observe(_binary, argv, environment):
        calls.append((argv, environment))
        raise SystemExit(0)

    def run(argv, *, env, check):
        assert not check
        calls.append((argv, env))
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(agent_launcher.codex_connection, "chatgpt_login", lambda _env, **_kwargs: True)
    monkeypatch.setattr(os, "execve", observe)
    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(SystemExit, match="^0$"):
        agent_launcher.main_sol(
            ["--subscription", "-m", "synthetic-model", "--", "--remote", "foo", "--credits"],
            os_name=system,
            home=tmp_path,
            resolve=lambda *_args: tmp_path / "codex",
        )

    argv, environment = calls[0]
    assert "--no-daemon" in argv
    assert argv[-4:] == ["--", "--remote", "foo", "--credits"]
    assert 'model_provider="openai"' in argv
    assert environment[agent_launcher.connection_limit.ENV] == "codex:subscription"
    assert "OPENAI_API_KEY" not in environment


@pytest.mark.parametrize("flags", [("--subscription", "--payg"), ("--credits",)])
def test_claude_refuses_conflicting_arguments_or_interactive_api_credits(monkeypatch, tmp_path, flags):
    monkeypatch.setattr(agent_launcher, "_wait_for_claude", lambda *_args: pytest.fail("本体は起動しない"))
    with pytest.raises(SystemExit, match="^2$"):
        agent_launcher.main_opus(list(flags), os_name="nt", home=tmp_path, resolve=lambda *_args: tmp_path / "claude")


@pytest.mark.parametrize("entrypoint", [agent_launcher.main_opus, agent_launcher.main_sonnet, agent_launcher.main_fable])
@pytest.mark.parametrize("print_option", [None, "-p", "--print"])
def test_claude_credits_are_only_available_for_print(monkeypatch, tmp_path, capsys, entrypoint, print_option):
    observe_stopping_subscriptions()
    config.save_mutable_settings({"claude_credits_env": "ANTHROPIC_API_KEY=synthetic-credits-key\n"})
    monkeypatch.delenv(agent_launcher.connection_limit.ENV, raising=False)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "synthetic-subscription")
    calls = []

    def launch(argv, env):
        settings_arg = next(arg.removeprefix("--settings=") for arg in argv if arg.startswith("--settings="))
        settings = json.loads(pathlib.Path(settings_arg).read_text(encoding="utf-8"))
        calls.append((argv, env, settings))
        return 0

    monkeypatch.setattr(agent_launcher, "_wait_for_claude", launch)
    args = ["--credits"] if print_option is None else ["--credits", print_option, "確認"]
    with pytest.raises(SystemExit) as caught:
        entrypoint(args, os_name="nt", home=tmp_path, resolve=lambda *_: tmp_path / "claude", isatty=lambda _: False)

    if print_option is None:
        assert caught.value.code == 2
        assert not calls
        assert "対話起動に使えません" in capsys.readouterr().err
    else:
        assert caught.value.code == 0
        [(argv, environment, settings)] = calls
        assert argv[-2:] == [print_option, "確認"]
        assert environment[agent_launcher.connection_limit.ENV] == "claude:credits"
        assert "CLAUDE_CODE_OAUTH_TOKEN" not in environment
        assert "ANTHROPIC_API_KEY" not in environment
        assert settings["apiKeyHelper"]


@pytest.mark.parametrize("entry", [agent_launcher.main_sol, agent_launcher.main_astra, agent_launcher.main_terra])
@pytest.mark.parametrize("selection", [[], ["--subscription"]])
@pytest.mark.parametrize(
    "spec",
    [
        ["-c", 'model="example"'],
        ["--config", 'model_reasoning_effort="high"'],
        ['-cmodel_reasoning_effort="low"'],
        ['--config=model="example"'],
    ],
)
@pytest.mark.usefixtures("subscription_only_backend")
def test_selected_codex_accepts_model_and_effort_config(monkeypatch, tmp_path, entry, selection, spec):
    calls = []
    monkeypatch.delenv(agent_launcher.connection_limit.ENV, raising=False)
    monkeypatch.setattr(agent_launcher.codex_connection, "chatgpt_login", lambda _env, **_kwargs: True)
    monkeypatch.setattr(subprocess, "run", lambda argv, **_kwargs: calls.append(argv) or subprocess.CompletedProcess(argv, 0))
    explicit_model = [] if any("model=" in item for item in spec) else ["-m", "example"]
    with pytest.raises(SystemExit, match="^0$"):
        entry(
            [*selection, *spec, *explicit_model, "exec", "prompt"],
            os_name="nt",
            home=tmp_path,
            resolve=lambda *_args: tmp_path / "codex",
            run=lambda argv: calls.append(argv) or 0,
        )
    assert calls[0][-len(spec + explicit_model + ["exec", "prompt"]) :] == [*spec, *explicit_model, "exec", "prompt"]


@pytest.mark.parametrize(
    "options",
    [
        ["-c", 'model_provider="other"'],
        ["-cmodel_providers.openai.requires_openai_auth=false"],
        ['--config=forced_login_method="api"'],
        ["--remote", "remote.example.invalid"],
    ],
)
def test_selected_codex_still_refuses_connection_overrides(options):
    with pytest.raises(ValueError, match="接続指定"):
        agent_launcher_arguments.require_codex_connection_arguments(options)


@pytest.mark.parametrize(("wrapper", "waits"), [("opus", True), ("poteto-mode", False)])
@pytest.mark.parametrize("selection", [[], ["--subscription"]])
@pytest.mark.usefixtures("subscription_only_backend")
def test_completion_wait_is_the_same_with_a_selected_connection(monkeypatch, tmp_path, wrapper, waits, selection):
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "synthetic-subscription")
    monkeypatch.delenv(agent_launcher.connection_limit.ENV, raising=False)
    environments = []

    def execute(*_args: object) -> NoReturn:
        environments.append(dict(os.environ))
        raise SystemExit(0)

    monkeypatch.setattr(agent_launcher, "_wait_for_claude", lambda _command, env: environments.append(env) or 0)
    monkeypatch.setattr(agent_launcher.os, "execv", execute)
    with pytest.raises(SystemExit, match="^0$"):
        getattr(agent_launcher, f"main_{wrapper.replace('-', '_')}")(
            [*selection, "hello"], home=tmp_path, os_name="posix", resolve=lambda *_: tmp_path / "claude", isatty=lambda _: True
        )
    assert [LAUNCH_ENV in env for env in environments] == [waits]


@pytest.mark.parametrize(
    ("arguments", "interactive", "conversation"),
    [
        ([], True, True),
        (["hello"], True, True),
        (["--env", "env-id"], True, True),
        (["--env", "env-id", "resume"], True, True),
        (["--env", "env-id", "exec", "hello"], False, True),
        (["--cloud", "--env", "env-id"], False, False),
        (["--cloud", "exec", "hello"], False, False),
        (["--worktree"], False, True),
        (["--env=env-id", "review"], False, True),
        (["--env", "env-id", "mcp", "list"], False, False),
        (["-c", "--help", "hello"], True, True),
        (["hello", "--help"], False, False),
        (["exec", "help"], False, False),
        (["exec", "--effort", "high", "help"], False, False),
        (["exec", "resume", "help"], False, True),
        (["-C", "--", "--remote", "foo"], True, True),
        (["--", "exec"], True, True),
        (["--no-daemon"], False, True),
    ],
)
def test_codex_launch_kind_skips_option_values(arguments, interactive, conversation):
    assert codex_launcher.is_interactive(arguments) is interactive
    assert codex_launcher.uses_startup_features(arguments) is conversation
