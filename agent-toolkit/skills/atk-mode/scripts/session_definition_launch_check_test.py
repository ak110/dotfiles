import json
from pathlib import Path

import pytest
from agent_toolkit._testing import session_definition_reads_support as reads_support
from agent_toolkit._testing import session_evidence_support as support


def _launch_entry(route: str) -> dict:
    if route == "start":
        return support.claude_call(
            "2026-10-21T00:00:04Z", "launch", "mcp__agents_server__start", {"subagent_md_path": "reader-fit-review"}
        )
    if route == "start-submit":
        return support.claude_call(
            "2026-10-21T00:00:04Z",
            "launch",
            "mcp__agents_server__start_submit",
            {"request_id": "r", "arguments": {"cwd": "/repo", "subagent_md_path": "reader-fit-review"}},
        )
    if route == "agent":
        return support.claude_call(
            "2026-10-21T00:00:04Z",
            "launch",
            "Agent",
            {"description": "読者別探索", "prompt": "reader-fit-review.subagent.md の手順で探索せよ"},
        )
    cells = {
        "exec-spawn": 'await tools.spawn_agent({message: "reader-fit-review.subagent.md の手順で探索せよ"});',
        "exec-start-submit": (
            'await tools.mcp__agents_server__start_submit({request_id: "r",'
            ' arguments: {cwd: "/repo", subagent_md_path: "reader-fit-review"}});'
        ),
    }
    cell = cells.get(route, 'await tools.mcp__agents_server__start({cwd: "/repo", subagent_md_path: "reader-fit-review"});')
    return support.codex_item(
        "2026-10-21T00:00:04Z",
        {"type": "custom_tool_call", "name": "functions.exec", "call_id": "launch", "input": cell},
    )


@pytest.mark.parametrize(
    ("context", "suspected"),
    [
        ("no-launch", False),
        ("own-definition", False),
        ("other-role-launch", False),
        ("launch-before-read", False),
        ("start", True),
        ("exec-start", True),
        ("start-submit", True),
        ("exec-start-submit", True),
        ("exec-spawn", True),
        ("agent", True),
    ],
)
def test_definition_read_is_mandatory_only_when_the_same_role_is_launched_after_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], context: str, suspected: bool
) -> None:
    message = f"次の文書の手順を実行せよ（出所: {reads_support.ROLE_PATH}）。" if context == "own-definition" else "作業依頼"
    entries = [{"type": "user", "message": {"role": "user", "content": message}}]
    if context == "launch-before-read":
        entries.append(_launch_entry("start"))
    entries.extend(reads_support.read_call("Read"))
    if context == "other-role-launch":
        entries.append(
            support.claude_call("2026-10-21T00:00:04Z", "launch", "mcp__agents_server__start", {"subagent_md_path": "add-wi"})
        )
    elif context in {"start", "agent", "own-definition"}:
        entries.append(_launch_entry("agent" if context == "agent" else "start"))
    elif context in {"exec-start", "exec-spawn"}:
        entries.append(_launch_entry("exec-spawn" if context == "exec-spawn" else "exec"))
    elif context in {"start-submit", "exec-start-submit"}:
        entries.append(_launch_entry(context))
    output, candidates = reads_support.prepare(tmp_path, monkeypatch, capsys, entries)
    assert len(candidates) == 1
    check = candidates[0]["calls"][0]["launch_check"]
    assert check["status"] == ("suspected" if suspected else "cleared") and check["reason"]
    assert (candidates[0]["candidate_id"] in output["mandatory_candidates"]) is suspected
    index = [json.loads(line) for line in Path(output["review_index_path"]).read_text(encoding="utf-8").splitlines()]
    assert next(row for row in index if row["candidate_id"] == candidates[0]["candidate_id"])["mandatory"] is suspected
    evidence = [
        json.loads(line)
        for line in (Path(output["work_dir"]) / "bundle/candidate-evidence.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    row = next(row for row in evidence if row.get("candidate_id") == candidates[0]["candidate_id"])
    detail = json.loads((Path(output["work_dir"]) / "bundle" / row["path"]).read_text(encoding="utf-8"))
    assert detail["definition_reads"][0]["launch_check"] == check


def test_read_and_launch_in_the_same_codex_cell_remain_suspected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Codexの同じセルで手順書を読み、同じ役割を`start(`で起動した読取は、前後を決められないため疑いありに残す。"""
    turn_id = "turn-same-cell"
    cell = (
        f'await tools.exec_command({{cmd: "cat -- {reads_support.ROLE_PATH}"}});'
        'await tools.mcp__agents_server__start({cwd: "/repo", subagent_md_path: "reader-fit-review"});'
    )
    entries = [
        support.codex_item(
            "2026-10-21T00:00:02Z",
            {"type": "custom_tool_call", "name": "functions.exec", "call_id": "outer", "turn_id": turn_id, "input": cell},
        ),
        reads_support.codex_outer_result("2026-10-21T00:00:03Z", "outer", turn_id),
    ]
    output, candidates = reads_support.prepare(tmp_path, monkeypatch, capsys, entries)
    assert candidates[0]["calls"][0]["launch_check"]["status"] == "suspected"
    assert candidates[0]["candidate_id"] in output["mandatory_candidates"]


@pytest.mark.parametrize(
    ("context", "suspected"),
    [
        ("no-launch", False),
        ("launch-before-read", False),
        ("start", True),
        ("agent-without-definition", True),
        ("start-submit", True),
        ("exec-start-submit", True),
        ("same-cell-start", True),
    ],
)
def test_unresolved_read_is_mandatory_only_when_any_launch_follows_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], context: str, suspected: bool
) -> None:
    """未確定の読取は役割を特定できないため、役割名を照合せず、同じ呼び出しか後に起動があるかで判定する。

    pyfltr: allow-comment
    """
    entries: list[dict] = [{"type": "user", "message": {"role": "user", "content": "作業依頼"}}]
    if context == "launch-before-read":
        entries.append(_launch_entry("start"))
    if context == "same-cell-start":
        cell = (
            "await tools.exec_command({cmd: dynamicCommand});"
            'await tools.mcp__agents_server__start({cwd: "/repo", subagent_md_path: "add-wi"});'
        )
        entries.append(
            support.codex_item(
                "2026-10-21T00:00:02Z", {"type": "custom_tool_call", "name": "functions.exec", "call_id": "read", "input": cell}
            )
        )
    else:
        entries.append(support.claude_call("2026-10-21T00:00:02Z", "read", "Bash", {"command": 'cat "$ROLE_PATH"'}))
    if context == "start":
        entries.append(
            support.claude_call("2026-10-21T00:00:04Z", "launch", "mcp__agents_server__start", {"subagent_md_path": "add-wi"})
        )
    elif context in {"start-submit", "exec-start-submit"}:
        entries.append(_launch_entry(context))
    elif context == "agent-without-definition":
        entries.append(support.claude_call("2026-10-21T00:00:04Z", "launch", "Agent", {"prompt": "調査せよ"}))
    output, candidates = reads_support.prepare(tmp_path, monkeypatch, capsys, entries, kind=None)
    unresolved = next(row for row in candidates if row["candidate_kind"] == "definition-read-unresolved")
    check = unresolved["calls"][0]["launch_check"]
    assert check["status"] == ("suspected" if suspected else "cleared") and check["reason"]
    assert bool(check["launch_lines"]) is suspected
    assert (unresolved["candidate_id"] in output["mandatory_candidates"]) is suspected
    index = [json.loads(line) for line in Path(output["review_index_path"]).read_text(encoding="utf-8").splitlines()]
    assert next(row for row in index if row["candidate_id"] == unresolved["candidate_id"])["mandatory"] is suspected
