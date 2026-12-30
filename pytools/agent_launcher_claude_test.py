import json
import os
import pathlib
import re
import secrets
import sys
from collections.abc import Callable
from typing import Any, NoReturn

import pytest
from agent_toolkit._common.completion_exit import LAUNCH_ENV

from pytools import agent_launcher
from pytools._internal import agent_launcher_arguments

type Entrypoint = Callable[..., NoReturn]


def _capture_command(commands: list[list[str]]) -> Callable[[list[str]], int]:
    def run(arguments: list[str]) -> int:
        commands.append(arguments)
        return 0

    return run


@pytest.mark.parametrize("wrapper", ["opus", "sonnet", "fable"])
@pytest.mark.parametrize(
    ("state", "status", "display"),
    [
        ("exiting", 0, True),
        ("requested", 0, False),
        ("missing", 0, False),
        ("other-launch", 0, False),
        ("exiting", 17, False),
    ],
)
def test_claude_completion_after_child_exit(
    wrapper: str,
    state: str,
    status: int,
    display: bool,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capfd: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    marker = secrets.token_hex()
    paths: list[pathlib.Path] = []
    child_hint = "Resume this session with:\nclaude --resume session-a"
    actual_wait = agent_launcher._wait_for_claude
    events: list[dict] = [
        {
            "type": "assistant",
            "message": {
                "content": [
                    {
                        "type": "tool_use",
                        "name": "mcp__plugin_agent-toolkit_agents_server__send_to_user",
                        "id": call,
                        "input": {"kind": "completion", "message": message},
                    },
                ]
            },
        }
        for call, message in [("call-a", "完了報告\n\n本文"), ("call-b", "別の誤った報告")]
    ]
    events.extend(
        {
            "type": "user",
            "message": {
                "content": [
                    {"type": "tool_result", "tool_use_id": call, "content": json.dumps({"ok": ok}), "is_error": not ok},
                ]
            },
        }
        for call, ok in [("call-a", True), ("call-b", False)]
    )
    record = "".join(json.dumps(event) + "\n" for event in events)
    fake = tmp_path / "fake_claude.py"
    fake.write_text(
        f"""import json, os, pathlib, sys
root = pathlib.Path(os.environ["CLAUDE_CONFIG_DIR"])
launch = os.environ["AGENT_TOOLKIT_COMPLETION_LAUNCH_ID"]
with open(sys.argv[1], encoding="utf-8") as source:
    if json.load(source)["env"]["CUSTOM_TEST_VALUE"] != os.environ["SYNTHETIC_EXPECTATION"]:
        raise RuntimeError("設定が子に届かない")
state = {state!r}
if state != "missing":
    directory = root / "agent-toolkit-function-hooks"
    directory.mkdir()
    if state == "other-launch":
        launch, state = "a" * 32, "exiting"
    path = directory / f"completion-exit-{{launch}}.txt"
    path.write_text(json.dumps({{"session": "session-a", "call": "call-a", "status": state}}), encoding="utf-8")
path = root / "projects" / "test" / "session-a.jsonl"
path.parent.mkdir(parents=True)
path.write_text({record!r}, encoding="utf-8")
print({child_hint!r})
sys.exit({status})
""",
        encoding="utf-8",
    )

    def wait(command: list[str], env: dict[str, str]) -> int:
        assert command[-2:] == ["--resume", "session-a"]
        if any(marker in value for value in command):
            pytest.fail("合成値が引数にある", pytrace=False)
        path = pathlib.Path(next(value.partition("=")[2] for value in command if value.startswith("--settings=")))
        paths.append(path)
        return actual_wait([sys.executable, str(fake), str(path)], {**env, "SYNTHETIC_EXPECTATION": marker})

    monkeypatch.setattr(agent_launcher, "_wait_for_claude", wait)
    with pytest.raises(SystemExit) as error:
        getattr(agent_launcher, f"main_{wrapper}")(
            ["--settings", json.dumps({"env": {"CUSTOM_TEST_VALUE": marker}}), "--resume", "session-a"],
            home=tmp_path,
            resolve=lambda *_: pathlib.Path("claude"),
            isatty=lambda _: True,
        )
    assert error.value.code == status
    assert len(paths) == 1 and not paths[0].exists()
    output = capfd.readouterr().out
    assert output.startswith(child_hint + "\n")
    if display:
        assert output.splitlines()[:-2] == [
            *child_hint.splitlines(),
            "このセッションの完了報告:",
            "完了報告",
            "",
            "本文",
            "",
            "以上で、このセッションの作業は全て終わった。",
        ]
        assert output.splitlines()[-2] == "同じ起動方法で再開:"
        assert output.splitlines()[-1] == f"{wrapper} --resume session-a"
        assert "別の誤った報告" not in output
        assert not list((tmp_path / "agent-toolkit-function-hooks").iterdir())
    else:
        assert output == child_hint + "\n"


@pytest.mark.parametrize("entrypoint", [agent_launcher.main_opus, agent_launcher.main_sonnet, agent_launcher.main_fable])
@pytest.mark.parametrize(
    "args",
    [
        ["--print", "hello"],
        ["-p", "hello"],
        ["--resume", "--print", "hello"],
        ["-r", "-p", "hello"],
        ["--resume", "session-a", "-p"],
        ["--version"],
    ],
)
def test_claude_entrypoints_keep_noninteractive_path(
    entrypoint: Entrypoint,
    args: list[str],
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def run(command: list[str]) -> int:
        assert command[-len(args) :] == args
        print("本体出力")
        return 19

    with pytest.raises(SystemExit) as error:
        entrypoint(
            args,
            home=tmp_path,
            os_name="nt",
            resolve=lambda *_: pathlib.Path("claude"),
            isatty=lambda _: True,
            run=run,
        )
    assert error.value.code == 19
    assert capsys.readouterr().out == "本体出力\n"


@pytest.mark.parametrize("entrypoint", [agent_launcher.main_opus, agent_launcher.main_sonnet, agent_launcher.main_fable])
@pytest.mark.parametrize(
    "args",
    [
        [],
        ["hello"],
        ["--model", "sonnet"],
        ["--model=sonnet", "hello"],
        ["--model", "sonnet", "--resume", "session-a"],
        ["--model", "sonnet", "-r"],
        ["--model=sonnet", "--continue"],
        ["--resume"],
        ["-r", "session-a"],
        ["--continue"],
        ["two words"],
        ["--add-dir", "/one", "/two", "mcp"],
        ["--resume", "mcp"],
        ["--unknown-option", "hello"],
        ["--", "hello"],
        ["--", "--print"],
    ],
)
@pytest.mark.parametrize("fds", [{0, 1}, {0}, {1}])
def test_claude_resume_checks_both_terminal_descriptors(
    entrypoint: Entrypoint,
    args: list[str],
    fds: set[int],
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    launches: list[str] = []

    def wait(_command: list[str], env: dict[str, str]) -> int:
        launches.append(env[LAUNCH_ENV])
        return 21

    monkeypatch.setattr(agent_launcher, "_wait_for_claude", wait)
    with pytest.raises(SystemExit) as error:
        entrypoint(
            args,
            home=tmp_path,
            os_name="nt",
            resolve=lambda *_: pathlib.Path("claude"),
            isatty=lambda fd: fd in fds,
            run=lambda _: 19,
        )
    assert error.value.code == (21 if fds == {0, 1} else 19)
    assert len(launches) == (1 if fds == {0, 1} else 0)
    assert all(len(launch) == 32 for launch in launches)


@pytest.mark.parametrize("entrypoint", [agent_launcher.main_opus, agent_launcher.main_sonnet, agent_launcher.main_fable])
@pytest.mark.parametrize(
    "args",
    [
        ["--", "mcp", "list"],
        ["--model", "sonnet", "--", "mcp", "list"],
        ["mcp", "list"],
        ["auth", "status"],
        ["auto-mode"],
        ["plugins"],
        ["--bg", "hello"],
        ["--background", "hello"],
        ["--desktop", "--resume", "session-a"],
        ["--debug", "hooks", "plugins", "list"],
        ["--plugin-url", "https://example.invalid/plugin.zip", "mcp", "list"],
        ["--model=sonnet", "mcp", "list"],
        ["--unknown-option", "mcp", "list"],
        ["--add-dir=/missing", "mcp", "list"],
        ["--add-dir", "/one", "/two", "--debug", "hooks", "plugin", "list"],
        ["--cloud"],
        ["--environment", "remote-id"],
        ["-p", "hello"],
        ["--resume", "--print", "hello"],
        ["-r", "-p", "hello"],
    ],
)
def test_claude_noninteractive_launch_preserves_posix_execv(
    entrypoint: Entrypoint,
    args: list[str],
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv(LAUNCH_ENV, raising=False)

    def execv(path: str, command: list[str]) -> NoReturn:
        assert path == str(tmp_path / "claude")
        assert command[-len(args) :] == args
        assert LAUNCH_ENV not in os.environ
        print("本体出力")
        raise SystemExit(19)

    monkeypatch.setattr(agent_launcher.os, "execv", execv)
    monkeypatch.setattr(agent_launcher, "_run_completion_launcher", lambda *_: pytest.fail("別画面・非対話の起動は待機しない"))
    with pytest.raises(SystemExit) as error:
        entrypoint(args, home=tmp_path, os_name="posix", resolve=lambda *_: tmp_path / "claude", isatty=lambda _: True)
    assert error.value.code == 19
    assert capsys.readouterr().out == "本体出力\n"


def _claude_launch_help_contract() -> tuple[set[str], set[str], set[str], set[str], set[str]]:
    help_text = pathlib.Path(__file__).with_name("fixtures").joinpath("claude-2.1.332-help.txt").read_text(encoding="utf-8")
    option_text, command_text = help_text.split("\nOptions:\n", 1)[1].split("\nCommands:\n", 1)
    single: set[str] = set()
    optional: set[str] = set()
    variadic: set[str] = set()
    for names, value in re.findall(
        r"^  (-[a-zA-Z0-9-]+(?:, -[a-zA-Z0-9-]+)*) (<[^>]+>|\[[^\]]+\])",
        option_text,
        re.MULTILINE,
    ):
        (variadic if "..." in value else optional if value.startswith("[") else single).update(names.split(", "))
    hidden = {f"{option}-file" for option in re.findall(r"(--[a-z-]+)\[-file\]", option_text)}
    management = {
        name
        for aliases in re.findall(r"^  ([a-z][a-z-]*(?:\|[a-z][a-z-]*)*)(?= +)", command_text, re.MULTILINE)
        for name in aliases.split("|")
    }
    return single, optional, variadic, hidden, management


def test_claude_launch_option_and_command_lists_match_published_help() -> None:
    single, optional, variadic, hidden, management = _claude_launch_help_contract()
    assert single == agent_launcher_arguments._CLAUDE_VALUE_OPTIONS
    assert optional == agent_launcher_arguments._CLAUDE_OPTIONAL_VALUE_OPTIONS
    assert variadic == agent_launcher_arguments._CLAUDE_VARIADIC_OPTIONS
    assert hidden == agent_launcher_arguments._CLAUDE_HIDDEN_VALUE_OPTIONS
    assert management == agent_launcher_arguments._CLAUDE_MANAGEMENT_COMMANDS


def _claude_value_prefixes() -> list[list[str]]:
    single, optional, variadic, hidden, _ = _claude_launch_help_contract()
    prefixes = [[option, "value"] for option in sorted(single | optional | hidden)]
    prefixes.extend([option, "first", "second", "--verbose"] for option in sorted(variadic))
    prefixes.extend([f"{option}=value"] for option in sorted(variadic))
    return prefixes


@pytest.mark.parametrize("prefix", _claude_value_prefixes())
def test_each_value_option_before_a_claude_management_command_excludes_launch(prefix: list[str]) -> None:
    assert not agent_launcher_arguments.can_retain_claude_output([*prefix, "mcp", "list"], lambda _: True)
    assert not agent_launcher_arguments.claude_conversation([*prefix, "mcp", "list"])
    assert agent_launcher_arguments.claude_conversation([*prefix, "hello"])
    assert agent_launcher_arguments.can_retain_claude_output([*prefix, "hello"], lambda _: True) == (
        prefix[0] not in {"--cloud", "--environment"}
    )


@pytest.mark.parametrize(("mode", "expected"), [("false", "0"), ("true", "1")])
@pytest.mark.parametrize("full", [False, True])
def test_claude_code_mode_is_passed_in_settings_layer(
    mode: str, expected: str, full: bool, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_CODE_MODE", mode)
    opposite = "1" if expected == "0" else "0"
    user_settings = tmp_path / "user-settings.json"
    user_settings.write_text(
        json.dumps({"env": {"CLAUDE_CODE_EXPERIMENTAL_CODE_MODE": opposite, "USER_ONLY": "kept"}, "theme": "dark"}),
        encoding="utf-8",
    )
    commands: list[list[str]] = []
    settings: dict[str, Any] = {}
    runtime = tmp_path / "claude.exe"
    extra = {"enabledPlugins": {"custom@example": True}, "env": {"SECOND": "added"}}
    arguments = ["--settings", str(user_settings), f"--settings={json.dumps(extra)}", "-n", "name", "hello"]

    def read_child_settings(command: list[str]) -> int:
        commands.append(command)
        matches = [argument for argument in command if argument.startswith("--settings=")]
        assert len(matches) == 1
        path = pathlib.Path(matches[0].partition("=")[2])
        settings.update(json.loads(path.read_text(encoding="utf-8")))
        return 0

    with pytest.raises(SystemExit, match="0"):
        agent_launcher.main_poteto_mode(
            [*(["--full"] if full else []), *arguments],
            os_name="nt",
            home=tmp_path,
            resolve=lambda *_: runtime,
            run=read_child_settings,
        )
    settings_arguments = [argument for argument in commands[0] if argument.startswith("--settings")]
    assert len(settings_arguments) == 1
    assert not pathlib.Path(settings_arguments[0].partition("=")[2]).exists()
    assert settings["env"] == {"CLAUDE_CODE_EXPERIMENTAL_CODE_MODE": expected, "USER_ONLY": "kept", "SECOND": "added"}
    assert settings["theme"] == "dark"
    assert settings["enabledPlugins"]["pstack@pstack-claude"] is True
    assert settings["enabledPlugins"]["agent-toolkit@synced"] is False
    assert settings["enabledPlugins"]["custom@example"] is True
    if full:
        assert "playwright@claude-plugins-official" not in settings["enabledPlugins"]
    else:
        assert settings["enabledPlugins"]["playwright@claude-plugins-official"] is False
    assert ("syncClaudeAiPlugins" in settings) is not full
    assert commands[0][-3:] == ["-n", "name", "hello"]


@pytest.mark.parametrize(
    "arguments",
    [
        ["plugins", "list"],
        ["auto-mode"],
        ["upgrade"],
        ["--", "mcp", "list"],
        ["--add-dir", "a", "b", "--verbose", "doctor"],
        ["--worktree", "work", "logs", "1"],
        ["-d", "hooks", "auth", "status"],
        ["--version"],
    ],
)
def test_claude_management_command_receives_no_conversation_settings(arguments, tmp_path, capsys):
    commands: list[list[str]] = []
    options: dict[str, Any] = {
        "os_name": "nt",
        "home": tmp_path,
        "resolve": lambda *_: pathlib.Path("claude"),
        "run": _capture_command(commands),
        "isatty": lambda _: True,
    }
    with pytest.raises(SystemExit, match="^0$"):
        agent_launcher.main_opus(arguments, **options)
    assert commands == [["claude", "--permission-mode=auto", "--model=opus[1m]", *arguments]]

    with pytest.raises(SystemExit, match="^2$"):
        agent_launcher.main_opus(["--payg", *arguments], **options)
    assert "会話起動でのみ" in capsys.readouterr().err
    assert len(commands) == 1


@pytest.mark.parametrize("option", ["--append-system-prompt", "--name"])
def test_claude_option_value_is_not_read_as_an_option(option):
    arguments = [option, "--payg", "--print", "hello"]
    assert agent_launcher_arguments.connection_arguments("claude", arguments) == (None, arguments)
    assert agent_launcher_arguments.claude_conversation([option, "--version", "hello"])
