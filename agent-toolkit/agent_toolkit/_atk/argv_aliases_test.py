import argparse
import pathlib

import pytest

from agent_toolkit import atk
from agent_toolkit._atk import argv_aliases, help_text, outcome, run_script
from agent_toolkit._testing import git_repository


@pytest.mark.parametrize(
    ("guessed", "actual"),
    [
        (["wait-ci", "--timeout", "5"], ["run-script", "wait-ci", "--", "--timeout", "5"]),
        (["wi", "improvement-intake", "add"], ["run-script", "improvement-intake", "--", "add"]),
        (["wi", "process-loop", "improvement-intake"], ["run-script", "improvement-intake", "--"]),
        (["run-script", "wait-ci", "--help"], ["run-script", "wait-ci", "--", "--help"]),
        (["run-script", "verify-command", "--", "--", "true"], ["run-script", "verify-command", "--", "--", "true"]),
        (["wi", "search", "語"], ["wi", "grep", "語"]),
        (["agents", "status"], ["agents", "list"]),
        (["agents", "status", "--json"], ["agents", "list", "--json"]),
        (["agents", "status", "a2-child"], ["agents", "show", "a2-child"]),
        (["agents", "result", "a2-child"], ["agents", "logs", "--responses", "a2-child"]),
        (["wi", "read", "WI"], ["wi", "show", "WI"]),
        (["agents", "send_message", "--schema"], ["agents", "send-message", "--schema"]),
        (["run-script", "--help"], ["run-script", "--help"]),
        (["wi", "grep", "wait-ci"], ["wi", "grep", "wait-ci"]),
        (["wi", "list", "--grep", "-語", "--state=all"], ["wi", "grep", "--regexp=-語", "--state=all"]),
        (["wi", "list", "--state=all", "--grep=語"], ["wi", "grep", "--regexp=語", "--state=all"]),
        (["wi", "list", "--grep"], ["wi", "list", "--grep"]),
        (["wi", "list", "20261225-022021-261.md"], ["wi", "show", "20261225-022021-261.md"]),
        (["wi", "list", "--skip-pull", "20261225-022021-261"], ["wi", "show", "--skip-pull", "20261225-022021-261"]),
        (
            ["wi", "list", "--staleness-for", "20261225-022021-261.md"],
            ["wi", "list", "--staleness-for", "20261225-022021-261.md"],
        ),
        (["config", "show", "remote_hosts"], ["config", "get", "remote_hosts"]),
        (["config", "remote_hosts"], ["config", "get", "remote_hosts"]),
        (["config", "repositories"], ["config", "get", "repositories"]),
        (["config", "show"], ["config", "show"]),
        (["config", "set", "remote_hosts", "a"], ["config", "set", "remote_hosts", "a"]),
        (["wi", "attach", "WI", "b.png", "--replace", "a.png"], ["wi", "attach", "--replace", "WI", "b.png", "a.png"]),
        (["wi", "attach", "WI", "a.png"], ["wi", "attach", "WI", "a.png"]),
        ([], []),
    ],
)
def test_guessed_names_reach_the_same_operation(guessed: list[str], actual: list[str]) -> None:
    assert argv_aliases.resolve(guessed) == actual


def _commands(parser: argparse.ArgumentParser, prefix: tuple[str, ...] = ()) -> set[tuple[str, ...]]:
    found: set[tuple[str, ...]] = set()
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, child in action.choices.items():
                found |= {(*prefix, name)} | _commands(child, (*prefix, name))
    return found


def test_aliases_never_hide_a_command_and_never_change_state_under_another_name() -> None:
    commands = _commands(atk._build_parser())
    scripts = {(*prefix, name) for prefix in argv_aliases.SCRIPT_PREFIXES for name in run_script.SCRIPT_PATHS}
    assert not commands & (scripts | argv_aliases.ALIASES.keys())
    assert all(argv_aliases.resolve(list(command)) == list(command) for command in commands)
    for guessed, actual in argv_aliases.ALIASES.items():
        assert actual in commands
        spelling_only = [word.replace("_", "-") for word in guessed] == list(actual)
        assert spelling_only or f"atk {' '.join(actual)}" in outcome.READ_ONLY_COMMANDS | {"atk config usage"}


def test_noun_help_lists_the_arguments_of_every_subcommand(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit, match="0"):
        atk.main(["wi", "--help"])
    output = capsys.readouterr().out
    assert "[FILENAME] [--append] [--body-file PATH]" in output
    assert "<FILENAME> (--body-file PATH | --question-file PATH) [--post ID]" in output


def test_preferred_options_exist() -> None:
    root = atk._build_parser()
    for command, options in help_text.MAIN_OPTIONS.items():
        parser = root
        for name in command.split()[1:]:
            parser = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction)).choices[name]
        assert set(options) <= parser._option_string_actions.keys(), command


def test_omitted_repository_is_taken_from_the_worktree_and_shown(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    git_repository.init_repository(tmp_path)
    git_repository.run_git(tmp_path, "remote", "add", "origin", "https://github.com/example/project.git")
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit) as exited:
        atk.main(["review-audit", "list"])
    assert exited.value.code == 0
    assert "対象: example/project" in capsys.readouterr().err
