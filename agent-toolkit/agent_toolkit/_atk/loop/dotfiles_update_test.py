from __future__ import annotations

import contextlib
import dataclasses
import datetime
import io
import json
import pathlib
import subprocess
from collections.abc import Mapping
from typing import Any, cast

import pytest

from agent_toolkit._atk import publisher
from agent_toolkit._atk import service_versions as versions
from agent_toolkit._atk.loop import (
    dotfiles_update,
    failure_questions,
    orchestrator_status,
    periodic_commands,
    runner,
    supervisor,
    supervisor_records,
)
from agent_toolkit._atk.loop.message_box_test import NOW, _hosts, _poll_every_step  # noqa: F401
from agent_toolkit._atk.wi import layout
from agent_toolkit._common import loop_cgroup, process_tree, state_paths, storage_locations
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.process_loop_snapshot_support import git

pytestmark = [pytest.mark.usefixtures("agents_server_isolation")]


def _completed(argv: list[str], returncode: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(argv, returncode, stdout=stdout, stderr=stderr)


def _mismatch(*_args: object) -> dotfiles_update._VersionResult:  # noqa: SLF001
    return dotfiles_update._VersionResult("mismatch", 0, "不一致")  # noqa: SLF001


def test_only_the_updater_leaves_the_service(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []
    environments: list[dict[str, str]] = []

    def run(argv: list[str], **options: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        environments.append({name: value for name, value in options["env"].items() if name in {"KEPT", "REQUEST"}})
        if "stdout" in options:
            options["stdout"].write(b"updated")
            options["stderr"].write(b"warning")
        return _completed(argv)

    monkeypatch.setattr(loop_cgroup, "in_service", lambda _: True)
    monkeypatch.setattr(process_tree, "run_with_timeout", run)
    command = ["update-dotfiles", "--published-head", "a" * 40]
    monkeypatch.setenv("KEPT", "1")
    result = dotfiles_update._default_run(command, tmp_path, 10, environment={"REQUEST": "a"})  # noqa: SLF001
    assert environments.pop() == {"KEPT": "1", "REQUEST": "a"}
    assert (result.stdout, result.stderr) == ("updated", "warning")
    dotfiles_update._default_run(["git", "status"], tmp_path, 10)  # noqa: SLF001
    monkeypatch.setattr(loop_cgroup, "in_service", lambda _: False)
    dotfiles_update._default_run(command, tmp_path, 10, environment={"REQUEST": "b"})  # noqa: SLF001
    assert environments == [{"KEPT": "1"}, {"KEPT": "1", "REQUEST": "b"}]
    assert calls == [[*loop_cgroup.SCOPE, *command], ["git", "status"], command]


def test_select_develop_candidate_skips_unverified_first_attempt(tmp_path: pathlib.Path) -> None:
    tip = "a" * 40
    rerun_only = "b" * 40
    cancelled = "c" * 40
    good = "d" * 40
    not_ancestor = "e" * 40

    runs = [
        {"databaseId": 101, "headSha": not_ancestor, "status": "completed", "conclusion": "success"},
        {"databaseId": 102, "headSha": tip, "status": "in_progress", "conclusion": None},
        {"databaseId": 103, "headSha": rerun_only, "status": "completed", "conclusion": "success"},
        {"databaseId": 104, "headSha": cancelled, "status": "completed", "conclusion": "cancelled"},
        {"databaseId": 105, "headSha": good, "status": "completed", "conclusion": "success"},
    ]
    attempts = {
        102: {"status": "in_progress", "conclusion": None},
        103: {"status": "completed", "conclusion": "failure"},
        104: {"status": "completed", "conclusion": "cancelled"},
        105: {"status": "completed", "conclusion": "success"},
    }
    ancestors = {tip, rerun_only, cancelled, good}

    def fake_run(argv: list[str], cwd: pathlib.Path, timeout: float) -> subprocess.CompletedProcess[str]:
        if argv[:3] == ["git", "rev-parse", "--abbrev-ref"]:
            return _completed(argv, 0, "origin/develop\n")
        if argv[:2] == ["git", "fetch"]:
            return _completed(argv, 0)
        if argv[:3] == ["git", "remote", "get-url"]:
            return _completed(argv, 0, "https://github.com/ak110/dotfiles.git\n")
        if argv[:3] == ["gh", "run", "list"]:
            return _completed(argv, 0, json.dumps(runs))
        if argv == ["git", "rev-parse", "--verify", "HEAD^{commit}"]:
            return _completed(argv, stdout=tip)
        if argv[:3] == ["git", "merge-base", "--is-ancestor"]:
            return _completed(argv, 0 if argv[3].removesuffix("^{commit}") in ancestors else 1)
        if argv[:2] == ["gh", "api"] and "/attempts/1" in argv[2]:
            run_id = int(argv[2].split("/runs/")[1].split("/")[0])
            return _completed(argv, 0, json.dumps(attempts[run_id]))
        raise AssertionError(f"unexpected command: {argv}")

    result = dotfiles_update.select_candidate(
        tmp_path,
        run=fake_run,
        version_probe=_mismatch,
    )
    assert result.status == "update"
    assert result.branch == "develop"
    assert result.candidate == good


@pytest.mark.parametrize(
    ("newer", "candidate"),
    [
        (("in_progress", None), True),
        (("completed", "cancelled"), True),
        (("completed", "success"), True),
        (("completed", "failure"), False),
        (None, False),
    ],
)
def test_later_run_of_the_commit_does_not_hide_its_first_success(
    tmp_path: pathlib.Path, newer: tuple[str, str | None] | None, candidate: bool
) -> None:
    sha = "a" * 40

    def fake_run(argv: list[str], cwd: pathlib.Path, timeout: float) -> subprocess.CompletedProcess[str]:
        if argv[:3] == ["gh", "run", "list"]:
            return _completed(argv, 0, json.dumps([{"databaseId": run_id, "headSha": sha} for run_id in (2, 1)]))
        if argv[:2] == ["gh", "api"]:
            attempt = newer if "/runs/2/" in argv[2] else ("completed", "success")
            if attempt is None:
                return _completed(argv, 1)
            return _completed(argv, 0, json.dumps({"status": attempt[0], "conclusion": attempt[1]}))
        return _completed(argv)

    selected, _ = dotfiles_update._select_develop_candidate(tmp_path, "o/r", "origin/develop", fake_run)  # noqa: SLF001
    assert selected == (sha if candidate else None)


def test_apply_update_runs_once_per_candidate_and_skips_when_no_candidate(tmp_path: pathlib.Path) -> None:
    candidate = "f" * 40
    update_calls: list[list[str]] = []

    def fake_run(argv: list[str], cwd: pathlib.Path, timeout: float, **_options: Any) -> subprocess.CompletedProcess[str]:
        if argv[:3] == ["git", "rev-parse", "--abbrev-ref"]:
            return _completed(argv, 0, "origin/master\n")
        if argv[:2] == ["git", "fetch"]:
            return _completed(argv, 0)
        if argv[:3] == ["git", "rev-parse", "--verify"]:
            return _completed(argv, 0, f"{candidate}\n")
        if argv[0] == "update-dotfiles":
            update_calls.append(argv)
            return _completed(argv, 1, stderr="update error\n")
        raise AssertionError(f"unexpected command: {argv}")

    attempted: set[str] = set()
    first = dotfiles_update.apply_update(
        tmp_path, attempted=attempted, run=fake_run, command="update-dotfiles", version_probe=_mismatch
    )
    assert (first.status, first.versions) == ("failed", "mismatch")
    assert first.candidate == candidate
    assert update_calls == [["update-dotfiles", "--published-head", candidate]]

    attempted.add(candidate)
    second = dotfiles_update.apply_update(
        tmp_path, attempted=attempted, run=fake_run, command="update-dotfiles", version_probe=_mismatch
    )
    assert second.status == "failed"
    assert len(update_calls) == 1

    def fake_no_candidate(argv: list[str], cwd: pathlib.Path, timeout: float) -> subprocess.CompletedProcess[str]:
        if argv[:3] == ["git", "rev-parse", "--abbrev-ref"]:
            return _completed(argv, 0, "origin/develop\n")
        if argv[:2] == ["git", "fetch"]:
            return _completed(argv, 0)
        if argv[:3] == ["git", "remote", "get-url"]:
            return _completed(argv, 0, "https://github.com/ak110/dotfiles.git\n")
        if argv[:3] == ["gh", "run", "list"]:
            return _completed(argv, 0, "[]")
        raise AssertionError(f"unexpected command: {argv}")

    third = dotfiles_update.apply_update(tmp_path, attempted=set(), run=fake_no_candidate, command="update-dotfiles")
    assert (third.status, third.selection) == ("no_candidate", "no_candidate")
    assert len(update_calls) == 1


@pytest.mark.parametrize(
    ("update_result", "expect_uwi", "expected_snippet"),
    [
        (
            dotfiles_update.UpdateResult("updated", candidate="1" * 40, branch="develop", reason="候補111111111111へ更新した"),
            False,
            "",
        ),
        (
            dotfiles_update.UpdateResult("failed", candidate="2" * 40, branch="develop", reason="update-dotfilesが終了1で失敗"),
            True,
            "配布物の自動更新に失敗しました",
        ),
        (
            dotfiles_update.UpdateResult(
                "no_candidate", branch="develop", reason="初回のCIが完了・成功した公開候補が見つからない"
            ),
            True,
            "取り込める新しい配布物の候補がありません",
        ),
    ],
)
def test_supervisor_launch_failure_triggers_distribution_update(
    hosts,
    monkeypatch: pytest.MonkeyPatch,
    update_result: dotfiles_update.UpdateResult,
    expect_uwi: bool,
    expected_snippet: str,
) -> None:
    (host,) = hosts("local")
    ops = host.ops
    recover_calls: list[set[str]] = []
    opened: list[str] = []

    def fake_recover(attempted: set[str]) -> dotfiles_update.UpdateResult:
        recover_calls.append(set(attempted))
        return update_result

    def fake_open(proposal: str, title: str, *, context: Mapping[str, Any] | None = None) -> str:
        name = failure_questions.open_question(host.notes, proposal, title, context=context)
        opened.append(name)
        return name

    monkeypatch.setattr(ops, "recover_distribution", fake_recover, raising=False)
    monkeypatch.setattr(ops, "open_failure", fake_open)

    loop = supervisor.Supervisor(host.directory, ops, box=host.notes)
    loop._failure_continues(NOW, "launch", "起動", "failed", auth={"kind": "none", "engines": []})
    assert recover_calls == []
    loop._failure_continues(
        NOW + supervisor_records.FAILURE_NOTICE_SECONDS,
        "launch",
        "起動",
        "failed",
        auth={"kind": "none", "engines": []},
    )
    assert len(recover_calls) == 1
    assert bool(opened) is expect_uwi
    if expect_uwi:
        body = layout.entry_path(host.notes, opened[0]).read_text(encoding="utf-8")
        assert expected_snippet in body
        assert "復旧のために操作する必要はありません" not in body
        waits = orchestrator_status.launch_waits(
            {
                "distribution_update_status": loop.state.distribution_update_status,
            }
        )
        assert any("配布物" in item for item in waits)
    else:
        assert loop.state.distribution_update_attempted == ["1" * 40]
        assert loop.state.distribution_update_status is not None
        assert loop.state.distribution_update_status["status"] == "updated"
        assert orchestrator_status.launch_waits({"distribution_update_status": loop.state.distribution_update_status}) == []


_FAKE_SECRET = "fake-update-credential"


def _failed_update(tmp_path: pathlib.Path) -> dotfiles_update.UpdateResult:
    def run(argv: list[str], _cwd: pathlib.Path, _timeout: float, **_options: Any) -> subprocess.CompletedProcess[str]:
        if argv[0] == "fixture-update":
            return _completed(
                argv,
                1,
                stdout="古い行\n" * 100 + "## chezmoi apply (post-apply実行)\nchezmoi: 合成した失敗の理由\n",
                stderr=f"password={_FAKE_SECRET}\n次の操作: 失敗理由を確認し、再実行してください。\n",
            )
        return _completed(argv, stdout={"--abbrev-ref": "origin/master", "--verify": "a" * 40}.get(argv[2], ""))

    return dotfiles_update.apply_update(tmp_path, attempted=set(), run=run, command="fixture-update", version_probe=_mismatch)


def test_a_failed_update_hands_over_the_redacted_output(hosts, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    result = _failed_update(tmp_path)
    assert result.status == "failed" and result.reason.count("古い行") < 30

    home = tmp_path / "home"
    (home / "dotfiles" / ".git").mkdir(parents=True)
    monkeypatch.setattr(storage_locations, "home", lambda: home)
    monkeypatch.setattr(dotfiles_update, "apply_update", lambda _repo, **_known: result)
    monkeypatch.setattr(dotfiles_update, "saved_log", lambda *_args: "記録なし")
    context = periodic_commands.Context(tmp_path / "loop", "supervisor", NOW, NOW, tmp_path / "notes")
    handed = periodic_commands.execute("dotfiles-update", context)
    assert handed.handoff
    (saved,) = (context.directory / "commands").glob("dotfiles-output-*.txt")
    output = saved.read_text(encoding="utf-8")
    assert output.count("古い行") == 100 and "次の操作: 失敗理由を確認し" in output and _FAKE_SECRET not in output

    (host,) = hosts("local")
    opened: list[str] = []

    def open_failure(proposal: str, title: str, *, context: Mapping[str, Any] | None = None) -> str:
        opened.append(failure_questions.open_question(host.notes, proposal, title, context=context))
        return opened[-1]

    monkeypatch.setattr(host.ops, "recover_distribution", lambda _attempted: result, raising=False)
    monkeypatch.setattr(host.ops, "open_failure", open_failure)
    loop = supervisor.Supervisor(host.directory, host.ops, box=host.notes)
    for at in (NOW, NOW + supervisor_records.FAILURE_NOTICE_SECONDS):
        loop._failure_continues(at, "launch", "起動", "failed", auth={"kind": "none", "engines": []})
    status = loop.state.distribution_update_status
    assert status is not None
    question = layout.entry_path(host.notes, opened[0]).read_text(encoding="utf-8")
    assert "    ## chezmoi apply" in question, "出力の見出しを質問の見出しにしない"
    for text in (handed.text, status["reason"], question):
        assert "合成した失敗の理由" in text and "次の操作: 失敗理由を確認し" in text
        assert _FAKE_SECRET not in text


def test_dotfiles_candidate_cli_reports_failure_on_stderr(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import argparse  # noqa: PLC0415

    from agent_toolkit._atk.loop import cli as loop_cli  # noqa: PLC0415

    args = argparse.Namespace(repo=tmp_path, json=False)
    assert loop_cli.cmd_dotfiles_candidate(args) == 1
    captured = capsys.readouterr()
    assert "状態: error" in captured.out
    assert "失敗: " in captured.err
    assert "次の操作: " in captured.err


@pytest.mark.parametrize(
    "case", ["nonzero", "empty", "wrong-oid", "wrong-branch", "wrong-checkout", "duplicate", "complex", "timeout", "launch"]
)
def test_version_error_does_not_hold_back_the_published_update(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    published = "a" * 40
    mismatch = {"status": "mismatch", "published": published, "branch": "master", "checkout": str(tmp_path.resolve())}

    def failed_probe(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if case == "timeout":
            raise subprocess.TimeoutExpired("fixture", 1)
        if case == "launch":
            raise OSError("fixture")
        stdout = {
            "nonzero": json.dumps(mismatch),
            "empty": "",
            "wrong-oid": json.dumps({**mismatch, "published": "b" * 40}),
            "wrong-branch": json.dumps({**mismatch, "branch": "develop"}),
            "wrong-checkout": json.dumps({**mismatch, "checkout": str(tmp_path / "other")}),
            "duplicate": json.dumps(mismatch)[:-1] + ', "status": "mismatch"}',
            "complex": json.dumps({**mismatch, "status": ["mismatch"]}),
        }[case]
        return _completed([], int(case == "nonzero"), stdout)

    def git_only(argv: list[str], _cwd: pathlib.Path, _timeout: float, **_options: Any) -> subprocess.CompletedProcess[str]:
        if argv[:3] == ["git", "rev-parse", "--abbrev-ref"]:
            return _completed(argv, stdout="origin/master")
        if argv[:2] == ["git", "fetch"]:
            return _completed(argv)
        if argv[:3] == ["git", "rev-parse", "--verify"]:
            return _completed(argv, stdout=published)
        assert argv == ["fixture-update", "--published-head", published]
        updates.append(published)
        return _completed(argv)

    updates: list[str] = []
    monkeypatch.setattr(dotfiles_update.children, "atk", failed_probe)
    monkeypatch.setattr(dotfiles_update, "_VERSION_RETRY_SECONDS", 0)
    selection = dotfiles_update.select_candidate(tmp_path, run=git_only)
    assert selection.status == "update" and selection.candidate == published and selection.reason
    result = dotfiles_update.apply_update(tmp_path, attempted=set(), command="fixture-update", run=git_only)
    assert (result.status, result.versions, updates) == ("updated", "error", [published])
    assert f"更新前の{selection.reason}" in result.reason
    again = dotfiles_update.apply_update(tmp_path, attempted={published}, command="fixture-update", run=git_only)
    assert again.status == "failed" and selection.reason in again.reason and updates == [published]


@pytest.mark.parametrize("exit_code", [0, 1])
def test_update_result_keeps_why_the_versions_could_not_be_read_before_it(
    checkout: tuple[pathlib.Path, str, str, str], exit_code: int
) -> None:
    repo, _old, head, _divergent = checkout
    run_ci = _fixture_ci(repo, head, head)
    probes = [
        dotfiles_update._VersionResult("error", 1, "照合の失敗"),  # noqa: SLF001
        dotfiles_update._VersionResult("match", 0, "一致"),  # noqa: SLF001
    ]

    def run(argv: list[str], cwd: pathlib.Path, timeout: float, **_options: Any) -> subprocess.CompletedProcess[str]:
        return _completed(argv, exit_code) if argv[0] == "fixture-update" else run_ci(argv, cwd, timeout)

    result = dotfiles_update.apply_update(
        repo, attempted=set(), run=run, command="fixture-update", version_probe=lambda *_args: probes.pop(0)
    )
    assert result.status == ("failed" if exit_code else "updated")
    assert "更新前の照合の失敗" in result.reason and "バージョンの照合: 一致" in result.reason


def test_versions_are_read_again_while_a_service_is_being_replaced(
    checkout: tuple[pathlib.Path, str, str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _old, head, _divergent = checkout
    matched = json.dumps({"status": "match", "published": head, "branch": "develop", "checkout": str(repo.resolve())})
    results = [_completed([], 1, stderr="atk serve: バージョンを取得できません"), _completed([], 0, matched)]
    monkeypatch.setattr(dotfiles_update.children, "atk", lambda *_args, **_kwargs: results.pop(0))
    monkeypatch.setattr(dotfiles_update, "_VERSION_RETRY_SECONDS", 0)
    result = dotfiles_update.select_candidate(repo, run=_fixture_ci(repo, head, head))
    assert result.status == "up_to_date" and not results


def test_updater_exit_and_failed_post_probe_remain_distinct(tmp_path: pathlib.Path) -> None:
    published = "a" * 40
    calls: list[str] = []
    probes = iter(
        [
            _mismatch(),
            dotfiles_update._VersionResult("error", 1, "合成したバージョン照合の失敗"),  # noqa: SLF001
        ]
    )

    def fake_run(argv: list[str], _cwd: pathlib.Path, _timeout: float, **_options: Any) -> subprocess.CompletedProcess[str]:
        if argv[:3] == ["git", "rev-parse", "--abbrev-ref"]:
            return _completed(argv, stdout="origin/master")
        if argv[:2] == ["git", "fetch"]:
            return _completed(argv)
        if argv[:3] == ["git", "rev-parse", "--verify"]:
            return _completed(argv, stdout=published)
        assert argv == ["fixture-update", "--published-head", published]
        calls.append(argv[0])
        return _completed(argv)

    def probe(_repo: pathlib.Path, candidate: str, branch: str) -> dotfiles_update._VersionResult:  # noqa: SLF001
        assert (candidate, branch) == (published, "master")
        return next(probes)

    result = dotfiles_update.apply_update(
        tmp_path, attempted=set(), run=fake_run, version_probe=probe, command="fixture-update"
    )
    assert calls == ["fixture-update"]
    assert result.status == "updated" and result.exit_code == 0
    assert result.versions_exit_code == 1 and "合成したバージョン照合の失敗" in result.reason
    assert "・一致" not in result.reason


def test_a_timed_out_update_names_the_command_for_its_own_log(checkout: tuple[pathlib.Path, str, str, str]) -> None:
    repo, _old, head, _divergent = checkout
    run_ci = _fixture_ci(repo, head, head)
    requests: list[str] = []

    def run(
        argv: list[str], cwd: pathlib.Path, timeout: float, *, environment: Mapping[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        if argv[0] != "fixture-update":
            return run_ci(argv, cwd, timeout)
        assert environment is not None
        requests.extend(environment.values())
        raise subprocess.TimeoutExpired(argv, timeout)

    with pytest.raises(RuntimeError, match="timed out") as caught:
        dotfiles_update.apply_update(repo, attempted=set(), run=run, command="fixture-update", version_probe=_mismatch)
    (request,) = requests
    assert f"`update-dotfiles logs --request {request}`" in str(caught.value)


@pytest.fixture(name="checkout")
def _checkout(tmp_path: pathlib.Path) -> tuple[pathlib.Path, str, str, str]:
    repo = tmp_path / "dotfiles"
    repo.mkdir()
    git(repo, "init", "-b", "develop")
    git(repo, "commit", "--allow-empty", "-m", "published")
    old = git_repository.git_output(repo, "rev-parse", "HEAD")
    git(repo, "commit", "--allow-empty", "-m", "installed")
    head = git_repository.git_output(repo, "rev-parse", "HEAD")
    git(repo, "switch", "--detach", old)
    git(repo, "commit", "--allow-empty", "-m", "other")
    divergent = git_repository.git_output(repo, "rev-parse", "HEAD")
    git(repo, "switch", "develop")
    return repo, old, head, divergent


def _fixture_ci(
    repo: pathlib.Path, rerun: str, published: str, updater_calls: list[str] | None = None
) -> dotfiles_update.CommandRunner:
    def run(argv: list[str], cwd: pathlib.Path, timeout: float, **_options: Any) -> subprocess.CompletedProcess[str]:
        assert cwd == repo
        if argv == ["git", "rev-parse", "--abbrev-ref", "@{upstream}"]:
            return _completed(argv, stdout="origin/develop")
        if argv == ["git", "fetch", "origin", "develop"]:
            return _completed(argv)
        if argv == ["git", "remote", "get-url", "origin"]:
            return _completed(argv, stdout="https://github.com/example/dotfiles.git")
        if argv[:3] == ["gh", "run", "list"]:
            runs = [{"databaseId": 2, "headSha": published}]
            if rerun != published:
                runs.insert(0, {"databaseId": 1, "headSha": rerun})
            return _completed(argv, stdout=json.dumps(runs))
        if argv[:2] == ["gh", "api"]:
            assert argv[2].endswith("/attempts/1")
            status = "success" if "/runs/2/" in argv[2] else "failure"
            return _completed(argv, stdout=json.dumps({"status": "completed", "conclusion": status}))
        if argv[:3] == ["git", "merge-base", "--is-ancestor"] and argv[-1] == "origin/develop":
            return _completed(argv, int(argv[3] not in (rerun, published)))
        if argv[0] == "git":
            return subprocess.run(argv, cwd=cwd, check=False, capture_output=True, text=True, timeout=timeout)
        assert updater_calls is not None and argv == ["fixture-update", "--published-head", published]
        updater_calls.append(published)
        return _completed(argv)

    return run


@pytest.mark.parametrize(
    ("selection", "running", "expected"),
    [
        ("old", "head", "up_to_date"),
        ("head", "head", "up_to_date"),
        ("old", "old", "up_to_date"),
        ("old", "divergent", "update"),
        ("divergent", "head", "update"),
        ("divergent", "divergent", "update"),
    ],
)
def test_version_probe_uses_checkout_only_for_proven_ancestor(
    checkout: tuple[pathlib.Path, str, str, str], selection: str, running: str, expected: str
) -> None:
    repo, old, head, divergent = checkout
    revisions = {"old": old, "head": head, "divergent": divergent}
    candidate = revisions[selection]
    probes: list[str] = []

    def probe(_repo: pathlib.Path, target: str, branch: str) -> dotfiles_update._VersionResult:  # noqa: SLF001
        probes.append(target)
        assert branch == "develop"
        status = "match" if target == revisions[running] else "mismatch"
        return dotfiles_update._VersionResult(status, 0, status)  # noqa: SLF001

    result = dotfiles_update.select_candidate(repo, run=_fixture_ci(repo, head, candidate), version_probe=probe)
    assert (result.status, result.candidate) == (expected, candidate)
    expected_probes = {"divergent": [divergent], "head": [head]}.get(selection, [head] if running == "head" else [head, old])
    assert probes == expected_probes


@pytest.mark.parametrize("unknown", ["head", "missing_commit", "shallow", "checkout_changed", "git_timeout"])
def test_unknown_ancestry_or_changed_checkout_prevents_update(
    checkout: tuple[pathlib.Path, str, str, str], unknown: str
) -> None:
    repo, old, head, divergent = checkout
    published = divergent if unknown == "shallow" else old
    run_ci = _fixture_ci(repo, head, published)
    probes: list[str] = []

    def run(argv: list[str], cwd: pathlib.Path, timeout: float) -> subprocess.CompletedProcess[str]:
        if unknown == "head" and argv == ["git", "rev-parse", "--verify", "HEAD^{commit}"]:
            return _completed(argv, stdout="invalid")
        if unknown == "missing_commit" and argv[:3] == ["git", "merge-base", "--is-ancestor"] and argv[4] != "origin/develop":
            return _completed(argv, 128)
        if unknown == "shallow" and argv == ["git", "rev-parse", "--is-shallow-repository"]:
            return _completed(argv, stdout="true")
        if unknown == "git_timeout" and argv[:3] == ["git", "merge-base", "--is-ancestor"] and argv[4] != "origin/develop":
            raise subprocess.TimeoutExpired(argv, timeout)
        return run_ci(argv, cwd, timeout)

    def probe(_repo: pathlib.Path, target: str, _branch: str) -> dotfiles_update._VersionResult:  # noqa: SLF001
        probes.append(target)
        assert unknown == "checkout_changed"
        git(repo, "update-ref", "HEAD", divergent, head)
        return dotfiles_update._VersionResult("match", 0, "一致")  # noqa: SLF001

    result = dotfiles_update.apply_update(repo, attempted=set(), run=run, command="never", version_probe=probe)
    assert (result.status, result.selection) == ("no_candidate", "error")
    assert probes == ([head] if unknown == "checkout_changed" else [])


def test_periodic_update_keeps_attempt_record_and_does_not_handoff_for_verified_newer_checkout(
    checkout: tuple[pathlib.Path, str, str, str], tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, old, head, _divergent = checkout
    monkeypatch.setattr(storage_locations, "home", lambda: tmp_path)
    context = periodic_commands.Context(tmp_path / "supervisor", "fixture", NOW - 1800, NOW, tmp_path / "private-notes")
    attempted = context.directory / "commands" / "dotfiles-mismatch"
    attempted.parent.mkdir(parents=True)
    attempted.write_text(old, encoding="utf-8")
    real_apply = dotfiles_update.apply_update
    probes: list[str] = []

    def probe(_repo: pathlib.Path, target: str, branch: str) -> dotfiles_update._VersionResult:  # noqa: SLF001
        probes.append(target)
        assert branch == "develop"
        status = "match" if target == head else "mismatch"
        return dotfiles_update._VersionResult(status, 0, status)  # noqa: SLF001

    def apply(path: pathlib.Path, **known: Any) -> dotfiles_update.UpdateResult:
        return real_apply(path, **known, run=_fixture_ci(repo, head, old), command="never", version_probe=probe)

    monkeypatch.setattr(dotfiles_update, "apply_update", apply)
    for _ in range(2):
        result = periodic_commands.execute("dotfiles-update", context)
        assert result.handoff is False
        assert "状態: up_to_date" in result.text and old in result.text
    assert attempted.read_text(encoding="utf-8") == old
    assert probes == [head, head]


def test_periodic_update_runs_once_for_a_candidate_whose_versions_cannot_always_be_read(
    checkout: tuple[pathlib.Path, str, str, str], tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, old, head, _divergent = checkout
    monkeypatch.setattr(storage_locations, "home", lambda: tmp_path)
    context = periodic_commands.Context(tmp_path / "supervisor", "fixture", NOW - 1800, NOW, tmp_path / "private-notes")
    (context.directory / "commands").mkdir(parents=True)
    real_apply = dotfiles_update.apply_update
    published = [head]
    probes: list[str] = []
    updates: list[str] = []

    def run(argv: list[str], cwd: pathlib.Path, timeout: float, **_options: Any) -> subprocess.CompletedProcess[str]:
        if argv[0] == "fixture-update":
            updates.append(argv[-1])
            return _completed(argv)
        return _fixture_ci(repo, head, published[0])(argv, cwd, timeout)

    def probe(*_args: object) -> dotfiles_update._VersionResult:  # noqa: SLF001
        reason = probes.pop(0)
        return dotfiles_update._VersionResult(cast(Any, reason), 0, reason)  # noqa: SLF001

    def apply(path: pathlib.Path, **known: Any) -> dotfiles_update.UpdateResult:
        return real_apply(path, run=run, command="fixture-update", version_probe=probe, **known)

    monkeypatch.setattr(dotfiles_update, "apply_update", apply)
    monkeypatch.setattr(dotfiles_update, "saved_log", lambda *_args: "記録なし")
    for observed in (["mismatch", "match"], ["match"], ["error"], ["match"], ["error"]):
        probes[:] = observed
        assert periodic_commands.execute("dotfiles-update", context).handoff is (len(observed) == 2) and not probes
    assert updates == [head]
    published[0] = old
    probes[:] = ["error", "match"]
    assert periodic_commands.execute("dotfiles-update", context).handoff
    assert updates == [head, old], "まだ反映していない候補は、照合できなくても更新する"


@pytest.mark.parametrize(("running", "status"), [("old", "up_to_date"), ("head", "up_to_date"), ("missing", "update")])
def test_selected_ancestor_uses_versions_comparison_json(
    checkout: tuple[pathlib.Path, str, str, str], monkeypatch: pytest.MonkeyPatch, running: str, status: str
) -> None:
    repo, old, head, _divergent = checkout
    observed = {"old": old, "head": head, "missing": None}[running]
    monkeypatch.setattr(versions, "serve_identity", lambda *_args, **_kwargs: observed and versions.ServeIdentity(observed))
    monkeypatch.setattr(versions, "published_plugin", lambda *_args: "2.381.0.15674")

    def child(argv: list[str], *, cwd: pathlib.Path, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        assert cwd == repo.resolve()
        published = argv[3]
        assert published in (head, old)
        assert argv == ["serve", "versions", "--published", published, "--published-branch", "develop", "--comparison-json"]
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors := io.StringIO()):
            exit_code = versions.show_versions(
                cwd,
                published=published,
                serve_address=("127.0.0.1", 1),
                agents=(True, "2.381.0.15674"),
                published_branch="develop",
                comparison_json=True,
            )
        return _completed(argv, exit_code, output.getvalue(), errors.getvalue())

    monkeypatch.setattr(dotfiles_update.children, "atk", child)
    monkeypatch.setattr(dotfiles_update, "_VERSION_RETRY_SECONDS", 0)
    result = dotfiles_update.select_candidate(repo, run=_fixture_ci(repo, head, old))
    assert (result.status, result.candidate) == (status, old)
    assert ("atk serve: バージョンを取得できません" in result.reason) is (running == "missing")


def test_an_updated_candidate_is_not_updated_again_while_an_unpushed_integration_remains(
    checkout: tuple[pathlib.Path, str, str, str],
) -> None:
    repo, published, head, _divergent = checkout
    updates: list[str] = []

    def probe(_repo: pathlib.Path, target: str, _branch: str) -> dotfiles_update._VersionResult:  # noqa: SLF001
        status = "match" if updates and target == published else "mismatch"
        return dotfiles_update._VersionResult(status, 0, status)  # noqa: SLF001

    run = _fixture_ci(repo, head, published, updates)
    results = [
        dotfiles_update.apply_update(repo, attempted=set(), run=run, command="fixture-update", version_probe=probe).status
        for _ in range(3)
    ]
    assert results == ["updated", "up_to_date", "up_to_date"] and updates == [published]


@pytest.mark.parametrize(
    ("last_update", "endings"),
    [
        ("succeeded", []),
        ("failed", ["succeeded"]),
        ("running", ["succeeded"]),
        ("failed", ["failed", "timeout", "succeeded"]),
    ],
    ids=["finished", "failed", "interrupted", "failed-again"],
)
def test_periodic_update_repeats_until_the_last_update_on_the_host_finished_although_the_versions_match(
    checkout: tuple[pathlib.Path, str, str, str],
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    last_update: str,
    endings: list[str],
) -> None:
    repo, _old, head, _divergent = checkout
    monkeypatch.setattr(storage_locations, "home", lambda: tmp_path)
    context = periodic_commands.Context(tmp_path / "supervisor", "fixture", NOW - 1800, NOW, tmp_path / "private-notes")
    (context.directory / "commands").mkdir(parents=True)
    matched = context.directory / "commands" / "dotfiles-matched"
    # 前にバージョンの不一致で終わった候補でも、やり直しは止めない。 pyfltr: allow-comment(判断の理由)
    (context.directory / "commands" / "dotfiles-mismatch").write_text(head, encoding="utf-8")
    report = state_paths.state_dir() / "sync-report.json"
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(json.dumps({"status": last_update}), encoding="utf-8")
    real_apply = dotfiles_update.apply_update
    remaining = list(endings)

    def run(argv: list[str], cwd: pathlib.Path, timeout: float, **_options: Any) -> subprocess.CompletedProcess[str]:
        if argv[0] != "fixture-update":
            return _fixture_ci(repo, head, head)(argv, cwd, timeout)
        ending = remaining.pop(0)
        report.write_text(json.dumps({"status": "running" if ending == "timeout" else ending}), encoding="utf-8")
        if ending == "timeout":
            raise subprocess.TimeoutExpired(argv, timeout)
        return _completed(argv, int(ending == "failed"))

    def probe(*_args: object) -> dotfiles_update._VersionResult:  # noqa: SLF001
        return dotfiles_update._VersionResult("match", 0, "一致")  # noqa: SLF001

    def apply(path: pathlib.Path, **known: Any) -> dotfiles_update.UpdateResult:
        return real_apply(path, run=run, command="fixture-update", version_probe=probe, **known)

    monkeypatch.setattr(dotfiles_update, "apply_update", apply)
    monkeypatch.setattr(dotfiles_update, "saved_log", lambda *_args: "記録なし")
    for ending in endings:
        assert not matched.exists(), "終わらなかった候補を反映済みにしない"
        result = periodic_commands.execute("dotfiles-update", context)
        assert result.handoff and ("状態: updated" in result.text) is (ending == "succeeded")
    assert not periodic_commands.execute("dotfiles-update", context).handoff
    assert not remaining and matched.read_text(encoding="utf-8") == head


_ELSEWHERE = publisher.Publisher("publisher-host", "publisher", "Linux")
_HOUR = 3600.0


@pytest.fixture(name="periodic_host")
def _periodic_host(
    checkout: tuple[pathlib.Path, str, str, str], tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> _PeriodicHost:
    repo, _published, head, _divergent = checkout
    git(repo, "remote", "add", "origin", "https://github.com/example/dotfiles.git")
    for branch in ("develop", "master"):
        git(repo, "update-ref", f"refs/remotes/origin/{branch}", head)
    git(repo, "branch", "--set-upstream-to=origin/develop")
    monkeypatch.setattr(storage_locations, "home", lambda: tmp_path)
    host = _PeriodicHost(repo, tmp_path / "supervisor", [])
    (host.directory / "commands").mkdir(parents=True)
    host.register(monkeypatch, _ELSEWHERE)
    real_apply = dotfiles_update.apply_update

    def apply(path: pathlib.Path, **known: Any) -> dotfiles_update.UpdateResult:
        run = _fixture_ci(repo, head, head, host.updates)
        return real_apply(path, run=run, command="fixture-update", version_probe=_mismatch, **known)

    monkeypatch.setattr(dotfiles_update, "apply_update", apply)
    monkeypatch.setattr(dotfiles_update, "saved_log", lambda *_args: "記録なし")
    return host


@dataclasses.dataclass
class _PeriodicHost:
    repo: pathlib.Path
    directory: pathlib.Path
    updates: list[str]

    def register(self, monkeypatch: pytest.MonkeyPatch, owner: publisher.Publisher | None) -> None:
        owners = {"github.com/example/dotfiles": owner}
        monkeypatch.setattr(publisher, "get_publisher", owners.__getitem__)

    def last_update(self, status: str, elapsed: float) -> None:
        started = datetime.datetime.fromtimestamp(NOW - elapsed, datetime.UTC)
        report = state_paths.state_dir() / "sync-report.json"
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text(json.dumps({"status": status, "started_at": started.isoformat()}), encoding="utf-8")

    def periodic(self) -> supervisor_records.CommandResult:
        context = periodic_commands.Context(self.directory, "fixture", NOW - 1800, NOW, self.directory / "private-notes")
        return periodic_commands.execute("dotfiles-update", context)


@pytest.mark.parametrize(
    ("status", "elapsed", "updated"),
    [
        ("succeeded", 3 * _HOUR - 1, False),
        ("succeeded", 3 * _HOUR, True),
        ("succeeded", -1.0, True),
        ("failed", 0.5 * _HOUR, True),
        ("running", 0.5 * _HOUR, True),
    ],
    ids=["within-3-hours", "after-3-hours", "clock-went-back", "failed", "interrupted"],
)
def test_a_host_away_from_the_publisher_updates_at_most_every_3_hours_as_the_user_asked_in_20261216_103332_001(
    periodic_host: _PeriodicHost, status: str, elapsed: float, updated: bool
) -> None:
    periodic_host.last_update(status, elapsed)
    assert periodic_host.periodic().handoff is updated
    assert len(periodic_host.updates) == updated


@pytest.mark.parametrize("place", ["publisher", "unregistered", "unreadable", "master"])
def test_other_hosts_keep_the_periodic_update_interval(
    periodic_host: _PeriodicHost, monkeypatch: pytest.MonkeyPatch, place: str
) -> None:
    periodic_host.last_update("succeeded", 0.5 * _HOUR)
    if place == "publisher":
        periodic_host.register(monkeypatch, publisher.here())
    elif place == "unregistered":
        periodic_host.register(monkeypatch, None)
    elif place == "unreadable":
        record = periodic_host.directory / "publisher.json"
        record.write_text("{", encoding="utf-8")
        monkeypatch.setattr(publisher, "get_publisher", lambda _repo: publisher._read(record))  # noqa: SLF001
    else:
        git(periodic_host.repo, "branch", "--set-upstream-to=origin/master")
    assert periodic_host.periodic().handoff
    assert len(periodic_host.updates) == 1


def test_recovery_does_not_wait_for_the_periodic_update_interval(periodic_host: _PeriodicHost) -> None:
    periodic_host.last_update("succeeded", 0.5 * _HOUR)
    assert not periodic_host.periodic().handoff
    assert runner.AgentsOperations(periodic_host.directory).recover_distribution(set()).status == "updated"
    assert len(periodic_host.updates) == 1
