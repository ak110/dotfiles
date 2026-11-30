from pathlib import Path

import pytest
from agent_toolkit._testing import session_definition_reads_support as reads_support
from agent_toolkit._testing import session_evidence_support as support


@pytest.mark.parametrize("tool_name", ["exec", "functions.exec", "Exec", "functions.EXEC"])
def test_dynamic_outer_cell_does_not_claim_an_unlinked_inner_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tool_name: str
) -> None:
    turn_id = "turn-1"
    entries = [
        support.codex_item(
            "2026-10-21T00:00:02Z",
            {
                "type": "custom_tool_call",
                "name": tool_name,
                "call_id": "outer-call",
                "turn_id": turn_id,
                "input": "await Promise.all(cmds.map((cmd) => tools.exec_command({cmd})));",
            },
        ),
        reads_support.codex_execution(
            "2026-10-21T00:00:03Z", f"cat -- {reads_support.ROLE_PATH}", "execution-other-id", turn_id
        ),
        reads_support.codex_outer_result("2026-10-21T00:00:04Z", "outer-call", turn_id),
    ]
    output, candidates = reads_support.prepare(tmp_path, monkeypatch, capsys, entries, kind=None)
    reads = next(row for row in candidates if row["candidate_kind"] == "definition-body-read")
    call = reads["calls"][0]
    assert call["tool"] == "CommandExecution"
    assert call["line"] == call["result_line"] == 2
    assert call["targets"] == [reads_support.ROLE_PATH]
    assert reads["locators"] == [{"record": "codex:record", "line": 2}]
    unresolved = next(row for row in candidates if row["candidate_kind"] == "definition-read-unresolved")
    assert [call["line"] for call in unresolved["calls"]] == [1]
    assert call["launch_check"]["status"] == "cleared"
    assert reads["candidate_id"] not in output["mandatory_candidates"]


@pytest.mark.parametrize("tool_name", ["functions.exec", "functions.Exec", "functions.EXEC"])
def test_parallel_outer_cells_keep_ambiguous_execution_attribution_unresolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tool_name: str
) -> None:
    turn_id = "turn-parallel"
    entries = [
        support.codex_item(
            "2026-10-21T00:00:02Z",
            {
                "type": "custom_tool_call",
                "name": tool_name,
                "call_id": "outer-a",
                "turn_id": turn_id,
                "input": "await tools.exec_command({cmd: dynamicA});",
            },
        ),
        support.codex_item(
            "2026-10-21T00:00:03Z",
            {
                "type": "custom_tool_call",
                "name": tool_name,
                "call_id": "outer-b",
                "turn_id": turn_id,
                "input": "await tools.exec_command({cmd: dynamicB});",
            },
        ),
        reads_support.codex_execution("2026-10-21T00:00:04Z", f"cat -- {reads_support.ROLE_PATH}", "completed-first", turn_id),
        reads_support.codex_outer_result("2026-10-21T00:00:05Z", "outer-a", turn_id),
        reads_support.codex_outer_result("2026-10-21T00:00:06Z", "outer-b", turn_id),
    ]
    _output, candidates = reads_support.prepare(tmp_path, monkeypatch, capsys, entries, kind=None)
    reads = next(row for row in candidates if row["candidate_kind"] == "definition-body-read")
    unresolved = next(row for row in candidates if row["candidate_kind"] == "definition-read-unresolved")
    assert reads["calls"][0]["line"] == 3 and reads["calls"][0]["targets"] == [reads_support.ROLE_PATH]
    assert [call["line"] for call in unresolved["calls"]] == [1, 2]


def test_missing_inner_execution_is_kept_as_unresolved_with_outer_location(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    entries = [
        support.codex_item(
            "2026-10-21T00:00:02Z",
            {
                "type": "custom_tool_call",
                "name": "functions.exec",
                "call_id": "outer",
                "turn_id": "turn-missing",
                "input": "await tools.exec_command({cmd: dynamicCommand});",
            },
        )
    ]
    output, candidates = reads_support.prepare(tmp_path, monkeypatch, capsys, entries, kind=None)
    unresolved = next(row for row in candidates if row["candidate_kind"] == "definition-read-unresolved")
    call = unresolved["calls"][0]
    assert call["line"] == 1 and call["result_line"] is None
    assert unresolved["candidate_id"] not in output["mandatory_candidates"]


def test_repeated_inner_executions_remain_one_candidate_with_all_source_locations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    turn_id = "turn-repeat"
    entries = [
        support.codex_item(
            "2026-10-21T00:00:02Z",
            {
                "type": "custom_tool_call",
                "name": "functions.exec",
                "call_id": "outer",
                "turn_id": turn_id,
                "input": "await cmds.map((cmd) => tools.exec_command({cmd}));",
            },
        ),
        reads_support.codex_execution("2026-10-21T00:00:03Z", f"cat -- {reads_support.ROLE_PATH}", "first", turn_id),
        reads_support.codex_execution("2026-10-21T00:00:04Z", f"cat -- {reads_support.ROLE_PATH}", "second", turn_id),
        reads_support.codex_outer_result("2026-10-21T00:00:05Z", "outer", turn_id),
    ]
    _output, candidates = reads_support.prepare(tmp_path, monkeypatch, capsys, entries, kind=None)
    reads = next(row for row in candidates if row["candidate_kind"] == "definition-body-read")
    assert reads["count"] == 2
    assert reads["locators"] == [
        {"record": "codex:record", "line": 2},
        {"record": "codex:record", "line": 3},
    ]


def test_sequential_outer_cells_do_not_claim_execution_by_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    turn_id = "turn-sequential"
    entries = [
        support.codex_item(
            "2026-10-21T00:00:02Z",
            {
                "type": "custom_tool_call",
                "name": "functions.exec",
                "call_id": "first",
                "turn_id": turn_id,
                "input": "await tools.exec_command({cmd: dynamicFirst});",
            },
        ),
        reads_support.codex_execution("2026-10-21T00:00:03Z", f"cat -- {reads_support.ROLE_PATH}", "first-execution", turn_id),
        reads_support.codex_outer_result("2026-10-21T00:00:035Z", "first", turn_id),
        support.codex_item(
            "2026-10-21T00:00:04Z",
            {
                "type": "custom_tool_call",
                "name": "functions.exec",
                "call_id": "second",
                "turn_id": turn_id,
                "input": "await tools.exec_command({cmd: dynamicSecond});",
            },
        ),
        reads_support.codex_execution("2026-10-21T00:00:05Z", f"cat -- {reads_support.ROLE_PATH}", "second-execution", turn_id),
        reads_support.codex_outer_result("2026-10-21T00:00:06Z", "second", turn_id),
    ]
    _output, candidates = reads_support.prepare(tmp_path, monkeypatch, capsys, entries, kind=None)
    reads = next(row for row in candidates if row["candidate_kind"] == "definition-body-read")
    assert [call["line"] for call in reads["calls"]] == [2, 5]
    unresolved = next(row for row in candidates if row["candidate_kind"] == "definition-read-unresolved")
    assert [call["line"] for call in unresolved["calls"]] == [1, 4]


def test_static_outer_read_survives_missing_inner_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    turn_id = "turn-static-missing"
    entries = [
        support.codex_item(
            "2026-10-21T00:00:02Z",
            {
                "type": "custom_tool_call",
                "name": "functions.exec",
                "call_id": "outer",
                "turn_id": turn_id,
                "input": f'await tools.exec_command({{cmd: "cat -- {reads_support.ROLE_PATH}"}});',
            },
        ),
        reads_support.codex_outer_result("2026-10-21T00:00:03Z", "outer", turn_id),
    ]
    _output, candidates = reads_support.prepare(tmp_path, monkeypatch, capsys, entries, kind=None)
    reads = next(row for row in candidates if row["candidate_kind"] == "definition-body-read")
    assert reads["calls"][0]["targets"] == [reads_support.ROLE_PATH]
    assert not [row for row in candidates if row["candidate_kind"] == "definition-read-unresolved"]


@pytest.mark.parametrize(
    "code",
    [
        'await tools.exec_command({cmd: "uv run --frozen pytest example_test.py"});',
        'await tools.apply_patch("*** Begin Patch\\n*** End Patch");',
        'await tools.mcp__agents_server__send_message({session_id: "child", prompt: "続行"});',
    ],
)
def test_completed_outer_without_definition_read_does_not_require_inner_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], code: str
) -> None:
    """静的に読取を含まないセルは、内側実行が無くても必須候補にならない。"""
    entries = [
        support.codex_item(
            "2026-10-21T00:00:02Z",
            {"type": "custom_tool_call", "name": "functions.exec", "call_id": "outer", "turn_id": "turn-1", "input": code},
        ),
        support.codex_item(
            "2026-10-21T00:00:03Z",
            {
                "type": "custom_tool_call_output",
                "call_id": "outer",
                "turn_id": "turn-1",
                "output": '{"session_id": 123, "output": "", "wall_time_seconds": 1.0}',
            },
        ),
    ]
    _output, candidates = reads_support.prepare(tmp_path, monkeypatch, capsys, entries, kind=None)
    assert not [row for row in candidates if row["candidate_kind"].startswith("definition-")]


def test_yielded_dynamic_execution_keeps_completion_uncertain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    entries = [
        support.codex_item(
            "2026-10-21T00:00:02Z",
            {
                "type": "custom_tool_call",
                "name": "functions.exec",
                "call_id": "outer",
                "turn_id": "turn-1",
                "input": "await tools.exec_command({cmd: dynamicCommand});",
            },
        ),
        support.codex_item(
            "2026-10-21T00:00:03Z",
            {
                "type": "custom_tool_call_output",
                "call_id": "outer",
                "turn_id": "turn-1",
                "output": '{"session_id": 123, "output": "", "wall_time_seconds": 1.0}',
            },
        ),
    ]
    _output, candidates = reads_support.prepare(tmp_path, monkeypatch, capsys, entries, kind=None)
    unresolved = next(row for row in candidates if row["candidate_kind"] == "definition-read-unresolved")
    assert unresolved["calls"][0]["operations"][0]["reason"] == "実行引数を静的に確定できない"


def test_ambiguous_outer_keeps_inner_execution_as_its_own_read_material(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    turn_id = "turn-ambiguous-inner"
    entries = [
        support.codex_item(
            "2026-10-21T00:00:02Z",
            {
                "type": "custom_tool_call",
                "name": "functions.exec",
                "call_id": "a",
                "turn_id": turn_id,
                "input": "await tools.exec_command({cmd: dynamicA});",
            },
        ),
        support.codex_item(
            "2026-10-21T00:00:03Z",
            {
                "type": "custom_tool_call",
                "name": "functions.exec",
                "call_id": "b",
                "turn_id": turn_id,
                "input": "await tools.exec_command({cmd: dynamicB});",
            },
        ),
        reads_support.codex_execution("2026-10-21T00:00:04Z", f"cat -- {reads_support.ROLE_PATH}", "inner", turn_id),
        reads_support.codex_outer_result("2026-10-21T00:00:05Z", "a", turn_id),
        reads_support.codex_outer_result("2026-10-21T00:00:06Z", "b", turn_id),
    ]
    _output, candidates = reads_support.prepare(tmp_path, monkeypatch, capsys, entries, kind=None)
    reads = next(row for row in candidates if row["candidate_kind"] == "definition-body-read")
    assert reads["calls"][0]["line"] == 3 and reads["calls"][0]["targets"] == [reads_support.ROLE_PATH]


@pytest.mark.parametrize(
    "cell",
    ["const answer = 6 * 7;", "await tools.view_image({path: '/tmp/preview.png'});"],
)
def test_non_command_outer_cells_do_not_create_definition_read_candidates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], cell: str
) -> None:
    turn_id = "turn-non-command"
    entries = [
        support.codex_item(
            "2026-10-21T00:00:02Z",
            {"type": "custom_tool_call", "name": "functions.exec", "call_id": "outer", "turn_id": turn_id, "input": cell},
        ),
        reads_support.codex_outer_result("2026-10-21T00:00:03Z", "outer", turn_id),
    ]
    _output, candidates = reads_support.prepare(tmp_path, monkeypatch, capsys, entries, kind=None)
    assert not any(row["candidate_kind"] in {"definition-body-read", "definition-read-unresolved"} for row in candidates)


def test_task_started_turn_id_does_not_prove_execution_attribution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Codex rust-v0.164.0のprotocol/src/protocol.rsは、TurnStartedをtask_startedへ
    # serializeし、TurnStartedEventがsnake_caseのturn_idを持つと定義する。
    # https://github.com/openai/codex/blob/rust-v0.164.0/codex-rs/protocol/src/protocol.rs
    turn_id = "turn-inherited"
    entries = [
        support.codex_item("2026-10-21T00:00:01Z", {"type": "task_started", "turn_id": turn_id}),
        support.codex_item(
            "2026-10-21T00:00:02Z",
            {
                "type": "custom_tool_call",
                "name": "functions.exec",
                "call_id": "outer",
                "input": "await tools.exec_command({cmd: dynamicCommand});",
            },
        ),
        reads_support.codex_execution("2026-10-21T00:00:03Z", f"cat -- {reads_support.ROLE_PATH}", "inner", ""),
        support.codex_item("2026-10-21T00:00:04Z", {"type": "custom_tool_call_output", "call_id": "outer", "output": "完了"}),
        support.codex_item("2026-10-21T00:00:05Z", {"type": "task_complete"}),
    ]
    _output, candidates = reads_support.prepare(tmp_path, monkeypatch, capsys, entries, kind=None)
    reads = next(row for row in candidates if row["candidate_kind"] == "definition-body-read")
    assert reads["locators"] == [{"record": "codex:record", "line": 3}]
    unresolved = next(row for row in candidates if row["candidate_kind"] == "definition-read-unresolved")
    assert [call["line"] for call in unresolved["calls"]] == [2]


def test_task_boundaries_do_not_reuse_a_previous_turn_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    entries = [
        support.codex_item("2026-10-21T00:00:01Z", {"type": "task_started", "turn_id": "first"}),
        support.codex_item("2026-10-21T00:00:02Z", {"type": "task_complete"}),
        support.codex_item("2026-10-21T00:00:03Z", {"type": "task_started"}),
        support.codex_item(
            "2026-10-21T00:00:04Z",
            {
                "type": "custom_tool_call",
                "name": "functions.exec",
                "call_id": "outer",
                "input": "await tools.exec_command({cmd: dynamicCommand});",
            },
        ),
        reads_support.codex_execution("2026-10-21T00:00:05Z", f"cat -- {reads_support.ROLE_PATH}", "inner", ""),
        support.codex_item("2026-10-21T00:00:06Z", {"type": "custom_tool_call_output", "call_id": "outer", "output": "完了"}),
    ]
    _output, candidates = reads_support.prepare(tmp_path, monkeypatch, capsys, entries, kind=None)
    reads = next(row for row in candidates if row["candidate_kind"] == "definition-body-read")
    unresolved = next(row for row in candidates if row["candidate_kind"] == "definition-read-unresolved")
    assert reads["calls"][0]["line"] == 5
    assert unresolved["calls"][0]["line"] == 4
