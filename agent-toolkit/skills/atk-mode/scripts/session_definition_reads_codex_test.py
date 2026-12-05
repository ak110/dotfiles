from pathlib import Path

import pytest
from agent_toolkit._testing import session_definition_reads_support as reads_support
from agent_toolkit._testing import session_evidence_support as support

CAT = f"cat -- {reads_support.ROLE_PATH}"
BODY_READ = "definition-body-read"
UNRESOLVED = "definition-read-unresolved"


@pytest.fixture
def prepare(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    """記録を準備し、(出力, 候補の一覧)を返す。"""
    return lambda entries: reads_support.prepare(tmp_path, monkeypatch, capsys, entries, kind=None)


def _candidate(candidates: list[dict], kind: str) -> dict:
    return next(row for row in candidates if row["candidate_kind"] == kind)


def _lines(candidate: dict) -> list[int]:
    return [call["line"] for call in candidate["calls"]]


@pytest.mark.parametrize("tool_name", ["exec", "functions.exec", "Exec", "functions.EXEC"])
def test_dynamic_outer_cell_does_not_claim_an_unlinked_inner_execution(prepare, tool_name: str) -> None:
    entries = [
        reads_support.codex_outer_call(
            "2026-10-21T00:00:02Z",
            "outer-call",
            "await Promise.all(cmds.map((cmd) => tools.exec_command({cmd})));",
            "turn-1",
            name=tool_name,
        ),
        reads_support.codex_execution("2026-10-21T00:00:03Z", CAT, "execution-other-id", "turn-1"),
        reads_support.codex_outer_result("2026-10-21T00:00:04Z", "outer-call", "turn-1"),
    ]
    output, candidates = prepare(entries)
    reads = _candidate(candidates, BODY_READ)
    call = reads["calls"][0]
    assert call["tool"] == "CommandExecution"
    assert call["line"] == call["result_line"] == 2
    assert call["targets"] == [reads_support.ROLE_PATH]
    assert reads["locators"] == [{"record": "codex:record", "line": 2}]
    assert _lines(_candidate(candidates, UNRESOLVED)) == [1]
    assert call["launch_check"]["status"] == "cleared"
    assert reads["candidate_id"] not in output["mandatory_candidates"]


@pytest.mark.parametrize("tool_name", ["functions.exec", "functions.Exec", "functions.EXEC"])
def test_parallel_outer_cells_keep_ambiguous_execution_attribution_unresolved(prepare, tool_name: str) -> None:
    turn_id = "turn-parallel"
    entries = [
        reads_support.codex_outer_call(
            "2026-10-21T00:00:02Z", "outer-a", "await tools.exec_command({cmd: dynamicA});", turn_id, name=tool_name
        ),
        reads_support.codex_outer_call(
            "2026-10-21T00:00:03Z", "outer-b", "await tools.exec_command({cmd: dynamicB});", turn_id, name=tool_name
        ),
        reads_support.codex_execution("2026-10-21T00:00:04Z", CAT, "completed-first", turn_id),
        reads_support.codex_outer_result("2026-10-21T00:00:05Z", "outer-a", turn_id),
        reads_support.codex_outer_result("2026-10-21T00:00:06Z", "outer-b", turn_id),
    ]
    _output, candidates = prepare(entries)
    reads = _candidate(candidates, BODY_READ)
    assert reads["calls"][0]["line"] == 3 and reads["calls"][0]["targets"] == [reads_support.ROLE_PATH]
    assert _lines(_candidate(candidates, UNRESOLVED)) == [1, 2]


def test_missing_inner_execution_is_kept_as_unresolved_with_outer_location(prepare) -> None:
    entries = [
        reads_support.codex_outer_call(
            "2026-10-21T00:00:02Z", "outer", "await tools.exec_command({cmd: dynamicCommand});", "turn-missing"
        )
    ]
    output, candidates = prepare(entries)
    unresolved = _candidate(candidates, UNRESOLVED)
    call = unresolved["calls"][0]
    assert call["line"] == 1 and call["result_line"] is None
    assert unresolved["candidate_id"] not in output["mandatory_candidates"]


def test_repeated_inner_executions_remain_one_candidate_with_all_source_locations(prepare) -> None:
    turn_id = "turn-repeat"
    entries = [
        reads_support.codex_outer_call(
            "2026-10-21T00:00:02Z", "outer", "await cmds.map((cmd) => tools.exec_command({cmd}));", turn_id
        ),
        reads_support.codex_execution("2026-10-21T00:00:03Z", CAT, "first", turn_id),
        reads_support.codex_execution("2026-10-21T00:00:04Z", CAT, "second", turn_id),
        reads_support.codex_outer_result("2026-10-21T00:00:05Z", "outer", turn_id),
    ]
    _output, candidates = prepare(entries)
    reads = _candidate(candidates, BODY_READ)
    assert reads["count"] == 2
    assert reads["locators"] == [{"record": "codex:record", "line": 2}, {"record": "codex:record", "line": 3}]


def test_sequential_outer_cells_do_not_claim_execution_by_order(prepare) -> None:
    turn_id = "turn-sequential"
    entries = [
        reads_support.codex_outer_call(
            "2026-10-21T00:00:02Z", "first", "await tools.exec_command({cmd: dynamicFirst});", turn_id
        ),
        reads_support.codex_execution("2026-10-21T00:00:03Z", CAT, "first-execution", turn_id),
        reads_support.codex_outer_result("2026-10-21T00:00:035Z", "first", turn_id),
        reads_support.codex_outer_call(
            "2026-10-21T00:00:04Z", "second", "await tools.exec_command({cmd: dynamicSecond});", turn_id
        ),
        reads_support.codex_execution("2026-10-21T00:00:05Z", CAT, "second-execution", turn_id),
        reads_support.codex_outer_result("2026-10-21T00:00:06Z", "second", turn_id),
    ]
    _output, candidates = prepare(entries)
    assert _lines(_candidate(candidates, BODY_READ)) == [2, 5]
    assert _lines(_candidate(candidates, UNRESOLVED)) == [1, 4]


def test_static_outer_read_survives_missing_inner_execution(prepare) -> None:
    turn_id = "turn-static-missing"
    entries = [
        reads_support.codex_outer_call(
            "2026-10-21T00:00:02Z", "outer", f'await tools.exec_command({{cmd: "{CAT}"}});', turn_id
        ),
        reads_support.codex_outer_result("2026-10-21T00:00:03Z", "outer", turn_id),
    ]
    _output, candidates = prepare(entries)
    assert _candidate(candidates, BODY_READ)["calls"][0]["targets"] == [reads_support.ROLE_PATH]
    assert not [row for row in candidates if row["candidate_kind"] == UNRESOLVED]


@pytest.mark.parametrize(
    "code",
    [
        'await tools.exec_command({cmd: "uv run --frozen pytest example_test.py"});',
        'await tools.apply_patch("*** Begin Patch\\n*** End Patch");',
        'await tools.mcp__agents_server__send_message({session_id: "child", prompt: "続行"});',
        "const answer = 6 * 7;",
        "await tools.view_image({path: '/tmp/preview.png'});",
    ],
)
@pytest.mark.parametrize("yielded", [True, False], ids=["yielded", "completed"])
def test_cells_without_definition_read_do_not_require_inner_execution(prepare, code: str, yielded: bool) -> None:
    """静的に読取を含まないセルは、内側実行が無くても、実行を保持して戻っても候補にならない。"""
    result = reads_support.codex_yielded_result if yielded else reads_support.codex_outer_result
    entries = [
        reads_support.codex_outer_call("2026-10-21T00:00:02Z", "outer", code, "turn-1"),
        result("2026-10-21T00:00:03Z", "outer", "turn-1"),
    ]
    _output, candidates = prepare(entries)
    assert not [row for row in candidates if row["candidate_kind"].startswith("definition-")]


def test_yielded_dynamic_execution_keeps_completion_uncertain(prepare) -> None:
    entries = [
        reads_support.codex_outer_call(
            "2026-10-21T00:00:02Z", "outer", "await tools.exec_command({cmd: dynamicCommand});", "turn-1"
        ),
        reads_support.codex_yielded_result("2026-10-21T00:00:03Z", "outer", "turn-1"),
    ]
    _output, candidates = prepare(entries)
    unresolved = _candidate(candidates, UNRESOLVED)
    assert unresolved["calls"][0]["operations"][0]["reason"] == "実行引数を静的に確定できない"


def test_task_started_turn_id_does_not_prove_execution_attribution(prepare) -> None:
    # Codex rust-v0.164.0のprotocol/src/protocol.rsは、TurnStartedをtask_startedへ
    # serializeし、TurnStartedEventがsnake_caseのturn_idを持つと定義する。
    # https://github.com/openai/codex/blob/rust-v0.164.0/codex-rs/protocol/src/protocol.rs
    entries = [
        support.codex_item("2026-10-21T00:00:01Z", {"type": "task_started", "turn_id": "turn-inherited"}),
        reads_support.codex_outer_call("2026-10-21T00:00:02Z", "outer", "await tools.exec_command({cmd: dynamicCommand});"),
        reads_support.codex_execution("2026-10-21T00:00:03Z", CAT, "inner", ""),
        support.codex_item("2026-10-21T00:00:04Z", {"type": "custom_tool_call_output", "call_id": "outer", "output": "完了"}),
        support.codex_item("2026-10-21T00:00:05Z", {"type": "task_complete"}),
    ]
    _output, candidates = prepare(entries)
    assert _candidate(candidates, BODY_READ)["locators"] == [{"record": "codex:record", "line": 3}]
    assert _lines(_candidate(candidates, UNRESOLVED)) == [2]


def test_task_boundaries_do_not_reuse_a_previous_turn_id(prepare) -> None:
    entries = [
        support.codex_item("2026-10-21T00:00:01Z", {"type": "task_started", "turn_id": "first"}),
        support.codex_item("2026-10-21T00:00:02Z", {"type": "task_complete"}),
        support.codex_item("2026-10-21T00:00:03Z", {"type": "task_started"}),
        reads_support.codex_outer_call("2026-10-21T00:00:04Z", "outer", "await tools.exec_command({cmd: dynamicCommand});"),
        reads_support.codex_execution("2026-10-21T00:00:05Z", CAT, "inner", ""),
        support.codex_item("2026-10-21T00:00:06Z", {"type": "custom_tool_call_output", "call_id": "outer", "output": "完了"}),
    ]
    _output, candidates = prepare(entries)
    assert _candidate(candidates, BODY_READ)["calls"][0]["line"] == 5
    assert _candidate(candidates, UNRESOLVED)["calls"][0]["line"] == 4
