import datetime
import json
import pathlib

import pytest

from agent_toolkit._hooks import repeated_test_failures

_SESSION = "11111111-2222-3333-4444-555555555555"
_A, _B = "tests/a_test.py::test_a", "tests/b_test.py::test_b[x-1]"


def _stamp(at: float) -> str:
    return datetime.datetime.fromtimestamp(at, datetime.UTC).isoformat().replace("+00:00", "Z")


def _claude(at: float, text: str, **fields: object) -> dict:
    block = {"type": "tool_result", "tool_use_id": f"t{at}", "content": [{"type": "text", "text": text}]}
    return {"type": "user", "timestamp": _stamp(at), "message": {"content": [block]}, **fields}


def _codex(at: float, text: str) -> dict:
    payload = {"type": "function_call_output", "call_id": f"t{at}", "output": text}
    return {"type": "response_item", "timestamp": _stamp(at), "payload": payload}


def _pytest(seconds: float, *failed: str) -> str:
    lines = [f"\x1b[31mFAILED\x1b[0m {name} - AssertionError" for name in failed]
    summary = f"{len(failed)} failed, 3 passed" if failed else "3 passed"
    return "\n".join((*lines, f"===== {summary} in {seconds}s ====="))


def _write(path: pathlib.Path, rows: list[dict]) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")
    return str(path)


def _run(at: float, command: str, text: str) -> list[dict]:
    call = {"type": "tool_use", "id": f"t{at}", "name": "Bash", "input": {"command": command}}
    return [{"type": "assistant", "timestamp": _stamp(at), "message": {"content": [call]}}, _claude(at, text)]


def _failures(tmp_path: pathlib.Path, *runs: tuple[str, str], since: float = 0.0) -> dict[str, int]:
    rows = [row for at, (command, text) in enumerate(runs, start=1) for row in _run(at, command, text)]
    path = _write(tmp_path / f"{_SESSION}.jsonl", rows)
    return repeated_test_failures.repeated_failures({"session_id": _SESSION, "transcript_path": path}, since)


_RUN_A, _RUN_B, _RUN_ALL = "pytest tests/a_test.py", "pytest tests/b_test.py", "pytest tests"


@pytest.mark.parametrize(
    ("runs", "expected"),
    [
        (((_RUN_A, _pytest(1.1, _A)), (_RUN_A, _pytest(1.2, _A)), (_RUN_ALL, _pytest(1.3, _A, _B))), {_A: 3}),
        (
            (
                (_RUN_A, _pytest(1.1, _A)),
                (_RUN_B, "5 passed in 1.0s"),
                (_RUN_A, _pytest(1.2, _A)),
                (_RUN_B, "5 passed in 2.0s"),
                (_RUN_A, _pytest(1.3, _A)),
                (_RUN_B, "5 passed in 3.0s"),
            ),
            {_A: 3},
        ),
        (((_RUN_A, _pytest(1.1, _A)), (_RUN_A, _pytest(1.2, _A)), (_RUN_A, "1 failed, 3 passed in 1.3s")), {_A: 2}),
        (
            ((_RUN_ALL, _pytest(1.1, _A)), (_RUN_ALL, f"ERROR {_B}\n2 passed, 2 errors in 1.2s"), (_RUN_ALL, _pytest(1.3, _A))),
            {_A: 2},
        ),
        (
            (
                (_RUN_ALL, _pytest(1.1, _A)),
                (_RUN_ALL, f"FAILED {_B}\n1 failed, 2 passed, 1 error in 1.2s"),
                (_RUN_ALL, _pytest(1.3, _A)),
            ),
            {_A: 2},
        ),
        (((_RUN_A, "1 failed in 0.03s\nFAILED " + _A),) * 3, {_A: 3}),
        (((_RUN_A + " > a.log", ""), ("tail a.log", _pytest(1.1, _A)), ("tail a.log", _pytest(1.1, _A))), {}),
        (((_RUN_A, _pytest(1.1, _A)), ("grep FAILED a.log; tail a.log", _pytest(1.1, _A))), {}),
        (((_RUN_A, _pytest(1.1, _A)), (_RUN_A, _pytest(1.2, _A)), (_RUN_A, _pytest(1.3))), {}),
        (((_RUN_A, _pytest(1.1, _A)), (_RUN_A, _pytest(1.2, _A)), (_RUN_ALL, "90 passed in 1.3s")), {}),
        (((_RUN_A, _pytest(1.1, _A)), (_RUN_A, _pytest(1.2, _A)), (_RUN_A + " -k other", _pytest(1.3))), {_A: 2}),
        (
            (
                (_RUN_A, _pytest(1.1, _A)),
                (_RUN_A, _pytest(1.2, _A)),
                (_RUN_A + " > $M/a.log 2>&1", ""),
                ("sleep 5; tail -3 $M/a.log", _pytest(1.3)),
            ),
            {},
        ),
        (((_RUN_A, _pytest(1.1, _A)), (_RUN_B, _pytest(1.2, _B))), {}),
        (((_RUN_A, f"FAILED {_A}"), (_RUN_A, f"FAILED {_A} 読み直し")), {}),
    ],
    ids=[
        "repeated",
        "other-tests-between",
        "names-hidden",
        "some-errors-hidden",
        "error-hidden-among-failures",
        "same-duration",
        "same-log-reread",
        "reread-after-direct-run",
        "fixed",
        "fixed-in-wider-run",
        "deselected",
        "fixed-in-redirected-run",
        "different-tests",
        "no-run-summary",
    ],
)
def test_counts_failures_until_the_test_is_seen_to_pass(tmp_path, runs, expected) -> None:
    assert _failures(tmp_path, *runs) == expected


@pytest.mark.parametrize("command", ["$t = pytest a.py; $t", "1..2 | ForEach-Object { pytest a.py }", "$PYTEST a.py"])
def test_powershell_syntax_does_not_hide_a_run(tmp_path, command) -> None:
    assert _failures(tmp_path, *[(command, _pytest(1.1, "a.py::t"))] * 2) == {"a.py::t": 2}


def test_parameters_with_spaces_name_separate_tests(tmp_path) -> None:
    first, second = "a.py::t[a b]", "a.py::t[a c]"
    runs = [("pytest a.py", _pytest(1.1, first, second)), ("pytest a.py", _pytest(1.2, first))]
    assert _failures(tmp_path, *runs) == {first: 2}


def test_counts_only_after_the_previous_check(tmp_path) -> None:
    runs = [(_RUN_A, _pytest(1 + n / 10, _A)) for n in range(4)]
    assert _failures(tmp_path, *runs, since=2.0) == {_A: 2}
    assert _failures(tmp_path, *runs, since=3.0) == {}


_RUNNERS = {
    "playwright": (
        "e2e/login.spec.ts:3:1 › ログイン",
        "  ✘  1 [chromium] › e2e/login.spec.ts:3:1 › ログイン ({0}s)\n\n"
        "  1 failed\n    [chromium] › e2e/login.spec.ts\n  3 passed ({0}s)",
        "  4 passed ({0}s)",
    ),
    "playwright-windows": (
        "e2e/login.spec.ts:3:1 › ログイン",
        "  x  1 [chromium] › e2e/login.spec.ts:3:1 › ログイン ({0}s)\n\n"
        "  1 failed\n    [chromium] › e2e/login.spec.ts\n  3 passed ({0}s)",
        "  4 passed ({0}s)",
    ),
    "vitest": (
        "src/a.test.ts > 合計",
        " FAIL  src/a.test.ts > 合計\n Test Files  1 failed (1)\n      Tests  1 failed | 3 passed (4)\n   Duration  {0}s",
        " Test Files  1 passed (1)\n      Tests  4 passed (4)\n   Duration  {0}s",
    ),
    "cargo": (
        "codec::reads",
        "test codec::reads ... FAILED\ntest result: FAILED. 1 passed; 1 failed; 0 ignored; finished in {0}s",
        "test codec::reads ... ok\ntest result: ok. 2 passed; 0 failed; 0 ignored; finished in {0}s\n"
        "   Doc-tests codec\ntest result: ok. 0 passed; 0 failed; 0 ignored; finished in 0.00s",
    ),
    "vitest-projects": (
        "src/a.test.ts > 合計",
        " FAIL  |node| src/a.test.ts > 合計\n Test Files  1 failed (1)\n      Tests  1 failed (1)\n   Duration  {0}s",
        " Test Files  1 passed (1)\n      Tests  1 passed (1)\n   Duration  {0}s",
    ),
    "vitest-colored-projects": (
        "src/a.test.ts > 合計",
        " FAIL   dom  src/a.test.ts > 合計\n Test Files  1 failed (1)\n      Tests  1 failed (1)\n   Duration  {0}s",
        " Test Files  1 passed (1)\n      Tests  1 passed (1)\n   Duration  {0}s",
    ),
    "playwright-all-failed": (
        "e2e/login.spec.ts:3:1 › ログイン",
        "  ✘  1 [chromium] › e2e/login.spec.ts:3:1 › ログイン ({0}s)\n\n  1 failed\n    [chromium] › e2e/login.spec.ts",
        "  1 passed ({0}s)",
    ),
    "cargo-equal-binaries": (
        "reads",
        "test a ... ok\ntest result: ok. 2 passed; 0 failed; finished in 0.00s\n"
        "test reads ... FAILED\ntest result: FAILED. 1 passed; 1 failed; finished in 0.00s",
        "test a ... ok\ntest result: ok. 2 passed; 0 failed; finished in 0.00s\n"
        "test reads ... ok\ntest result: ok. 2 passed; 0 failed; finished in 0.00s",
    ),
}


@pytest.mark.parametrize("runner", _RUNNERS)
def test_reads_the_results_of_other_test_runners(tmp_path, runner) -> None:
    name, failed, passed = _RUNNERS[runner]
    failures = [("make test", failed.format(1.1)), ("make test", failed.format(1.2))]
    assert _failures(tmp_path, *failures) == {name: 2}
    assert _failures(tmp_path, *failures, ("make test", passed.format(1.3))) == {}


@pytest.mark.parametrize("runner", ["playwright", "vitest"])
def test_last_lines_of_a_failed_run_keep_the_count(tmp_path, runner) -> None:
    name, failed, _passed = _RUNNERS[runner]
    failures = [("make test", failed.format(1.1)), ("make test", failed.format(1.2))]
    last = "\n".join(failed.format(1.3).splitlines()[-3:])
    assert _failures(tmp_path, *failures, ("make test | tail -3", last)) == {name: 2}
    assert _failures(tmp_path, *failures, ("make other", "  1 passed (1.0s)\n   Duration  1.0s")) == {name: 2}


@pytest.mark.parametrize(
    ("log", "reader"),
    [
        ("e.log", "cat e.log"),
        ("e.log", "type e.log"),
        ("e.log", "Get-Content e.log | Select-Object -Last 5"),
        ("e.log", "(gc e.log -Tail 5)"),
        ("e.log", "Get-Content e.log | ForEach-Object { $_ }"),
        ("e.log", "$t = Get-Content e.log; $t[-5..-1]"),
        (r".\logs\e.log", r"Get-Content -Path .\logs\e.log"),
        (r".\logs\e.log", r"Select-String -Path '.\logs\e.log' -Pattern failed"),
    ],
)
def test_logs_without_durations_are_told_apart_by_the_run_that_wrote_them(tmp_path, log, reader) -> None:
    name, failed, _passed = _RUNNERS["playwright-all-failed"]
    output = failed.format("1.0")
    run, read = (f"npx playwright test > {log}", ""), (reader, output)
    assert _failures(tmp_path, run, read, read) == {}
    assert _failures(tmp_path, run, read, run, read) == {name: 2}


def test_each_worker_is_judged_by_its_own_record(tmp_path) -> None:
    parent = _write(
        tmp_path / f"{_SESSION}.jsonl",
        [_claude(1, _pytest(1.1, _A)), _claude(2, _pytest(1.2, _A)), _claude(3, _pytest(1.3), isSidechain=True)],
    )
    _write(
        tmp_path / _SESSION / "subagents" / "agent-child.jsonl",
        [_claude(1, _pytest(2.1, _B), isSidechain=True), _claude(2, _pytest(2.2, _B), isSidechain=True)],
    )
    payload = {"session_id": _SESSION, "transcript_path": parent}
    assert repeated_test_failures.repeated_failures(payload, 0.0) == {_A: 2}
    assert repeated_test_failures.repeated_failures({**payload, "agent_id": "child"}, 0.0) == {_B: 2}
    assert repeated_test_failures.repeated_failures({**payload, "agent_id": "missing"}, 0.0) == {}


def test_reads_codex_record(tmp_path) -> None:
    path = _write(
        tmp_path / f"rollout-2026-12-25T00-00-00-{_SESSION}.jsonl",
        [_codex(1, _pytest(1.1, _A)), _codex(2, _pytest(1.2, _A))],
    )
    payload = {"session_id": _SESSION, "transcript_path": path, "turn_id": "turn-1"}
    assert repeated_test_failures.repeated_failures(payload, 0.0) == {_A: 2}


@pytest.mark.parametrize(
    ("command", "output", "expected"),
    [
        (f"git checkout -q HEAD -- src; {_RUN_A}; git apply fix.diff; {_RUN_A}", (_pytest(1.1, _A), _pytest(1.2)), {}),
        (f"{_RUN_A} 2>&1 | tail -3\n{_RUN_B} \\\n  -q", (_pytest(1.1, _A), "5 passed in 1.2s"), {_A: 2}),
        ('t() { pytest "$@"; }; t tests/a_test.py; t tests/a_test.py', (_pytest(1.1, _A), _pytest(1.2)), {}),
        ('t() { pytest "$@"; }; t tests/a_test.py; t tests/b_test.py', (_pytest(1.1, _A), "5 passed in 1.2s"), {_A: 2}),
        (
            't() { pytest -v "$@"; }; t $OLD; t tests/a_test.py tests/b_test.py',
            (_pytest(1.1, _A), f"{_A} PASSED [ 50%]\n{_B} PASSED [100%]\n2 passed in 1.2s"),
            {},
        ),
        (f"{_RUN_A}; git apply mutant.diff; {_RUN_A}", (_pytest(1.1), _pytest(1.2, _A)), {}),
        (f"{_RUN_A}; {_RUN_A}; {_RUN_A}", (_pytest(1.1, _A), _pytest(1.2), _pytest(1.3, _A)), {}),
        (f"{_RUN_A}; {_RUN_A}", (_pytest(1.1, _A), _pytest(1.2, "tests/a_test.py::test_z")), {}),
        (f"for i in 1 2 3; do {_RUN_A}; done", [_pytest(n / 10, _A) for n in (11, 12, 13)], {_A: 2}),
    ],
    ids=[
        "fixed",
        "other-file",
        "fixed-by-function",
        "other-file-by-function",
        "shown-as-passed",
        "broken-again",
        "fixed-then-broken",
        "other-test-still-fails",
        "loop",
    ],
)
def test_runs_in_one_output_are_read_in_order(tmp_path, command, output, expected) -> None:
    runs = [(_RUN_A, _pytest(1.0, _A)), (command, "\n".join(output))]
    assert _failures(tmp_path, *runs) == expected


def test_the_same_result_shown_again_is_not_a_later_pass(tmp_path) -> None:
    output = "\n".join(("90 passed in 9.0s", _pytest(1.1, _A), "90 passed in 9.0s"))
    assert _failures(tmp_path, (f"tail -1 all.log; {_RUN_A}; tail -1 all.log", output), (_RUN_A, _pytest(1.2, _A))) == {_A: 2}


@pytest.mark.parametrize(
    ("runner", "start"),
    [
        ("playwright", ""),
        ("vitest", ""),
        ("playwright-all-failed", "Running 1 test using 1 worker\n"),
        ("cargo", "    Finished `test` profile [unoptimized] target(s) in 0.02s\n"),
    ],
)
def test_other_runners_fixed_in_one_output_are_not_reported(tmp_path, runner, start) -> None:
    name, failed, passed = _RUNNERS[runner]
    both = "\n".join((start + failed.format(1.2), start + passed.format(1.3)))
    assert _failures(tmp_path, ("make test", failed.format(1.1)), ("make test; git apply fix; make test", both)) == {}
    assert _failures(tmp_path, ("make test", failed.format(1.1)), ("make test", failed.format(1.2))) == {name: 2}


def test_the_result_being_reported_is_read_before_it_is_recorded(tmp_path) -> None:
    rows = [row for at in (1, 2) for row in _run(at, _RUN_A, _pytest(1 + at / 10, _A))]
    payload = {
        "session_id": _SESSION,
        "transcript_path": _write(tmp_path / f"{_SESSION}.jsonl", rows),
        "hook_event_name": "PostToolUse",
        "tool_name": "Bash",
        "tool_use_id": "t3",
        "tool_input": {"command": _RUN_A},
        "tool_response": {"stdout": _pytest(1.3), "stderr": "", "interrupted": False},
    }
    assert repeated_test_failures.repeated_failures(payload, 0.0) == {}
    read = {
        **payload,
        "tool_name": "Read",
        "tool_input": {"file_path": "$M/a.log"},
        "tool_response": {"type": "text", "file": {"filePath": "$M/a.log", "content": _pytest(1.3)}},
    }
    _write(tmp_path / f"{_SESSION}.jsonl", [*rows, *_run(2.5, _RUN_A + " > $M/a.log", "")])
    assert repeated_test_failures.repeated_failures(read, 0.0) == {}
    recorded = {**payload, "tool_use_id": "t2", "tool_response": {"stdout": _pytest(1.2, _A), "stderr": ""}}
    assert repeated_test_failures.repeated_failures(recorded, 0.0) == {_A: 2}
