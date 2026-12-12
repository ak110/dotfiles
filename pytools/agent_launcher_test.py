import json
import os
import pathlib
import re
import secrets
import stat
import subprocess
import sys
from collections.abc import Callable
from typing import Any, NoReturn

import pytest
from agent_toolkit._common.completion_exit import LAUNCH_ENV
from agent_toolkit._testing.config_support import permit_credits

from pytools import agent_launcher
from pytools._internal import agent_launcher_arguments

# 計画で指定された分岐条件を、外部プロセスを起動せず直接検証する。
# pylint: disable=protected-access

type Entrypoint = Callable[..., NoReturn]


def _capture_command(commands: list[list[str]]) -> Callable[[list[str]], int]:
    def run(arguments: list[str]) -> int:
        commands.append(arguments)
        return 0

    return run


@pytest.mark.parametrize(
    ("entrypoint", "model_args"),
    [
        (
            agent_launcher.main_sonnet,
            ["--permission-mode=auto", "--model=sonnet[1m]"],
        ),
        (
            agent_launcher.main_opus,
            ["--permission-mode=auto", "--model=opus[1m]"],
        ),
        (
            agent_launcher.main_fable,
            [
                "--permission-mode=auto",
                "--model=fable",
                "--fallback-model=opus[1m]",
            ],
        ),
        (
            agent_launcher.main_poteto_mode,
            [
                "--permission-mode=auto",
                "--model=opus[1m]",
                '--settings={"enabledPlugins":{"agent-basics@ak110-dotfiles":false,'
                '"agent-toolkit@ak110-dotfiles":false,"agent-basics@synced":false,'
                '"agent-toolkit@synced":false,"pstack@pstack-claude":true}}',
            ],
        ),
    ],
)
def test_model_entrypoint_forwards_arguments_unchanged(
    entrypoint: Entrypoint, model_args: list[str], tmp_path: pathlib.Path
) -> None:
    commands: list[list[str]] = []

    def run(command: list[str]) -> int:
        commands.append(command)
        return 23

    with pytest.raises(SystemExit, match="23"):
        entrypoint(
            ["--version", "追加引数"],
            os_name="nt",
            home=tmp_path,
            which=lambda _name: None,
            resolve=lambda _name, _preferred: pathlib.Path("claude.exe"),
            run=run,
            isatty=lambda _: True,
        )

    assert commands == [["claude.exe", *model_args, "--version", "追加引数"]]


@pytest.mark.parametrize(
    ("argv", "return_code", "stdout_tty", "stderr_tty", "clear_bin"),
    [
        ([], 0, True, True, "c"),
        (["prompt"], 0, True, True, "c"),
        (["--help"], 0, True, True, "c"),
        ([], 1, True, True, "c"),
        ([], 0, False, True, "c"),
        ([], 0, True, False, "c"),
        ([], 0, True, True, None),
    ],
)
def test_launch_does_not_clear_terminal(
    argv: list[str],
    return_code: int,
    stdout_tty: bool,
    stderr_tty: bool,
    clear_bin: str | None,
    tmp_path: pathlib.Path,
) -> None:
    commands: list[list[str]] = []

    def which(name: str) -> str | None:
        if name == "claude":
            return "claude"
        return clear_bin

    def run(command: list[str]) -> int:
        commands.append(command)
        return 0 if command == ["c"] else return_code

    def isatty(fd: int) -> bool:
        return stdout_tty if fd == 1 else stderr_tty

    result = agent_launcher._run_claude(
        ("--model=test",),
        argv,
        os_name="nt",
        home=tmp_path,
        which=which,
        resolve=lambda _name, _preferred: pathlib.Path("claude"),
        run=run,
        isatty=isatty,
    )

    assert result == return_code
    assert len(commands) == 1
    assert commands[0][:2] == ["claude", "--model=test"]
    assert commands[0][len(commands[0]) - len(argv) :] == argv


def test_resolve_claude_bin_prefers_user_install_on_all_platforms(
    tmp_path: pathlib.Path,
) -> None:
    preferred = tmp_path / ".local" / "bin" / "claude"
    calls: list[tuple[str, tuple[pathlib.Path, ...]]] = []

    def resolve(name: str, directories: tuple[pathlib.Path, ...]) -> pathlib.Path:
        calls.append((name, directories))
        return preferred

    assert agent_launcher._resolve_claude_bin("posix", tmp_path, resolve) == str(preferred)
    assert agent_launcher._resolve_claude_bin("nt", tmp_path, resolve) == str(preferred)
    assert calls == [("claude", (preferred.parent,)), ("claude", (preferred.parent,))]


def test_missing_claude_returns_127(capsys: pytest.CaptureFixture[str], tmp_path: pathlib.Path) -> None:
    result = agent_launcher._run_claude(
        ("--model=test",),
        [],
        os_name="nt",
        home=tmp_path,
        which=lambda _: None,
        resolve=lambda _name, _preferred: None,
        run=lambda _: pytest.fail("コマンドは実行されない"),
        isatty=lambda _: True,
    )

    assert result == 127
    assert capsys.readouterr().err == (
        "claudeコマンドが見つかりません。~/.local/binとPATHの導入先を確認し、update-dotfilesを再実行してください。\n"
    )


@pytest.mark.parametrize(
    ("entrypoint", "model_args", "command_name"),
    [
        (agent_launcher.main_sonnet, ["--permission-mode=auto", "--model=sonnet[1m]"], "claude"),
        (agent_launcher.main_opus, ["--permission-mode=auto", "--model=opus[1m]"], "claude"),
        (
            agent_launcher.main_fable,
            ["--permission-mode=auto", "--model=fable", "--fallback-model=opus[1m]"],
            "claude",
        ),
    ],
)
def test_posix_launch_replaces_process_with_command_name(
    entrypoint: Entrypoint,
    model_args: list[str],
    command_name: str,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, list[str]]] = []
    command_path = tmp_path / command_name

    def execv(path: str, arguments: list[str]) -> NoReturn:
        calls.append((path, arguments))
        raise SystemExit(0)

    monkeypatch.setattr(agent_launcher.os, "execv", execv)
    with pytest.raises(SystemExit, match="0"):
        entrypoint(
            ["--version", "追加引数"],
            os_name="posix",
            home=tmp_path,
            resolve=lambda _name, _preferred: command_path,
            run=lambda _: pytest.fail("子プロセスは起動されない"),
        )

    assert calls == [(str(command_path), [command_name, *model_args, "--version", "追加引数"])]


@pytest.mark.parametrize(
    ("entrypoint", "family"),
    [
        (agent_launcher.main_astra, "astra"),
        (agent_launcher.main_sol, "sol"),
        (agent_launcher.main_terra, "terra"),
    ],
)
def test_codex_entrypoint_uses_latest_visible_model_and_same_startup_context(
    entrypoint: Entrypoint,
    family: str,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(os, "isatty", lambda _fd: False)
    commands: list[list[str]] = []
    runtime = str(tmp_path / "codex.exe")
    arguments = ["-C", str(tmp_path), "-c", 'model_reasoning_effort="medium"', "--", "--model"]

    def list_models(command: tuple[str, ...], *, cwd: str | None) -> list[dict[str, object]]:
        assert command == (runtime, "-c", 'model_reasoning_effort="medium"', "app-server", "--stdio")
        assert cwd == str(tmp_path)
        return [
            {"id": f"gpt-6.9-{family}"},
            {"model": f"gpt-6.12-{family}"},
            {"id": f"gpt-7-{family}", "hidden": True},
        ]

    def run(command: list[str]) -> int:
        commands.append(command)
        return 23

    monkeypatch.setattr(agent_launcher_arguments.codex_models, "list_models_at", list_models)
    with pytest.raises(SystemExit, match="23"):
        entrypoint(
            ["--full", *arguments],
            os_name="nt",
            home=tmp_path,
            resolve=lambda _name, _preferred: pathlib.Path(runtime),
            run=run,
        )

    assert commands == [[runtime, "-m", f"gpt-6.12-{family}", *arguments]]


@pytest.mark.parametrize(
    ("arguments", "defaults"),
    [
        (["--profile=work", "--model", "explicit"], []),
        (["-pwork"], []),
        (["--profile", "work"], []),
        (["--profile=work"], []),
        (["--model=explicit"], []),
        (["exec", "-m", "explicit", "prompt"], []),
        (["-mexplicit", "--model=second"], []),
        (["--version"], []),
        (["login", "status"], []),
        (["exec", "help"], []),
        (["e", "--json", "help"], []),
        (["exec", "--color", "always", "help"], []),
        (["exec", "--color=always", "help"], []),
        (["--oss"], []),
        (["-c", 'model_provider="custom"'], []),
        (["--config='model_provider' = custom", "-m", "explicit"], []),
    ],
)
def test_codex_launch_without_catalog(
    arguments: list[str], defaults: list[str], tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(os, "isatty", lambda _fd: False)
    commands: list[list[str]] = []
    runtime = tmp_path / "codex.exe"
    monkeypatch.setattr(agent_launcher_arguments.codex_models, "list_models_at", lambda *_, **__: pytest.fail("一覧は不要"))
    with pytest.raises(SystemExit, match="0"):
        agent_launcher.main_sol(
            ["--full", *arguments], os_name="nt", home=tmp_path, resolve=lambda *_: runtime, run=_capture_command(commands)
        )
    assert commands == [[str(runtime), *defaults, *arguments]]


@pytest.mark.parametrize(
    "entrypoint",
    [agent_launcher.main_sonnet, agent_launcher.main_opus, agent_launcher.main_fable, agent_launcher.main_poteto_mode],
)
@pytest.mark.parametrize("explicit", [["--model", "haiku"], ["--model=haiku"]])
def test_claude_explicit_model_is_not_duplicated(entrypoint: Entrypoint, explicit: list[str], tmp_path: pathlib.Path) -> None:
    commands: list[list[str]] = []
    runtime = tmp_path / "claude.exe"
    with pytest.raises(SystemExit, match="0"):
        entrypoint(explicit, os_name="nt", home=tmp_path, resolve=lambda *_: runtime, run=_capture_command(commands))
    assert commands[0][-len(explicit) :] == explicit
    assert not any(arg.startswith("--model=") for arg in commands[0][: -len(explicit)])
    if entrypoint is agent_launcher.main_fable:
        assert "--fallback-model=opus[1m]" in commands[0]
    if entrypoint is agent_launcher.main_poteto_mode:
        assert any(arg.startswith("--settings=") for arg in commands[0])


@pytest.mark.parametrize("arguments", [["--", "--model"], ["--append-system-prompt", "--model"], ["-n", "--model"]])
def test_claude_model_literal_does_not_remove_default(arguments: list[str], tmp_path: pathlib.Path) -> None:
    commands: list[list[str]] = []
    runtime = tmp_path / "claude.exe"
    with pytest.raises(SystemExit, match="0"):
        agent_launcher.main_opus(
            ["--full", *arguments], os_name="nt", home=tmp_path, resolve=lambda *_: runtime, run=_capture_command(commands)
        )
    assert commands[0][:3] == [str(runtime), "--permission-mode=auto", "--model=opus[1m]"]
    assert commands[0][3].startswith("--settings=")
    assert commands[0][4:] == arguments


def test_codex_explicit_help_prompt_and_openai_override_still_use_catalog(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    monkeypatch.setattr(agent_launcher_arguments.codex_models, "list_models_at", lambda *_a, **_kw: [{"model": "gpt-7-sol"}])
    arguments = ["-cmodel_provider=custom", "-c", "model_provider=openai", "exec", "--color", "always", "--", "help"]
    monkeypatch.setattr(os, "isatty", lambda _fd: False)
    commands: list[list[str]] = []
    runtime = tmp_path / "codex.exe"
    with pytest.raises(SystemExit, match="0"):
        agent_launcher.main_sol(
            ["--full", *arguments], os_name="nt", home=tmp_path, resolve=lambda *_: runtime, run=_capture_command(commands)
        )
    assert commands == [[str(runtime), "-m", "gpt-7-sol", *arguments]]


@pytest.mark.parametrize("missing_series", [False, True])
def test_codex_selection_failure_is_distinguished_and_safe(
    missing_series: bool, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: pathlib.Path
) -> None:
    def list_models(*_args: object, **_kwargs: object) -> list[dict[str, object]]:
        if missing_series:
            return [{"model": "gpt-7-astra"}]
        raise ValueError("private catalog error")

    monkeypatch.setattr(agent_launcher_arguments.codex_models, "list_models_at", list_models)
    with pytest.raises(SystemExit, match="1"):
        agent_launcher.main_sol(
            [], os_name="nt", home=tmp_path, resolve=lambda *_: pathlib.Path("codex"), run=lambda _: pytest.fail("起動しない")
        )
    error = capsys.readouterr().err
    assert ("sol系列がありません" if missing_series else "モデル一覧を取得できません") in error
    assert "--modelで完全なID" in error and "private catalog error" not in error


def test_codex_missing_returns_127(capsys: pytest.CaptureFixture[str], tmp_path: pathlib.Path) -> None:
    with pytest.raises(SystemExit, match="127"):
        agent_launcher.main_astra(
            [],
            os_name="nt",
            home=tmp_path,
            resolve=lambda _name, _preferred: None,
            run=lambda _: pytest.fail("コマンドは実行されない"),
        )

    assert capsys.readouterr().err == (
        "codexコマンドが見つかりません。~/.local/binとPATHの導入先を確認し、update-dotfilesを再実行してください。\n"
    )


def test_executable_search_keeps_symlink_path(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    binary = tmp_path / "binary"
    binary.write_text("#!/bin/sh\n", encoding="utf-8")
    binary.chmod(binary.stat().st_mode | stat.S_IXUSR)
    link = tmp_path / "claude"
    link.symlink_to(binary)
    monkeypatch.setattr(agent_launcher.common, "mise_shim_directories", set)
    monkeypatch.setenv("PATH", str(tmp_path))

    assert agent_launcher._resolve_executable("claude", ()) == link


@pytest.mark.parametrize(
    ("name", "command", "entrypoint"),
    [
        ("sonnet", "claude", agent_launcher.main_sonnet),
        ("opus", "claude", agent_launcher.main_opus),
        ("fable", "claude", agent_launcher.main_fable),
        ("poteto-mode", "claude", agent_launcher.main_poteto_mode),
        ("astra", "codex", agent_launcher.main_astra),
        ("sol", "codex", agent_launcher.main_sol),
        ("terra", "codex", agent_launcher.main_terra),
    ],
)
@pytest.mark.parametrize("flag", ["-h", "--help"])
def test_wrapper_help_without_resolving_cli(name, command, entrypoint, flag, capsys):
    def unexpected(*_args):
        pytest.fail("ヘルプ表示に本体CLIは不要")

    with pytest.raises(SystemExit, match="0"):
        entrypoint([flag], resolve=unexpected, run=unexpected)
    output = capsys.readouterr().out
    assert f"使い方: {name}" in output
    assert "既定:" in output
    assert f"`{command} --help`" in output


def test_get_claude_options_extracts_long_options() -> None:
    result = subprocess.CompletedProcess(
        args=["claude", "--help"],
        returncode=0,
        stdout="  -p, --print  Print\n  --model <model>\n  --model <model>\n",
        stderr="",
    )

    assert agent_launcher._get_claude_options("claude", run_help=lambda _: result) == ["--model", "--print"]


@pytest.mark.parametrize(
    "result",
    [None, subprocess.CompletedProcess(args=[], returncode=1, stdout="--model", stderr="")],
)
def test_get_claude_options_returns_empty_on_help_failure(
    result: subprocess.CompletedProcess[str] | None,
) -> None:
    assert agent_launcher._get_claude_options("claude", run_help=lambda _: result) == []


@pytest.mark.skipif(os.name == "nt", reason="bash補完の疎通確認はPOSIX専用")
def test_argcomplete_writes_claude_options_to_fd8(tmp_path: pathlib.Path) -> None:
    claude_bin = tmp_path / ".local" / "bin" / "claude"
    claude_bin.parent.mkdir(parents=True)
    claude_bin.write_text(
        ("#!/bin/sh\nprintf '  --model <model>\\n  --permission-mode <mode>\\n'\n"),
        encoding="utf-8",
    )
    claude_bin.chmod(claude_bin.stat().st_mode | stat.S_IXUSR)

    launcher = tmp_path / "sonnet"
    launcher.write_text(
        (f"#!{sys.executable}\nfrom pytools.agent_launcher import main_sonnet\nmain_sonnet()\n"),
        encoding="utf-8",
    )
    launcher.chmod(launcher.stat().st_mode | stat.S_IXUSR)

    completion_output = tmp_path / "completion-output"
    env = {
        **os.environ,
        "HOME": str(tmp_path),
        "_ARGCOMPLETE": "1",
        "_ARGCOMPLETE_IFS": "\v",
        "COMP_LINE": "sonnet --",
        "COMP_POINT": str(len("sonnet --")),
        "COMP_TYPE": "9",
        "COMP_WORDBREAKS": " ",
    }
    subprocess.run(
        [
            "bash",
            "-c",
            'exec 8>"$1"; exec "$2"',
            "bash",
            str(completion_output),
            str(launcher),
        ],
        check=True,
        env=env,
    )

    candidates = completion_output.read_text(encoding="utf-8").split("\v")
    assert "--model" in candidates
    assert "--permission-mode" in candidates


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


def _claude_launch_help_contract() -> tuple[set[str], set[str], set[str], set[str]]:
    help_text = pathlib.Path(__file__).with_name("fixtures").joinpath("claude-2.1.332-help.txt").read_text(encoding="utf-8")
    option_text, command_text = help_text.split("\nOptions:\n", 1)[1].split("\nCommands:\n", 1)
    single: set[str] = set()
    variadic: set[str] = set()
    for names, value in re.findall(
        r"^  (-[a-zA-Z0-9-]+(?:, -[a-zA-Z0-9-]+)*) (<[^>]+>|\[[^\]]+\])",
        option_text,
        re.MULTILINE,
    ):
        (variadic if "..." in value else single).update(names.split(", "))
    hidden = {f"{option}-file" for option in re.findall(r"(--[a-z-]+)\[-file\]", option_text)}
    management = {
        name
        for aliases in re.findall(r"^  ([a-z][a-z-]*(?:\|[a-z][a-z-]*)*)(?= +)", command_text, re.MULTILINE)
        for name in aliases.split("|")
    }
    return single, variadic, hidden, management


def test_claude_launch_option_and_command_lists_match_published_help() -> None:
    single, variadic, hidden, management = _claude_launch_help_contract()
    assert single == agent_launcher_arguments._CLAUDE_LAUNCH_VALUE_OPTIONS
    assert variadic == agent_launcher_arguments._CLAUDE_LAUNCH_VARIADIC_OPTIONS
    assert hidden == agent_launcher_arguments._CLAUDE_LAUNCH_HIDDEN_VALUE_OPTIONS
    assert management == agent_launcher_arguments._CLAUDE_MANAGEMENT_COMMANDS


def _claude_value_prefixes() -> list[list[str]]:
    single, variadic, hidden, _ = _claude_launch_help_contract()
    prefixes = [[option, "value"] for option in sorted(single | hidden)]
    # pyfltr: allow-comment -- 可変長引数は裸の位置引数まで消費するため、実物で成立する2形に限る。
    prefixes.extend([option, "first", "second", "--verbose"] for option in sorted(variadic))
    prefixes.extend([f"{option}=value"] for option in sorted(variadic))
    return prefixes


@pytest.mark.parametrize("prefix", _claude_value_prefixes())
def test_each_value_option_before_a_claude_management_command_excludes_launch(prefix: list[str]) -> None:
    assert not agent_launcher_arguments.can_retain_claude_output([*prefix, "mcp", "list"], lambda _: True)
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
    arguments = ["--settings", str(user_settings), "-n", "name", "hello"]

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
    assert settings["env"] == {"CLAUDE_CODE_EXPERIMENTAL_CODE_MODE": expected, "USER_ONLY": "kept"}
    assert settings["theme"] == "dark"
    assert settings["enabledPlugins"]["pstack@pstack-claude"] is True
    assert ("syncClaudeAiPlugins" in settings) is not full
    assert commands[0][-3:] == ["-n", "name", "hello"]


@pytest.mark.parametrize("completion", [False, True])
def test_claude_reclaims_owned_settings_when_child_cannot_start(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, completion: bool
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
            ["--subscription", "-m", "synthetic-model", "--", "--credits"],
            os_name=system,
            home=tmp_path,
            resolve=lambda *_args: tmp_path / "codex",
        )

    argv, environment = calls[0]
    assert "--no-daemon" in argv
    assert argv[-2:] == ["--", "--credits"]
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
    permit_credits(monkeypatch)
    credits_file = tmp_path / "credits.env"
    credits_file.write_text("ANTHROPIC_API_KEY=synthetic-credits-key\n", encoding="utf-8")
    monkeypatch.setattr(agent_launcher.claude_selection.config_env, "reference", lambda _key: str(credits_file))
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
