from __future__ import annotations

import contextlib
import datetime
import json
import pathlib
import shutil
import sqlite3
from typing import Any

import pytest
import wi_stage_costs
import wi_stage_costs_records as records
from agent_toolkit._common import agents_db, usage_observation
from agent_toolkit._testing.session_evidence_support import write_jsonl
from wi_stage_costs import main
from wi_stage_costs_lane import _LANE_REVIEW_SPAN, _lane_phase, _requested_round, review_reruns
from wi_stage_costs_period import place_summary, quota_efficiency, weekly_quota_percent_used
from wi_stage_costs_records import _is_read, _read_paths, _turn_inputs, role_of

LANE = "10000000-0000-4000-8000-000000000001"
SUCCESSOR = "10000000-0000-4000-8000-000000000002"
REVIEW = "10000000-0000-4000-8000-000000000003"
READER = "10000000-0000-4000-8000-000000000004"
PUBLISH = "10000000-0000-4000-8000-000000000005"
CLAUDE_REVIEW = "10000000-0000-4000-8000-000000000006"
ORCHESTRATOR = "10000000-0000-4000-8000-000000000007"
OTHER_LANE = "10000000-0000-4000-8000-000000000008"
SUPERVISOR_PUBLISH = "10000000-0000-4000-8000-000000000009"
SUPERVISOR = "20000000-0000-4000-8000-000000000001"
SCHEDULER = "20000000-0000-4000-8000-000000000002"
HEAD_A = "a" * 40
HEAD_B = "b" * 40
WI_1 = "20261206-000000-001.md"
WI_2 = "20261206-000000-002.md"
FIRST_PROMPT = f"役割: 実行レビュー\n入力:\nレビュー基準: 計画,WI\n対象HEAD: {HEAD_A}\n検証結果のファイル: /v1.md\nround: 1\n"
RE_REVIEW = f"再レビューせよ\nround: 2\n対象HEAD: {HEAD_B}"
CORRECTION = "訂正: ラウンド2の検証結果のファイルは/v2.mdです"


def _register(state: pathlib.Path, session_id: str, released: bool = False, **fields: Any) -> None:
    info = {"session_id": session_id, "engine": "codex", "label": "", "created_at": "2026-12-06T01:00:00+00:00", **fields}
    launcher = info.pop("launcher_session_id", None)
    successor = info.pop("handoff_successor", None)
    raw: dict[str, Any] = {"session_id": session_id, "launcher_session_id": launcher}
    raw |= {"released_reason": "retention_expired", "handoff_info": info} if released else info
    if successor:
        raw["handoff_successor"] = successor
    path = state / "agents-server" / "sessions" / f"{session_id}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")


def _usage(at: str, value: int, total: int) -> dict[str, Any]:
    last = {"input_tokens": value, "cached_input_tokens": 0, "output_tokens": 1, "total_tokens": value + 1}
    return {
        "timestamp": at,
        "type": "event_msg",
        "payload": {"type": "token_count", "info": {"last_token_usage": last, "total_token_usage": {"total_tokens": total}}},
    }


def _started(at: str) -> dict[str, Any]:
    return {"timestamp": at, "type": "event_msg", "payload": {"type": "task_started"}}


def _said(at: str, text: str) -> dict[str, Any]:
    content = [{"type": "input_text", "text": f"<atk-auto>前置き</atk-auto>\n{text}"}]
    return {"timestamp": at, "type": "response_item", "payload": {"type": "message", "role": "user", "content": content}}


def _output(at: str, value: dict[str, Any]) -> dict[str, Any]:
    wrapped = json.dumps({"chunk_id": "c", "exit_code": 0, "output": json.dumps(value) + "\n"})
    payload = {"type": "function_call_output", "call_id": "c", "output": [{"type": "input_text", "text": wrapped}]}
    return {"timestamp": at, "type": "response_item", "payload": payload}


def _report(at: str, lane: str, phase: str) -> dict[str, Any]:
    return _output(at, {"lane_id": lane, "phase": phase, "report": f"/r/{lane}-{phase}.json"})


def _finalized(at: str, lane: str, wis: list[str]) -> dict[str, Any]:
    state = {
        "phase": "finalized",
        "record_path": f"/state/lanes/x/{lane}.json",
        "new_head": HEAD_B,
        "input": {"manifest": {"processed_wis": wis}},
    }
    return {
        "timestamp": at,
        "type": "response_item",
        "payload": {"type": "function_call_output", "call_id": "c1", "output": "結果:\n" + json.dumps(state)},
    }


def _read(at: str, call_id: str, cell: bool = False) -> list[dict[str, Any]]:
    if cell:
        source = "const r = await tools.exec_command({cmd: `cat docs/a.md`}); text(r.output)"
        call: dict[str, Any] = {"type": "custom_tool_call", "name": "exec", "input": source, "call_id": call_id}
        output = {"type": "custom_tool_call_output", "call_id": call_id, "output": "本文"}
        return [
            {"timestamp": at, "type": "response_item", "payload": call},
            {"timestamp": at, "type": "response_item", "payload": output},
        ]
    arguments = json.dumps({"cmd": "cat docs/a.md"})
    call = {"type": "function_call", "name": "exec_command", "arguments": arguments, "call_id": call_id}
    output = {"type": "function_call_output", "call_id": call_id, "output": "本文"}
    return [
        {"timestamp": at, "type": "response_item", "payload": call},
        {"timestamp": at, "type": "response_item", "payload": output},
    ]


def _rollout(codex: pathlib.Path, session_id: str, entries: list[dict[str, Any]]) -> None:
    write_jsonl(codex / "sessions" / "2026" / "12" / "06" / f"rollout-2026-12-06T01-00-00-{session_id}.jsonl", entries)


def test_wi_names_between_japanese_are_counted(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "rollout.jsonl"
    write_jsonl(path, [_said("2026-12-06T01:00:00Z", f"対象は{WI_1}である。次は {WI_2} を扱う")])
    usage = records._read_files(("codex", [path], []), None, False, False)
    assert usage.mentions == {WI_1, WI_2}


def _wi(notes: pathlib.Path, name: str, state: str, at: str) -> None:
    path = notes / "2026" / "12" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\ntarget_repo: r\nstate: {state}\n---\n\n## 処理結果\n\n- 処理日時: {at}\n", encoding="utf-8")


@pytest.fixture(name="homes")
def _homes(tmp_path: pathlib.Path) -> dict[str, pathlib.Path]:
    state, codex, claude = tmp_path / "state", tmp_path / "codex", tmp_path / "claude"
    lane_role: dict[str, Any] = {"task_role": "exec.subagent.md", "label": "lane-01-exec", "launcher_session_id": SUPERVISOR}
    _register(state, LANE, handoff_successor=SUCCESSOR, released=True, **lane_role)
    _register(state, SUCCESSOR, created_at="2026-12-06T03:00:00+00:00", **lane_role)
    _register(
        state,
        REVIEW,
        task_role="exec-review.subagent.md",
        launcher_session_id=LANE,
        created_at="2026-12-06T02:00:00+00:00",
        prompt=FIRST_PROMPT,
        followup_prompts=[RE_REVIEW, CORRECTION],
    )
    _register(
        state, READER, label="lane-01-reader-fit-review", launcher_session_id=REVIEW, created_at="2026-12-06T02:30:00+00:00"
    )
    _register(state, PUBLISH, task_role="publication.subagent.md", launcher_session_id=SUCCESSOR)
    _register(
        state,
        CLAUDE_REVIEW,
        engine="claude",
        task_role="ui-ux-review.subagent.md",
        launcher_session_id=SUCCESSOR,
        created_at="2026-12-06T05:00:00+00:00",
        prompt="入力:\nround: 1\n画面を確かめる",
        followup_prompts=["第2ラウンドの再レビューをお願いします。"],
    )
    _register(state, OTHER_LANE, task_role="exec.subagent.md", label="lane-02-exec", launcher_session_id=SCHEDULER)
    _register(state, ORCHESTRATOR, label="オーケストレーター", launcher_session_id=SUPERVISOR)
    _register(state, SUPERVISOR_PUBLISH, task_role="publication.subagent.md", launcher_session_id=SUPERVISOR)
    _rollout(codex, LANE, [_started("2026-12-06T01:00:00Z"), _usage("2026-12-06T01:00:10Z", 100, 101)])
    _rollout(
        codex,
        SUCCESSOR,
        [
            _started("2026-12-06T03:00:00Z"),
            _report("2026-12-06T03:00:05Z", "lane-01", "plan_ready"),
            _usage("2026-12-06T03:00:10Z", 50, 51),
            _report("2026-12-06T03:30:00Z", "lane-01", "integration_ready"),
            _usage("2026-12-06T03:40:00Z", 30, 82),
            *_read("2026-12-06T03:41:00Z", "c7"),
            *_read("2026-12-06T03:42:00Z", "c8", cell=True),
            _finalized("2026-12-06T04:00:00Z", "lane-01", [WI_1, WI_2]),
        ],
    )
    _rollout(
        codex,
        REVIEW,
        [
            _started("2026-12-06T02:00:00Z"),
            _said("2026-12-06T02:00:01Z", "AGENTS.mdの内容"),
            _said("2026-12-06T02:00:02Z", FIRST_PROMPT),
            _usage("2026-12-06T02:00:10Z", 10, 11),
            _usage("2026-12-06T02:00:11Z", 10, 11),
            _started("2026-12-06T02:20:00Z"),
            _said("2026-12-06T02:20:01Z", RE_REVIEW),
            _usage("2026-12-06T02:20:10Z", 20, 32),
            _said("2026-12-06T02:21:00Z", CORRECTION),
            _started("2026-12-06T02:40:00Z"),
            _usage("2026-12-06T02:40:10Z", 4, 37),
        ],
    )
    _rollout(codex, READER, [_started("2026-12-06T02:30:00Z"), _usage("2026-12-06T02:30:10Z", 7, 8)])
    _rollout(codex, PUBLISH, [_started("2026-12-06T05:00:00Z"), _usage("2026-12-06T05:00:10Z", 5, 6)])
    _rollout(codex, SUPERVISOR_PUBLISH, [_started("2026-12-06T05:00:00Z"), _usage("2026-12-06T05:00:10Z", 8, 9)])
    _rollout(codex, OTHER_LANE, [_finalized("2026-11-01T00:00:00Z", "lane-02", ["old.md"])])
    _rollout(
        codex,
        ORCHESTRATOR,
        [
            _started("2026-12-06T00:00:00Z"),
            _usage("2026-12-06T00:10:00Z", 30, 31),
            _started("2026-12-06T00:20:00Z"),
            _usage("2026-12-06T00:20:10Z", 10, 42),
            _started("2026-12-06T00:30:00Z"),
            _usage("2026-12-06T00:30:10Z", 6, 49),
            _started("2026-12-08T00:00:00Z"),
            _usage("2026-12-08T00:10:00Z", 300, 350),
        ],
    )
    write_jsonl(
        claude / "projects" / "p" / f"{CLAUDE_REVIEW}.jsonl",
        [
            {"type": "user", "promptId": "p0", "timestamp": "2026-12-06T04:59:00Z", "message": {"content": "起動の確認"}},
            {
                "type": "user",
                "promptId": "p1",
                "timestamp": "2026-12-06T05:00:00Z",
                "message": {"content": "入力:\nround: 1\n画面を確かめる"},
            },
            {
                "type": "assistant",
                "timestamp": "2026-12-06T05:00:05Z",
                "message": {"id": "m1", "usage": {"input_tokens": 3, "output_tokens": 1}},
            },
            {
                "type": "user",
                "promptId": "p1",
                "timestamp": "2026-12-06T05:00:06Z",
                "message": {"content": [{"type": "tool_result", "content": "ok"}]},
            },
            {
                "type": "user",
                "promptId": "p2",
                "timestamp": "2026-12-06T05:10:00Z",
                "message": {"content": "第2ラウンドの再レビューをお願いします。"},
            },
            {
                "type": "assistant",
                "timestamp": "2026-12-06T05:10:05Z",
                "message": {"id": "m2", "usage": {"input_tokens": 4, "output_tokens": 2}},
            },
        ],
    )
    supervisor = state / "process-loop" / "supervisor"
    supervisor.mkdir(parents=True)
    orchestrators = [{"generation": 1, "session_id": ORCHESTRATOR, "reason": "起動"}]
    (supervisor / "state.json").write_text(
        json.dumps({"supervisor_id": SUPERVISOR, "orchestrators": orchestrators}), encoding="utf-8"
    )
    (state / "process-loop" / "state.json").write_text(json.dumps({"scheduler_id": SCHEDULER}), encoding="utf-8")
    return {"state": state, "codex": codex, "claude": claude}


def _run(homes: dict[str, pathlib.Path], capsys: pytest.CaptureFixture[str], *args: str) -> dict[str, Any]:
    paths = ["--state-dir", str(homes["state"]), "--codex-home", str(homes["codex"]), "--claude-home", str(homes["claude"])]
    assert main([args[0], *paths, *args[1:]]) == 0
    return json.loads(capsys.readouterr().out)


def test_lane_splits_phases_and_maps_turns_to_starting_prompts(
    homes: dict[str, pathlib.Path], capsys: pytest.CaptureFixture[str]
) -> None:
    lane = _run(homes, capsys, "lane", "--agents-session-id", SUCCESSOR)["lanes"][0]
    assert lane["lane_sessions"] == [LANE, SUCCESSOR]
    assert lane["wis"] == [WI_1, WI_2]
    assert lane["delegated_sessions"] == 4
    stages = {name: value["total_tokens"] for name, value in lane["stages"].items()}
    assert stages == {
        "計画": 101,
        _LANE_REVIEW_SPAN: 51,
        "取り込み": 31,
        "実行レビュー": 11 + 21 + 5 + 8,
        "公開とCIの修正": 6,
        "UI/UXレビュー": 4 + 6,
    }
    rounds = {name: {key: value["total_tokens"] for key, value in items.items()} for name, items in lane["rounds"].items()}
    assert rounds == {"実行レビュー": {"1": 11, "2": 21 + 5 + 8}, "UI/UXレビュー": {"1": 4, "2": 6}}
    for name, items in rounds.items():
        assert sum(items.values()) == stages[name]
    assert lane["review_prompts"] == {
        "starts": 4,
        "rounds_from_text": 1,
        "rounds_inferred": 0,
        "followup_turns": 0,
        "steered": 1,
        "unmatched": 0,
        "turns_without_prompt": 1,
    }
    assert lane["roles"]["reader-fit-review"]["total_tokens"] == 8
    assert lane["stages"]["取り込み"]["rereads"] == {"count": 1, "utf8_bytes": len("本文".encode())}
    assert lane["review_reruns"]["starts"] == 4
    assert lane["review_reruns"]["unmatched"]["count"] == 2


def _adopt(state: pathlib.Path, conversation: str) -> str:
    columns = {"owner_root": SUPERVISOR, "owner_writer": "root.json", "cwd": "/", "plugin_root": "/"}
    with agents_db.connect(state) as connection:
        agent_id = agents_db.adopt(connection, conversation, caller={}, resume={}, row={"turn_seq": 1}, **columns)
        connection.execute("UPDATE agents SET resume=NULL")
    return agent_id


def test_lane_accepts_the_id_of_the_agent(homes: dict[str, pathlib.Path], capsys: pytest.CaptureFixture[str]) -> None:
    by_conversation = _run(homes, capsys, "lane", "--agents-session-id", SUCCESSOR)
    agent_id = _adopt(homes["state"], SUCCESSOR)
    assert _run(homes, capsys, "lane", "--agents-session-id", agent_id, "--agents-session-id", LANE) == by_conversation


@pytest.mark.parametrize("unknown", ["a2-00000000-0000-4000-8000-000000000000", "no-such-conversation"])
def test_lane_fails_for_an_id_without_records(
    homes: dict[str, pathlib.Path], capsys: pytest.CaptureFixture[str], unknown: str
) -> None:
    paths = ["--state-dir", str(homes["state"]), "--codex-home", str(homes["codex"]), "--claude-home", str(homes["claude"])]
    assert main(["lane", *paths, "--agents-session-id", LANE, "--agents-session-id", unknown]) == 2
    captured = capsys.readouterr()
    assert captured.out == "" and unknown in captured.err


def test_registry_prefers_the_record_of_the_runner_agent(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _register(tmp_path, "conversation", label="前の側")
    record = {
        "session_id": "conversation",
        "engine": "claude",
        "label": "続き",
        "launcher_session_id": "lane",
        "prompt": "依頼",
    }
    monkeypatch.setattr(records.peer_sessions, "launch_records", lambda _root: {"conversation": record})
    session = records.load_registry(tmp_path)["conversation"]
    assert (session.engine, session.label, session.launcher, session.prompts) == ("claude", "続き", "lane", ["依頼"])


def test_turn_inputs_replace_a_former_name_with_the_current_one() -> None:
    turns = records._turn_inputs(  # noqa: SLF001
        ["検証結果の返却原本: /v1.md\nround: 1", "round: 2", "検証結果のファイル: /v3.md\nround: 3"]
    )
    assert [turn.get("検証結果の返却原本") for turn in turns] == ["/v1.md", "/v1.md", None]
    assert turns[2]["検証結果のファイル"] == "/v3.md"


@pytest.mark.parametrize("name", ["検証結果の返却原本", "検証結果のファイル"])
def test_review_reruns_separate_repeats_rotations_and_required_starts(name: str) -> None:
    def start(session: str, turn: int, head: str, premise: str = "/v1.md", **extra: str) -> dict[str, Any]:
        inputs = {"対象HEAD": head, name: premise, **extra}
        tokens = {"input_tokens": 10, "output_tokens": 0, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}
        return {"lane": "L", "role": "exec-review", "session_id": session, "turn": turn, "inputs": inputs, "tokens": tokens}

    result = review_reruns(
        [
            start("s1", 1, HEAD_A),
            start("s1", 2, HEAD_A),
            start("s2", 1, HEAD_A),
            start("s2", 2, HEAD_A, "/v2.md"),
            start("s2", 3, HEAD_B, 対象HEAD引継ぎ="1"),
            start("s3", 1, "unknown"),
        ]
    )
    assert result["starts"] == 6
    assert (result["repeated_same_owner"]["count"], result["repeated_same_owner"]["total_tokens"]) == (1, 10)
    assert result["repeated_after_rotation"]["samples"] == ["s2#1"]
    assert result["required_same_head"]["count"] == 1
    assert result["unmatched"]["count"] == 2


@pytest.mark.parametrize("runner", [False, True])
def test_period_counts_launcher_sessions_modes_and_orchestrator_wakes(
    homes: dict[str, pathlib.Path], capsys: pytest.CaptureFixture[str], runner: bool
) -> None:
    if runner:
        agent_id = _adopt(homes["state"], ORCHESTRATOR)
        path = homes["state"] / "process-loop" / "supervisor" / "state.json"
        path.write_text(path.read_text(encoding="utf-8").replace(ORCHESTRATOR, agent_id), encoding="utf-8")
    result = _run(homes, capsys, "period", "--since", "2026-12-05T00:00:00+00:00", "--until", "2026-12-07T00:00:00+00:00")
    assert [lane["lane_sessions"] for lane in result["lanes"]] == [[LANE, SUCCESSOR]]
    assert result["lanes_without_integration_in_period"] == 1
    llm = result["modes"]["llm-orchestrator"]
    assert (llm["lanes"], llm["wis"]) == (1, 2)
    assert llm["stages"]["公開とCIの修正"]["total_tokens"] == 6 + 9
    orchestrators = llm["orchestrators"]
    assert (orchestrators["total_tokens"], orchestrators["wakes"]) == (31 + 11 + 7, 3)
    assert (orchestrators["first_turn_non_cache_upper"], orchestrators["first_turn_non_cache_lower"]) == (31, 22)
    assert llm["per_wi"]["オーケストレーター"]["total_tokens"] == round(49 / 2)
    assert sum(value["total_tokens"] for value in llm["rounds"]["実行レビュー"].values()) == 45
    assert (llm["roles"]["publication"]["total_tokens"], llm["roles"]["publication"]["turns"]) == (6 + 9, 2)
    assert (llm["roles"]["オーケストレーター"]["total_tokens"], llm["roles"]["オーケストレーター"]["turns"]) == (49, 3)
    assert llm["stages"]["オーケストレーター"]["seconds"] == orchestrators["seconds"]


def test_period_assigns_each_wi_once_and_splits_lanes_at_reported_integration(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state, codex, notes = tmp_path / "state", tmp_path / "codex", tmp_path / "notes"
    first, integrated, later, other = (f"30000000-0000-4000-8000-00000000000{number}" for number in (1, 2, 3, 4))
    prompt = f"入力:\n所有登録: /lanes/s/lane-05.json\nWI: {WI_1}\n"
    for session_id, hour in ((first, "10"), (integrated, "11"), (later, "13")):
        _register(state, session_id, task_role="exec.subagent.md", prompt=prompt, created_at=f"2026-12-06T{hour}:00:00+00:00")
        _rollout(codex, session_id, [_started(f"2026-12-06T{hour}:00:00Z"), _usage(f"2026-12-06T{hour}:00:10Z", 10, 11)])
    _rollout(
        codex,
        integrated,
        [
            _started("2026-12-06T11:00:00Z"),
            _usage("2026-12-06T11:00:10Z", 10, 11),
            _report("2026-12-06T12:00:00Z", "lane-05", "integrated"),
        ],
    )
    _register(state, other, task_role="exec.subagent.md", prompt=f"入力:\n所有登録: /lanes/s/lane-06.json\nWI: {WI_1}\n")
    _rollout(codex, other, [_started("2026-12-06T11:00:00Z"), _finalized("2026-12-06T11:50:00Z", "lane-06", [WI_1])])
    _wi(notes, WI_1, "adopted", "2026-12-06T20:58:00+09:00")
    _wi(notes, WI_2, "rejected", "2026-12-06T20:58:00+09:00")
    homes = {"state": state, "codex": codex, "claude": tmp_path / "claude"}
    result = _run(
        homes, capsys, "period", "--wi-dir", str(notes), "--since", "2026-12-06T00:00:00Z", "--until", "2026-12-07T00:00:00Z"
    )
    wis = {tuple(lane["lane_sessions"]): lane["wis"] for lane in result["lanes"]}
    assert wis == {(first, integrated): [], (other,): [WI_1]}
    assert [wi["name"] for wi in result["processed_wis_unassigned"]] == [WI_2]
    assert result["lanes_without_integration_in_period"] == 1
    assert result["modes"]["previous-orchestrator"]["wis"] == 1
    assert any("スーパーバイザーの記録" in warning for warning in result["warnings"])


def test_period_rejects_broken_supervisor_state(homes: dict[str, pathlib.Path], capsys: pytest.CaptureFixture[str]) -> None:
    (homes["state"] / "process-loop" / "supervisor" / "state.json").write_text("{", encoding="utf-8")
    paths = ["--state-dir", str(homes["state"]), "--codex-home", str(homes["codex"]), "--claude-home", str(homes["claude"])]
    assert main(["period", *paths, "--since", "2026-12-05T00:00:00Z", "--until", "2026-12-07T00:00:00Z"]) == 2
    assert "スーパーバイザーの記録（LLMのオーケストレーター）を読めない" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("role", "label", "expected"),
    [
        ("exec-review.subagent.md", "", "exec-review"),
        (None, "lane-20261206-201418-001-reader-fit-review", "reader-fit-review"),
        (None, "lane-02-exec-review", "exec-review"),
        (None, "dotfiles-定時公開", None),
    ],
)
def test_role_of_reads_task_role_or_lane_label(role: str | None, label: str, expected: str | None) -> None:
    assert role_of(role, label) == expected


def _at(hour: int) -> datetime.datetime:
    return datetime.datetime(2026, 12, 6, hour, tzinfo=datetime.UTC)


@pytest.mark.parametrize(
    ("hour", "with_markers", "with_reviews", "expected"),
    [
        (1, True, True, "計画"),
        (3, True, True, "実装・セルフレビュー"),
        (5, True, True, _LANE_REVIEW_SPAN),
        (8, True, True, "取り込み"),
        (3, True, False, "実装・セルフレビュー"),
        (8, True, False, "取り込み"),
        (3, False, True, "計画・実装・セルフレビュー"),
        (5, False, True, _LANE_REVIEW_SPAN),
        (7, False, True, "取り込み"),
        (3, False, False, "レーン担当（区切り不明）"),
    ],
)
def test_lane_phase_uses_reports_then_review_span(hour: int, with_markers: bool, with_reviews: bool, expected: str) -> None:
    markers = [(_at(2), "plan_ready"), (_at(7), "integration_ready")] if with_markers else []
    reviews = (_at(4), _at(6)) if with_reviews else None
    assert _lane_phase(_at(hour), markers, reviews) == expected


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("cat a.md", True),
        ("p=/x; sed -n '1,9p' \"$p/SKILL.md\"", True),
        ("git status && head -3 f", True),
        ("git status --short", False),
    ],
)
def test_is_read_finds_read_commands_in_compound_commands(command: str, expected: bool) -> None:
    assert _is_read(command) is expected


@pytest.mark.parametrize(
    ("prompt", "expected"),
    [
        ("実行レビュー第5回を依頼します。\n- 対象HEAD: " + HEAD_B, 5),
        ("第2ラウンドの再レビューをお願いします。固定HEAD 48e9e52", 2),
        ("第3ラウンドの固定HEADは ad04a738 です。", 3),
        ("再レビューせよ\n対象HEAD: " + HEAD_B, 0),
        ("第6回の対象HEADの訂正です。統合候補は 82b6a339 に進みました。", None),
        ("ラウンド3の起動後、検証でtextlintの警告が出ました", None),
        ("指摘を採用します。", None),
        ("ラウンド2 として再判定してください（対象HEADは同じ 2daeac0d8）。", 2),
        ("ラウンド3 の依頼（lane-10）です。範囲は指摘1の修正だけです。", 3),
        ("別単位の実行レビューの依頼です（lane-10）。CI修正の commit ab7a2ac37 です。", 0),
        ("ラウンド5（同じ契約の追加分）: 取り込み済みの 25bdfe854 を確かめてください。", 5),
    ],
)
def test_requested_round_reads_rereview_requests_without_round_line(prompt: str, expected: int | None) -> None:
    inputs = _turn_inputs([FIRST_PROMPT, prompt])[1]
    assert _requested_round(prompt, inputs, _turn_inputs([FIRST_PROMPT])[0]) == expected


def test_read_paths_treats_ranges_of_the_same_file_as_one_document() -> None:
    first = _read_paths(json.dumps({"file_path": "/a/SKILL.md", "offset": 1}))
    assert first & _read_paths(json.dumps({"file_path": "/a/SKILL.md", "offset": 80}))
    assert _read_paths("sed -n '1,9p' docs/a.md") & _read_paths("cat docs/a.md")
    assert not (_read_paths('cat "$(ls -t a*.md | head -1)"') & _read_paths('cat "$(git rev-parse HEAD)"'))
    assert not (_read_paths('head -n "$((N+1))" x.py') & _read_paths('head -c "$((N+1))" y.py'))


def test_period_warns_about_pruned_generations_and_missing_records(
    homes: dict[str, pathlib.Path], capsys: pytest.CaptureFixture[str]
) -> None:
    period = ("period", "--since", "2026-12-05T00:00:00+00:00", "--until", "2026-12-07T00:00:00+00:00")
    (homes["state"] / "process-loop" / "state.json").unlink()
    supervisor = homes["state"] / "process-loop" / "supervisor" / "state.json"
    value = json.loads(supervisor.read_text(encoding="utf-8"))
    pruned_until = datetime.datetime(2026, 12, 6, tzinfo=datetime.UTC).timestamp()
    supervisor.write_text(json.dumps({**value, "orchestrators_pruned_until": pruned_until}), encoding="utf-8")
    pruned = _run(homes, capsys, *period)["warnings"]
    assert any("保持期間" in warning for warning in pruned)
    assert not any("常駐スケジューラーの記録" in warning for warning in pruned)
    later = _run(homes, capsys, "period", "--since", "2026-12-06T00:00:00+00:00", "--until", "2026-12-07T00:00:00+00:00")
    assert not any("保持期間" in warning for warning in later["warnings"])
    supervisor.unlink()
    assert any("常駐スケジューラーの記録" in warning for warning in _run(homes, capsys, *period)["warnings"])


def test_period_price_separates_adoptions_and_includes_unfinished(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state, codex, notes = tmp_path / "state", tmp_path / "codex", tmp_path / "notes"
    homes = {"state": state, "codex": codex, "claude": tmp_path / "claude"}
    at = "2026-12-06T12:00:00Z"
    for sid in (LANE, OTHER_LANE):
        _register(state, sid, task_role="exec.subagent.md")
    _wi(notes, WI_1, "adopted", at)
    _wi(notes, WI_2, "rejected", at)
    model = {"type": "turn_context", "payload": {"model": "gpt-5.6-sol"}, "timestamp": at}
    _rollout(
        codex,
        LANE,
        [
            _started(at),
            model,
            _usage(at, 10, 11),
            _usage(at, 10, 11),
            {"timestamp": at, "type": "compacted"},
            _finalized(at, "lane-05", [WI_1, WI_2]),
        ],
    )

    def report():
        return _run(
            homes,
            capsys,
            "period",
            "--wi-dir",
            str(notes),
            "--since",
            "2026-12-06T00:00:00Z",
            "--until",
            "2026-12-07T00:00:00Z",
        )

    _rollout(codex, OTHER_LANE, [_started(at), _usage(at, 10, 11)])
    assert report()["api_cost"]["total_usd"] is None
    _rollout(codex, OTHER_LANE, [_started(at), model, _usage(at, 10, 11)])
    result = report()
    assert result["modes"]["previous-orchestrator"]["wis"] == 2
    api = result["api_cost"]
    assert api["adopted"] == 1 and api["responses"] == 2
    assert api["usd_per_adopted"] == pytest.approx(160 / 1_000_000)
    assert api["lane_conversations"][LANE]["mean_context_tokens"] == 10
    assert api["lane_conversations"][LANE]["compactions"]["unknown"] == 1
    _wi(notes, WI_1, "rejected", at)
    assert report()["api_cost"]["usd_per_adopted"] is None


def test_period_prices_cache_lifetimes_and_compaction_positions(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state, claude = tmp_path / "state", tmp_path / "claude"
    homes = {"state": state, "codex": tmp_path / "codex", "claude": claude}
    at = "2026-12-06T12:00:00Z"
    _register(state, LANE, task_role="exec.subagent.md", engine="claude")
    path = claude / "projects" / "p" / f"{LANE}.jsonl"
    model = "claude-sonnet-5"

    def report(read: int, short: int, long: int):
        usage = {
            "input_tokens": 10,
            "output_tokens": 1,
            "cache_read_input_tokens": read,
            "cache_creation_input_tokens": short + long,
            "cache_creation": {"ephemeral_5m_input_tokens": short, "ephemeral_1h_input_tokens": long},
        }
        event = {"type": "assistant", "timestamp": at, "message": {"id": "response", "model": model, "usage": usage}}
        write_jsonl(
            path,
            [
                event,
                event,
                *[
                    {"timestamp": at, "type": "system", "subtype": "compact_boundary", "compactMetadata": {"trigger": trigger}}
                    for trigger in ("auto", "manual")
                ],
            ],
        )
        write_jsonl(path.parent / LANE / "subagents" / "agent-a.jsonl", [event])
        return _run(homes, capsys, "period", "--since", "2026-12-06T00:00:00Z", "--until", "2026-12-07T00:00:00Z")["api_cost"]

    before = report(100, 0, 0)
    after = report(50, 30, 10)
    assert after["responses"] == 1
    assert after["total_usd"] > before["total_usd"]
    assert after["by_model"][model]["write_5m"] == 30
    assert after["by_model"][model]["write_1h_or_default"] == 10
    assert after["total_usd"] == pytest.approx((20 + 10 + 10 + 75 + 40) / 1_000_000)
    lane = after["lane_conversations"][LANE]
    assert lane["mean_context_tokens"] == 100
    assert lane["compactions"] == {"auto": 1, "manual": 1, "unknown": 0}
    assert lane["positions"]["auto"][0]["line"] == 3
    assert lane["positions"]["manual"][0]["line"] == 4


@pytest.mark.parametrize("nested", [False, True])
def test_claude_partial_usage(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], nested: bool) -> None:
    homes = {name: tmp_path / name for name in ("state", "claude", "codex")}
    _register(homes["state"], LANE, task_role="exec.subagent.md", engine="claude")
    parent = homes["claude"] / "projects" / "p" / f"{LANE}.jsonl"
    child = parent.parent / LANE / "subagents" / "agent-a.jsonl"
    at = "2026-12-06T12:00:00Z"
    base = {"type": "assistant", "timestamp": at}
    usage = {"input_tokens": 10, "output_tokens": 1}
    first = {"id": "first", "model": "claude-sonnet-5"}
    measured = {**base, "message": {**first, "usage": usage}}
    second = {**first, "id": "second"}

    def report(message: dict[str, Any]):
        extra = {**base, "message": message}
        write_jsonl(parent, [measured] if nested else [extra, measured])
        write_jsonl(child, [extra, measured] if nested else [measured])
        return _run(homes, capsys, "period", "--since", at, "--until", "2026-12-07T00:00:00Z")["api_cost"]

    partial = report(second)
    assert partial["missing_sessions"] == [LANE]
    assert partial["responses"] == 2 and partial["unmeasured_responses"] == 1
    assert partial["total_usd"] is None
    assert partial["known_usd"] == pytest.approx(30e-6)
    assert report(first)["total_usd"] == pytest.approx(30e-6)
    assert report({**second, "usage": usage})["total_usd"] == pytest.approx(60e-6)


def test_adoption_before_integration_boundary(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    homes = {name: tmp_path / name for name in ("state", "claude", "codex")}
    notes = tmp_path / "notes"
    at = "2026-12-06T23:59:59Z"
    after = "2026-12-07T00:00:05Z"
    for sid, name, end in [(LANE, WI_1, at), (OTHER_LANE, WI_2, after)]:
        _register(homes["state"], sid, task_role="exec.subagent.md")
        _wi(notes, name, "adopted", at)
        model = {"timestamp": at, "type": "turn_context", "payload": {"model": "gpt-5.6-sol"}}
        _rollout(homes["codex"], sid, [model, _usage(at, 10, 11), _finalized(end, sid, [name])])

    def report(until: str = "2026-12-07T00:00:00Z"):
        return _run(homes, capsys, "period", "--wi-dir", str(notes), "--since", at, "--until", until)

    for result, size in [(report(), 1), (report("2026-12-07T00:00:06Z"), 2)]:
        assert result["modes"]["previous-orchestrator"]["wis"] == size
        assert result["api_cost"]["adopted"] == 2
        assert result["api_cost"]["usd_per_adopted"] == pytest.approx(80e-6)
    _wi(notes, "20261206-000000-003.md", "adopted", at)
    api = report()["api_cost"]
    assert api["adopted_wis"] == [WI_1, WI_2]
    assert api["usd_per_adopted"] is None


def _epoch(day: int, hour: float) -> float:
    return datetime.datetime(2026, 12, day, tzinfo=datetime.UTC).timestamp() + hour * 3600


def _observe(state: pathlib.Path, engine: str, window_id: str, points: list[tuple[float, float, float]]) -> None:
    state.mkdir(parents=True, exist_ok=True)
    identity = json.dumps([engine, "acct", window_id, "all"])
    with contextlib.closing(sqlite3.connect(state / "usage-observations.sqlite3")) as db, db:
        for command in usage_observation._SCHEMA.split(";"):
            if command.strip():
                db.execute(command)
        first = db.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM history").fetchone()[0]
        for seq, (stamp, resets_at, used) in enumerate(points, first):
            window = {
                "engine": engine,
                "account": "acct",
                "window_id": window_id,
                "scope": "all",
                "contract": "pro",
                "duration_seconds": 604800.0,
                "resets_at": resets_at,
                "used_percent": used,
                "observed_at": stamp,
            }
            db.execute(
                "INSERT INTO history VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (seq, identity, engine, stamp, 1, seq, None, json.dumps({"window": window})),
            )


def test_weekly_quota_counts_each_percent_once(tmp_path: pathlib.Path) -> None:
    reset = _epoch(13, 0)
    gemini = [(0, 10.0), (1, 10.0), (2, 14.0), (3, 13.0), (4, 14.0), (5, 13.5), (6, 20.0)]
    _observe(tmp_path, "agy", "gemini-weekly", [(_epoch(6, hour), reset, used) for hour, used in gemini])
    _observe(tmp_path, "claude", "weekly_all", [(_epoch(6, 1), reset, 61.0), (_epoch(6, 6), reset, 80.0)])
    _observe(tmp_path, "claude", "seven_day", [(_epoch(6, 5), reset, 76.0), (_epoch(6, 6), reset, 80.0)])
    _observe(tmp_path, "codex", "codex:primary", [(_epoch(6, 1), reset, 90.0), (_epoch(6, 6), reset + 604800, 5.0)])
    day = [datetime.datetime(2026, 12, day, tzinfo=datetime.UTC) for day in (6, 7)]
    assert weekly_quota_percent_used(tmp_path, day[0], day[1], []) == {"agy:gemini": 10.0, "claude": 19.0, "codex": 5.0}


def test_weekly_quota_counts_consumption_on_both_sides_of_recovery(tmp_path: pathlib.Path) -> None:
    reset = _epoch(13, 0)
    _observe(tmp_path, "claude", "weekly_all", [(_epoch(6, h), reset, used) for h, used in enumerate((97.0, 99.0, 0.0, 2.0))])
    _observe(tmp_path, "claude", "seven_day", [(_epoch(6, h), reset, used) for h, used in enumerate((97.0, 98.0, 98.0, 2.0))])
    day = [datetime.datetime(2026, 12, day, tzinfo=datetime.UTC) for day in (6, 7)]
    assert weekly_quota_percent_used(tmp_path, day[0], day[1], []) == {"claude": 4.0}


def test_weekly_quota_counts_only_values_observed_in_the_period(tmp_path: pathlib.Path) -> None:
    reset = _epoch(13, 0)
    _observe(tmp_path, "claude", "weekly_all", [(_epoch(6, hour), reset, used) for hour, used in ((0, 10.0), (5.9, 20.0))])
    _observe(tmp_path, "claude", "weekly_all", [(_epoch(6, 6.4), reset, 21.0), (_epoch(6, 7), reset, 22.0)])
    period = [datetime.datetime(2026, 12, 6, hour, tzinfo=datetime.UTC) for hour in (6, 9)]
    assert weekly_quota_percent_used(tmp_path, period[0], period[1], []) == {"claude": 1.0}

    with contextlib.closing(sqlite3.connect(tmp_path / "usage-observations.sqlite3")) as db, db:
        db.execute("UPDATE history SET payload=json_set(payload, '$.last_observed_at', ?) WHERE seq=2", (_epoch(6, 6.2),))
    assert weekly_quota_percent_used(tmp_path, period[0], period[1], []) == {"claude": 2.0}


def test_weekly_quota_of_the_merged_history_equals_every_observation(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reset = _epoch(13, 0)
    points = [(_epoch(6, step / 12), reset, 10.0 + (step + step % 3) // 9) for step in range(120)]
    _observe(tmp_path / "raw", "claude", "weekly_all", points)
    monkeypatch.setattr(usage_observation, "state_dir", lambda: tmp_path / "merged")
    monkeypatch.setattr(usage_observation.time, "time", lambda: points[-1][0])
    usage_observation.observe(
        [
            usage_observation.QuotaWindow(
                "claude", "acct", "weekly_all", used, resets_at, stamp, contract="pro", duration_seconds=604800.0
            )
            for stamp, resets_at, used in points
        ]
    )
    period = [datetime.datetime(2026, 12, 6, hour, tzinfo=datetime.UTC) for hour in (2, 8)]
    merged, raw = (weekly_quota_percent_used(tmp_path / name, period[0], period[1], []) for name in ("merged", "raw"))
    assert merged == raw == {"claude": 8.0}


def test_antigravity_quota_for_costs_and_responses() -> None:
    since = datetime.datetime(2026, 12, 6, tzinfo=datetime.UTC)
    until = since + datetime.timedelta(hours=3)
    api = {
        "adopted": None,
        "known_usd": 10,
        "by_model": {
            "claude-opus-5-xhigh": {"known_usd": 1, "responses": 2},
            "claude-sonnet-5-max": {"known_usd": 2, "responses": 3},
            "helium": {"known_usd": 3, "responses": 4},
            "claude-opus-5": {"known_usd": 4, "responses": 5},
        },
    }
    models = quota_efficiency(None, since, until, api, [])["by_model"]
    assert {name: (row["quota_bucket"], row["responses"]) for name, row in models.items()} == {
        "claude-opus-5-xhigh": ("agy:3p", 2),
        "claude-sonnet-5-max": ("agy:3p", 3),
        "helium": ("agy:gemini", 4),
        "claude-opus-5": ("claude", 5),
    }
    assert place_summary(api, {}, "host", since, until)["usd_by_quota"] == {"agy:3p": 3, "agy:gemini": 3, "claude": 4}


def test_quota_efficiency_reports_model_quota(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    homes = {name: tmp_path / name for name in ("state", "claude", "codex")}
    notes = tmp_path / "notes"
    since = "2026-12-06T00:00:00Z"
    until = "2026-12-06T06:00:00Z"
    at_1 = "2026-12-06T01:00:00Z"
    at_2 = "2026-12-06T04:00:00Z"
    _register(homes["state"], LANE, task_role="exec.subagent.md")
    _wi(notes, WI_1, "adopted", at_2)
    _wi(notes, WI_2, "adopted", at_2)
    model = {"timestamp": at_1, "type": "turn_context", "payload": {"model": "gpt-6.3-astra"}}
    _rollout(
        homes["codex"],
        LANE,
        [
            model,
            _usage(at_1, 10, 11),
            _finalized(at_2, LANE, [WI_1]),
        ],
    )
    reset = _epoch(13, 0)
    _observe(
        homes["state"],
        "codex",
        "codex:primary",
        [(_epoch(6, 0.5), reset, 10.0), (_epoch(6, 3), reset + 2.0, 12.0), (_epoch(6, 5.5), reset + 1.0, 12.0)],
    )
    flags = ["period", "--wi-dir", str(notes), "--since", since, "--until", until]
    partial = _run(homes, capsys, *flags)
    assert any("週枠の観測履歴" in warning for warning in partial["warnings"])
    missing = partial["quota_efficiency"]
    assert missing["weekly_quota_percent_used"] == {}
    assert missing["by_model"]["gpt-6.3-astra"]["estimated_weekly_percent_used"] is None
    assert missing["by_model"]["gpt-6.3-astra"]["adopted_per_weekly_percent"] is None
    paths = ["--state-dir", str(homes["state"]), "--codex-home", str(homes["codex"]), "--claude-home", str(homes["claude"])]
    assert main([*flags, *paths, "--table"]) == 0
    table = capsys.readouterr()
    assert "週枠の観測履歴" in table.err
    assert "| codex | 不明 |" in table.out
    assert "採用: 2件" in table.out
    _observe(homes["state"], "codex", "codex:primary", [(_epoch(6, 0), reset, 10.0)])
    result = _run(homes, capsys, *flags)
    assert not any("週枠の観測履歴" in warning for warning in result["warnings"])
    assert result["api_cost"] == partial["api_cost"]
    qe = result["quota_efficiency"]
    assert result["api_cost"]["unassigned_adoptions"] == [WI_2]
    assert qe["adopted"] == result["api_cost"]["methods"]["by_method"]["exec"]["adopted"] == 2
    assert qe["adopted_per_3h"] == pytest.approx(1.0)
    assert qe["weekly_quota_percent_used"] == {"codex": 2.0}
    assert qe["by_model"]["gpt-6.3-astra"]["adopted_per_weekly_percent"] == pytest.approx(1.0)


@pytest.mark.parametrize("hour", [1, 5, 7])
def test_period_table_matches_full_history(
    homes: dict[str, pathlib.Path], capsys: pytest.CaptureFixture[str], hour: int
) -> None:
    from wi_stage_costs_period import cost_table

    start = f"2026-12-06T{hour:02}:00:00Z"
    end = "2026-12-06T08:00:00Z"
    flags = ["--since", start, "--until", end]
    full = _run(homes, capsys, "period", *flags)
    paths = ["--state-dir", str(homes["state"]), "--codex-home", str(homes["codex"]), "--claude-home", str(homes["claude"])]
    assert main(["period", *paths, *flags, "--table"]) == 0
    expected = cost_table(
        full["api_cost"],
        full["quota_efficiency"]["weekly_quota_percent_used"],
        datetime.datetime.fromisoformat(start),
        datetime.datetime.fromisoformat(end),
    )
    assert capsys.readouterr().out == expected + "\n"


def test_table_parallel_lanes_match_serial_with_missing_records(
    homes: dict[str, pathlib.Path], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import os

    for number in range(32):
        sid = f"30000000-0000-4000-8000-{number:012d}"
        _register(homes["state"], sid, task_role="exec.subagent.md", launcher_session_id=SUPERVISOR)
        if number % 2:
            _rollout(homes["codex"], sid, [_usage("2026-12-06T02:00:00Z", number, number + 1)])
    paths = ["--state-dir", str(homes["state"]), "--codex-home", str(homes["codex"]), "--claude-home", str(homes["claude"])]
    args = ["period", *paths, "--since", "2026-12-06T01:00:00Z", "--until", "2026-12-06T08:00:00Z", "--table"]
    monkeypatch.setattr(os, "process_cpu_count", lambda: 1)
    assert main(args) == 0
    serial = capsys.readouterr()
    read = records.read_usage

    def read_other(session_id: str, sources: records._RecordSources) -> records._Usage:
        assert session_id not in sources.lanes
        return read(session_id, sources)

    shutil.rmtree(homes["state"] / "session-review")
    monkeypatch.setattr(os, "process_cpu_count", lambda: 2)
    monkeypatch.setattr(records, "read_usage", read_other)
    assert main(args) == 0
    assert capsys.readouterr() == serial


def test_lane_event_lists_only_wis_settled_by_that_integration() -> None:
    treatments = {"a.md": "adopt", "b.md": "done", "c.md": "return", "d.md": "continue", "e.md": "reject"}
    rows = [{"name": name, "treatment": treatment} for name, treatment in treatments.items()]
    value = {"phase": "finalized", "record_path": "/lanes/lane-01.json", "new_head": "a", "input": {"wis": rows}}
    [event], _markers = records._lane_events(None, json.dumps(value))  # noqa: SLF001
    assert event["wis"] == ["a.md", "c.md", "e.md"]


def test_period_keeps_registration_loss_distinct_from_unreadable_sessions(homes, capsys, monkeypatch):
    period = ("period", "--since", "2026-12-05T00:00:00Z", "--until", "2026-12-07T00:00:00Z")
    sweep = homes["state"] / "sweeps" / "session-end.json"
    sweep.parent.mkdir()
    cutoff = datetime.datetime(2026, 12, 12, tzinfo=datetime.UTC).timestamp()
    sweep.write_text(json.dumps({"started": cutoff}), encoding="utf-8")
    assert not _run(homes, capsys, *period)["api_cost"]["registration_gap"]
    load = wi_stage_costs.load_registry

    def during_sweep(state):
        sweep.write_text(json.dumps({"started": cutoff + 1}), encoding="utf-8")
        return load(state)

    monkeypatch.setattr(wi_stage_costs, "load_registry", during_sweep)
    result = _run(homes, capsys, *period)
    api = result["api_cost"]
    assert api["registration_gap"] and api["total_usd"] is None and api["usd_per_adopted"] is None
    assert api["methods"]["weekly_forecast_usd"] is None
    assert any("担当の登録" in warning for warning in result["warnings"])
    assert _run(homes, capsys, *period, "--summary")["registration_gap"]


def test_detail_keeps_the_previous_lane_and_its_reviews_before_the_period(
    homes: dict[str, pathlib.Path], capsys: pytest.CaptureFixture[str]
) -> None:
    result = _run(homes, capsys, "period", "--since", "2026-12-06T03:30:00Z", "--until", "2026-12-06T06:00:00Z")
    lane = result["lanes"][0]
    assert lane["lane_sessions"] == [LANE, SUCCESSOR]
    assert lane["stages"]["計画"] == 101
    assert lane["rounds"]["実行レビュー"] == {"1": 11, "2": 34}
