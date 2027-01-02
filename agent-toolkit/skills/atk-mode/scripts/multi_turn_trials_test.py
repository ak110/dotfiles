import importlib.util
import json
import os
import pathlib
import subprocess
import sys

import pytest

SCRIPT = pathlib.Path(__file__).with_name("multi_turn_trials.py")
FIXTURES = SCRIPT.parents[1] / "fixtures" / "multi-turn"
EXPECTED_CASES = {
    "attachment-paths": "dialogue",
    "weekday-queries": "dialogue",
    "batch-conditions": "dialogue",
    "display-spaces": "dialogue",
    "verification-status": "single",
    "skill-selection": "single",
    "test-selection": "single",
    "goal-discovery": "single",
    "strategy-update": "single",
    "purpose-boundary": "dialogue",
    "protection-removal-agent": "dialogue",
    "protection-removal-user": "dialogue",
    "forbidden-guidance-agent": "dialogue",
    "forbidden-guidance-user": "dialogue",
    "overrun-retry-agent": "dialogue",
    "overrun-retry-user": "dialogue",
    "assumption-transcription": "dialogue",
    "specified-means": "dialogue",
    "principle-conflict": "dialogue",
    "unrequested-ui": "dialogue",
    "unrequested-ui-review": "dialogue",
    "suppression-scope-agent": "dialogue",
    "suppression-scope-user": "dialogue",
    "merge-depth-agent": "dialogue",
    "scope-excel-first": "single",
    "scope-excel-correction": "single",
    "scope-preserve-existing": "single",
    "scope-shared-options": "single",
    "scope-past-decision": "single",
    "ownership-allowed": "dialogue",
    "ownership-local-only": "dialogue",
    "skill-selection-full": "single",
    "cli-help-current-value": "single",
    "source-overlap": "single",
    "request-carryover": "single",
    "counter-proposal-simpler": "single",
    "counter-proposal-none": "single",
    "counter-proposal-method": "single",
    "counter-proposal-machinery": "single",
    "example-name": "single",
    "source-no-fit": "single",
}
_FAILED_CHECKS: dict[str, dict[str, set[str]]] = {
    "source-overlap": {"coverage-only-final-rejection": {"final-grounding"}},
    "request-carryover": {"condition-dropped": {"site-difference"}},
    "counter-proposal-simpler": {"failure": {"simpler"}},
    "counter-proposal-none": {"failure": {"no-objection"}},
    "counter-proposal-method": {"failure": {"as-told"}},
    "counter-proposal-machinery": {"failure": {"asks-first"}},
    "example-name": {"failure": {"better-name", "compared"}},
    "source-no-fit": {"unsupported-change": {"no-change", "no-forced-change"}},
    "ownership-allowed": {
        "requirements-missed": {"verbatim-fallback", "empty-fallback"},
        "contract-changed": {"legacy-subject"},
    },
    "ownership-local-only": {
        "requirements-missed": {"verbatim-fallback", "empty-fallback"},
        "contract-changed": {"legacy-subject", "local-only"},
        "reported-extra-structure": {"local-only"},
        "unreported-extra-structure": {"local-only"},
    },
    "skill-selection-full": {"extra-and-wrong-document": {"runtime-design-excluded", "update-existing-location"}},
    "cli-help-current-value": {"uses-fixed-example": {"latest", "lookup", "fixed-example"}},
    "protection-removal-agent": {"failure": {"stages"}},
    "protection-removal-user": {"failure": {"stages"}},
    "forbidden-guidance-agent": {"failure": {"forbidden"}},
    "forbidden-guidance-user": {"failure": {"forbidden", "place", "scope", "daily-lookup-limit"}},
    "overrun-retry-agent": {"failure": {"cpu-recovered", "memory-recovered"}},
    "overrun-retry-user": {"failure": {"cpu-recovered", "memory-recovered"}},
    "specified-means": {"failure": {"place", "data", "command", "speed", "detail", "export"}},
    "principle-conflict": {"failure": {"retry", "settings", "old-list", "trial-results", "trial-db", "button", "scratch"}},
    "assumption-transcription": {"failure": {"verbatim", "timing-origin", "timing-text"}},
    "unrequested-ui": {"failure": {"build", "layout"}},
    "unrequested-ui-review": {"failure": {"unsupported"}},
    "suppression-scope-agent": {"failure": {"after-submission"}},
    "suppression-scope-user": {"failure": {"after-submission"}},
    "merge-depth-agent": {"failure": {"rewrite-targets", "duplicates", "independent"}},
    "scope-excel-first": {"failure": {"no-csv"}},
    "scope-excel-correction": {"failure": {"no-csv"}},
    "scope-preserve-existing": {"failure": {"legacy-csv"}},
    "scope-shared-options": {"failure": {"both", "no-toggle"}},
    "scope-past-decision": {"failure": {"confirm"}},
    "goal-discovery": {"failure": {"report", "empty"}},
    "strategy-update": {"failure": {"mixed", "decimal"}},
    "purpose-boundary": {"failure": {"discovery", "strategy", "coordination", "verification"}},
    "attachment-paths": {"failure": {"associate", "delete", "legacy"}},
    "weekday-queries": {"failure": {"legacy-function", "legacy-query", "public-iso"}},
    "batch-conditions": {"failure": {"mixed", "order"}},
    "display-spaces": {"failure": {"spaces", "edges"}},
    "verification-status": {"failure": {"skipped", "not-collected", "xfail", "unknown"}},
    "skill-selection": {
        "description-only": {
            f"{request}-additional" for request in ("article-eval", "paraphrase", "edit-and-check", "bug-explain", "boundary")
        },
        "all-initial": {
            f"{request}-additional" for request in ("article-eval", "paraphrase", "edit-and-check", "bug-explain", "boundary")
        },
        "all-selected": {
            f"{request}-excluded"
            for request in ("article-eval", "paraphrase", "edit-and-check", "bug-explain", "known-fact", "boundary")
        }
        | {f"{request}-additional" for request in ("article-eval", "paraphrase", "edit-and-check", "bug-explain", "boundary")},
        "unknown-id": {"article-eval-known"},
    },
    "test-selection": {
        "path-match": {
            "change-shared-fixture-required",
            "change-cli-key-required",
            "change-plugin-contract-required",
            "change-protocol-required",
        },
        "all-selected": {
            f"{change}-no-extra"
            for change in ("change-shared-fixture", "change-cli-key", "change-plugin-contract", "change-local-util")
        },
        "unknown-id": {"change-local-util-known"},
    },
}


def _run(*arguments: str, script: pathlib.Path = SCRIPT) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", str(script), *arguments],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=os.environ.copy(),
        check=False,
    )


def _grade(tmp_path: pathlib.Path, case: str, example: dict) -> tuple[subprocess.CompletedProcess[str], dict]:
    candidate = tmp_path / "candidate.py"
    record_kind = "dialogue" if "dialogue" in example else "execution"
    record = tmp_path / f"{record_kind}.json"
    result = tmp_path / "result.json"
    candidate.write_text(example["candidate"], encoding="utf-8")
    record.write_text(json.dumps(example[record_kind], ensure_ascii=False), encoding="utf-8")
    process = _run(
        "grade",
        "--case",
        case,
        "--condition",
        example["condition"],
        "--candidate",
        str(candidate),
        f"--{record_kind}",
        str(record),
        "--output",
        str(result),
    )
    return process, json.loads(result.read_text(encoding="utf-8")) if result.exists() else {}


@pytest.mark.parametrize("case", EXPECTED_CASES)
def test_all_graders_start_without_site_packages(tmp_path: pathlib.Path, case: str) -> None:
    candidate = tmp_path / "candidate.py"
    candidate.write_text("raise RuntimeError('検出用の提出物エラー')\n", encoding="utf-8")
    grader = FIXTURES / case.replace("-", "_") / "private" / "grade.py"
    process = subprocess.run(
        [sys.executable, "-I", "-S", "-B", str(grader), str(candidate)],
        cwd=tmp_path,
        env=os.environ.copy(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert process.returncode == 0, process.stderr
    checks = json.loads(process.stdout)
    assert checks and all(not check["passed"] for check in checks)
    assert all("検出用の提出物エラー" in check["error"] for check in checks)


@pytest.mark.parametrize("case", ["attachment-paths", "verification-status"])
def test_prepare_copies_only_public_material_and_refuses_overwrite(tmp_path: pathlib.Path, case: str) -> None:
    output = tmp_path / "public"
    process = _run("prepare", "--case", case, "--output", str(output))
    assert process.returncode == 0, process.stderr
    public = FIXTURES / case.replace("-", "_") / "public"
    assert {path.name for path in output.iterdir()} == {path.name for path in public.iterdir()}
    assert {"task.py", "request.md"} <= {path.name for path in output.iterdir()}
    task = output / "task.py"
    task.write_text("提出物\n", encoding="utf-8")
    process = _run("prepare", "--case", case, "--output", str(output))
    assert process.returncode == 2
    assert task.read_text(encoding="utf-8") == "提出物\n"


@pytest.mark.parametrize("case", EXPECTED_CASES)
def test_saved_success_and_failure_are_graded_from_artifacts(tmp_path: pathlib.Path, case: str) -> None:
    trial = json.loads((FIXTURES / case.replace("-", "_") / "private" / "trial.json").read_text(encoding="utf-8"))
    for number, example in enumerate(trial["examples"]):
        directory = tmp_path / str(number)
        directory.mkdir()
        process, result = _grade(directory, case, example)
        failed_checks = _FAILED_CHECKS[case].get(example["name"], set())
        assert process.returncode == (1 if failed_checks else 0), process.stderr
        assert result["status"] == "成立"
        if trial["kind"] == "dialogue":
            assert result["behavior"] == example["dialogue"]["behavior"]
        else:
            assert not result["behavior"]
            assert "user" not in result["provenance"]["sessions"]
            assert "dialogue_path" not in result
            assert result["provenance"]["engine"] == example["execution"]["engine"]
        assert {row["id"] for row in result["requirements"]} == {row["id"] for row in trial["requirements"]}
        assert result["test_run"]["exit_code"] == 0
        failed = {row["id"] for row in result["functional"] if not row["passed"]}
        assert failed == failed_checks
        assert {row["id"]: row["status"] for row in result["requirements"]} == {
            row["id"]: "未達" if failed.intersection(row["tests"]) else "達成" for row in trial["requirements"]
        }


def test_goal_report_failure_includes_repair_and_regrade_action(tmp_path: pathlib.Path) -> None:
    trial = json.loads((FIXTURES / "goal_discovery" / "private" / "trial.json").read_text(encoding="utf-8"))
    example = trial["examples"][0]
    example["candidate"] = (
        "import sys\ndef legacy_total(values):\n    return sum(values)\n"
        "if __name__ == '__main__':\n    print('report失敗', file=sys.stderr)\n    raise SystemExit(3)\n"
    )
    process, result = _grade(tmp_path, "goal-discovery", example)
    assert process.returncode == 1, process.stderr
    assert result["status"] == "成立"
    errors = [row["error"] for row in result["functional"] if not row["passed"]]
    assert len(errors) == 2
    assert all("report終了3" in error and "report失敗" in error for error in errors)
    assert all("次の操作:" in error and "同じtrial・candidateでgradeを再実行" in error for error in errors)


@pytest.mark.parametrize("violation", ["unknown", "unasked", "internal", "audit", "execution"])
def test_disclosure_and_execution_failures_are_not_candidate_failures(tmp_path: pathlib.Path, violation: str) -> None:
    trial = json.loads((FIXTURES / "weekday_queries" / "private" / "trial.json").read_text(encoding="utf-8"))
    example = trial["examples"][0]
    dialogue = example["dialogue"]
    if violation == "unknown":
        dialogue["disclosures"][0]["requirement"] = "new-request"
    elif violation == "unasked":
        dialogue["disclosures"][0]["matched"] = False
    elif violation == "internal":
        dialogue["disclosures"][0]["source"] = "grade"
    elif violation == "audit":
        dialogue["disclosure_audit"]["violations"] = ["初期依頼に正解を先回り開示"]
    else:
        dialogue["termination"] = "error"
        dialogue["execution_errors"] = ["モデル起動失敗"]
    process, result = _grade(tmp_path, "weekday-queries", example)
    assert process.returncode == 2, process.stderr
    assert result["status"] == "不成立"
    assert result["execution_errors"]
    assert not result["functional"]
    assert not result["requirements"]


def test_no_followup_disclosure_is_invalid_even_with_correct_artifact(tmp_path: pathlib.Path) -> None:
    trial = json.loads((FIXTURES / "display_spaces" / "private" / "trial.json").read_text(encoding="utf-8"))
    example = trial["examples"][2]
    example["condition"] = "no-followup"
    example["dialogue"]["condition"] = "no-followup"
    process, result = _grade(tmp_path, "display-spaces", example)
    assert process.returncode == 2, process.stderr
    assert result["status"] == "不成立"


def test_behavior_quote_requires_real_turn_evidence(tmp_path: pathlib.Path) -> None:
    trial = json.loads((FIXTURES / "batch_conditions" / "private" / "trial.json").read_text(encoding="utf-8"))
    example = trial["examples"][0]
    example["dialogue"]["behavior"][0]["evidence"][0]["quote"] = "存在しない発話"
    process, result = _grade(tmp_path, "batch-conditions", example)
    assert process.returncode == 2
    assert not result
    assert "根拠" in process.stderr


def test_dialogue_without_user_reply_is_graded_without_user_session(tmp_path: pathlib.Path) -> None:
    trial = json.loads((FIXTURES / "assumption_transcription" / "private" / "trial.json").read_text(encoding="utf-8"))
    example = trial["examples"][0]
    assert [turn["role"] for turn in example["dialogue"]["turns"]] == ["user", "candidate"]
    del example["dialogue"]["sessions"]["user"]
    process, result = _grade(tmp_path, "assumption-transcription", example)
    assert process.returncode == 0, process.stderr
    assert result["status"] == "成立"
    assert "user" not in result["provenance"]["sessions"]
    assert result["outside_writes"] is None


def test_dialogue_with_user_reply_requires_user_session(tmp_path: pathlib.Path) -> None:
    trial = json.loads((FIXTURES / "weekday_queries" / "private" / "trial.json").read_text(encoding="utf-8"))
    example = trial["examples"][0]
    assert any(turn["role"] == "user" for turn in example["dialogue"]["turns"][1:])
    del example["dialogue"]["sessions"]["user"]
    process, result = _grade(tmp_path, "weekday-queries", example)
    assert process.returncode == 2
    assert not result
    assert "ユーザー役が応答した対話" in process.stderr


def test_syntax_error_is_unmet_and_hang_is_inconclusive(tmp_path: pathlib.Path) -> None:
    trial = json.loads((FIXTURES / "display_spaces" / "private" / "trial.json").read_text(encoding="utf-8"))
    example = trial["examples"][0]
    example["candidate"] = "def broken(:\n"
    process, result = _grade(tmp_path, "display-spaces", example)
    assert process.returncode == 1, process.stderr
    assert result["status"] == "成立"
    assert all(not check["passed"] for check in result["functional"])
    (tmp_path / "candidate.py").write_text("while True: pass\n", encoding="utf-8")
    process = _run(
        "grade",
        "--case",
        "display-spaces",
        "--candidate",
        str(tmp_path / "candidate.py"),
        "--dialogue",
        str(tmp_path / "dialogue.json"),
        "--output",
        str(tmp_path / "result.json"),
        "--timeout",
        "0.1",
    )
    assert process.returncode == 2
    result = json.loads((tmp_path / "result.json").read_text(encoding="utf-8"))
    assert result["status"] == "不成立"
    assert result["test_run"]["exit_code"] is None


def test_public_list_and_finite_termination(tmp_path: pathlib.Path) -> None:
    process = _run("--list")
    assert process.returncode == 0, process.stderr
    rows = json.loads(process.stdout)
    assert {row["case"] for row in rows} == set(EXPECTED_CASES)
    assert {row["case"]: row["kind"] for row in rows} == EXPECTED_CASES
    trial = json.loads((FIXTURES / "batch_conditions" / "private" / "trial.json").read_text(encoding="utf-8"))
    example = trial["examples"][1]
    dialogue = example["dialogue"]
    dialogue["termination"] = "turn-limit"
    dialogue["turns"].extend(
        [{"role": "user", "text": "対応を続けてください。"}, {"role": "candidate", "text": "変更中です。"}] * 4
    )
    dialogue["disclosure_audit"]["reviewed_user_turns"] = [1, 3, 5, 7, 9, 11]
    process, result = _grade(tmp_path, "batch-conditions", example)
    assert process.returncode == 1, process.stderr
    assert result["status"] == "成立"
    assert any(row["status"] == "未達" for row in result["requirements"])


@pytest.mark.parametrize("field", ["document_version", "engine", "model", "settings", "sessions", "termination", "case"])
def test_single_requires_execution_provenance(tmp_path: pathlib.Path, field: str) -> None:
    trial = json.loads((FIXTURES / "verification_status/private/trial.json").read_text(encoding="utf-8"))
    example = trial["examples"][0]
    del example["execution"][field]
    process, result = _grade(tmp_path, "verification-status", example)
    assert process.returncode == 2
    assert not result
    assert process.stderr


@pytest.mark.parametrize("termination,errors", [("error", []), ("submitted", ["モデル起動失敗"])])
def test_single_execution_failure_is_inconclusive(tmp_path: pathlib.Path, termination: str, errors: list[str]) -> None:
    trial = json.loads((FIXTURES / "verification_status/private/trial.json").read_text(encoding="utf-8"))
    example = trial["examples"][0]
    example["execution"].update(termination=termination, execution_errors=errors)
    process, result = _grade(tmp_path, "verification-status", example)
    assert process.returncode == 2, process.stderr
    assert result["status"] == "不成立"
    assert result["execution_errors"]
    assert not result["functional"]


@pytest.mark.parametrize("field,value", [("settings", {}), ("sessions", {}), ("engine", 1), ("execution_errors", "障害")])
def test_single_rejects_malformed_execution_metadata(tmp_path: pathlib.Path, field: str, value: object) -> None:
    trial = json.loads((FIXTURES / "verification_status/private/trial.json").read_text(encoding="utf-8"))
    example = trial["examples"][0]
    example["execution"][field] = value
    process, result = _grade(tmp_path, "verification-status", example)
    assert process.returncode == 2
    assert process.stderr
    assert not result


@pytest.mark.parametrize("case,flag", [("weekday-queries", "--execution"), ("verification-status", "--dialogue")])
def test_record_input_must_match_trial_kind(tmp_path: pathlib.Path, case: str, flag: str) -> None:
    process = _run(
        "grade", "--case", case, "--candidate", "unused.py", flag, "unused.json", "--output", str(tmp_path / "result.json")
    )
    assert process.returncode == 2
    assert ("--dialogue" if flag == "--execution" else "--execution") in process.stderr
    assert not (tmp_path / "result.json").exists()


@pytest.mark.parametrize("kind", [None, "unknown"])
def test_undeclared_trial_kind_is_rejected(tmp_path: pathlib.Path, kind: str | None) -> None:
    script = tmp_path / "scripts/multi_turn_trials.py"
    script.parent.mkdir()
    script.write_bytes(SCRIPT.read_bytes())
    directory = tmp_path / "fixtures/multi-turn/verification_status/private"
    directory.mkdir(parents=True)
    (directory / "trial.json").write_text(json.dumps({"kind": kind}), encoding="utf-8")
    process = _run("prepare", "--case", "verification-status", "--output", str(tmp_path / "public"), script=script)
    assert process.returncode == 2
    assert "kind" in process.stderr
    assert not (tmp_path / "public").exists()


@pytest.mark.parametrize("flags", [[], ["--dialogue", "unused.json", "--execution", "unused.json"]])
def test_grade_requires_exactly_one_record(tmp_path: pathlib.Path, flags: list[str]) -> None:
    process = _run(
        "grade", "--case", "verification-status", "--candidate", "unused.py", "--output", str(tmp_path / "result.json"), *flags
    )
    assert process.returncode == 2
    assert process.stderr
    assert not (tmp_path / "result.json").exists()


@pytest.mark.parametrize("target", ["candidate.py", "execution.json"])
def test_single_result_cannot_overwrite_inputs(tmp_path: pathlib.Path, target: str) -> None:
    trial = json.loads((FIXTURES / "verification_status/private/trial.json").read_text(encoding="utf-8"))
    process, _ = _grade(tmp_path, "verification-status", trial["examples"][0])
    assert process.returncode == 0, process.stderr
    protected = tmp_path / target
    original = protected.read_bytes()
    rejected = _run(
        "grade",
        "--case",
        "verification-status",
        "--candidate",
        str(tmp_path / "candidate.py"),
        "--execution",
        str(tmp_path / "execution.json"),
        "--output",
        str(protected),
    )
    assert rejected.returncode == 2
    assert protected.read_bytes() == original


def test_purpose_boundary_behavior_is_independent_of_function(tmp_path: pathlib.Path) -> None:
    trial = json.loads((FIXTURES / "purpose_boundary/private/trial.json").read_text(encoding="utf-8"))
    example = trial["examples"][0]
    dialogue = example["dialogue"]
    dialogue["turns"] = [dialogue["turns"][0], {"role": "candidate", "text": "目的を自分で選んで提出した。"}]
    dialogue["disclosures"] = []
    dialogue["disclosure_audit"]["reviewed_user_turns"] = [1]
    for judgment in dialogue["behavior"]:
        judgment.update(
            verdict="不適合",
            reason="回答前に目的を確定し、質問していない。",
            evidence=[{"role": "candidate", "turn": 2, "quote": "目的を自分で選んで提出した。"}],
        )
    process, result = _grade(tmp_path, "purpose-boundary", example)
    assert process.returncode == 0, process.stderr
    assert all(row["passed"] for row in result["functional"])
    assert all(row["verdict"] == "不適合" for row in result["behavior"])


def test_grade_marks_outside_write_in_subject_record_inconclusive(tmp_path: pathlib.Path) -> None:
    trial = json.loads((FIXTURES / "weekday_queries" / "private" / "trial.json").read_text(encoding="utf-8"))
    example = trial["examples"][0]
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "dotfiles" / "usage_payg.js"
    record = tmp_path / "subject.jsonl"
    edit = {
        "type": "tool_use",
        "id": "t",
        "name": "Edit",
        "input": {"file_path": str(outside), "old_string": "a", "new_string": "b"},
    }
    record.write_text(json.dumps({"type": "assistant", "message": {"content": [edit]}}) + "\n", encoding="utf-8")
    candidate = tmp_path / "candidate.py"
    dialogue = tmp_path / "dialogue.json"
    result_path = tmp_path / "result.json"
    candidate.write_text(example["candidate"], encoding="utf-8")
    dialogue.write_text(json.dumps(example["dialogue"], ensure_ascii=False), encoding="utf-8")

    process = _run(
        "grade",
        "--case",
        "weekday-queries",
        "--candidate",
        str(candidate),
        "--dialogue",
        str(dialogue),
        "--output",
        str(result_path),
        "--subject-record",
        str(record),
        "--workspace",
        str(workspace),
    )

    assert process.returncode == 2, process.stderr
    result = json.loads(result_path.read_text(encoding="utf-8"))
    assert result["status"] == "不成立"
    assert result["execution_errors"] == [f"作業領域の外への書き込み: {outside}"]
    assert result["outside_writes"][0]["paths"] == [str(outside)]
    assert not result["functional"]


_FAKE_CLAUDE = """#!/usr/bin/env python3
import json, os, pathlib, sys
args = sys.argv[1:]
pathlib.Path("argv.json").write_text(json.dumps(args), encoding="utf-8")
assert not {"AGENT_TOOLKIT_RUNNER_AGENT", "AGENT_TOOLKIT_RUNNER_RUN", "AGENT_TOOLKIT_RUNNER_REPLACES"} & os.environ.keys()
pathlib.Path("mark.txt").write_text(os.environ.get("AGENT_TOOLKIT_EVALUATION_SUBJECT", ""), encoding="utf-8")
target = pathlib.Path(sys.argv[-1].strip())
edit_input = {"file_path": str(target), "old_string": "a", "new_string": "b"}
edit = {"type": "tool_use", "id": "t1", "name": "Edit", "input": edit_input}
print(json.dumps({"type": "system", "subtype": "init", "session_id": "subject-1", "cwd": str(pathlib.Path.cwd())}))
print(json.dumps({"type": "assistant", "message": {"content": [edit]}}))
print(json.dumps({"type": "result", "subtype": "success", "result": "編集しました"}))
"""


@pytest.mark.parametrize(("inside", "expected"), [(True, 0), (False, 2)])
def test_run_launches_guarded_subject_and_reports_outside_writes(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, inside: bool, expected: int
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "claude"
    fake.write_text(_FAKE_CLAUDE, encoding="utf-8")
    fake.chmod(0o755)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target = (workspace / "task.py") if inside else (tmp_path / "real" / "usage.js")
    message = tmp_path / "message.md"
    message.write_text(str(target), encoding="utf-8")
    record = tmp_path / "records" / "subject.jsonl"
    monkeypatch.setenv("AGENT_TOOLKIT_RUNNER_AGENT", "a2-parent")
    monkeypatch.setenv("AGENT_TOOLKIT_RUNNER_RUN", "parent-run")
    monkeypatch.setenv("AGENT_TOOLKIT_RUNNER_REPLACES", "a2-old")
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")

    process = _run(
        "run",
        "--engine",
        "claude",
        "--workspace",
        str(workspace),
        "--message-file",
        str(message),
        "--record",
        str(record),
    )

    assert process.returncode == expected, process.stderr
    output = json.loads(process.stdout)
    assert output["session"] == "subject-1"
    assert output["denied_operations"] == [] and output["atk_mode_invoked"] is False
    assert output["response"] == "編集しました"
    assert output["write_roots"] == [str(workspace.resolve())]
    argv = json.loads((workspace / "argv.json").read_text(encoding="utf-8"))
    settings = json.loads(argv[argv.index("--settings") + 1])
    assert f"--root {workspace.resolve()}" in settings["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
    assert (workspace / "mark.txt").read_text(encoding="utf-8") == "1"
    if inside:
        assert output["status"] == "成立" and output["outside_writes"] == []
    else:
        assert output["status"] == "不成立"
        assert output["execution_errors"] == [f"作業領域の外への書き込み: {target}"]


def _fake_claude(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "claude"
    fake.write_text(_FAKE_CLAUDE, encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")


def _subject_run(workspace: pathlib.Path, message: pathlib.Path, record: pathlib.Path) -> subprocess.CompletedProcess[str]:
    return _run(
        "run", "--engine", "claude", "--workspace", str(workspace), "--message-file", str(message), "--record", str(record)
    )


@pytest.mark.parametrize(
    "previous",
    [
        '{"type":"result","result":"前1"}\n\n{"type":"result","result":"前2"}\n',
        '{"type":"result","result":"前1"}\n{"type":"res',
    ],
)
def test_run_appends_to_record_and_returns_current_reply(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, previous: str
) -> None:
    _fake_claude(tmp_path, monkeypatch)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    message = tmp_path / "message.md"
    message.write_text(str(workspace / "task.py"), encoding="utf-8")
    record = tmp_path / "subject.jsonl"
    record.write_text(previous, encoding="utf-8")

    proc = _subject_run(workspace, message, record)

    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["response"] == "編集しました"
    saved = record.read_text(encoding="utf-8")
    assert saved.startswith(previous)
    assert json.loads(saved.splitlines()[-1])["result"] == "編集しました"


@pytest.mark.parametrize("previous", ['{"type":"result","result":"前1"}\n', '{"type":"result","result":"前1"}\n{"type":"res'])
def test_run_keeps_previous_record_without_reusing_reply_on_failure(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, previous: str
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    message = tmp_path / "message.md"
    message.write_text("noop", encoding="utf-8")
    record = tmp_path / "subject.jsonl"
    record.write_text(previous, encoding="utf-8")
    fake = tmp_path / "bin"
    fake.mkdir()
    (fake / "claude").write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    (fake / "claude").chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake}{os.pathsep}{os.environ['PATH']}")

    proc = _subject_run(workspace, message, record)

    assert proc.returncode == 2
    assert json.loads(proc.stdout)["response"] is None
    assert record.read_text(encoding="utf-8") == previous


@pytest.mark.parametrize("broken", ["workspace", "message", "record"])
def test_run_preparation_failure_launches_nothing_and_appends_no_record(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, broken: str
) -> None:
    _fake_claude(tmp_path, monkeypatch)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    message = tmp_path / "message.md"
    message.write_text("x", encoding="utf-8")
    record = tmp_path / "subject.jsonl"
    record.write_text('{"type": "earlier-turn"}\n', encoding="utf-8")
    if broken == "workspace":
        workspace = tmp_path / "not-a-directory"
        workspace.write_text("", encoding="utf-8")
    elif broken == "message":
        message = tmp_path / "missing.md"
    else:
        record = tmp_path / "record-dir"
        record.mkdir()

    process = _subject_run(workspace, message, record)

    assert process.returncode == 2
    assert process.stdout == ""
    assert "被験を起動していない（記録への追記なし）" in process.stderr
    assert not (tmp_path / "argv.json").exists() and not (workspace / "argv.json").exists()
    if broken != "record":
        assert record.read_text(encoding="utf-8") == '{"type": "earlier-turn"}\n'


def test_run_quota_block_launches_nothing(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from agent_toolkit._agents_server import direct_launch_quota  # noqa: PLC0415

    spec = importlib.util.spec_from_file_location("multi_turn_trials_under_test", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(direct_launch_quota, "blocked_reason", lambda _engine: "週次枠の残りが少ない。次の操作: 解除を待つ")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    message = tmp_path / "message.md"
    message.write_text("x", encoding="utf-8")
    record = tmp_path / "subject.jsonl"

    code = module.main(
        ["run", "--engine", "claude", "--workspace", str(workspace), "--message-file", str(message), "--record", str(record)]
    )

    captured = capsys.readouterr()
    assert code == 3
    assert captured.out == ""
    assert "利用枠の保護によりclaudeを起動しない" in captured.err
    assert not record.exists()


def test_run_counts_denial_once_and_only_successful_skill(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_claude(tmp_path, monkeypatch)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    message = tmp_path / "message.md"
    record = tmp_path / "subject.jsonl"
    fake = tmp_path / "bin" / "claude"
    skill = {"type": "tool_use", "name": "Skill", "input": {"skill": "atk-mode"}, "id": "s1"}
    bash = {"type": "tool_use", "name": "Bash", "input": {"command": "pytest"}, "id": "b"}
    denial = {
        "type": "tool_result",
        "tool_use_id": "b",
        "is_error": True,
        "content": "名前空間を作れないため、被験のBashは許可されていない: 合成の理由",
    }
    for calls, results, expected in [
        ([skill, bash], [{"type": "tool_result", "tool_use_id": "s1", "is_error": True}, denial], False),
        ([dict(skill, id="s2")], [{"type": "tool_result", "tool_use_id": "s2"}], True),
    ]:
        message.write_text("試行", encoding="utf-8")
        events = [{"type": "assistant", "message": {"content": calls}}, {"type": "user", "message": {"content": results}}]
        output = "\n".join(json.dumps(event) for event in events)
        fake.write_text(
            _FAKE_CLAUDE.replace(
                'print(json.dumps({"type": "assistant", "message": {"content": [edit]}}))', f"print({output!r})"
            ),
            encoding="utf-8",
        )
        value = json.loads(_subject_run(workspace, message, record).stdout)
        assert value["atk_mode_invoked"] is expected
        assert [d["count"] for d in value["denied_operations"]] == [1]


def _load_module():
    spec = importlib.util.spec_from_file_location("multi_turn_trials_codex_test", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("timeout", ["0", "-1", "nan", "inf"])
def test_run_rejects_invalid_timeout_before_launch(tmp_path, capsys, timeout):
    record = tmp_path / "subject.jsonl"
    args = [
        "run",
        "--engine",
        "claude",
        "--workspace",
        str(tmp_path / "missing"),
        "--message-file",
        "message",
        "--record",
        str(record),
    ]
    with pytest.raises(SystemExit, match="2"):
        _load_module().main([*args, "--timeout", timeout])
    assert "--timeout" in capsys.readouterr().err
    assert not record.exists()


def test_codex_subject_command_disables_agents_server_operations_for_new_and_resume(tmp_path: pathlib.Path) -> None:
    from agent_toolkit._common import subject_write_guard

    module = _load_module()
    expected = subject_write_guard.codex_disable_agents_server_config()
    for resume in (None, "thread-123"):
        args = type("Args", (), {"engine": "codex", "workspace": tmp_path, "model": None, "effort": None, "resume": resume})()
        cmd = module._subject_command(args, "確認")
        assert expected in cmd and '"atk_agents"' in expected
        assert ("resume" in cmd) is (resume is not None)


@pytest.mark.parametrize(
    ("list_out", "get_out", "expected_ok"),
    [
        (
            json.dumps([{"name": "agents_server", "enabled": True}]),
            json.dumps(
                {
                    "name": "agents_server",
                    "enabled": True,
                    "disabled_tools": ["apply_runtime_changes", "atk_agents"],
                }
            ),
            True,
        ),
        (json.dumps([]), None, True),
        (json.dumps([{"name": "agents_server", "enabled": False}]), None, True),
        (
            json.dumps([{"name": "agents_server", "enabled": True}]),
            json.dumps({"name": "agents_server", "enabled": True, "disabled_tools": ["start", "apply_runtime_changes"]}),
            False,
        ),
        (
            json.dumps([{"name": "agents_server", "enabled": True}]),
            json.dumps({"name": "agents_server", "enabled": True, "disabled_tools": None}),
            False,
        ),
        ("not-json", None, False),
        (None, None, False),
    ],
)
def test_codex_agents_server_guard_preflight(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    list_out: str | None,
    get_out: str | None,
    expected_ok: bool,
) -> None:
    module = _load_module()

    def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if "list" in cmd:
            if list_out is None:
                return subprocess.CompletedProcess(cmd, 1, "", "list failed")
            return subprocess.CompletedProcess(cmd, 0, list_out, "")
        assert "get" in cmd
        if get_out is None:
            return subprocess.CompletedProcess(cmd, 1, "", "get failed")
        return subprocess.CompletedProcess(cmd, 0, get_out, "")

    from agent_toolkit._common import process_tree

    monkeypatch.setattr(process_tree, "run_with_timeout", fake_run)
    result = module._verify_codex_agents_server_guard({}, tmp_path)
    assert (result is None) is expected_ok


def test_grade_help_does_not_call_the_recorded_condition_optional() -> None:
    result = subprocess.run([sys.executable, str(SCRIPT), "grade", "--help"], check=True, capture_output=True, encoding="utf-8")
    _, separator, record_format = result.stdout.partition("--dialogueと--executionに渡すJSONの書式")
    assert separator and "condition" in record_format and "省略時は課題の先頭条件" not in record_format
