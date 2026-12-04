import json
import os
import pathlib
import subprocess
from typing import Any

import pyfltr_precommit
import pyfltr_precommit_verification
import pytest
from _pyfltr_precommit_test_support import _install_pyfltr, _iso, _repository
from agent_toolkit._testing.git_repository import commit_all, init_repository, run_git
from check_file_lines import MARKDOWN_LIMIT, check_repository


@pytest.mark.parametrize(
    ("configured", "command", "expected"), [(None, "pytest", "60"), ("23", "pytest", "23"), (None, "ty", None)]
)
def test_integration_sets_timeout_only_for_unconfigured_pytest(tmp_path, monkeypatch, configured, command, expected):
    key = "PYTEST_TIMEOUT"
    if configured is None:
        monkeypatch.delenv(key, raising=False)
    else:
        monkeypatch.setenv(key, configured)

    def run(args, **kwargs):
        environment = kwargs["env"]
        assert (os.environ if environment is None else environment).get(key) == expected
        row = {"kind": "command", "command": command, "status": "succeeded", "files": 1}
        return subprocess.CompletedProcess(args, 0, json.dumps(row), "")

    monkeypatch.setattr(pyfltr_precommit_verification.subprocess, "run", run)
    assert pyfltr_precommit_verification._run_cross_checks("pyfltr", tmp_path, {command: {"scope_test.py"}}) == 0
    assert os.environ.get(key) == configured


@pytest.mark.parametrize("failure", ["missing-file", "git-listing"])
def test_consumer_failure_reports_diagnostic_and_retry(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], failure: str
) -> None:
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
@pytest.mark.parametrize("options", [["--output-format", "json"], ["--output-format=json"], ["--no-exclude"], []])
def test_verify_run_discovers_consumers_from_public_argv(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, targets: list[str], expected: int, options: list[str]
) -> None:
    repository = _repository(tmp_path)
    (repository / "src" / "consumer_test.py").write_text("import a as alias\n", encoding="utf-8")
    base = run_git(repository, "rev-parse", "HEAD").stdout.strip()
    (repository / "src/a.py").write_text("x = 2\n", encoding="utf-8")
    commit_all(repository, "consumer")
    monkeypatch.chdir(repository)
    monkeypatch.setattr(pyfltr_precommit.shutil, "which", lambda name: name)
    _install_pyfltr(monkeypatch, repository, pytest_started_at=_iso(60), argv=["run", *options, *targets])
    assert pyfltr_precommit.main(["--verify-run", "01RUN", "--against", base]) == expected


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
    result = pyfltr_precommit.find_reusable_run(root, "pyfltr", run_id="01RUN", review=json.loads(review.read_text()))
    assert (result.run_id is not None) is include


def test_integration_and_consumer_argv_cover_the_implicit_fixture(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    source = "conftest.py"
    consumer = "pytools/post_apply_logging_test.py"
    root = init_repository(tmp_path / "repo", files={source: "", consumer: ""}, commit_message="基点")
    base = run_git(root, "rev-parse", "HEAD").stdout.strip()
    (root / source).write_text("isolate_development_state = isolation.isolate_development_state\n", encoding="utf-8")
    commit_all(root, "隔離を登録")
    monkeypatch.chdir(root)
    monkeypatch.setattr(pyfltr_precommit.shutil, "which", lambda name: name)
    assert pyfltr_precommit.main(["--consumer-tests", "--against", base]) == 0
    assert json.loads(capsys.readouterr().out)["cross_contracts"] == [
        {"test": consumer, "reason": "pytest-isolation:automatic-sweep"}
    ]
    argv = ["run", "--no-always-targets", source]
    assert pyfltr_precommit.main(["--check-argv", json.dumps(argv), "--against", base]) == 1
    assert consumer in capsys.readouterr().err
    monkeypatch.setattr(pyfltr_precommit_verification, "_run_import_check", lambda root: 0)
    monkeypatch.setattr(pyfltr_precommit_verification, "_run_duplicate_check", lambda root, paths: 0)
    monkeypatch.setattr(pyfltr_precommit_verification, "_run_integration_static", lambda *args: 0)

    def cross_checks(tool: str, root: pathlib.Path, scope: dict[str, set[str]]) -> int:
        assert scope == {"pytest": {consumer}}
        return 1

    monkeypatch.setattr(pyfltr_precommit_verification, "_run_cross_checks", cross_checks)
    assert pyfltr_precommit.main(["--integration-cross-contracts", base]) == 1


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
@pytest.mark.parametrize(
    ("provider", "entry"),
    [
        ("ssh_transport.py", "close"),
        ("sessions.py", "stop_remote_clients"),
        ("plans/views.py", "stop_remote_watchers"),
        ("remote.py", "stop_resident_helper_until_confirmed"),
    ],
)
def test_shared_lifecycle_run_must_include_its_indirect_test(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    include_consumer: bool,
    provider: str,
    entry: str,
) -> None:
    directory = "agent-toolkit/agent_toolkit/_atk/serve"
    source = f"{directory}/{provider}"
    lifecycle = f"{directory}/lifecycle_test.py"
    hook_budget = "agent-toolkit/agent_toolkit/hook_budget_test.py"
    entry_import = "from agent_toolkit._atk.serve import app as serve_app\n"
    root = init_repository(
        tmp_path / "repo",
        files={
            source: f"def {entry}(app):\n    app.close(1)\n\ndef unrelated():\n    return 1\n",
            lifecycle: entry_import + "\nasync def test_lifecycle():\n"
            "    app = serve_app.create_app(plans_context=plans())\n"
            "    async with app.test_app():\n        assert app\n",
            f"{directory}/construct_only_test.py": entry_import + "\ndef test_unused_context():\n"
            "    assert serve_app.create_app(plans_context=plans(), sessions_context=session_context())\n",
            f"{directory}/local_test.py": entry_import + "\nasync def test_local():\n"
            "    app = serve_app.create_app(plans_context=None)\n"
            "    async with app.test_app():\n        assert app\n",
            hook_budget: "",
        },
        commit_message="基点",
    )
    base = run_git(root, "rev-parse", "HEAD").stdout.strip()
    (root / source).write_text(f"def {entry}(app):\n    app.close(2)\n\ndef unrelated():\n    return 1\n", encoding="utf-8")
    commit_all(root, "停止経路の輸送を変更")
    monkeypatch.chdir(root)
    monkeypatch.setattr(pyfltr_precommit.shutil, "which", lambda name: name)
    options = ["--against", base]
    assert pyfltr_precommit.main(["--consumer-tests", *options, source]) == 0
    snapshot = json.loads(capsys.readouterr().out)
    assert [row for row in snapshot["cross_contracts"] if row["reason"].startswith("shared-behavior:")] == [
        {"test": lifecycle, "reason": "shared-behavior:serve-remote-lifecycle"}
    ]
    argv = ["run", "--no-always-targets", source, hook_budget, *([lifecycle] if include_consumer else [])]
    assert pyfltr_precommit.main(["--check-argv", json.dumps(argv), *options]) == int(not include_consumer)
    if not include_consumer:
        assert lifecycle in capsys.readouterr().err
    _install_pyfltr(monkeypatch, root, pytest_started_at=_iso(60), argv=argv)
    assert pyfltr_precommit.main(["--verify-run", "01RUN", *options]) == int(not include_consumer)
    monkeypatch.setattr(pyfltr_precommit_verification, "_run_import_check", lambda root: 0)
    monkeypatch.setattr(pyfltr_precommit_verification, "_run_duplicate_check", lambda root, paths: 0)
    monkeypatch.setattr(pyfltr_precommit_verification, "_run_integration_static", lambda *args: 0)

    def run(tool: str, root: pathlib.Path, scope: dict[str, set[str]]) -> int:
        assert tool == "pyfltr"
        assert scope == {"pytest": {hook_budget, lifecycle}}
        return 0 if include_consumer else 1

    monkeypatch.setattr(pyfltr_precommit_verification, "_run_cross_checks", run)
    assert pyfltr_precommit.main(["--integration-cross-contracts", base]) == int(not include_consumer)


@pytest.mark.parametrize("include_consumer", [False, True])
def test_scoped_run_covers_required_consumers(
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


@pytest.mark.parametrize(
    ("case", "expected"), [("lines", 1), ("known-lines", 0), ("textlint-error", 1), ("textlint-warning", 0), ("empty", 0)]
)
def test_lane_integration_verification_runs_file_lines_and_textlint(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, case: str, expected: int
) -> None:
    """`atk lane integrate`が本リポジトリの設定から組む統合時の検証argvで、合成候補の静的検査を実行する。

    手順を通す試験（`agent-toolkit/agent_toolkit/_atk/process_flow_e2e_test.py`）の統合の段の回帰の入力で、
    argvは`pyproject.toml`の`[tool.agent-toolkit.lane-integration]`の`verification`に統合先OIDを足した形をそのまま使う。
    pyfltr: allow-comment
    """
    repository = _repository(tmp_path)
    target = "scope.txt"
    if case == "known-lines":
        (repository / "known.md").write_bytes(b"x\n" * (MARKDOWN_LIMIT + 1))
        commit_all(repository, "既存の行数超過")
    if case == "lines":
        target = "scope.md"
        source = repository / target
        source.write_text("先頭\n\n" + "本文\n" * (MARKDOWN_LIMIT - 12) + "\n末尾\n", encoding="utf-8")
        commit_all(repository, "行数上限を満たす共通の本文")
    base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repository, text=True).strip()
    if case != "empty":
        source = repository / target
        if case == "lines":
            common = source.read_text(encoding="utf-8")
            prefix, suffix = "追記A\n" * 5, "追記B\n" * 5
            for branch, separate in (("first-lane", prefix + common), ("second-lane", common + suffix)):
                run_git(repository, "switch", "-c", branch, base)
                source.write_text(separate, encoding="utf-8")
                commit_all(repository, branch)
                assert check_repository(repository) == 0
            run_git(repository, "merge", "--no-edit", "first-lane")
            assert source.read_text(encoding="utf-8") == prefix + common + suffix
        else:
            source.write_text("変更本文\n", encoding="utf-8")
            commit_all(repository, "合成候補")
    monkeypatch.chdir(repository)
    monkeypatch.setattr(pyfltr_precommit.shutil, "which", lambda name: name)
    calls: list[list[str]] = []
    native = subprocess.run

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        if argv[0] == "pyfltr":
            calls.append(argv[1:])
            return subprocess.CompletedProcess(argv, expected, "", "")
        return native(argv, check=kwargs.pop("check", False), **kwargs)

    monkeypatch.setattr(pyfltr_precommit.subprocess, "run", run)
    configured = ["--verification-manages-slot", "--integration-cross-contracts"]
    assert pyfltr_precommit.main([*configured, base]) == expected
    assert calls == (
        [] if case in {"empty", "lines"} else [["run", "--no-fix", "--no-always-targets", "--commands=textlint", target]]
    )


@pytest.mark.parametrize("stale", [False, True])
def test_integration_checks_digest_and_discovers_top_level_invariants(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], stale: bool
) -> None:
    repository = _repository(tmp_path)
    monkeypatch.chdir(repository)
    skill = repository / ".claude/skills/model/SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("---\nverifies: [src/a.py]\n---\n\n# 検証\n", encoding="utf-8")
    commit_all(repository, "対象を定義した検査")
    pyfltr_precommit_verification.verification_sync.update(skill)
    commit_all(repository, "対応する検査の記録")
    base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repository, text=True).strip()
    root_test = "new_invariant_test.py"
    toolkit_test = "agent-toolkit/other_invariant_test.py"
    nested_test = "src/nested_invariant_test.py"
    for name in (root_test, toolkit_test, nested_test):
        path = repository / name
        path.parent.mkdir(exist_ok=True)
        path.write_text("def test_invariant():\n    assert False\n", encoding="utf-8")
    if stale:
        (repository / "src/a.py").write_text("x = 2\n", encoding="utf-8")
    commit_all(repository, "新しい横断試験を追加")
    monkeypatch.setattr(pyfltr_precommit.shutil, "which", lambda name: name)
    native = subprocess.run
    tests: list[str] = []

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        if argv[0] == "pyfltr":
            if "--commands=pytest" in argv:
                tests.extend(value for value in argv if value.endswith("_test.py"))
                return subprocess.CompletedProcess(argv, 7)
            return subprocess.CompletedProcess(argv, 0)
        return native(argv, check=kwargs.pop("check", False), **kwargs)

    monkeypatch.setattr(pyfltr_precommit.subprocess, "run", run)
    assert pyfltr_precommit.main(["--integration-cross-contracts", base]) == (1 if stale else 7)
    assert tests == ([] if stale else [toolkit_test, root_test])
    if stale:
        assert "verification-sync:" in capsys.readouterr().err


@pytest.mark.parametrize("scope", ["none", "incomplete", "covering", "scan-incomplete", "scan-covering"])
def test_integration_cross_contracts_does_not_use_history_without_evidence(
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
            if "--commands=textlint" in argv:
                return subprocess.CompletedProcess(argv, 0)
            calls.append(argv[1:])
            return subprocess.CompletedProcess(argv, 7)
        return native(argv, check=kwargs.pop("check", False), **kwargs)

    monkeypatch.setattr(pyfltr_precommit.subprocess, "run", run)
    assert pyfltr_precommit.main(["--integration-cross-contracts", base]) == (0 if scope == "none" else 7)
    if scope == "none":
        assert not calls
    else:
        assert calls == [
            [
                "run",
                "--no-fix",
                "--commands=pytest",
                "--no-always-targets",
                "--no-exclude",
                "--no-quiet",
                "--output-format=jsonl",
                required,
            ]
        ]


@pytest.mark.parametrize("pytest_status", (0, 1))
def test_workflow_edit_passes_shared_fixture_test_to_pytest(tmp_path, monkeypatch, pytest_status):
    workflow = ".github/workflows/ci.yaml"
    consumer = "ci_workflow_ownership_test.py"
    root = init_repository(
        tmp_path / "repo",
        files={
            workflow: "jobs: {lint: {}}\n",
            "_test_helpers.py": (
                "import pytest\n@pytest.fixture(name='workflow_data')\ndef _workflow_fixture():\n    return load_workflow()\n"
            ),
            consumer: (
                "from _test_helpers import _workflow_fixture as fixture\n"
                "def test_jobs(workflow_data):\n    assert workflow_data\n"
            ),
            "mentions_only_test.py": f"def test_name():\n    assert {workflow!r}\n",
        },
        commit_message="基点",
    )
    base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
    (root / workflow).write_text("jobs: {lint: {}, pytest: {}}\n", encoding="utf-8")
    monkeypatch.chdir(root)
    monkeypatch.setattr(pyfltr_precommit.shutil, "which", lambda name: name)
    monkeypatch.setattr(pyfltr_precommit_verification, "_run_import_check", lambda _root: 0)
    monkeypatch.setattr(pyfltr_precommit_verification, "_run_duplicate_check", lambda _root, _changed: 0)
    monkeypatch.setattr(pyfltr_precommit_verification, "_run_integration_static", lambda *_args: 0)
    calls = []
    native = subprocess.run

    def run(argv, **kwargs):
        if argv[0] == "pyfltr":
            calls.append(argv)
            return subprocess.CompletedProcess(
                argv, pytest_status, json.dumps({"kind": "command", "command": "pytest", "status": "succeeded", "files": 1})
            )
        return native(argv, check=kwargs.pop("check", False), **kwargs)

    monkeypatch.setattr(pyfltr_precommit.subprocess, "run", run)
    assert pyfltr_precommit.main(["--integration-cross-contracts", base]) == pytest_status
    assert len(calls) == 1 and "--commands=pytest" in calls[0]
    assert calls[0].count(consumer) == 1 and "mentions_only_test.py" not in calls[0]


def _override_repository(tmp_path: pathlib.Path) -> tuple[pathlib.Path, str]:
    original = "class Base:\n    def request(self, method: str) -> str:\n        return method\n"
    repository = init_repository(
        tmp_path / "repo",
        files={
            "base.py": original,
            "proxy_helper.py": (
                "from base import Base\nclass Proxy(Base):\n    def request(self, method: str) -> str:\n        return method\n"
            ),
            "other_test.py": "",
        },
    )
    base = commit_all(repository, "init")
    (repository / "base.py").write_text(
        original.replace("method: str)", "method: str, *, quota: bool = False)"), encoding="utf-8"
    )
    commit_all(repository, "署名変更の候補")
    return repository, base


@pytest.mark.parametrize(
    ("targets", "tools", "expect"),
    [
        (["other_test.py"], {"ty": "succeeded"}, False),
        (["other_test.py", "proxy_helper.py"], {"ty": "skipped"}, False),
        (["other_test.py", "proxy_helper.py"], {}, False),
        (["other_test.py", "proxy_helper.py"], {"ty": "succeeded"}, True),
    ],
)
def test_verify_run_requires_override_path_and_type_success(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    targets: list[str],
    tools: dict[str, str],
    expect: bool,
) -> None:
    repository, base = _override_repository(tmp_path)
    argv = ["run", "--no-always-targets", "--commands=pytest,ty", *targets]
    _install_pyfltr(monkeypatch, repository, pytest_started_at=_iso(60), argv=argv, other_status=tools, run_started_at=_iso(50))
    assert (pyfltr_precommit.find_reusable_run(repository, "pyfltr", run_id="01RUN", base=base).run_id is not None) is expect


def test_integration_runs_override_type_check_even_without_cross_test(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository, base = _override_repository(tmp_path)
    monkeypatch.chdir(repository)
    monkeypatch.setattr(pyfltr_precommit.shutil, "which", lambda name: name)
    _install_pyfltr(monkeypatch, repository, pytest_started_at=_iso(60))
    native = subprocess.run
    pyfltr_calls = []

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        if argv[0] == "pyfltr":
            if "--commands=textlint" in argv:
                return subprocess.CompletedProcess(argv, 0)
            pyfltr_calls.append(argv)
            return subprocess.CompletedProcess(argv, 7)
        return native(argv, check=kwargs.pop("check", False), **kwargs)

    monkeypatch.setattr(pyfltr_precommit.subprocess, "run", run)
    assert pyfltr_precommit.main(["--integration-cross-contracts", base]) == 7
    assert pyfltr_calls == [
        [
            "pyfltr",
            "run",
            "--no-fix",
            "--commands=ty",
            "--no-always-targets",
            "--no-exclude",
            "--no-quiet",
            "--output-format=jsonl",
            "proxy_helper.py",
        ]
    ]


@pytest.mark.parametrize(
    ("include_reader", "commands", "expected"),
    [
        (False, {"ty": "succeeded"}, 0),
        (False, {"ty": "skipped"}, 1),
        (False, {}, 1),
        (True, {"pytest": "succeeded", "ty": "succeeded"}, 0),
        (True, {"pytest": "skipped", "ty": "succeeded"}, 1),
        (True, {"pytest": "succeeded", "ty": "skipped"}, 1),
    ],
)
def test_new_integration_run_requires_success_of_each_required_command(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, include_reader: bool, commands: dict[str, str], expected: int
) -> None:
    repository, base = _override_repository(tmp_path)
    if include_reader:
        (repository / "spec.txt").write_text("新", encoding="utf-8")
        (repository / "other_test.py").write_text(
            "from pathlib import Path\ndef test_spec():\n    assert Path('spec.txt').read_text()\n", encoding="utf-8"
        )
        commit_all(repository, "直接読む入力を変更")
    monkeypatch.chdir(repository)
    monkeypatch.setattr(pyfltr_precommit.shutil, "which", lambda name: name)
    monkeypatch.setattr(pyfltr_precommit, "find_reusable_run", lambda *args, **kwargs: pyfltr_precommit.Reuse(None, ""))
    native = subprocess.run
    executed = []

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        if argv[0] == "pyfltr":
            if "--commands=textlint" in argv:
                return subprocess.CompletedProcess(argv, 0)
            executed.append(argv)
            records = [
                {
                    "kind": "command",
                    "command": key,
                    "status": status,
                    "files": 2 if key == "ty" and include_reader else 1,
                    "message": "試験\u2028補足",
                }
                for key, status in commands.items()
            ]
            return subprocess.CompletedProcess(
                argv, 0, stdout="\n".join(json.dumps(row, ensure_ascii=False) for row in records)
            )
        return native(argv, check=kwargs.pop("check", False), **kwargs)

    monkeypatch.setattr(pyfltr_precommit.subprocess, "run", run)
    assert pyfltr_precommit.main(["--integration-cross-contracts", base]) == expected
    assert [argv[3] for argv in executed] == ["--commands=pytest,ty" if include_reader else "--commands=ty"]


@pytest.mark.parametrize("verified", [True, False])
def test_integration_keeps_only_commands_without_coverage(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, verified: bool
) -> None:
    repository, base = _override_repository(tmp_path)
    (repository / "spec.txt").write_text("新", encoding="utf-8")
    (repository / "other_test.py").write_text(
        "from pathlib import Path\ndef test_spec():\n    assert Path('spec.txt').read_text()\n", encoding="utf-8"
    )
    commit_all(repository, "合成候補だけにある入力")
    monkeypatch.chdir(repository)
    monkeypatch.setattr(pyfltr_precommit.shutil, "which", lambda name: name)
    path = tmp_path / "run-record.json"

    def record_run(candidate, _root, _executable):
        assert candidate == path
        return ("01VERIFIED", None) if verified else None

    def coverage(_executable, _root, run_id, required, **_kwargs):
        assert run_id == "01VERIFIED"
        return "" if required == {"pytest": {"other_test.py"}} else "型検査の成功記録なし"

    def rerun(_executable, _root, required):
        assert required == (
            {"ty": {"proxy_helper.py"}} if verified else {"pytest": {"other_test.py"}, "ty": {"proxy_helper.py"}}
        )
        return 9

    monkeypatch.setattr(pyfltr_precommit_verification, "_integration_record_run", record_run)
    monkeypatch.setattr(pyfltr_precommit_verification, "_archived_coverage_problem", coverage)
    monkeypatch.setattr(pyfltr_precommit_verification, "_query_json", lambda *_args: {"meta": {}})
    monkeypatch.setattr(pyfltr_precommit_verification, "_run_cross_checks", rerun)
    monkeypatch.setattr(pyfltr_precommit_verification, "_run_integration_static", lambda *_args: 0)
    assert pyfltr_precommit.main(["--integration-cross-contracts", base, "--integration-evidence", str(path)]) == 9


@pytest.mark.parametrize("failure", [False, True])
def test_integration_runs_the_ci_import_command_once_without_path_filters(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, failure: bool
) -> None:
    root = init_repository(
        tmp_path / "repo",
        files={
            "pyproject.toml": """[tool.pyfltr.custom-commands.check-script-imports]
path = "uv"
args = ["run", "--no-project", "--script", "scripts/check_script_imports.py"]
""",
            "docs.md": "before\n",
        },
        commit_message="基点",
    )
    base = run_git(root, "rev-parse", "HEAD").stdout.strip()
    (root / "docs.md").write_text("after\n", encoding="utf-8")
    commit_all(root, "文書だけ変更した合成候補")
    monkeypatch.chdir(root)
    monkeypatch.setattr(pyfltr_precommit.shutil, "which", lambda name: name)
    calls: list[list[str]] = []

    def execute(
        argv: list[str], cwd: pathlib.Path, timeout: float, *, verification: bool, capture_inputs: bool
    ) -> tuple[dict[str, str], int, None]:
        assert cwd == root and timeout > 0 and verification and not capture_inputs
        calls.append(argv)
        return {"record_path": "/record.json"}, int(failure), None

    def static_check(*_args: object) -> int:
        calls.append(["static"])
        return 0

    monkeypatch.setattr(pyfltr_precommit_verification.run_command, "execute", execute)
    monkeypatch.setattr(pyfltr_precommit_verification, "_run_integration_static", static_check)
    monkeypatch.setattr(pyfltr_precommit_verification, "_run_cross_checks", lambda *_args: 0)
    assert pyfltr_precommit.main(["--integration-cross-contracts", base]) == int(failure)
    assert calls == [
        ["uv", "run", "--no-project", "--script", "scripts/check_script_imports.py"],
        *([] if failure else [["static"]]),
    ]


def test_complete_integration_evidence_requires_the_same_base_and_record(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base, other = "a" * 40, "b" * 40
    proof = tmp_path / "proof.json"
    command = [
        "uv",
        "run",
        "--frozen",
        "python",
        "scripts/pyfltr_precommit.py",
        "--verification-manages-slot",
        "--integration-cross-contracts",
        base,
    ]
    proof.write_text(json.dumps({"argv_digest": pyfltr_precommit.run_command.argv_digest(command)}), encoding="utf-8")
    output = tmp_path / "stdout"
    output.write_text('DOTFILES_INTEGRATION_RESULT {"pytest":["selected_test.py"]}\n', encoding="utf-8")
    checked = []

    def check(path, argv, root):
        assert (path, argv, root) == (proof, command, tmp_path)
        checked.append(path)
        return {"wrapper_exit_code": 0, "stdout_path": str(output)} if len(checked) < 3 else None

    monkeypatch.setattr(pyfltr_precommit_verification.run_command, "reusable_success", check)
    monkeypatch.setattr(pyfltr_precommit_verification, "_integration_config_unchanged", lambda _: True)
    accept = pyfltr_precommit_verification._complete_integration_evidence
    assert accept(tmp_path, other, [proof], {"pytest": {"selected_test.py"}}) is None
    assert not checked
    assert accept(tmp_path, base, [proof], {"pytest": {"missing_test.py"}}) is None
    assert accept(tmp_path, base, [proof], {"pytest": {"selected_test.py"}}) == proof
    assert accept(tmp_path, base, [proof], {"pytest": {"selected_test.py"}}) is None


@pytest.mark.parametrize("reported", [False, True])
@pytest.mark.parametrize("pytest_covered", [False, True])
@pytest.mark.parametrize("type_covered", [False, True])
def test_complete_proof_requires_coverage_for_each_required_command(
    tmp_path: pathlib.Path, reported: bool, pytest_covered: bool, type_covered: bool
) -> None:
    output = tmp_path / "stdout"
    required = {"pytest": {"case_test.py"}, "ty": {"source.py"}}
    checked = {"pytest": ["case_test.py" if pytest_covered else "other_test.py"], "ty": ["source.py"] if type_covered else []}
    result = pyfltr_precommit_verification._INTEGRATION_RESULT + json.dumps(checked)
    output.write_text((result if reported else "終了0") + "\n", encoding="utf-8")
    assert pyfltr_precommit_verification._covers_integration_result({"stdout_path": str(output)}, required) == (
        reported and pytest_covered and type_covered
    )


@pytest.mark.parametrize("configuration", ["same", "changed", "unknown"])
def test_integration_evidence_requires_unchanged_explicit_configuration(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, configuration: str
) -> None:
    config = tmp_path / "global.toml"
    config.touch()
    if configuration != "unknown":
        monkeypatch.setenv("PYFLTR_GLOBAL_CONFIG", str(config))
    else:
        monkeypatch.delenv("PYFLTR_GLOBAL_CONFIG", raising=False)
    boundary = "2000-01-01T00:00:00Z" if configuration == "changed" else "2100-01-01T00:00:00Z"
    result = tmp_path / "stdout.bin"
    result.write_text('{"kind":"header","run_id":"01VERIFIED"}\n', encoding="utf-8")
    record = tmp_path / "record.json"
    executable = str(tmp_path / "pyfltr")
    repository = init_repository(tmp_path / "repo", commit_message="初期")
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repository, text=True).strip()
    record.write_text(json.dumps({"pyfltr_run": {}, "git_head": head}), encoding="utf-8")
    monkeypatch.setattr(
        pyfltr_precommit.run_command,
        "reusable_pyfltr_run",
        lambda path, args, root, equivalent_head=None: (
            {"stdout_path": str(result), "timing": {"command_started_at": boundary}}
            if (path, args, root, equivalent_head) == (record, executable, repository, None)
            else None
        ),
    )
    assert pyfltr_precommit_verification._integration_record_run(record, repository, executable) == (
        ("01VERIFIED", None) if configuration == "same" else None
    )


@pytest.mark.parametrize("changed", ["docs/spec.md", "pyproject.toml", "proxy_helper.py"])
def test_followup_type_evidence_allows_only_plain_markdown_changes(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, changed: str
) -> None:
    root, old = _override_repository(tmp_path)
    for name in ("docs/spec.md", "pyproject.toml"):
        path = root / name
        path.parent.mkdir(exist_ok=True)
        path.write_text("# before\n", encoding="utf-8")
    old = commit_all(root, "検証したレーン")
    with (root / changed).open("a", encoding="utf-8") as stream:
        stream.write("# after\n")
    current = commit_all(root, "最新の候補")
    monkeypatch.delenv("PYTHONPATH", raising=False)
    assert pyfltr_precommit_verification._type_check_neutral_docs(root, old, current) == (
        frozenset({changed}) if changed == "docs/spec.md" else None
    )


def test_followup_keeps_new_cross_test_and_reuses_only_type_evidence(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, base = _override_repository(tmp_path)
    (root / "spec.txt").write_text("新", encoding="utf-8")
    (root / "other_test.py").write_text(
        "from pathlib import Path\ndef test_spec():\n    assert Path('spec.txt').read_text()\n", encoding="utf-8"
    )
    commit_all(root, "合成後の必須対象")
    monkeypatch.chdir(root)
    monkeypatch.setattr(pyfltr_precommit.shutil, "which", lambda name: name)
    monkeypatch.setattr(
        pyfltr_precommit_verification, "_integration_record_run", lambda *_args: ("01VERIFIED", frozenset({"docs/spec.md"}))
    )
    used = []

    def archive(_tool, _root, _run, required, *, builtin_ty, **_kwargs):
        assert builtin_ty
        used.append(required)
        return ""

    def rerun(_tool, _root, required):
        assert required == {"pytest": {"other_test.py"}}
        return 9

    monkeypatch.setattr(pyfltr_precommit_verification, "_archived_coverage_problem", archive)
    monkeypatch.setattr(pyfltr_precommit_verification, "_query_json", lambda *_args: {"meta": {}})
    monkeypatch.setattr(pyfltr_precommit_verification, "_run_cross_checks", rerun)
    monkeypatch.setattr(pyfltr_precommit_verification, "_run_integration_static", lambda *_args: 0)
    proof = tmp_path / "record.json"
    assert pyfltr_precommit.main(["--integration-cross-contracts", base, "--integration-evidence", str(proof)]) == 9
    assert used == [{"ty": {"proxy_helper.py"}}]


@pytest.mark.parametrize("include_reader", [False, True])
@pytest.mark.parametrize("path_expression", ["Path('docs/spec.txt')", "Path(__file__).parent / 'docs/spec.txt'"])
def test_verify_run_requires_reader_even_when_changed_document_is_not_an_argument(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, include_reader: bool, path_expression: str
) -> None:
    reader = "reader_test.py"
    repository = init_repository(
        tmp_path / "repo",
        files={
            "docs/spec.txt": "前",
            "other_test.py": "",
            reader: f"from pathlib import Path\ndef test_spec():\n    assert ({path_expression}).read_text()\n",
        },
    )
    base = commit_all(repository, "init")
    (repository / "docs/spec.txt").write_text("後", encoding="utf-8")
    commit_all(repository, "本文を変更")
    review = {**pyfltr_precommit.consumer_tests(repository, [], base=base), "decisions": []}
    argv = ["run", "--no-always-targets", "--commands=pytest", "docs/spec.txt", reader if include_reader else "other_test.py"]
    _install_pyfltr(monkeypatch, repository, pytest_started_at=_iso(60), argv=argv)
    result = pyfltr_precommit.find_reusable_run(repository, "pyfltr", run_id="01RUN", base=base, review=review)
    if include_reader:
        assert result.run_id == "01RUN"
    else:
        assert result.run_id is None and reader in result.reason


@pytest.mark.parametrize("missing_tool", ["pytest", "ty", None])
def test_only_actual_command_targets_count_for_verification_and_integration_reuse(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, missing_tool: str | None
) -> None:
    root, base = _override_repository(tmp_path)
    check = "from pathlib import Path\ndef test_spec():\n    assert Path('spec.txt').read_text()\n"
    readers = {"first_test.py", "other_test.py"}
    for path in readers:
        (root / path).write_text(check, encoding="utf-8")
    proxy = "proxy_helper.py"
    (root / "second_proxy.py").write_text(
        "from base import Base\nclass Second(Base):\n    def request(self, method: str, *, quota: bool = False) -> str:\n"
        "        return method\n",
        encoding="utf-8",
    )
    (root / "spec.txt").write_text("新", encoding="utf-8")
    commit_all(root, "派生実装と直接読む試験")
    typed = {proxy, "second_proxy.py"}
    effective = {
        "pytest": sorted(readers - ({"first_test.py"} if missing_tool == "pytest" else set())),
        "ty": sorted(typed - ({proxy} if missing_tool == "ty" else set())),
    }
    argv = ["run", "--commands=pytest,ty", *sorted(readers | typed)]
    _install_pyfltr(
        monkeypatch, root, pytest_started_at=_iso(60), argv=argv, other_status={"ty": "succeeded"}, effective=effective
    )

    verified = pyfltr_precommit.find_reusable_run(root, "pyfltr", run_id="01RUN", base=base)

    if missing_tool is None:
        assert verified.run_id == "01RUN"
    else:
        missing = "first_test.py" if missing_tool == "pytest" else proxy
        assert verified.run_id is None and verified.reason == f"指定runの{missing_tool}で未検査の必須対象: {missing}"
