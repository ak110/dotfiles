import argparse
import json

import pytest

from agent_toolkit._atk import research_subscriptions, run_script
from agent_toolkit._testing import git_repository


@pytest.fixture(name="clones")
def _clones(tmp_path):
    remote = git_repository.init_bare_repository(tmp_path / "remote.git")
    first = git_repository.init_repository(
        tmp_path / "first",
        initial_branch="main",
        origin=str(remote),
        commit_message="初回",
    )
    git_repository.run_git(first, "push", "--set-upstream", "origin", "main")
    second = tmp_path / "second"
    git_repository.run_git(tmp_path, "clone", str(remote), str(second))
    return remote, first, second


def _run(*args):
    return run_script.dispatch(argparse.Namespace(script_name="research-sources", script_args=list(args)))


def test_answer_updates_latest_subscription_on_another_host(clones, monkeypatch, capsys):
    remote, first, second = clones
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(first))
    assert _run("--add-account=One", "--add-query=two words") == 0
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(second))
    assert _run("--remove-account=@one", "--add-account=Two") == 0
    assert _run("--remove-account=one", "--add-account=two") == 0

    assert research_subscriptions.read(second) == {"accounts": ("Two",), "queries": ("two words",)}
    assert research_subscriptions.read(first)["accounts"] == ("One",)
    exported = git_repository.git_output(remote, "show", f"HEAD:{research_subscriptions.FILENAME}")
    assert json.loads(exported) == {"accounts": ["Two"], "queries": ["two words"]}
    assert git_repository.git_output(remote, "rev-list", "--count", "HEAD") == "3"
    assert capsys.readouterr().out.count('"x_subscriptions"') == 3
