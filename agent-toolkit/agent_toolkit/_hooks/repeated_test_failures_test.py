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


def test_counts_only_after_the_previous_check(tmp_path) -> None:
    runs = [(_RUN_A, _pytest(1 + n / 10, _A)) for n in range(4)]
    assert _failures(tmp_path, *runs, since=2.0) == {_A: 2}
    assert _failures(tmp_path, *runs, since=3.0) == {}


@pytest.mark.parametrize(
    ("template", "name"),
    [
        (
            "  ✘  1 [chromium] › e2e/login.spec.ts:3:1 › ログイン ({0}s)\n\n  1 failed ({0}s)",
            "e2e/login.spec.ts:3:1 › ログイン",
        ),
        (" FAIL  src/a.test.ts > 合計\n   Duration  {0}s", "src/a.test.ts > 合計"),
        ("test codec::reads ... FAILED\ntest result: FAILED. 0 passed; 1 failed; finished in {0}s", "codec::reads"),
    ],
    ids=["playwright", "vitest", "cargo"],
)
def test_reads_the_failures_of_other_test_runners(tmp_path, template, name) -> None:
    assert _failures(tmp_path, ("make test", template.format(1.1)), ("make test", template.format(1.2))) == {name: 2}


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
