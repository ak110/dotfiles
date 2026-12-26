import argparse
import json
import os
import pathlib
import sys

import pytest

from agent_toolkit import atk
from agent_toolkit._atk import run_script
from agent_toolkit._common import next_action
from agent_toolkit._testing import subprocess_diagnostics


def test_list_prints_public_names_that_can_be_run(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as result:
        atk.main(["run-script", "--list"])
    assert result.value.code == 0
    names = capsys.readouterr().out.splitlines()
    assert "session-review-prepare" in names
    assert all(run_script.registered_script_path(name).is_file() for name in names)
    assert set(names) == run_script.SCRIPT_PATHS.keys()


@pytest.mark.parametrize("case,kind", [("weekday-queries", "dialogue"), ("verification-status", "single")])
def test_public_multi_turn_trials_prepares_and_grades_saved_artifacts(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, case: str, kind: str
) -> None:
    trial = json.loads(
        (
            run_script.PLUGIN_ROOT / "skills/atk-mode/fixtures/multi-turn" / case.replace("-", "_") / "private/trial.json"
        ).read_text(encoding="utf-8")
    )
    command = [sys.executable, "-m", "agent_toolkit.atk", "run-script", "multi-turn-trials", "--"]
    public = tmp_path / "public"
    environment = dict(os.environ)
    listed = subprocess_diagnostics.run_with_timeout_diagnostics(
        [*command, "--list"], capture_output=True, text=True, encoding="utf-8", env=environment, timeout=30, check=False
    )
    assert listed.returncode == 0, listed.stderr
    assert {row["case"]: row["kind"] for row in json.loads(listed.stdout)}[case] == kind
    prepared = subprocess_diagnostics.run_with_timeout_diagnostics(
        [*command, "prepare", "--case", case, "--output", str(public)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=environment,
        timeout=30,
        check=False,
    )
    assert prepared.returncode == 0, prepared.stderr
    assert {path.name for path in public.iterdir()} == {"task.py", "request.md"}
    for example in trial["examples"]:
        candidate = public / "task.py"
        candidate.write_text(example["candidate"], encoding="utf-8")
        record_kind = "dialogue" if kind == "dialogue" else "execution"
        record = tmp_path / f"{record_kind}.json"
        record.write_text(json.dumps(example[record_kind], ensure_ascii=False), encoding="utf-8")
        result = tmp_path / "result.json"
        graded = subprocess_diagnostics.run_with_timeout_diagnostics(
            [
                *command,
                "grade",
                "--case",
                case,
                "--candidate",
                str(candidate),
                f"--{record_kind}",
                str(record),
                "--output",
                str(result),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=environment,
            timeout=30,
            check=False,
        )
        assert graded.returncode == (0 if example["name"] == "success" else 1), graded.stderr
        saved = json.loads(result.read_text(encoding="utf-8"))
        assert saved["status"] == "成立"
        assert (
            any(row["status"] == "達成" for row in saved["requirements"])
            if example["name"] == "success"
            else any(row["status"] == "未達" for row in saved["requirements"])
        )


@pytest.mark.parametrize("termination,errors", [("error", []), ("submitted", ["モデル起動失敗"])])
def test_public_multi_turn_trials_execution_failure_has_retry_action(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, termination: str, errors: list[str]
) -> None:
    trial = json.loads(
        (run_script.PLUGIN_ROOT / "skills/atk-mode/fixtures/multi-turn/verification_status/private/trial.json").read_text(
            encoding="utf-8"
        )
    )
    example = trial["examples"][0]
    candidate = tmp_path / "task.py"
    candidate.write_text(example["candidate"], encoding="utf-8")
    execution = tmp_path / "execution.json"
    for phase, ending, failures, expected_code in [
        ("failure", termination, errors, 2),
        ("retry", "submitted", [], 0),
    ]:
        example["execution"].update(termination=ending, execution_errors=failures)
        execution.write_text(json.dumps(example["execution"], ensure_ascii=False), encoding="utf-8")
        result = tmp_path / f"{phase}.json"
        process = subprocess_diagnostics.run_with_timeout_diagnostics(
            [
                sys.executable,
                "-m",
                "agent_toolkit.atk",
                "run-script",
                "multi-turn-trials",
                "--",
                "grade",
                "--case",
                "verification-status",
                "--candidate",
                str(candidate),
                "--execution",
                str(execution),
                "--output",
                str(result),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=dict(os.environ),
            timeout=30,
            check=False,
        )
        assert process.returncode == expected_code, process.stderr
        saved = json.loads(result.read_text(encoding="utf-8"))
        assert json.loads(process.stdout)["result_path"] == str(result)
        assert saved["provenance"]["sessions"]["candidate"] == example["execution"]["sessions"]["candidate"]
        assert saved["execution_path"] == str(execution)
        if phase == "failure":
            assert saved["status"] == "不成立"
            diagnostic = "\n".join(saved["execution_errors"])
            assert "起動" in diagnostic
            assert "sessions.candidate" in diagnostic
            assert "起動記録" in diagnostic
            assert "障害を確認" in diagnostic
            assert "同一条件" in diagnostic
            assert "再実行" in diagnostic
            assert set(errors) <= set(saved["execution_errors"])
            assert not saved["functional"]
            assert not saved["requirements"]
        else:
            assert saved["status"] == "成立"
            assert not saved["execution_errors"]
            assert all(row["status"] == "達成" for row in saved["requirements"])


def test_dispatch_rejects_missing_registered_script(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(run_script.SCRIPT_PATHS, "missing", pathlib.Path("missing.py"))
    args = argparse.Namespace(script_name="missing", script_args=[])
    with pytest.raises(ValueError, match="プラグインルート内に存在しません"):
        run_script.dispatch(args)


def test_dispatch_consumes_session_review_evidence_arguments(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    transcript = tmp_path / "transcript.jsonl"
    original_text = '原文の"引用"\tと\n改行、空白  を保持'
    transcript.write_text(
        "".join(
            json.dumps(
                {"type": "user", "timestamp": timestamp, "message": {"role": "user", "content": text}},
                ensure_ascii=False,
            )
            + "\n"
            for timestamp, text in [
                ("2026-09-21T19:59:59Z", "区間前"),
                ("2026-09-21T20:01:00Z", original_text),
                ("2026-09-21T20:05:01Z", "区間後"),
            ]
        ),
        encoding="utf-8",
    )
    original_bytes = transcript.read_bytes()
    previous_argv, previous_path = list(sys.argv), list(sys.path)
    script_args = [
        "--transcript",
        str(transcript),
        "--user-events",
        "--since",
        "2026-09-21T20:00:00Z",
        "--observation-boundary",
        "2026-09-21T20:05:00Z",
    ]

    assert run_script.dispatch(argparse.Namespace(script_name="session-review-evidence", script_args=["--", *script_args])) == 0

    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [(event["record"], event["line"], event["text"]) for event in events[:-1]] == [
        ("claude:transcript", 2, original_text)
    ]
    assert events[-1] == {"kind": "summary", "count": 1}
    assert transcript.read_bytes() == original_bytes
    assert sys.argv == previous_argv
    assert sys.path == previous_path


@pytest.mark.parametrize(
    ("module_name", "script_source"),
    [
        ("eager_sibling", "import eager_sibling\nprint(eager_sibling.VALUE)\n"),
        (
            "delayed_sibling",
            "def main():\n    import delayed_sibling\n    print(delayed_sibling.VALUE)\n\nmain()\n",
        ),
    ],
)
def test_dispatch_resolves_sibling_module_and_restores_sys_path(
    module_name: str,
    script_source: str,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    plugin_root = tmp_path / "plugin"
    plugin_root.mkdir()
    (plugin_root / f"{module_name}.py").write_text("VALUE = 'resolved'\n", encoding="utf-8")
    (plugin_root / "probe.py").write_text(script_source, encoding="utf-8")
    monkeypatch.setattr(run_script, "PLUGIN_ROOT", plugin_root)
    monkeypatch.setitem(run_script.SCRIPT_PATHS, "probe", pathlib.Path("probe.py"))
    previous_path = list(sys.path)

    try:
        assert run_script.dispatch(argparse.Namespace(script_name="probe", script_args=[])) == 0

        assert capsys.readouterr().out == "resolved\n"
        assert sys.path == previous_path
    finally:
        sys.modules.pop(module_name, None)


def test_dispatch_restores_sys_path_when_script_raises(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin_root = tmp_path / "plugin"
    plugin_root.mkdir()
    script = plugin_root / "probe.py"
    script.write_text("import sys\nsys.path.append('leaked')\nraise RuntimeError('probe failed')\n", encoding="utf-8")
    monkeypatch.setattr(run_script, "PLUGIN_ROOT", plugin_root)
    monkeypatch.setitem(run_script.SCRIPT_PATHS, "probe", pathlib.Path("probe.py"))
    previous_path = list(sys.path)

    with pytest.raises(RuntimeError, match="probe failed"):
        run_script.dispatch(argparse.Namespace(script_name="probe", script_args=[]))

    assert sys.path == previous_path


def test_dispatch_keeps_worktree_inputs_independent(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    plugin_root = tmp_path / "plugin"
    plugin_root.mkdir()
    script = plugin_root / "probe.py"
    script.write_text(
        "import json, pathlib, sys\nprint(json.dumps({'cwd': str(pathlib.Path.cwd()), 'args': sys.argv[1:]}))\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(run_script, "PLUGIN_ROOT", plugin_root)
    monkeypatch.setitem(run_script.SCRIPT_PATHS, "probe", pathlib.Path("probe.py"))

    results: list[dict[str, object]] = []
    for name in ("worktree-a", "worktree-b"):
        worktree = tmp_path / name
        worktree.mkdir()
        monkeypatch.chdir(worktree)
        assert run_script.dispatch(argparse.Namespace(script_name="probe", script_args=["--", name])) == 0
        results.append(json.loads(capsys.readouterr().out))

    assert results == [
        {"cwd": str(tmp_path / "worktree-a"), "args": ["worktree-a"]},
        {"cwd": str(tmp_path / "worktree-b"), "args": ["worktree-b"]},
    ]


def test_unregistered_script_lists_registered_names() -> None:
    with pytest.raises(next_action.ActionableError) as raised:
        run_script.registered_script_path("unknown-script")

    assert "session-review-prepare" in raised.value.next_action
    assert "session-review-prepare" in raised.value.next_action


def test_string_system_exit_is_reported_as_failure_with_next_action(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def exit_with_message(_target: str, *, run_name: str) -> None:
        del run_name
        raise SystemExit("入力ファイルが無い")

    monkeypatch.setattr(run_script.runpy, "run_path", exit_with_message)

    assert run_script.dispatch(argparse.Namespace(script_name="session-review-prepare", script_args=[])) == 1

    lines = capsys.readouterr().err.splitlines()
    assert lines[0].startswith("失敗: ")
    assert "入力ファイルが無い" in lines[0]
    assert lines[1].startswith("次の操作: ")
    assert "atk run-script session-review-prepare -- --help" in lines[1]
