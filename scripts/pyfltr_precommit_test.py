import datetime
import json
import os
import pathlib
import shlex
import subprocess
import sys
import time
from typing import Any

import pyfltr_precommit
import pytest
import yaml
from agent_toolkit._testing.git_repository import commit_all, init_repository, run_git

_VERSION = "3.30.1"

_RUN_STARTED_AT = "2000-01-01T00:00:00+00:00"


def _repository(tmp_path: pathlib.Path) -> pathlib.Path:
    repository = init_repository(tmp_path / "repo")
    (repository / "src").mkdir()
    (repository / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
    commit_all(repository, "init")
    return repository


def _iso(offset_seconds: float) -> str:
    return (datetime.datetime.now(datetime.UTC) + datetime.timedelta(seconds=offset_seconds)).isoformat()


@pytest.mark.parametrize("failure", ["missing-file", "git-listing"])
def test_consumer_failure_reports_diagnostic_and_retry(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], failure: str
) -> None:
    """公開候補操作の失敗は診断を保持し、同じ操作の再試行を案内する。"""
    repository = _repository(tmp_path)
    monkeypatch.chdir(repository)
    source = "src/missing.py" if failure == "missing-file" else "src/a.py"
    diagnostic = source if failure == "missing-file" else "listing-failed"
    if failure == "git-listing":
        monkeypatch.setattr(
            pyfltr_precommit.git_command,
            "run",
            lambda *args, **kwargs: subprocess.CompletedProcess([], 1, b"", b"listing-failed"),
        )
    assert pyfltr_precommit.main(["--consumer-tests", source]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert diagnostic in captured.err
    assert "次の操作:" in captured.err
    assert "--consumer-tests" in captured.err


@pytest.mark.parametrize(
    "targets, expected",
    [(["src/a.py"], 1), (["src/a.py", "src/consumer_test.py"], 0), (["src"], 0), ([], 0)],
)
@pytest.mark.parametrize("options", [["--output-format", "json"], ["--output-format=json"], []])
def test_verify_run_discovers_consumers_from_public_argv(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, targets: list[str], expected: int, options: list[str]
) -> None:
    repository = _repository(tmp_path)
    (repository / "src" / "consumer_test.py").write_text("import a as alias\n", encoding="utf-8")
    commit_all(repository, "consumer")
    monkeypatch.chdir(repository)
    monkeypatch.setattr(pyfltr_precommit.shutil, "which", lambda name: name)
    _install_pyfltr(monkeypatch, repository, pytest_started_at=_iso(60), argv=["run", *options, *targets])
    assert pyfltr_precommit.main(["--verify-run", "01RUN"]) == expected


def test_consumer_and_verify_modes_are_exclusive() -> None:
    with pytest.raises(SystemExit) as exc:
        pyfltr_precommit.main(["--consumer-tests", "--verify-run", "01RUN"])
    assert exc.value.code == 2


@pytest.mark.parametrize("include", [False, True])
def test_document_consumers_are_required_by_both_verification_operations(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], include: bool
) -> None:
    document = "docs/behavior.md"
    consumer = "reader_test.py"
    root = init_repository(
        tmp_path / "repo", files={document: "# 手順", consumer: f"SOURCE = {document!r}"}, commit_message="init"
    )
    monkeypatch.chdir(root)
    monkeypatch.setattr(pyfltr_precommit.shutil, "which", lambda name: name)
    assert pyfltr_precommit.main(["--consumer-tests", document]) == 0
    snapshot = json.loads(capsys.readouterr().out)
    assert len(snapshot["candidates"]) == 1
    assert snapshot["candidates"][0]["required"] is False
    review = tmp_path / "review.json"
    review.write_text(
        json.dumps(
            {**snapshot, "decisions": [{"source": document, "test": consumer, "include": True, "reason": "文書を読む"}]}
        ),
        encoding="utf-8",
    )
    argv = ["run", "--no-always-targets", document, *([consumer] if include else [])]
    options = ["--consumer-review", str(review)]
    _install_pyfltr(monkeypatch, root, pytest_started_at=_iso(60), argv=argv)
    assert pyfltr_precommit.main(["--check-argv", json.dumps(argv), *options]) == int(not include)
    assert pyfltr_precommit.main(["--verify-run", "01RUN", *options]) == int(not include)


@pytest.mark.parametrize("base_given", [False, True], ids=["individual", "composed"])
def test_scan_contract_required_in_scoped_argv_and_run(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], base_given: bool
) -> None:
    source = "pytools/agents_exit_session.py"
    test = "agent-toolkit/agent_toolkit/warning_actionability_invariant_test.py"
    other_test = "unrelated_test.py"
    root = init_repository(
        tmp_path / "repo", files={source: "before = True\n", test: "", other_test: ""}, commit_message="基点"
    )
    base = run_git(root, "rev-parse", "HEAD").stdout.strip()
    (root / source).rename(root / "changed.py")
    run_git(root, "add", "-A", "--", source, "changed.py")
    if base_given:
        commit_all(root, "候補")
    monkeypatch.chdir(root)
    monkeypatch.setattr(pyfltr_precommit.shutil, "which", lambda name: name)
    options = ["--against", base] if base_given else []
    assert pyfltr_precommit.main(["--consumer-tests", *options, "changed.py"]) == 0
    candidate = json.loads(capsys.readouterr().out)
    assert test in {row["test"] for row in candidate["cross_contracts"]}
    assert pyfltr_precommit.main(["--consumer-tests", *options, source, "changed.py", other_test, test]) == 0
    more_targets = json.loads(capsys.readouterr().out)
    assert more_targets["cross_contracts"] == candidate["cross_contracts"]
    for targets in ([other_test], [other_test, test]):
        complete = test in targets
        argv = ["run", "--no-always-targets", "changed.py", *targets]
        assert pyfltr_precommit.main(["--check-argv", json.dumps(argv), *options]) == int(not complete)
        if not complete:
            assert test in capsys.readouterr().err
        if base_given:
            _install_pyfltr(monkeypatch, root, pytest_started_at=_iso(60), argv=argv)
            assert pyfltr_precommit.main(["--verify-run", "01RUN", *options]) == int(not complete)


@pytest.mark.parametrize("base_given", [False, True], ids=["individual", "composed"])
@pytest.mark.parametrize("remap", [False, True], ids=["entry", "registration"])
def test_registered_local_dispatch_is_required_in_scoped_argv_and_run(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], base_given: bool, remap: bool
) -> None:
    registry = "agent-toolkit/agent_toolkit/_atk/run_script.py"
    package = pathlib.PurePosixPath(registry).parents[1]
    entry = (package / "old_entry.py").as_posix()
    other_contracts = (
        "agent-toolkit/agent_toolkit/hook_budget_test.py",
        "agent-toolkit/agent_toolkit/atk_help_test.py",
        "markdown_link_anchor_invariant_test.py",
    )
    registration = 'from pathlib import Path\nSCRIPT_PATHS = {"task-name": Path("agent_toolkit/old_entry.py")}\n'
    imports = "from argparse import Namespace\nfrom agent_toolkit._atk.run_script import dispatch\n"
    local = imports + '\ndef test_command():\n    args = Namespace(script_name="task-name")\n    assert dispatch(args) == 0\n'
    inline = imports + '\ndef test_command():\n    assert dispatch(Namespace(script_name="task-name")) == 0\n'
    root = init_repository(
        tmp_path / "repo",
        files={
            registry: registration,
            entry: "",
            **dict.fromkeys(other_contracts, ""),
            entry.replace("old_entry", "new_entry"): "",
            "inline_test.py": inline,
            "local_test.py": local,
            "dynamic_test.py": local.replace('"task-name"', "name()"),
            "unregistered_test.py": local.replace('"task-name"', '"test-double"'),
            "unused_test.py": imports,
        },
        commit_message="基点",
    )
    base = run_git(root, "rev-parse", "HEAD").stdout.strip()
    source, value = (registry, registration.replace("old_entry", "new_entry")) if remap else (entry, "updated = True\n")
    (root / source).write_text(value, encoding="utf-8")
    if base_given:
        commit_all(root, "候補")
    monkeypatch.chdir(root)
    monkeypatch.setattr(pyfltr_precommit.shutil, "which", lambda name: name)
    options = ["--against", base] if base_given else []
    assert pyfltr_precommit.main(["--consumer-tests", *options, source]) == 0
    candidate = json.loads(capsys.readouterr().out)
    assert {row["test"] for row in candidate["cross_contracts"] if row["reason"] == "registered-script:task-name"} == {
        "inline_test.py",
        "local_test.py",
    }
    review = tmp_path / "consumer-review.json"
    candidate["decisions"] = [
        {
            "source": row["source"],
            "test": row["test"],
            "include": False,
            "reason": "dispatch自体は変わらず、個々の登録コマンドの利用は静的選定で判定する",
        }
        for row in candidate["candidates"]
        if not row["required"]
    ]
    review.write_text(json.dumps(candidate), encoding="utf-8")
    options += ["--consumer-review", str(review)]
    for extra in ([], ["local_test.py"]):
        argv = ["run", "--no-always-targets", source, *other_contracts, "inline_test.py", *extra]
        assert pyfltr_precommit.main(["--check-argv", json.dumps(argv), *options]) == int(not extra)
        if not extra:
            assert "local_test.py" in capsys.readouterr().err
        if base_given:
            _install_pyfltr(monkeypatch, root, pytest_started_at=_iso(60), argv=argv)
            assert pyfltr_precommit.main(["--verify-run", "01RUN", *options]) == int(not extra)


@pytest.mark.parametrize("include_consumer", [False, True])
def test_scoped_run_is_only_reusable_for_lane_verification(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, include_consumer: bool
) -> None:
    repository = _repository(tmp_path)
    consumer = "src/consumer_test.py"
    (repository / consumer).write_text("import a\n", encoding="utf-8")
    commit_all(repository, "consumer")
    monkeypatch.chdir(repository)
    argv = ["run", "--no-always-targets", "src/a.py"]
    if include_consumer:
        argv.append(consumer)
    _install_pyfltr(monkeypatch, repository, pytest_started_at=_iso(60), argv=argv)
    assert pyfltr_precommit.main(["--check-argv", json.dumps(argv)]) == int(not include_consumer)
    assert (pyfltr_precommit.find_reusable_run(repository, "pyfltr", run_id="01RUN").run_id == "01RUN") is include_consumer
    assert pyfltr_precommit.find_reusable_run(repository, "pyfltr").run_id is None


@pytest.mark.parametrize("option", ["--pytest-args=-v", "--pytest-args=-v -rA --maxfail=10", "--only-failed"])
def test_planned_argv_rejects_same_non_neutral_input_as_verify(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], option: str
) -> None:
    repository = _repository(tmp_path)
    monkeypatch.chdir(repository)
    planned = ["run", option, "src/a.py"]
    assert pyfltr_precommit.main(["--check-argv", json.dumps(planned)]) == 1
    diagnostic = capsys.readouterr().err
    assert option in diagnostic
    assert "次の操作:" in diagnostic and "--check-argv" in diagnostic
    _install_pyfltr(monkeypatch, repository, pytest_started_at=_iso(60), argv=planned)
    result = pyfltr_precommit.find_reusable_run(repository, "pyfltr", run_id="01RUN")
    assert result.run_id is None
    assert option in result.reason


def test_ambiguous_candidate_proof_is_shared_by_preflight_and_verify(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repository = _repository(tmp_path)
    (repository / "unrelated_test.py").write_text("# a.pyという名称への言及だけ\n", encoding="utf-8")
    commit_all(repository, "candidate")
    monkeypatch.chdir(repository)
    planned = ["run", "src/a.py"]
    assert pyfltr_precommit.main(["--check-argv", json.dumps(planned)]) == 1
    snapshot = pyfltr_precommit.consumer_tests(repository, ["src/a.py"])
    proof = tmp_path / "proof.json"
    review = {
        **snapshot,
        "decisions": [
            {
                "source": "src/a.py",
                "test": "unrelated_test.py",
                "include": False,
                "reason": "コメントでのみ名称へ言及し、対象の処理を利用しない",
            }
        ],
    }
    proof.write_text(json.dumps(review), encoding="utf-8")
    assert pyfltr_precommit.main(["--check-argv", json.dumps(planned), "--consumer-review", str(proof)]) == 0
    assert "未確認" in capsys.readouterr().out
    _install_pyfltr(monkeypatch, repository, pytest_started_at=_iso(60), argv=planned)
    assert pyfltr_precommit.find_reusable_run(repository, "pyfltr", run_id="01RUN", review=review).run_id == "01RUN"
    (repository / "unrelated_test.py").write_text("# 別の内容でa.pyに言及\n", encoding="utf-8")
    assert pyfltr_precommit.main(["--check-argv", json.dumps(planned), "--consumer-review", str(proof)]) == 1
    diagnostic = capsys.readouterr().err
    assert "次の操作:" in diagnostic and "--consumer-tests" in diagnostic and "--consumer-review" in diagnostic


@pytest.mark.parametrize("value", ["{}", "[1]", "null", "invalid"])
def test_preflight_rejects_invalid_argv_json(value: str) -> None:
    assert pyfltr_precommit.main(["--check-argv", value]) == 2


@pytest.mark.parametrize("planned", [["fast"], ["run", "--commands=ruff-check"], ["run", "--commands", "ruff-check"]])
def test_preflight_rejects_known_pytest_scope_omissions(planned: list[str]) -> None:
    assert pyfltr_precommit.main(["--check-argv", json.dumps(planned)]) == 1


def _install_pyfltr(
    monkeypatch: pytest.MonkeyPatch,
    repository: pathlib.Path,
    *,
    pytest_started_at: str,
    argv: list[str] | None = None,
    cwd: pathlib.Path | str | None = None,
    version: str = _VERSION,
    pytest_status: str = "succeeded",
    list_returncode: int = 0,
    launch_boundary_at: str | None = None,
) -> list[list[str]]:
    calls: list[list[str]] = []
    pytest_command: dict[str, str] = {"command": "pytest", "status": pytest_status, "started_at": pytest_started_at}
    if launch_boundary_at is not None:
        pytest_command["launch_boundary_at"] = launch_boundary_at
    run = {
        "run_id": "01RUN",
        "started_at": _RUN_STARTED_AT,
        "finished_at": _iso(120),
        "exit_code": 0,
        "commands": ["ruff-check", "pytest"],
    }
    shown = {
        "run_id": "01RUN",
        "meta": {
            "cwd": str(repository if cwd is None else cwd),
            "version": version,
            "argv": argv if argv is not None else ["run", "--no-fix", "src/a.py"],
            "started_at": _RUN_STARTED_AT,
        },
        "commands": [{"command": "ruff-check", "status": "succeeded"}, pytest_command],
    }

    def _fake(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        del kwargs
        calls.append(cmd[1:])
        if cmd[1] == "--version":
            return subprocess.CompletedProcess(cmd, 0, f"pyfltr {_VERSION}\n", "")
        if cmd[1] == "list-runs":
            return subprocess.CompletedProcess(
                cmd, list_returncode, json.dumps({"runs": [run]}), "broken" if list_returncode else ""
            )
        return subprocess.CompletedProcess(cmd, 0, json.dumps(shown), "")

    monkeypatch.setattr(pyfltr_precommit, "run_subprocess", _fake)
    return calls


def test_reuses_successful_pytest_on_unchanged_tree(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repository = _repository(tmp_path)
    _install_pyfltr(
        monkeypatch, repository, pytest_started_at=_iso(60), argv=["run", "--output-format", "jsonl", "--commands=pytest"]
    )

    assert pyfltr_precommit.find_reusable_run(repository, "pyfltr") == pyfltr_precommit.Reuse("01RUN", "")


@pytest.mark.parametrize("scope", ["none", "incomplete", "covering", "scan-incomplete", "scan-covering"])
def test_integration_cross_contracts_runs_only_uncovered_scope(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, scope: str
) -> None:
    repository = _repository(tmp_path)
    base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repository, text=True).strip()
    scanning = scope.startswith("scan-")
    if scanning:
        (repository / "pytools").mkdir()
        (repository / "src" / "a.py").rename(repository / "pytools" / "a.py")
    else:
        (repository / "src" / "a.py").write_text("child.terminate()\n" if scope != "none" else "x = 2\n", encoding="utf-8")
    required = (
        "agent-toolkit/agent_toolkit/warning_actionability_invariant_test.py"
        if scanning
        else "subprocess_stop_invariant_test.py"
    )
    if scope != "none":
        (repository / required).parent.mkdir(parents=True, exist_ok=True)
        (repository / required).touch()
    commit_all(repository, "合成候補")
    monkeypatch.chdir(repository)
    monkeypatch.setattr(pyfltr_precommit.shutil, "which", lambda name: name)
    calls = _install_pyfltr(
        monkeypatch,
        repository,
        pytest_started_at=_iso(60),
        argv=["run", "--no-always-targets", required if scope.endswith("covering") else "unrelated_test.py"],
    )
    native = subprocess.run

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        if argv[0] == "pyfltr":
            calls.append(argv[1:])
            return subprocess.CompletedProcess(argv, 7)
        return native(argv, check=kwargs.pop("check", False), **kwargs)

    monkeypatch.setattr(pyfltr_precommit.subprocess, "run", run)
    incomplete = scope.endswith("incomplete")
    assert pyfltr_precommit.main(["--integration-cross-contracts", base]) == (7 if incomplete else 0)
    if scope == "none":
        assert not calls
    else:
        assert any(call[0] == "show-run" for call in calls)
        assert [call for call in calls if call[0] == "run"] == (
            [["run", "--no-fix", "--commands=pytest", "--no-always-targets", required]] if incomplete else []
        )


@pytest.mark.parametrize(
    "argv",
    [
        pytest.param(["run", "--pytest-args=-n 2 --maxfail=10"], id="integration-values"),
        pytest.param(["run", "--pytest-args", "--numprocesses=auto"], id="separate-value"),
    ],
)
def test_reuses_run_with_parallelism_and_maxfail_only(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, argv: list[str]
) -> None:
    repository = _repository(tmp_path)
    _install_pyfltr(monkeypatch, repository, pytest_started_at=_iso(60), argv=argv)

    assert pyfltr_precommit.find_reusable_run(repository, "pyfltr") == pyfltr_precommit.Reuse("01RUN", "")


@pytest.mark.parametrize(
    "overrides",
    [
        pytest.param({"pytest_started_at": _iso(-3600)}, id="changed-after-pytest-start"),
        pytest.param({"pytest_status": "failed"}, id="pytest-failed"),
        pytest.param({"version": "3.29.0"}, id="other-version"),
        pytest.param({"argv": ["run", "--pytest-args=-k one"]}, id="narrowed-pytest"),
        pytest.param({"argv": ["run", "--pytest-args=-n 2 -k one"]}, id="narrowed-with-parallelism"),
        pytest.param({"argv": ["run", "--pytest-args=--maxfail=auto"]}, id="non-numeric-maxfail"),
        pytest.param({"argv": ["run", "--only-failed"]}, id="only-failed"),
        pytest.param({"argv": ["run", "--commands"]}, id="option-without-value"),
        pytest.param({"argv": ["grep", "x"]}, id="other-subcommand"),
        pytest.param({"cwd_other": True}, id="other-worktree"),
        pytest.param({"cwd": ""}, id="empty-cwd"),
        pytest.param({"list_returncode": 1}, id="query-failed"),
    ],
)
def test_runs_pytest_unless_every_condition_holds(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, overrides: dict[str, Any]
) -> None:
    """条件のどれかを満たさない実行や、照会の失敗では再利用しない。"""
    repository = _repository(tmp_path)
    options: dict[str, Any] = {"pytest_started_at": _iso(60)}
    if overrides.pop("cwd_other", False):
        options["cwd"] = tmp_path
    options.update(overrides)
    _install_pyfltr(monkeypatch, repository, **options)

    reuse = pyfltr_precommit.find_reusable_run(repository, "pyfltr")

    assert reuse.run_id is None
    assert reuse.reason


@pytest.mark.parametrize(
    "change",
    [
        pytest.param("modify", id="unstaged-modification"),
        pytest.param("delete", id="unstaged-deletion"),
    ],
)
def test_worktree_differing_from_index_is_not_reused(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    repository = _repository(tmp_path)
    target = repository / "src" / "a.py"
    if change == "modify":
        target.write_text("x = 2\n", encoding="utf-8")
    else:
        target.unlink()
    calls = _install_pyfltr(monkeypatch, repository, pytest_started_at=_iso(60))

    reuse = pyfltr_precommit.find_reusable_run(repository, "pyfltr")

    assert reuse.run_id is None
    assert not calls


@pytest.mark.parametrize(
    ("reuse", "expected_extra"),
    [
        (pyfltr_precommit.Reuse("01RUN", ""), ["--disable", "pytest"]),
        (pyfltr_precommit.Reuse(None, "理由"), []),
    ],
)
def test_main_disables_only_pytest_when_reusing(
    monkeypatch: pytest.MonkeyPatch, reuse: pyfltr_precommit.Reuse, expected_extra: list[str]
) -> None:
    launched: list[list[str]] = []

    def _find(directory: pathlib.Path, pyfltr: str) -> pyfltr_precommit.Reuse:
        del directory, pyfltr
        return reuse

    def _run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        del kwargs
        launched.append(cmd)
        return subprocess.CompletedProcess(cmd, 3)

    monkeypatch.setattr(pyfltr_precommit.shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setattr(pyfltr_precommit, "current_branch", lambda directory: "develop")
    monkeypatch.setattr(pyfltr_precommit, "find_reusable_run", _find)
    monkeypatch.setattr(pyfltr_precommit.subprocess, "run", _run)

    assert pyfltr_precommit.main(["src/a.py"]) == 3
    assert launched == [["/bin/pyfltr", "fast", *expected_extra, "src/a.py"]]


@pytest.mark.parametrize(("add_untracked", "reused"), [(False, True), (True, False)], ids=["unchanged", "untracked-added"])
def test_untracked_file_added_after_pytest_start_is_not_reused(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, add_untracked: bool, reused: bool
) -> None:
    repository = _repository(tmp_path)
    # 作成した作業ツリーの更新時刻より後、追加するファイルの更新時刻より前にpytestが始まった実行を表す。
    # 秒未満を記録しないファイルシステムでも作業ツリーの作成と区別できるよう、次の秒に入ってから開始とする。
    time.sleep(1.05 - time.time() % 1)
    pytest_started_at = _iso(0)
    time.sleep(0.05)
    if add_untracked:
        (repository / "src" / "b.py").write_text("y = 1\n", encoding="utf-8")
    _install_pyfltr(monkeypatch, repository, pytest_started_at=pytest_started_at)

    reuse = pyfltr_precommit.find_reusable_run(repository, "pyfltr")

    assert (reuse.run_id == "01RUN") is reused


def _set_second_precision_times(repository: pathlib.Path, second: int) -> None:
    index = pathlib.Path(
        subprocess.run(
            ["git", "-C", str(repository), "rev-parse", "--path-format=absolute", "--git-path", "index"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
    )
    for path in [index, *(p for p in repository.rglob("*") if p.is_file() and ".git" not in p.parts)]:
        os.utime(path, ns=(second * 1_000_000_000, second * 1_000_000_000))


@pytest.mark.parametrize("run_id", [None, "01RUN"])
@pytest.mark.parametrize(
    ("boundary", "edit_after", "reused"),
    [
        pytest.param(False, False, False, id="legacy-run-same-second-is-conservative"),
        pytest.param(True, False, True, id="formatted-same-second-is-accepted"),
        pytest.param(True, True, False, id="edit-after-boundary-is-rejected"),
    ],
)
def test_launch_boundary_accepts_same_second_formatting_only(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    run_id: str | None,
    boundary: bool,
    edit_after: bool,
    reused: bool,
) -> None:
    repository = _repository(tmp_path)
    if edit_after:
        (repository / "src" / "a.py").write_text("x = 2\n", encoding="utf-8")
        commit_all(repository, "edit")

    time.sleep(1.05 - time.time() % 1)
    formatted_second = int(time.time())
    epoch = datetime.datetime.fromtimestamp(formatted_second, tz=datetime.UTC)
    _set_second_precision_times(repository, formatted_second)
    if edit_after:
        time.sleep(formatted_second + 1.05 - time.time())
        edited = (formatted_second + 1) * 1_000_000_000
        os.utime(repository / "src" / "a.py", ns=(edited, edited))
    started = epoch + datetime.timedelta(seconds=1.012 if boundary else 0.012)
    _install_pyfltr(
        monkeypatch,
        repository,
        pytest_started_at=started.isoformat(),
        launch_boundary_at=(epoch + datetime.timedelta(seconds=1)).isoformat() if boundary else None,
    )

    reuse = pyfltr_precommit.find_reusable_run(repository, "pyfltr", run_id=run_id)

    assert (reuse.run_id == "01RUN") is reused


@pytest.mark.parametrize("change", ["ignored-create", "ignored-delete", "modify", "delete", "rename"])
@pytest.mark.parametrize("run_id", [None, "01RUN"])
def test_reuse_tracks_commit_inputs_not_ignored_directory_changes(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, change: str, run_id: str | None
) -> None:
    repository = _repository(tmp_path)
    (repository / ".gitignore").write_text("src/*.log\n", encoding="utf-8")
    commit_all(repository, "ignore logs")
    ignored = repository / "src" / "output.log"
    if change == "ignored-delete":
        ignored.write_text("before", encoding="utf-8")

    time.sleep(1.05 - time.time() % 1)
    pytest_started_at = _iso(0)
    time.sleep(0.05)
    target = repository / "src" / "a.py"
    if change == "ignored-create":
        ignored.write_text("after", encoding="utf-8")
    elif change == "ignored-delete":
        ignored.unlink()
    elif change == "modify":
        target.write_text("x = 2\n", encoding="utf-8")
    elif change == "delete":
        target.unlink()
    else:
        target.rename(repository / "src" / "renamed.py")
    if not change.startswith("ignored-"):
        subprocess.run(["git", "-C", str(repository), "add", "-A"], check=True)
    _install_pyfltr(monkeypatch, repository, pytest_started_at=pytest_started_at)

    reuse = pyfltr_precommit.find_reusable_run(repository, "pyfltr", run_id=run_id)

    assert (reuse.run_id == "01RUN") is change.startswith("ignored-")


def test_main_runs_pytest_when_query_output_is_unexpected(monkeypatch: pytest.MonkeyPatch) -> None:
    launched: list[list[str]] = []

    def _find(directory: pathlib.Path, pyfltr: str) -> pyfltr_precommit.Reuse:
        del directory, pyfltr
        raise KeyError("run_id")

    def _run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        del kwargs
        launched.append(cmd)
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(pyfltr_precommit.shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setattr(pyfltr_precommit, "current_branch", lambda directory: "master")
    monkeypatch.setattr(pyfltr_precommit, "find_reusable_run", _find)
    monkeypatch.setattr(pyfltr_precommit.subprocess, "run", _run)

    assert pyfltr_precommit.main(["src/a.py"]) == 0
    assert launched == [["/bin/pyfltr", "fast", "src/a.py"]]


@pytest.mark.parametrize(
    ("branch", "expected_extra", "queried"),
    [
        pytest.param("process-wi-lane-01", ["--disable", "pytest"], False, id="lane-branch"),
        pytest.param("develop", [], True, id="develop"),
        pytest.param("master", [], True, id="master"),
        pytest.param("main", [], True, id="main"),
        pytest.param(None, [], True, id="detached-head"),
    ],
)
def test_main_skips_pytest_only_outside_integration_branches(
    monkeypatch: pytest.MonkeyPatch, branch: str | None, expected_extra: list[str], queried: bool
) -> None:
    launched: list[list[str]] = []
    finds: list[pathlib.Path] = []

    def _find(directory: pathlib.Path, pyfltr: str) -> pyfltr_precommit.Reuse:
        del pyfltr
        finds.append(directory)
        return pyfltr_precommit.Reuse(None, "理由")

    def _run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        del kwargs
        launched.append(cmd)
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(pyfltr_precommit.shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setattr(pyfltr_precommit, "current_branch", lambda directory: branch)
    monkeypatch.setattr(pyfltr_precommit, "find_reusable_run", _find)
    monkeypatch.setattr(pyfltr_precommit.subprocess, "run", _run)

    assert pyfltr_precommit.main(["src/a.py"]) == 0
    assert launched == [["/bin/pyfltr", "fast", *expected_extra, "src/a.py"]]
    assert bool(finds) is queried


def test_precommit_reuses_only_the_same_static_scope_and_preserves_pytest(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repository(tmp_path)
    monkeypatch.chdir(repo)
    tool = pathlib.Path(sys.executable).resolve()
    (repo / ".gitignore").write_text(".venv/\n", encoding="utf-8")
    commit_all(repo, "検査環境")
    child = repo / ".venv" / "lint"
    child.parent.mkdir()
    child.write_text("success", encoding="utf-8")
    clock = time.time_ns
    monkeypatch.setattr(pyfltr_precommit.run_command.time, "time_ns", lambda: clock() + 2_000_000_000)
    settings = b'{"values": {}}'
    launched = []

    def run(cmd, **_kwargs):
        if cmd[0] == str(tool):
            if cmd[1] == "config":
                return subprocess.CompletedProcess(cmd, 0, settings)
            launched.append(cmd[1:])
            return subprocess.CompletedProcess(cmd, 0)
        return subprocess_run(cmd, check=_kwargs.pop("check", False), **_kwargs)

    subprocess_run = subprocess.run
    which = pyfltr_precommit.shutil.which
    monkeypatch.setattr(
        pyfltr_precommit.shutil, "which", lambda name, **kwargs: str(tool) if name == "pyfltr" else which(name, **kwargs)
    )
    monkeypatch.setattr(pyfltr_precommit, "current_branch", lambda directory: "develop")
    monkeypatch.setattr(pyfltr_precommit, "find_reusable_run", lambda *a: pyfltr_precommit.Reuse(None, "pytest未実施"))
    monkeypatch.setattr(pyfltr_precommit.subprocess, "run", run)
    monkeypatch.setattr(pyfltr_precommit.process_tree, "run_with_timeout", run)

    target = "src/a.py"
    (repo / target).write_text("x = 2\n", encoding="utf-8")
    run_git(repo, "add", target)
    record = tmp_path / "static.json"
    assert pyfltr_precommit.main(["--static-record", str(record), target]) == 0
    assert record.is_file()
    monkeypatch.setenv("DOTFILES_PRECOMMIT_STATIC_RECORD", str(record))
    assert pyfltr_precommit.main([target]) == 0
    settings = b'{"values": {"changed": true}}'
    assert pyfltr_precommit.main([target]) == 0
    settings = b'{"values": {}}'
    replacement = child.with_suffix(".new")
    replacement.write_text("failure", encoding="utf-8")
    replacement.replace(child)
    assert pyfltr_precommit.main([target]) == 0
    (repo / target).write_text("x = 3\n", encoding="utf-8")
    run_git(repo, "add", target)
    assert pyfltr_precommit.main([target]) == 0
    assert launched == [
        ["fast", "--disable", "pytest", target],
        ["fast", "--commands=pytest", target],
        ["fast", target],
        ["fast", target],
        ["fast", target],
    ]


@pytest.mark.parametrize("failure", ["comment", "sync", "none"])
def test_local_fast_gates_stop_before_expensive_hook(tmp_path: pathlib.Path, failure: str) -> None:
    configuration = yaml.safe_load(pathlib.Path(".pre-commit-config.yaml").read_text(encoding="utf-8"))
    critical = {"comment-check", "pyfltr"}
    hooks = [
        item
        for group in configuration["repos"]
        if group["repo"] == "local"
        for item in group["hooks"]
        if item["id"] in critical
    ]
    assert [hook["id"] for hook in hooks] == ["comment-check", "pyfltr"]
    assert "--check-generated" in hooks[1]["entry"]
    sync = tmp_path / "sync"
    generator = f"from pathlib import Path\nPath({str(sync)!r}).open('a').write('sync\\n')\n"
    if failure == "sync":
        generator += "Path('generated').write_text('new')\n"
    repo = init_repository(
        tmp_path / "repo",
        initial_branch="lane",
        files={
            "input.py": '"""未登録の説明。"""\nx = 1\n' if failure == "comment" else "x = 1\n",
            "generated": "old\n",
            "scripts/sync_generated_files.py": generator,
        },
        commit_message="基点",
    )
    mark = tmp_path / "run"
    tool = tmp_path / ("pyfltr.cmd" if os.name == "nt" else "pyfltr")
    text = f'@echo %*>>"{mark}"\n' if os.name == "nt" else f'#!/bin/sh\nprintf "%s\\n" "$*" >> {shlex.quote(str(mark))}\n'
    tool.write_text(text, encoding="utf-8")
    tool.chmod(0o755)
    hooks[0]["entry"] = shlex.join([sys.executable, "-m", "pyfltr.comment_check"])
    hooks[1]["entry"] = shlex.join(
        [sys.executable, str(pathlib.Path(pyfltr_precommit.__file__).resolve()), "--check-generated"]
    )
    config = repo / "prek-test.json"
    config.write_text(json.dumps({"repos": [{"repo": "local", "hooks": hooks}]}), encoding="utf-8")
    result = subprocess.run(
        ["prek", "run", "--config", str(config), "--files", "input.py", "generated"],
        cwd=repo,
        env={**os.environ, "PATH": os.pathsep.join((str(tmp_path), os.environ["PATH"]))},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    assert (result.returncode == 0) is (failure == "none"), result.stdout + result.stderr
    assert mark.exists() is (failure == "none")
    assert (sync.read_text(encoding="utf-8").splitlines() if sync.exists() else []) == (
        [] if failure == "comment" else ["sync"]
    )
    if failure == "none":
        (call,) = mark.read_text(encoding="utf-8").splitlines()
        args = call.split()
        assert args[:3] == ["fast", "--disable", "sync-generated-files,pytest"]
        assert sorted(args[3:]) == ["generated", "input.py"]
        sync.unlink()
        single = subprocess.run(
            ["prek", "run", "--config", str(config), "pyfltr", "--files", "input.py", "generated"],
            cwd=repo,
            env={**os.environ, "PATH": os.pathsep.join((str(tmp_path), os.environ["PATH"]))},
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert single.returncode == 0, single.stdout + single.stderr
        assert sync.read_text(encoding="utf-8").splitlines() == ["sync"]
    if failure != "none":
        rejected = "comment-check" if failure == "comment" else "pyfltr"
        assert rejected in result.stdout and "Failed" in result.stdout


@pytest.mark.parametrize(
    ("script", "candidate"),
    [
        ("#!/usr/bin/env bash\nset -euo pipefail\nproducer | grep -qxF token\n", "grep"),
        ("set -o pipefail; producer | grep -m 1 token", "grep"),
        ("set -o pipefail; producer | head -n 10", "head"),
        ("set -o pipefail; producer | grep -F token", None),
        ("set -o pipefail; producer | grep -- -q", None),
        ("set -o pipefail; producer | grep -e -q", None),
        ("set -o pipefail; printf '%s\n' 'producer | head'", None),
        ("set -o pipefail; set +o pipefail; producer | head", None),
    ],
)
def test_main_observes_early_pipe_read_without_changing_exit(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    script: str,
    candidate: str | None,
) -> None:
    """候補を実行の失敗とみなさず、pyfltrの終了値をそのまま返す。"""
    monkeypatch.chdir(tmp_path)
    pathlib.Path("script.sh").write_text(script, encoding="utf-8")
    monkeypatch.setattr(pyfltr_precommit.shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setattr(pyfltr_precommit, "current_branch", lambda directory: "lane")
    monkeypatch.setattr(pyfltr_precommit.subprocess, "run", lambda argv, **kwargs: subprocess.CompletedProcess(argv, 7))

    assert pyfltr_precommit.main(["script.sh"]) == 7
    diagnostic = capsys.readouterr().err
    assert ("早期終了が重なる候補" in diagnostic) is (candidate is not None)
    if candidate is not None:
        assert f"後段{candidate}" in diagnostic


def test_current_branch_reads_branch_and_detached_head(tmp_path: pathlib.Path) -> None:
    repository = _repository(tmp_path)
    subprocess.run(["git", "-C", str(repository), "checkout", "-q", "-b", "work"], check=True)
    assert pyfltr_precommit.current_branch(repository) == "work"
    subprocess.run(["git", "-C", str(repository), "checkout", "-q", "--detach"], check=True)
    assert pyfltr_precommit.current_branch(repository) is None


def test_current_branch_is_not_confused_by_same_named_tag(tmp_path: pathlib.Path) -> None:
    repository = _repository(tmp_path)
    subprocess.run(["git", "-C", str(repository), "checkout", "-q", "-b", "develop"], check=True)
    subprocess.run(["git", "-C", str(repository), "tag", "develop"], check=True)
    assert pyfltr_precommit.current_branch(repository) == "develop"


@pytest.mark.parametrize("staged_change", [False, True], ids=["head-content", "index-differs-from-head"])
def test_verify_run_requires_head_content(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, staged_change: bool) -> None:
    repository = _repository(tmp_path)
    if staged_change:
        (repository / "src" / "a.py").write_text("x = 2\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repository), "add", "src/a.py"], check=True)
    calls = _install_pyfltr(monkeypatch, repository, pytest_started_at=_iso(60))

    reuse = pyfltr_precommit.find_reusable_run(repository, "pyfltr", run_id="01RUN")

    assert (reuse.run_id == "01RUN") is not staged_change

    assert all(call[0] != "list-runs" for call in calls)


@pytest.mark.parametrize(
    ("reuse", "expected"), [(pyfltr_precommit.Reuse("01RUN", ""), 0), (pyfltr_precommit.Reuse(None, "理由"), 1)]
)
def test_main_verify_run_returns_result_without_commit(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    reuse: pyfltr_precommit.Reuse,
    expected: int,
) -> None:
    launched: list[list[str]] = []

    def _find(directory: pathlib.Path, pyfltr: str, *, run_id: str | None = None) -> pyfltr_precommit.Reuse:
        del directory, pyfltr
        assert run_id == "01RUN"
        return reuse

    monkeypatch.setattr(pyfltr_precommit.shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setattr(pyfltr_precommit, "find_reusable_run", _find)
    monkeypatch.setattr(pyfltr_precommit.subprocess, "run", lambda cmd, **kwargs: launched.append(cmd))

    assert pyfltr_precommit.main(["--verify-run", "01RUN"]) == expected
    assert not launched
    if expected == 1:
        captured = capsys.readouterr()
        assert reuse.reason in captured.err
        assert "次の操作:" in captured.err
        assert "--verify-run" in captured.err


@pytest.mark.parametrize("verify", [False, True])
def test_git_failure_reports_context_independent_index_inspection(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], *, verify: bool
) -> None:
    """index照会に失敗した検収では、Gitの診断と対象を調べる公開コマンドを示す。"""
    repository = _repository(tmp_path)
    monkeypatch.chdir(repository)
    monkeypatch.setattr(pyfltr_precommit.shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setattr(pyfltr_precommit, "current_branch", lambda directory: "develop")
    original = pyfltr_precommit.git_command.run
    original_subprocess = subprocess.run
    launched: list[list[str]] = []

    def fail_index(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        if "--git-path" in command:
            return subprocess.CompletedProcess(command, 128, "", "index lookup failed")
        return original(command, **kwargs)

    monkeypatch.setattr(pyfltr_precommit.git_command, "run", fail_index)

    def run_command(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        if command[0] == "/bin/pyfltr":
            launched.append(command)
            return subprocess.CompletedProcess(command, 0)
        return original_subprocess(command, check=kwargs.pop("check", False), **kwargs)

    monkeypatch.setattr(pyfltr_precommit.subprocess, "run", run_command)

    assert pyfltr_precommit.main(["--verify-run", "01RUN"] if verify else []) == (1 if verify else 0)
    error = capsys.readouterr().err
    assert "index lookup failed" in error
    assert "git rev-parse --git-path index" in error
    if not verify:
        assert "--verify-run" not in error
    assert launched == ([] if verify else [["/bin/pyfltr", "fast"]])


@pytest.mark.parametrize(("run_id", "reused"), [("01RUN", True), (None, False)], ids=["specified-run", "automatic"])
def test_index_rewritten_after_boundary_by_stat_refresh(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, run_id: str | None, reused: bool
) -> None:
    repository = _repository(tmp_path)
    time.sleep(1.05 - time.time() % 1)
    formatted_second = int(time.time())
    _set_second_precision_times(repository, formatted_second)
    epoch = datetime.datetime.fromtimestamp(formatted_second, tz=datetime.UTC)
    time.sleep(formatted_second + 1.05 - time.time())

    subprocess.run(["git", "-C", str(repository), "update-index", "--really-refresh"], check=False, capture_output=True)
    index = repository / ".git" / "index"
    os.utime(index)
    _install_pyfltr(
        monkeypatch,
        repository,
        pytest_started_at=(epoch + datetime.timedelta(seconds=1.012)).isoformat(),
        launch_boundary_at=(epoch + datetime.timedelta(seconds=1)).isoformat(),
    )

    reuse = pyfltr_precommit.find_reusable_run(repository, "pyfltr", run_id=run_id)

    assert (reuse.run_id == "01RUN") is reused
