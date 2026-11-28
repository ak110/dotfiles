import json
import pathlib
import subprocess
from typing import Any

import pyfltr_precommit
import pytest
from _scripts_test_helpers import install_precommit_pyfltr, precommit_iso, precommit_repository
from agent_toolkit._testing.git_repository import commit_all, init_repository, run_git


@pytest.mark.parametrize("failure", ["missing-file", "git-listing"])
def test_consumer_failure_reports_diagnostic_and_retry(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], failure: str
) -> None:
    repository = precommit_repository(tmp_path)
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
    repository = precommit_repository(tmp_path)
    (repository / "src" / "consumer_test.py").write_text("import a as alias\n", encoding="utf-8")
    commit_all(repository, "consumer")
    monkeypatch.chdir(repository)
    monkeypatch.setattr(pyfltr_precommit.shutil, "which", lambda name: name)
    install_precommit_pyfltr(monkeypatch, repository, pytest_started_at=precommit_iso(60), argv=["run", *options, *targets])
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
    install_precommit_pyfltr(monkeypatch, root, pytest_started_at=precommit_iso(60), argv=argv)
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
            install_precommit_pyfltr(monkeypatch, root, pytest_started_at=precommit_iso(60), argv=argv)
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
            install_precommit_pyfltr(monkeypatch, root, pytest_started_at=precommit_iso(60), argv=argv)
            assert pyfltr_precommit.main(["--verify-run", "01RUN", *options]) == int(not extra)


@pytest.mark.parametrize("include_consumer", [False, True])
def test_scoped_run_is_only_reusable_for_lane_verification(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, include_consumer: bool
) -> None:
    repository = precommit_repository(tmp_path)
    consumer = "src/consumer_test.py"
    (repository / consumer).write_text("import a\n", encoding="utf-8")
    commit_all(repository, "consumer")
    monkeypatch.chdir(repository)
    argv = ["run", "--no-always-targets", "src/a.py"]
    if include_consumer:
        argv.append(consumer)
    install_precommit_pyfltr(monkeypatch, repository, pytest_started_at=precommit_iso(60), argv=argv)
    assert pyfltr_precommit.main(["--check-argv", json.dumps(argv)]) == int(not include_consumer)
    assert (pyfltr_precommit.find_reusable_run(repository, "pyfltr", run_id="01RUN").run_id == "01RUN") is include_consumer
    assert pyfltr_precommit.find_reusable_run(repository, "pyfltr").run_id is None


@pytest.mark.parametrize("option", ["--pytest-args=-v", "--pytest-args=-v -rA --maxfail=10", "--only-failed"])
def test_planned_argv_rejects_same_non_neutral_input_as_verify(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], option: str
) -> None:
    repository = precommit_repository(tmp_path)
    monkeypatch.chdir(repository)
    planned = ["run", option, "src/a.py"]
    assert pyfltr_precommit.main(["--check-argv", json.dumps(planned)]) == 1
    diagnostic = capsys.readouterr().err
    assert option in diagnostic
    assert "次の操作:" in diagnostic and "--check-argv" in diagnostic
    install_precommit_pyfltr(monkeypatch, repository, pytest_started_at=precommit_iso(60), argv=planned)
    result = pyfltr_precommit.find_reusable_run(repository, "pyfltr", run_id="01RUN")
    assert result.run_id is None
    assert option in result.reason


def test_ambiguous_candidate_proof_is_shared_by_preflight_and_verify(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repository = precommit_repository(tmp_path)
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
    install_precommit_pyfltr(monkeypatch, repository, pytest_started_at=precommit_iso(60), argv=planned)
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


@pytest.mark.parametrize("scope", ["none", "incomplete", "covering", "scan-incomplete", "scan-covering"])
def test_integration_cross_contracts_runs_only_uncovered_scope(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, scope: str
) -> None:
    repository = precommit_repository(tmp_path)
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
    calls = install_precommit_pyfltr(
        monkeypatch,
        repository,
        pytest_started_at=precommit_iso(60),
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


@pytest.mark.parametrize("staged_change", [False, True], ids=["head-content", "index-differs-from-head"])
def test_verify_run_requires_head_content(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, staged_change: bool) -> None:
    repository = precommit_repository(tmp_path)
    if staged_change:
        (repository / "src" / "a.py").write_text("x = 2\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repository), "add", "src/a.py"], check=True)
    calls = install_precommit_pyfltr(monkeypatch, repository, pytest_started_at=precommit_iso(60))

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
    repository = precommit_repository(tmp_path)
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
