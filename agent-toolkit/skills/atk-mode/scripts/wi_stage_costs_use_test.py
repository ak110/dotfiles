from __future__ import annotations

import json
import pathlib
from typing import Any

import pytest
from agent_toolkit._agents_server import launch_requests_inputs
from agent_toolkit._common import model_pricing, startup_documents, task_documents
from agent_toolkit._common import session_layout as shared_layout
from agent_toolkit._testing.session_evidence_support import write_jsonl
from wi_stage_costs_test import LANE, ORCHESTRATOR, OTHER_LANE, SUPERVISOR, _register, _rollout, _run, _said, _started
from wi_stage_costs_use import BASE, DOCUMENT, HELP, OUTPUT, TOOL, UNSPLIT, USES, WAIT, _call, split_use

M = 1_000_000
BODY = "x" * 4 * M
SKILL = "/p/skills/a/SKILL.md"


def _at(minute: int) -> str:
    return f"2026-12-06T12:{minute:02}:00Z"


def _claude(minute: int, *blocks: dict[str, Any], read: int = 0, fresh: int = 0, output: int = 0) -> dict[str, Any]:
    usage = {"input_tokens": fresh, "cache_read_input_tokens": read, "output_tokens": output}
    message = {"id": f"m{minute}", "model": "claude-sonnet-5", "usage": usage, "content": list(blocks)}
    return {"type": "assistant", "timestamp": _at(minute), "message": message}


def _use(ident: str, name: str, **tool_input: Any) -> dict[str, Any]:
    return {"type": "tool_use", "id": ident, "name": name, "input": tool_input}


def _result(minute: int, ident: str, text: str) -> dict[str, Any]:
    block = {"type": "tool_result", "tool_use_id": ident, "content": text}
    return {"type": "user", "timestamp": _at(minute), "message": {"role": "user", "content": [block]}}


def _codex(minute: int, total: int, *, cached: int = 0, fresh: int = 0, output: int = 0) -> dict[str, Any]:
    last = {"input_tokens": cached + fresh, "cached_input_tokens": cached, "output_tokens": output}
    info = {"last_token_usage": last, "total_token_usage": {"total_tokens": total}}
    return {"timestamp": _at(minute), "type": "event_msg", "payload": {"type": "token_count", "info": info}}


def _cell(minute: int, ident: str, source: str, text: str) -> list[dict[str, Any]]:
    call = {"type": "custom_tool_call", "name": "exec", "call_id": ident, "input": source}
    output = {"type": "custom_tool_call_output", "call_id": ident, "output": text}
    return [{"timestamp": _at(minute), "type": "response_item", "payload": payload} for payload in (call, output)]


def _agy(step: int, kind: str, **fields: Any) -> dict[str, Any]:
    source = "USER_EXPLICIT" if kind == "USER_INPUT" else "MODEL"
    return {"step_index": step, "source": source, "type": kind, "created_at": _at(step), **fields}


def _planner(step: int, *calls: tuple[str, dict[str, Any]], read: int, fresh: int, output: int = 0) -> dict[str, Any]:
    usage = {"input_tokens": fresh, "cache_read_tokens": read, "output_tokens": output}
    tool_calls = [{"name": name, "args": args} for name, args in calls]
    return _agy(step, "PLANNER_RESPONSE", model="gemini-4-neon", tool_calls=tool_calls, **usage)


def _uses(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], **records: list[dict[str, Any]]) -> dict[str, Any]:
    homes = {name: tmp_path / name for name in ("state", "codex", "claude")}
    supervisor = homes["state"] / "process-loop" / "supervisor" / "state.json"
    supervisor.parent.mkdir(parents=True)
    supervisor.write_text(
        json.dumps({"supervisor_id": SUPERVISOR, "orchestrators": [{"session_id": ORCHESTRATOR}]}), encoding="utf-8"
    )
    write_jsonl(homes["claude"] / "projects" / "p" / f"{ORCHESTRATOR}.jsonl", records.get("claude", []))
    for engine, session_id in (("codex", LANE), ("agy", OTHER_LANE)):
        if engine in records:
            role = "exec.subagent.md" if engine == "codex" else "exec-review.subagent.md"
            _register(homes["state"], session_id, engine=engine, task_role=role, launcher_session_id=ORCHESTRATOR)
    if "codex" in records:
        _rollout(homes["codex"], LANE, records["codex"])
    if "agy" in records:
        path = shared_layout.session_log_path(ORCHESTRATOR, OTHER_LANE, homes["state"], engine="agy")
        path.parent.mkdir(parents=True, exist_ok=True)
        write_jsonl(path, records["agy"])
    period = ("--since", "2026-12-06T00:00:00Z", "--until", "2026-12-07T00:00:00Z")
    return _run(homes, capsys, "period", *period)["api_cost"]


def _of(api: dict[str, Any], engine: str) -> dict[str, float]:
    return {use: row[engine] for use, row in api["known_usd_by_use"].items() if row.get(engine, 0) > 1e-9}


def _conversations() -> dict[str, list[dict[str, Any]]]:
    model = {"type": "turn_context", "payload": {"model": "gpt-5.6-sol"}, "timestamp": _at(0)}
    return {
        "claude": [
            {"type": "user", "timestamp": _at(0), "message": {"role": "user", "content": "始める"}},
            _claude(1, _use("a", "Read", file_path=SKILL), fresh=M),
            _result(2, "a", BODY),
            _claude(3, _use("b", "Bash", command="sleep 60; atk wi process-loop status"), read=M, fresh=M, output=M),
            _result(4, "b", "止まっている"),
            _claude(5, _use("c", "Bash", command="atk wi --help"), read=3 * M),
            _result(6, "c", BODY),
            _claude(7, read=3 * M, fresh=M),
        ],
        "codex": [
            _started(_at(0)),
            model,
            _said(_at(0), "始める"),
            *_cell(1, "a", f"text(await tools.exec_command({{cmd:`cat {SKILL}`}}))", BODY),
            _codex(2, 1, fresh=M),
            *_cell(3, "b", 'text(await tools.write_stdin({session_id:1,chars:"",yield_time_ms:1000}))', BODY),
            _codex(4, 2, cached=M, fresh=M),
            _codex(5, 3, cached=2 * M, fresh=M),
        ],
        "agy": [
            _agy(0, "USER_INPUT", content="始める"),
            _planner(1, ("view_file", {"AbsolutePath": SKILL}), read=0, fresh=M),
            _agy(2, "GENERIC", content=BODY),
            _planner(3, ("manage_task", {"Action": '"status"'}), read=M, fresh=M),
            _agy(4, "GENERIC", content=BODY),
            _planner(5, read=2 * M, fresh=M, output=M),
        ],
    }


def test_the_uses_add_up_to_the_roles_for_each_engine(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    api = _uses(tmp_path, capsys, **_conversations())
    engines = {"claude": "オーケストレーター", "codex": "exec", "agy": "exec-review"}
    assert set(api["known_usd_by_role"]) == set(engines.values())
    for engine, role in engines.items():
        assert api["known_usd_by_role"][role] > 0
        assert sum(_of(api, engine).values()) == pytest.approx(api["known_usd_by_role"][role])
    assert list(api["known_usd_by_use"]) == list(USES)
    assert sum(api["known_usd_by_document"].values()) == pytest.approx(sum(api["known_usd_by_use"][DOCUMENT].values()))


def test_each_engine_puts_a_read_and_its_rereads_in_one_use(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    api = _uses(tmp_path, capsys, **_conversations())

    def rates(model: str) -> tuple[float, float, float]:
        price = model_pricing.MODEL_PRICES[model]
        fresh, _, read, output = price.long_rates or price.rates
        return fresh, read, output

    fresh, read, output = rates("claude-sonnet-5")
    assert _of(api, "claude") == pytest.approx(
        {
            BASE: fresh + 2 * read,
            WAIT: fresh + read + output,
            DOCUMENT: 2 * read,
            OUTPUT: 2 * read,
            HELP: fresh,
        },
        abs=1e-3,
    )
    fresh, read, output = rates("gpt-5.6-sol")
    assert _of(api, "codex") == pytest.approx({BASE: fresh + read, WAIT: fresh + read, DOCUMENT: read, TOOL: fresh})
    fresh, read, output = rates("gemini-4-neon")
    assert _of(api, "agy") == pytest.approx(
        {BASE: fresh + read, WAIT: fresh + read, DOCUMENT: read, TOOL: fresh, OUTPUT: output}
    )


def test_a_compaction_drops_everything_but_the_base(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    boundary = {"type": "system", "subtype": "compact_boundary", "timestamp": _at(3)}
    api = _uses(
        tmp_path,
        capsys,
        claude=[
            _claude(1, _use("a", "Read", file_path=SKILL), fresh=M),
            _result(2, "a", BODY),
            boundary,
            _claude(4, fresh=2 * M),
        ],
    )
    uses = _of(api, "claude")
    assert uses[UNSPLIT] == pytest.approx(uses[BASE] / 2), "要約は区分を決められない"
    assert DOCUMENT not in uses


def test_a_result_delivered_later_keeps_the_use_of_its_call(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    event = f'<event nonce="n" kind="repl-eval" at="t" eval="7" ms="1" status="settled">\n{BODY}</event>'
    api = _uses(
        tmp_path,
        capsys,
        claude=[
            _claude(1, _use("a", "REPL", code=f"await $`cat {SKILL}`"), fresh=M),
            _result(2, "a", "(dispatched #7)"),
            _claude(3, _use("b", "Poll"), read=M),
            _result(4, "b", event),
            _claude(5, read=M, fresh=M),
        ],
    )
    uses = _of(api, "claude")
    assert uses[DOCUMENT] == pytest.approx(uses[BASE], rel=0.2)
    assert uses.get(TOOL, 0) < uses[DOCUMENT] / 1000


@pytest.mark.parametrize(
    ("name", "tool_input", "expected"),
    [
        ("Bash", {"command": "cd /r && cat .claude/skills/a/references/b.md | head -40"}, ({DOCUMENT}, False)),
        ("Bash", {"command": "sed -n '/^## /,$p' \"$P/AGENTS.md\""}, ({DOCUMENT}, False)),
        ("Bash", {"command": "for f in skills/a/SKILL.md skills/b/SKILL.md; do cat $f; done"}, ({DOCUMENT}, False)),
        ("Bash", {"command": "cat > skills/a/SKILL.md <<'E'\nx\nE"}, ({TOOL}, False)),
        ("Bash", {"command": "cat docs/a.md src/b.py"}, ({TOOL}, False)),
        ("Bash", {"command": "cat skills/a/SKILL.md; git log -3"}, ({DOCUMENT, TOOL}, False)),
        ("Bash", {"command": "uv run x --help 2>&1 | head"}, ({HELP}, False)),
        ("Bash", {"command": "'/p/scripts/atk' agents wait"}, ({TOOL}, True)),
        ("Bash", {"command": "until grep -q done x.log; do sleep 5; done; tail -3 /t/tasks/a.output"}, ({TOOL}, True)),
        ("Bash", {"command": "sleep 5; uv run pytest"}, ({TOOL}, False)),
        ("Bash", {"command": "tail -3 /t/tasks/a.output"}, ({TOOL}, False)),
        ("Skill", {"skill": "a"}, ({DOCUMENT}, False)),
        ("mcp__plugin_agent-toolkit_agents_server__list", {}, ({TOOL}, True)),
        ("mcp__plugin_agent-toolkit_agents_server__start", {}, ({TOOL}, False)),
        ("write_stdin", {"session_id": 1, "chars": "y\n"}, ({TOOL}, False)),
        ("exec", {"input": 'await tools.write_stdin({session_id:1,chars:"y"})'}, ({TOOL}, False)),
        ("exec", {"input": 'tools.write_stdin({chars:""});tools.exec_command({cmd:"git diff"})'}, ({TOOL}, False)),
        ("exec", {"input": "['skills/a/SKILL.md'].map(p=>tools.exec_command({cmd:`cat '${p}'`}))"}, ({DOCUMENT}, False)),
        ("REPL", {"code": "await file(R+'/skills/a/SKILL.md').text()"}, ({DOCUMENT}, False)),
        ("REPL", {"code": "await file(`${R}/skills/a/${name}.md`).text()"}, ({DOCUMENT}, False)),
        ("REPL", {"code": "const d='/t/a.md'; await file(d).text(); say('skills/a/SKILL.md を直した')"}, ({TOOL}, False)),
        ("REPL", {"code": "await file(R + '/src/a.py').text()"}, ({TOOL}, False)),
        (
            "REPL",
            {"code": "[await file(R+'/skills/a/SKILL.md').text(), await file(R+'/a.py').text()]"},
            ({DOCUMENT, TOOL}, False),
        ),
        (
            "REPL",
            {"code": "await Promise.all(['skills/a/SKILL.md','rules/b.md'].map(f=>file(D+'/'+f).text()))"},
            ({DOCUMENT}, False),
        ),
        ("manage_task", {"Action": "kill"}, ({TOOL}, False)),
    ],
)
def test_a_call_is_named_by_what_it_brings(name: str, tool_input: dict[str, Any], expected: tuple[set[str], bool]) -> None:
    uses, waits = _call(name, tool_input)
    assert ({split_use(use)[0] for use in uses}, waits) == expected


@pytest.mark.parametrize(
    ("name", "tool_input", "expected_items"),
    [
        ("Skill", {"skill": "agent-toolkit:a"}, {"skills/a/SKILL.md"}),
        ("Read", {"file_path": "/x/generation-1/agent-toolkit/skills/a/SKILL.md"}, {"skills/a/SKILL.md"}),
        ("Bash", {"command": "P=/x/skills; cat $P/a/references/b.md"}, {"skills/a/references/b.md"}),
        ("REPL", {"code": "await file(`${R}delegate/references/b.md`).text()"}, {"skills/delegate/references/b.md"}),
        ("Read", {"file_path": "/x/skills/delegate/roles/exec.subagent.md"}, {"skills/delegate/roles/exec.subagent.md"}),
        ("Read", {"file_path": "/home/u/.claude/rules/a.md.tmpl"}, {"rules/a.md"}),
        ("Read", {"file_path": "/repo/AGENTS.md"}, {"AGENTS.md"}),
        ("Bash", {"command": "cat skills/a/SKILL.md skills/b/SKILL.md"}, {"skills/a/SKILL.md", "skills/b/SKILL.md"}),
        ("Read", {"file_path": "/repo/a.py"}, {"a.py"}),
        ("Bash", {"command": "git diff c2f4fd7335"}, {"git diff"}),
        ("Bash", {"command": "git -C /repo log -5"}, {"git log"}),
        ("Bash", {"command": "git log develop"}, {"git log"}),
        ("Bash", {"command": "git grep handoff"}, {"git grep"}),
        ("Bash", {"command": "git show lane-02-hold-504"}, {"git show"}),
        ("Bash", {"command": "atk wi grep handoff --state=all"}, {"atk wi grep"}),
        ("Bash", {"command": "atk wi list --state active"}, {"atk wi list"}),
        ("Bash", {"command": "atk wi process-loop judgment lane-reason --show"}, {"atk wi process-loop judgment lane-reason"}),
        (
            "Bash",
            {"command": "cat skills/x/references/{worktree,verification,verification-execution}.md"},
            {
                "skills/x/references/worktree.md",
                "skills/x/references/verification.md",
                "skills/x/references/verification-execution.md",
            },
        ),
        ("Bash", {"command": "grep handoff a.md"}, {"grep"}),
        ("Bash", {"command": "rg foo src/"}, {"rg"}),
        ("Read", {"file_path": "/t/requirements-611.md"}, {"requirements.md"}),
        ("Read", {"file_path": "/t/verify-413.md"}, {"verify.md"}),
        ("Read", {"file_path": "/repo/test-base64.py"}, {"test-base64.py"}),
        ("Bash", {"command": "cat ${load('t')}/SKILL.md"}, {"SKILL.md"}),
        ("Bash", {"command": 'cat "${dir}/SKILL.md"'}, {"SKILL.md"}),
        ("Bash", {"command": "cat $(pwd)/SKILL.md"}, {"SKILL.md"}),
        ("Bash", {"command": "cat `pwd`/SKILL.md"}, {"SKILL.md"}),
        ("Bash", {"command": "cat ${a:-b}/SKILL.md"}, {"SKILL.md"}),
        ("Bash", {"command": "cat ${dir}/references/review.md"}, {"review.md"}),
        ("Bash", {"command": "cat $DIR/SKILL.md"}, {"SKILL.md"}),
        ("Bash", {"command": "cat $DIR/references/review.md"}, {"review.md"}),
        ("Bash", {"command": 'cat "${dir}/${name}.md"'}, {"変数パス/*.md"}),
        ("Bash", {"command": 'cat "${dir}/20270101-123456-001.md"'}, {"*.md"}),
        ("Bash", {"command": 'for f in skills/a/SKILL.md; do cat "${f}"; done'}, {"skills/a/SKILL.md"}),
        ("Read", {"file_path": "/x/a\nb\tc.md"}, {"a b c.md"}),
        (
            "REPL",
            {"code": "await file(R+'draft-wi/references/draft-uwi.md').text()"},
            {"skills/draft-wi/references/draft-uwi.md"},
        ),
        ("REPL", {"code": "await file(R+'draft-wi/SKILL.md').text()"}, {"skills/draft-wi/SKILL.md"}),
        ("Bash", {"command": "cat /x/skills/delegate/roles/*.md"}, {"skills/delegate/roles/*.md"}),
        ("Bash", {"command": "cat rules/*.md"}, {"rules/*.md"}),
        ("Bash", {"command": "cat /x/*.json; python3 run.py"}, {"変数パス/*.json", "python3"}),
        ("Bash", {"command": 'head -n "$((N+1))" file.py | grep x.txt'}, {"file.py"}),
        ("Bash", {"command": "cat /x/CHANGELOG* | head -0; grep -n 'a' /x/requirements.md | head -5"}, {"変数パス", "grep"}),
        (
            "Bash",
            {"command": "cat \"$(ls -t /a/*.log | head -1)\"; python3 - <<'EOF'\nk=json.load(sys.argv)\nEOF"},
            {"変数パス", "python3"},
        ),
    ],
)
def test_the_same_document_has_one_name_wherever_it_is_read(
    name: str, tool_input: dict[str, Any], expected_items: set[str]
) -> None:
    uses, _ = _call(name, tool_input)
    items = {split_use(use)[1] for use in uses}
    assert items == expected_items
    assert all(item is not None and not any(ord(ch) < 0x20 or ch == "\ue000" for ch in item) for item in items)


def test_read_items_strip_control_characters_from_atk_auto_and_commands(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    startup = (
        '<atk-auto source="agent-toolkit" kind="del\neg\tate\x00">委譲基準</atk-auto>'
        '<atk-auto source="agents-server" kind="startup-document">資料: /p/\x00/SKILL.md\n本文</atk-auto>'
        "通常の依頼文"
    )
    api = _uses(
        tmp_path,
        capsys,
        claude=[
            {"type": "user", "timestamp": _at(0), "message": {"role": "user", "content": startup}},
            _claude(1, _use("a", "Bash", command='cat "${dir}/SKILL.md" $DIR/SKILL.md'), fresh=M),
            _result(2, "a", "a" * 1000),
            _claude(3, read=M, fresh=M),
        ],
    )
    items = api["read_items"]
    assert "SKILL.md" in items
    assert "起動資料:SKILL.md" in items
    assert "起動:del eg ate" in items
    assert all(not any(ord(ch) < 0x20 or ch == "\ue000" for ch in key) for key in items)
    assert not any("DIR/SKILL.md" in key for key in items)


def test_combined_calls_split_cost_across_all_read_names_preserving_totals(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    api = _uses(
        tmp_path,
        capsys,
        claude=[
            {"type": "user", "timestamp": _at(0), "message": {"role": "user", "content": "開始"}},
            _claude(
                1,
                _use(
                    "a", "Bash", command="atk wi process-loop judgment lane-reason --show; atk wi show 20270101-212130-733.md"
                ),
                fresh=M,
            ),
            _result(2, "a", "x" * 2000),
            _claude(3, _use("b", "Bash", command="cat /t/handoff-fc4133ecab30.md /t/work-contract.md"), read=M, fresh=M),
            _result(4, "b", "y" * 2000),
            _claude(
                5,
                _use("c", "Bash", command=f"atk wi process-loop judgment lane-reason --show; cat {SKILL}"),
                read=2 * M,
                fresh=M,
            ),
            _result(6, "c", "z" * 2000),
            _claude(7, read=3 * M, fresh=M),
        ],
    )
    items = api["read_items"]
    for name in (
        "atk wi process-loop judgment lane-reason",
        "atk wi show",
        "handoff.md",
        "work-contract.md",
        "skills/a/SKILL.md",
    ):
        assert name in items and items[name][0] > 0
    use_total = sum(sum(api["known_usd_by_use"][k].values()) for k in (TOOL, BASE, DOCUMENT))
    assert sum(row[0] for row in items.values()) == pytest.approx(use_total)


def test_read_items_separate_lane_reason_handoff_wi_and_unknown_file_preserving_totals(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    startup = (
        '<atk-auto source="agent-toolkit" kind="delegate">委譲基準</atk-auto>'
        '<atk-auto source="agents-server" kind="startup-document">資料: /p/skills/process-wi/references/lane.md\n本文</atk-auto>'
        "通常の依頼文"
    )
    api = _uses(
        tmp_path,
        capsys,
        claude=[
            {"type": "user", "timestamp": _at(0), "message": {"role": "user", "content": startup}},
            _claude(1, _use("a", "Bash", command="atk wi process-loop judgment lane-reason --show"), fresh=M),
            _result(2, "a", "a" * 1000),
            _claude(3, _use("b", "Read", file_path="/tmp/handoff-fc4133ecab30.md"), read=M, fresh=M),
            _result(4, "b", "b" * 2000),
            _claude(
                5, _use("c", "Read", file_path="/home/u/private-notes/2027/01/20270101-212130-733.md"), read=2 * M, fresh=M
            ),
            _result(6, "c", "c" * 3000),
            _claude(7, _use("d", "Read", file_path="/home/u/work/novel-bloat-20270102-ab12cd34.txt"), read=3 * M, fresh=M),
            _result(8, "d", "d" * 4000),
            _claude(9, read=4 * M, fresh=M),
        ],
    )
    items = api["read_items"]
    for expected_name, expected_chars in (
        ("atk wi process-loop judgment lane-reason", 1000),
        ("handoff.md", 2000),
        ("private-notes/*.md", 3000),
        ("novel-bloat.txt", 4000),
    ):
        assert expected_name in items
        usd, cnt, total_c, max_c = items[expected_name]
        assert usd > 0
        assert (cnt, total_c, max_c) == (1, expected_chars, expected_chars)
    assert "起動:delegate" in items
    assert "起動資料:skills/process-wi/references/lane.md" in items
    assert "起動時の依頼文" in items
    use_total = sum(sum(api["known_usd_by_use"][k].values()) for k in (TOOL, BASE, DOCUMENT))
    assert sum(row[0] for row in items.values()) == pytest.approx(use_total)


@pytest.mark.parametrize("runtime", ["claude", "codex", "agy"])
def test_delivery_charges_each_startup_document_and_the_role_once(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], runtime: str
) -> None:
    paths = [tmp_path / "skills" / name / "SKILL.md" for name in ("first", "second")]
    for path in paths:
        path.parent.mkdir(parents=True)
        path.write_text(f'資料の本文 {path.parent.name}: `<atk-auto source="..." kind="warn|notice|block">`', encoding="utf-8")
    role = "役割: exec" + task_documents.TASK_PROMPT_REFERENCES + "役割文書の本文"
    body = launch_requests_inputs.with_launcher_record(role, {"status": "missing"})
    body = launch_requests_inputs.with_startup_documents(body, startup_documents.render(paths))
    delivery = launch_requests_inputs.wrap_delivery_body(body)
    instructions = _said(_at(0), "基本の指示")
    instructions["payload"]["role"] = "developer"
    records = {
        "claude": [
            {"type": "user", "timestamp": _at(0), "message": {"role": "user", "content": delivery}},
            _claude(1, fresh=M),
        ],
        "codex": [
            _started(_at(0)),
            {"type": "turn_context", "payload": {"model": "gpt-5.6-sol"}, "timestamp": _at(0)},
            instructions,
            _said(_at(0), "# AGENTS.md instructions"),
            _said(_at(0), delivery),
            _codex(1, 1, fresh=M),
        ],
        "agy": [_agy(0, "USER_INPUT", content=delivery), _planner(1, read=0, fresh=M)],
    }
    api = _uses(tmp_path, capsys, **{runtime: records[runtime]})
    items = api["read_items"]
    remainder = len(delivery)
    for path in paths:
        chars = len(startup_documents.render([path]))
        remainder -= chars
        assert tuple(items[f"起動資料:skills/{path.parent.name}/SKILL.md"][1:]) == (1, chars, chars)
    remainder -= items["起動:launcher-record"][2]
    assert tuple(items["起動:delivery"][1:]) == (1, remainder, remainder)
    assert "起動時の依頼文" not in items
    assert sum(row[0] for row in items.values()) == pytest.approx(sum(api["known_usd_by_use"][BASE].values()))
