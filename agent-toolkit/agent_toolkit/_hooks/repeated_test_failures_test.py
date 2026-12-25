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


def _failures(tmp_path: pathlib.Path, *outputs: str, since: float = 0.0) -> dict[str, int]:
    path = _write(tmp_path / f"{_SESSION}.jsonl", [_claude(at, text) for at, text in enumerate(outputs, start=1)])
    return repeated_test_failures.repeated_failures({"session_id": _SESSION, "transcript_path": path}, since)


@pytest.mark.parametrize(
    ("outputs", "expected"),
    [
        ((_pytest(1.1, _A), _pytest(1.2, _A), _pytest(1.3, _A, _B)), {_A: 3}),
        ((_pytest(1.1, _A), "編集した", _pytest(1.2, _A)), {_A: 2}),
        ((_pytest(1.1, _A), _pytest(1.1, _A), _pytest(1.1, _A)), {}),
        ((_pytest(1.1, _A), _pytest(1.2, _A), _pytest(1.3)), {}),
        ((_pytest(1.1, _A), _pytest(1.2, _B)), {}),
        ((f"FAILED {_A}", f"FAILED {_A} 読み直し"), {}),
    ],
    ids=["repeated", "other-output-between", "same-log-reread", "fixed", "different-tests", "no-run-summary"],
)
def test_counts_only_the_failures_that_still_continue(tmp_path, outputs, expected) -> None:
    assert _failures(tmp_path, *outputs) == expected


def test_counts_only_after_the_previous_check(tmp_path) -> None:
    runs = [_pytest(1 + n / 10, _A) for n in range(4)]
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
    assert _failures(tmp_path, template.format(1.1), template.format(1.2)) == {name: 2}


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
