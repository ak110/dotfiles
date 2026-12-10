import json
from pathlib import Path

import pytest
from agent_toolkit._testing import session_definition_reads_support as reads_support
from agent_toolkit._testing import session_evidence_support as support
from session_evidence_tool_calls_definitions import _CallOperations, _cell_operations, _definition_read_operations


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
    ("context", "launch"),
    [
        ("no-launch", None),
        ("launch-before-read", None),
        ("start", "launched"),
        ("agent-without-definition", "launched"),
        ("start-submit", "launched"),
        ("exec-start-submit", "launched"),
        ("same-cell-start", "launched"),
        ("dynamic-read-without-launch", None),
        ("template-code-without-launch", None),
        ("template-code-with-launch", "launched"),
        ("python-match-start", None),
        ("comment-and-quote", None),
        ("computed-call", "unresolved"),
        ("string-key-call", "launched"),
        ("aliased-launch-tool", "unresolved"),
        ("mixed-real-start", "launched"),
    ],
)
def test_unresolved_read_is_mandatory_only_when_any_launch_follows_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], context: str, launch: str | None
) -> None:
    """未確定の読取は役割を特定できないため、役割名を照合せず、同じ呼び出しか後に起動か起動未確定の呼び出しがあるかで判定する。

    pyfltr: allow-comment
    """
    entries: list[dict] = [{"type": "user", "message": {"role": "user", "content": "作業依頼"}}]
    if context == "launch-before-read":
        entries.append(_launch_entry("start"))
    if context in {"dynamic-read-without-launch", "template-code-without-launch", "template-code-with-launch"}:
        script = (
            "await tools.exec_command({cmd: `cat ${path}`});"
            if context == "dynamic-read-without-launch"
            else "await tools.exec_command({cmd: `python3 -c ${code}`});"
        )
        entries.append(
            support.codex_item(
                "2026-10-21T00:00:02Z",
                {
                    "type": "custom_tool_call",
                    "name": "functions.exec",
                    "call_id": "read",
                    "input": script,
                },
            )
        )
    elif context == "same-cell-start":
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
    if context in {"start", "template-code-with-launch"}:
        entries.append(
            support.claude_call("2026-10-21T00:00:04Z", "launch", "mcp__agents_server__start", {"subagent_md_path": "add-wi"})
        )
    elif context in {"start-submit", "exec-start-submit"}:
        entries.append(_launch_entry(context))
    elif context == "agent-without-definition":
        entries.append(support.claude_call("2026-10-21T00:00:04Z", "launch", "Agent", {"prompt": "調査せよ"}))
    cells = {
        "python-match-start": """await tools.exec_command({cmd: "python3 -c 'print(re.search(p, s).start())'"});""",
        "comment-and-quote": '// tools.spawn_agent({});\nlet x = "tools.mcp__agents_server__start({})";',
        "computed-call": "await tools[method]({});",
        "string-key-call": "await tools['mcp__agents_server__start']({subagent_md_path: 'add-wi'});",
        "aliased-launch-tool": "const launch = tools.spawn_agent; await launch({message: request});",
        "mixed-real-start": (
            """await tools.exec_command({cmd: "python3 -c 'print(match.start())'"});"""
            "await tools.mcp__agents_server__start({subagent_md_path: 'add-wi'});"
        ),
    }
    if context in cells:
        entries.append(
            support.codex_item(
                "2026-10-21T00:00:04Z",
                {"type": "custom_tool_call", "name": "functions.exec", "call_id": "cell", "input": cells[context]},
            )
        )
    output, candidates = reads_support.prepare(tmp_path, monkeypatch, capsys, entries, kind=None)
    unresolved = next(row for row in candidates if row["candidate_kind"] == "definition-read-unresolved")
    check = unresolved["calls"][0]["launch_check"]
    suspected = launch is not None
    assert check["status"] == ("suspected" if suspected else "cleared") and check["reason"]
    assert bool(check["launch_lines"]) is (launch == "launched")
    assert bool(check["unresolved_launch_lines"]) is (launch == "unresolved")
    assert (unresolved["candidate_id"] in output["mandatory_candidates"]) is suspected
    index = [json.loads(line) for line in Path(output["review_index_path"]).read_text(encoding="utf-8").splitlines()]
    assert next(row for row in index if row["candidate_id"] == unresolved["candidate_id"])["mandatory"] is suspected


def test_codex_template_filters_fixed_non_definition_suffix() -> None:
    assert _definition_read_operations("functions.exec", {}, "await tools.exec_command({cmd: `cat ${base}/task.log`});") == (
        [],
        [],
    )
    reads, unresolved = _definition_read_operations("functions.exec", {}, "await tools.exec_command({cmd: `cat ${base}.md`});")
    assert not reads and len(unresolved) == 1


def test_cell_roles_belong_to_launch_arguments_not_other_calls() -> None:
    definitions = {"add-wi.subagent.md", "reader-fit-review.subagent.md"}
    script = (
        "await tools.mcp__agents_server__start({"
        "subagent_md_path: 'add-wi', options: getOptions({subagent_md_path: 'reader-fit-review'})});"
        "await tools.exec_command({cmd: 'cat reader-fit-review.subagent.md'});"
        "await tools.apply_patch('*** Begin Patch');"
    )
    assert _cell_operations(script, definitions) == _CallOperations("launched", frozenset({"add-wi"}), frozenset(), edit=True)


@pytest.mark.parametrize(
    ("path", "roles"),
    [
        ("root + '/roles/add-wi.subagent.md'", {"add-wi"}),
        ("`${root}/roles/add-wi.subagent.md`", {"add-wi"}),
        ("root + name", set()),
        ("`${root}/${name}`", set()),
    ],
)
def test_launch_role_is_confirmed_only_when_the_file_name_is_static(path: str, roles: set[str]) -> None:
    operations = _cell_operations(
        f"await tools.mcp__agents_server__start({{subagent_md_path: {path}}});", {"add-wi.subagent.md"}
    )
    assert (operations.roles, bool(operations.unresolved_roles)) == (roles, not roles)


@pytest.mark.parametrize(
    ("operation", "suspected"),
    [
        ("await tools.mcp__agents_server__start({subagent_md_path: 'reader-fit-review'});", True),
        ("await tools.mcp__agents_server__start({...request, cwd: '/repo'});", True),
        ("await tools.mcp__agents_server__start_submit({arguments: {...request, cwd: '/repo'}});", True),
        ("await tools.apply_patch('*** Begin Patch');", False),
        ("const x = 4 / (await tools.mcp__agents_server__start({subagent_md_path: 'reader-fit-review'}));", True),
        ("const x = (await tools.apply_patch('*** Begin Patch')) / 4;", False),
    ],
)
def test_definition_related_operations_skip_non_callable_literals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], operation: str, suspected: bool
) -> None:
    entries = [{"type": "user", "message": {"role": "user", "content": "作業依頼"}}]
    entries.extend(reads_support.read_call("Read"))
    for offset, cell in enumerate(
        (
            r"const pattern = /tools.spawn_agent\(\)|tools.mcp__agents_server__start\(/;",
            r"const pattern = active && /tools.spawn_agent\(\)/;",
            r"const pattern = active || /tools.spawn_agent\(\)/;",
            r"const pattern = active ? /tools.spawn_agent\(\)/ : /tools.mcp__agents_server__start\(/;",
            "const description = 'tools.spawn_agent({})'; // tools.mcp__agents_server__start_submit({});",
            operation,
        )
    ):
        entries.append(
            support.codex_item(
                f"2026-10-21T00:00:{offset + 4:02}Z",
                {"type": "custom_tool_call", "name": "functions.exec", "call_id": str(offset), "input": cell},
            )
        )
    _, candidates = reads_support.prepare(tmp_path, monkeypatch, capsys, entries)
    event = candidates[0]["calls"][0]
    check = event["launch_check"]
    assert check["launch_lines"] + check["role_unresolved_launch_lines"] == ([len(entries)] if suspected else [])
    assert [related["line"] for related in event["related_operations"]] == [len(entries)]


_DRAFT_CELL = 'const p=load("p"); text(await tools.exec_command({cmd:`wc -lc ${p}/file.md`}));'
_FIXED_CELL = 'text(await tools.exec_command({cmd:"wc -lc /fixture/file.md"}));'
_SAVE_CELL = 'const p=load("p"); await tools.exec_command({cmd:`cp "${p}/draft.md" "${p}/saved.md"`});'
_WAIT_CELLS = (
    "await tools.exec_command({cmd: 'atk agents wait --all'});",
    "const r = await tools.mcp__agents_server__wait({request_id: ids[0]}); text(r);",
    "text(await tools.mcp__agents_server__result({request_id: load('id')}));",
    "await tools.mcp__agents_server__stop({request_id: load('id')});",
)
_REAL_LAUNCH = 'await tools.mcp__agents_server__start_submit({arguments:{subagent_md_path:"publication"}});'
_COMPUTED_CALL = 'await tools[load("name")]({});'


@pytest.mark.parametrize(
    ("launch_cell", "launch_lines", "unresolved_lines"),
    [(_REAL_LAUNCH, [5], []), (None, [], []), (_COMPUTED_CALL, [], [5])],
    ids=["real-launch", "no-launch", "computed-call"],
)
def test_unresolved_read_separates_confirmed_and_unresolved_launches(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    launch_cell: str | None,
    launch_lines: list[int],
    unresolved_lines: list[int],
) -> None:
    """読取の後のコマンド・保存・待機・返却取得・終了要求のセルは起動根拠に数えず、実起動だけを確定、計算された呼び出しを起動未確定とする。

    pyfltr: allow-comment
    """
    cells = [_DRAFT_CELL, _FIXED_CELL, *([launch_cell] if launch_cell else []), _SAVE_CELL, *_WAIT_CELLS]
    entries: list[dict] = [
        {"type": "user", "message": {"role": "user", "content": "作業依頼"}},
        support.claude_call("2026-10-21T00:00:02Z", "read", "Bash", {"command": 'cat "$ROLE_PATH"'}),
    ]
    entries.extend(
        support.codex_item(
            f"2026-10-21T00:00:{offset + 4:02}Z",
            {"type": "custom_tool_call", "name": "functions.exec", "call_id": f"cell-{offset}", "input": cell},
        )
        for offset, cell in enumerate(cells)
    )
    output, candidates = reads_support.prepare(tmp_path, monkeypatch, capsys, entries, kind="definition-read-unresolved")
    check = candidates[0]["calls"][0]["launch_check"]
    assert (check["launch_lines"], check["unresolved_launch_lines"]) == (launch_lines, unresolved_lines)
    suspected = bool(launch_lines or unresolved_lines)
    assert check["status"] == ("suspected" if suspected else "cleared")
    assert ("未確定" in check["reason"]) is bool(unresolved_lines)
    assert (candidates[0]["candidate_id"] in output["mandatory_candidates"]) is suspected


def _submitted(timestamp: str, item_id: str, request_id: str, role: str) -> dict:
    return support.codex_item(
        timestamp,
        {
            "type": "item_completed",
            "turn_id": "turn",
            "item": {
                "type": "McpToolCall",
                "id": item_id,
                "server": "agents_server",
                "tool": "start_submit",
                "arguments": {"request_id": request_id, "arguments": {"cwd": "/repo", "subagent_md_path": role}},
                "status": "completed",
                "result": {"content": [{"type": "text", "text": json.dumps({"request_id": request_id})}]},
            },
        },
    )


@pytest.mark.parametrize("attributed", [True, False], ids=["result-matches-submissions", "no-correspondence"])
def test_dynamic_submit_cell_takes_roles_only_from_matching_submissions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], attributed: bool
) -> None:
    first, second = "47275e14-527a-4dd3-b0dc-906918b432f6", "47b07e35-e962-4446-b8e9-8d8f7bbadf9a"
    cell = (
        'const ids = load("ids"); for (const [j, key] of [[0, "a"], [1, "b"]]) {'
        "let z = await tools.mcp__agents_server__start_submit({request_id: ids[j], arguments: load(key)});"
        "text(z.structuredContent ?? z.content);}"
    )
    output_text = f'{{"request_id":"{first}"}}\n{{"request_id":"{second}"}}' if attributed else "Script completed"
    entries = [{"type": "user", "message": {"role": "user", "content": "作業依頼"}}]
    entries.extend(reads_support.read_call("Read"))
    entries.extend(
        [
            reads_support.codex_outer_call("2026-10-21T00:00:04Z", "outer", cell, "turn"),
            _submitted("2026-10-21T00:00:05Z", "exec-1", first, "exec-review"),
            _submitted("2026-10-21T00:00:06Z", "exec-2", second, "ui-ux-review"),
            support.codex_item(
                "2026-10-21T00:00:07Z",
                {"type": "custom_tool_call_output", "call_id": "outer", "turn_id": "turn", "output": output_text},
            ),
        ]
    )
    output, candidates = reads_support.prepare(tmp_path, monkeypatch, capsys, entries)
    check = candidates[0]["calls"][0]["launch_check"]
    assert check["launch_lines"] == []
    assert check["role_unresolved_launch_lines"] == ([] if attributed else [4])
    assert check["status"] == ("cleared" if attributed else "suspected")
    assert "同じ役割を起動した" not in check["reason"]
    assert (candidates[0]["candidate_id"] in output["mandatory_candidates"]) is not attributed


@pytest.mark.parametrize(
    ("inputs", "same_role", "role_unresolved"),
    [
        ({"subagent_type": "reader-fit-review", "prompt": "探索せよ"}, True, False),
        ({"subagent_type": "add-wi", "prompt": "参考: reader-fit-review.subagent.md の用語に合わせよ"}, False, True),
        ({"subagent_type": "add-wi", "prompt": "WIを起票せよ"}, False, False),
        ({"prompt": "調査せよ"}, False, True),
        (None, False, False),
    ],
    ids=["explicit-same-role", "reference-only", "explicit-other-role", "no-role", "no-launch"],
)
def test_builtin_launch_role_is_not_inferred_from_reference_names(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    inputs: dict | None,
    same_role: bool,
    role_unresolved: bool,
) -> None:
    entries = [{"type": "user", "message": {"role": "user", "content": "作業依頼"}}]
    entries.extend(reads_support.read_call("Read"))
    if inputs is not None:
        entries.append(support.claude_call("2026-10-21T00:00:04Z", "launch", "Agent", inputs))
    output, candidates = reads_support.prepare(tmp_path, monkeypatch, capsys, entries)
    check = candidates[0]["calls"][0]["launch_check"]
    assert bool(check["launch_lines"]) is same_role
    assert bool(check["role_unresolved_launch_lines"]) is role_unresolved
    assert ("同じ役割を起動した" in check["reason"]) is same_role
    assert (candidates[0]["candidate_id"] in output["mandatory_candidates"]) is (same_role or role_unresolved)


_CELL_CLEARED = {
    "literal-array-map": (
        'const cmds = ["sed -n 1,80p /plugin/skills/draft-wi/SKILL.md", "grep -n wi /plugin/skills/manage-wi/SKILL.md",'
        ' "atk wi --help"];\nawait Promise.all(cmds.map((cmd) => tools.exec_command({cmd})));'
    ),
    "literal-array-async-map": (
        "const cmds = ['ls /plugin/skills', 'cat /plugin/skills/draft-wi/SKILL.md'];"
        "for (const r of await Promise.all(cmds.map(async cmd => await tools.exec_command({cmd: cmd})))) text(r);"
    ),
    "literal-constants": (
        'const p = "/plugin/skills/";\nconst atk = p + "../scripts/atk";\n'
        "await tools.exec_command({cmd: `${atk} wi add --help`});\n"
        "await tools.exec_command({cmd: `cat ${p}delegate/roles/wi-draft-review.parent.md`});"
    ),
}

_CELL_KEPT = {
    "outside-value": 'const p = load("p");\nawait tools.exec_command({cmd: `${p}/scripts/atk wi add --help`});',
    "pattern-expansion": (
        'const cmds = ["ls /plugin", "cat *.md"];\nawait Promise.all(cmds.map((cmd) => tools.exec_command({cmd})));'
    ),
    "mutated-array": (
        'const cmds = ["ls /plugin"];\ncmds.push(next);\nawait Promise.all(cmds.map((cmd) => tools.exec_command({cmd})));'
    ),
    "shadowed-constant": (
        'const p = "/plugin/skills/";\nfunction run(p) { return tools.exec_command({cmd: `cat ${p}`}); }\nawait run(load("p"));'
    ),
    "opaque-script": 'const s = "/plugin/scripts/collect.sh";\nawait tools.exec_command({cmd: `bash ${s}`});',
}


def _cell_with_launch(cell: str) -> list[dict]:
    return [
        {"type": "user", "message": {"role": "user", "content": "作業依頼"}},
        support.codex_item(
            "2026-10-21T00:00:02Z", {"type": "custom_tool_call", "name": "functions.exec", "call_id": "read", "input": cell}
        ),
        support.claude_call("2026-10-21T00:00:04Z", "launch", "mcp__agents_server__start", {"subagent_md_path": "add-wi"}),
    ]


@pytest.mark.parametrize("context", [*_CELL_CLEARED, *_CELL_KEPT])
def test_cell_literal_commands_clear_only_reads_that_cannot_name_a_definition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], context: str
) -> None:
    """同じセルの文字列で確定でき手順書を読まない操作だけを未確定の読取から外し、確定できない形は起動の後に疑いへ残す。

    pyfltr: allow-comment
    """
    cell = _CELL_CLEARED.get(context) or _CELL_KEPT[context]
    output, candidates = reads_support.prepare(tmp_path, monkeypatch, capsys, _cell_with_launch(cell), kind=None)
    unresolved = [row for row in candidates if row["candidate_kind"] == "definition-read-unresolved"]
    if context in _CELL_CLEARED:
        assert not unresolved
        assert not [row for row in candidates if row["candidate_kind"] == "definition-body-read"]
        return
    assert len(unresolved) == 1
    call = unresolved[0]["calls"][0]
    assert call["launch_check"]["status"] == "suspected" and call["launch_check"]["launch_lines"]
    assert call["operations"]
    assert unresolved[0]["candidate_id"] in output["mandatory_candidates"]
    index = [json.loads(line) for line in Path(output["review_index_path"]).read_text(encoding="utf-8").splitlines()]
    assert next(row for row in index if row["candidate_id"] == unresolved[0]["candidate_id"])["mandatory"] is True


def test_cell_literal_array_element_that_reads_a_definition_is_detected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """配列の1要素だけが手順書を読むセルは、その要素を静的な読取として検出し、後の同じ役割の起動で疑いにする。

    pyfltr: allow-comment
    """
    cell = (
        f'const cmds = ["ls /plugin", "cat -- {reads_support.ROLE_PATH}"];\n'
        "await Promise.all(cmds.map((cmd) => tools.exec_command({cmd})));"
    )
    entries = _cell_with_launch(cell)
    entries[-1] = support.claude_call(
        "2026-10-21T00:00:04Z", "launch", "mcp__agents_server__start", {"subagent_md_path": "reader-fit-review"}
    )
    output, candidates = reads_support.prepare(tmp_path, monkeypatch, capsys, entries, kind=None)
    reads = next(row for row in candidates if row["candidate_kind"] == "definition-body-read")
    call = reads["calls"][0]
    assert call["targets"] == [reads_support.ROLE_PATH]
    assert [(row["element"], row["targets"]) for row in call["operations"]] == [(2, [reads_support.ROLE_PATH])]
    assert call["launch_check"]["status"] == "suspected"
    assert reads["candidate_id"] in output["mandatory_candidates"]
    assert not [row for row in candidates if row["candidate_kind"] == "definition-read-unresolved"]


@pytest.mark.parametrize(
    "cell",
    [
        "await tools.exec_command({cmd: `cat ${base}/task.log`});",
        'const base = "/work";\nawait tools.exec_command({cmd: `cat ${base}/task.log`});',
        'await tools.exec_command({cmd: "cat /plugin/skills/draft-wi/SKILL.md"});',
    ],
)
def test_cell_resolution_keeps_operations_already_cleared(cell: str) -> None:
    assert _definition_read_operations("functions.exec", {}, cell) == ([], [])


@pytest.mark.parametrize(
    "cell",
    [
        'const p = "/a"; { let p = load("p"); await tools.exec_command({cmd: `cat ${p}.md`}); }',
        'const p = "/a"; const {p: q, r} = load("x"); await tools.exec_command({cmd: `cat ${q}.md`});',
        'const cmds = ["ls"]; await Promise.all(cmds.map((cmd) => tools.exec_command({cmd, ...extra})));',
        'const cmds = ["ls"]; await Promise.all(cmds.map((cmd) => tools.exec_command({cmd: cmd, cmd: other})));',
        'const cmds = ["ls"]; await Promise.all(cmds.map((cmd) => { return tools.exec_command({cmd}); }));',
        'const cmds = ["ls"]; cmds[0] = other; await Promise.all(cmds.map((cmd) => tools.exec_command({cmd})));',
        'const cmds = ["ls", other]; await Promise.all(cmds.map((cmd) => tools.exec_command({cmd})));',
        'const c = "cat"; eval("c = x"); await tools.exec_command({cmd: `${c} ${d}.md`});',
    ],
)
def test_cell_resolution_keeps_uncertain_values_unresolved(cell: str) -> None:
    reads, unresolved = _definition_read_operations("functions.exec", {}, cell)
    assert not reads and unresolved
    assert all("resolution" not in row for row in unresolved)


@pytest.mark.parametrize(
    ("command", "outcome"),
    [
        ("atk wi --help", "cleared"),
        ("/plugin/scripts/atk wi add -h", "cleared"),
        ("ls /plugin/skills", "cleared"),
        ("echo $(cat /plugin/notes.md)", "cleared"),
        ("atk wi add", "unresolved"),
        ("atk wi show x.md", "unresolved"),
        ("python3 --help", "unresolved"),
        ("bash /plugin/run.sh --help", "unresolved"),
        ("rg -n instructions .", "unresolved"),
        ("rg -n instructions", "unresolved"),
        ("grep -nR instructions .", "unresolved"),
        ("grep --recursive instructions .", "unresolved"),
        ("ls /plugin < /plugin/share/x.subagent.md", "unresolved"),
        ("atk wi --help < /plugin/input", "unresolved"),
        ("atk $(cat /plugin/args) --help", "unresolved"),
        ("echo $(cat /plugin/share/x.subagent.md)", "read"),
    ],
)
def test_cell_resolved_command_is_cleared_only_for_known_non_reading_calls(command: str, outcome: str) -> None:
    reads, unresolved = _definition_read_operations(
        "functions.exec", {}, f'const c = "{command}";\nawait tools.exec_command({{cmd: `${{c}}`}});'
    )
    assert ("read" if reads else "unresolved" if unresolved else "cleared") == outcome
    assert all(row["resolution"] for row in [*reads, *unresolved])
