import os
import pathlib
import stat
import subprocess
import sys
import types
from collections.abc import Callable
from typing import NoReturn

import pytest
from agent_toolkit._common import startup_features

from pytools import agent_launcher, codex_launcher
from pytools._internal import agent_launcher_arguments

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
            resolve=lambda _name, _preferred: pathlib.Path("claude.exe"),
            run=run,
            isatty=lambda _: True,
        )

    assert commands == [["claude.exe", *model_args, "--version", "追加引数"]]


@pytest.mark.parametrize(
    ("argv", "return_code", "stdout_tty", "stderr_tty"),
    [
        ([], 0, True, True),
        (["prompt"], 0, True, True),
        (["--help"], 0, True, True),
        ([], 1, True, True),
        ([], 0, False, True),
        ([], 0, True, False),
    ],
)
def test_launch_does_not_clear_terminal(
    argv: list[str],
    return_code: int,
    stdout_tty: bool,
    stderr_tty: bool,
    tmp_path: pathlib.Path,
) -> None:
    commands: list[list[str]] = []

    def run(command: list[str]) -> int:
        commands.append(command)
        return return_code

    def isatty(fd: int) -> bool:
        return stdout_tty if fd == 1 else stderr_tty

    result = agent_launcher._run_model(
        "claude",
        ("--model=test",),
        argv,
        os_name="nt",
        home=tmp_path,
        resolve=lambda _name, _preferred: pathlib.Path("claude"),
        run=run,
        isatty=isatty,
        wrapper="other",
    )

    assert result == return_code
    assert len(commands) == 1
    assert commands[0][:2] == ["claude", "--model=test"]
    assert commands[0][len(commands[0]) - len(argv) :] == argv


def test_missing_claude_returns_127(capsys: pytest.CaptureFixture[str], tmp_path: pathlib.Path) -> None:
    result = agent_launcher._run_model(
        "claude",
        ("--model=test",),
        [],
        os_name="nt",
        home=tmp_path,
        resolve=lambda _name, _preferred: None,
        run=lambda _: pytest.fail("コマンドは実行されない"),
        isatty=lambda _: True,
        wrapper="other",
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


@pytest.mark.parametrize("option", ["--worktree", "--cloud"])
def test_codex_options_refused_with_a_remote_server_start_without_the_relay(
    option: str, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(codex_launcher, "run_interactive", lambda *_args, **_options: pytest.fail("中継を使わない"))
    commands: list[list[str]] = []
    runtime = tmp_path / "codex.exe"
    with pytest.raises(SystemExit, match="0"):
        agent_launcher.main_sol(
            ["-m", "explicit", option, "依頼"],
            os_name="nt",
            home=tmp_path,
            resolve=lambda *_: runtime,
            run=_capture_command(commands),
            isatty=lambda _: True,
        )
    startup = [] if option == "--cloud" else startup_features.codex_arguments()
    assert commands == [[str(runtime), *startup, "-m", "explicit", option, "依頼"]]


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
        (
            [
                "exec",
                "--web-search",
                "cached",
                "--approvals-reviewer",
                "user",
                "--service-tier",
                "fast",
                "--reasoning-summary",
                "auto",
                "--verbosity",
                "low",
                "--effort",
                "high",
                "help",
            ],
            [],
        ),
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


@pytest.mark.parametrize("standalone", [True, False])
def test_astra_uses_configured_codex(monkeypatch, tmp_path, standalone):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setenv("CODEX_INSTALL_DIR", str(tmp_path / "configured"))
    monkeypatch.setenv("PATH", str(tmp_path / "other"))
    if standalone:
        binary = tmp_path / "packages/standalone/current/bin" / ("codex.exe" if sys.platform == "win32" else "codex")
    else:
        binary = tmp_path / "configured/codex"
        other = tmp_path / "other/codex"
        other.parent.mkdir()
        other.touch(mode=0o755)
        monkeypatch.setattr(agent_launcher.codex_runtime, "sys", types.SimpleNamespace(platform="linux"))
    binary.parent.mkdir(parents=True)
    binary.touch(mode=0o755)
    commands = []
    with pytest.raises(SystemExit, match="^0$"):
        agent_launcher.main_astra(["exec", "--effort", "high", "help"], os_name="nt", run=_capture_command(commands))
    assert commands == [[str(binary), "exec", "--effort", "high", "help"]]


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


@pytest.mark.skipif(os.name == "nt", reason="POSIXの実行権限を確認する")
def test_codex_ignores_non_executable_candidates(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setenv("CODEX_INSTALL_DIR", str(tmp_path / "empty"))
    first, second = (tmp_path / name / "codex" for name in ("a", "b"))
    for path in (first, second):
        path.parent.mkdir()
        path.touch()
    monkeypatch.setenv("PATH", os.pathsep.join(map(str, (first.parent, second.parent))))
    second.chmod(0o755)
    assert agent_launcher._resolve_executable("codex", ()) == second
    second.chmod(0o644)
    assert agent_launcher._resolve_executable("codex", ()) is None
