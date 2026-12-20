import json
from pathlib import Path

import pytest
import session_evidence_tool_calls_definitions
from agent_toolkit._common import task_documents
from agent_toolkit._testing import session_definition_reads_support as reads_support
from agent_toolkit._testing import session_evidence_support as support


def test_delegating_subagent_read_is_included_with_its_own_role_and_range(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    children = [
        {
            "type": "user",
            "message": {"role": "user", "content": "次の文書の手順を実行せよ（出所: /plugin/share/exec-review.subagent.md）。"},
        },
        support.claude_call(
            "2026-10-21T00:00:02Z", "read", "Read", {"file_path": reads_support.ROLE_PATH, "offset": 10, "limit": 5}
        ),
        support.claude_result("2026-10-21T00:00:03Z", "read", "入力の定義本文"),
        support.claude_call(
            "2026-10-21T00:00:04Z", "launch", "mcp__agents_server__start", {"subagent_md_path": "reader-fit-review"}
        ),
    ]
    output, candidates = reads_support.prepare(
        tmp_path,
        monkeypatch,
        capsys,
        [{"type": "user", "message": {"role": "user", "content": "レビューを依頼する"}}],
        child_entries=children,
    )
    assert len(candidates) == 1 and candidates[0]["candidate_id"] in output["mandatory_candidates"]
    call = candidates[0]["calls"][0]
    assert call["role"] == "subagent" and call["role_document"] == "exec-review"
    assert call["targets"] == [reads_support.ROLE_PATH] and call["read_range"] == {"offset": 10, "limit": 5}


@pytest.mark.parametrize(
    "command",
    [
        f"test -f {reads_support.ROLE_PATH} && cat -- {reads_support.ROLE_PATH}",
        f"sed -n '1,20p' {reads_support.ROLE_PATH}",
        f"atk read-file --start 10 -- {reads_support.ROLE_PATH}",
        f"/opt/plugin/agent_toolkit/atk.py read-file -- {reads_support.ROLE_PATH}",
        f"cat < {reads_support.ROLE_PATH}",
        f"Get-Content -Path '{reads_support.ROLE_PATH}' -TotalCount 10",
        f"Get-Content -Delimiter /notes.txt -LiteralPath '{reads_support.ROLE_PATH}'",
    ],
)
def test_shell_body_reads_keep_compound_and_partial_acquisition(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: str,
) -> None:
    entries = [{"type": "user", "message": {"role": "user", "content": "定義を取得する"}}]
    entries.append(support.claude_call("2026-10-21T00:00:02Z", "read", "Bash", {"command": command}))
    _output, candidates = reads_support.prepare(tmp_path, monkeypatch, capsys, entries)
    assert len(candidates) == 1 and reads_support.ROLE_PATH in candidates[0]["calls"][0]["targets"]


@pytest.mark.parametrize("route", ["Read", "Bash", "exec_command", "functions.exec", "McpToolCall"])
def test_successful_definition_read_is_mandatory_with_result_and_launch_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], route: str
) -> None:
    entries = [{"type": "user", "message": {"role": "user", "content": "読者別探索を起動する。"}}]
    entries.extend(reads_support.read_call(route))
    entries.append(
        support.claude_call(
            "2026-10-21T00:00:04Z", "launch", "mcp__agents_server__start", {"subagent_md_path": "reader-fit-review"}
        )
    )
    output, candidates = reads_support.prepare(tmp_path, monkeypatch, capsys, entries)
    assert len(candidates) == 1
    candidate = candidates[0]
    assert candidate["candidate_id"] in output["mandatory_candidates"]
    call = candidate["calls"][0]
    assert call["line"] == 2 and call["result_line"] == (2 if route == "McpToolCall" else 3)
    assert call["targets"] == [reads_support.ROLE_PATH] and call["purpose"] == "未判定"
    assert call["related_operations"] == [{"line": len(entries), "tool": "mcp__agents_server__start", "result_line": None}]
    index = [json.loads(line) for line in Path(output["review_index_path"]).read_text(encoding="utf-8").splitlines()]
    assert next(row for row in index if row["candidate_id"] == candidate["candidate_id"])["mandatory"] is True


@pytest.mark.parametrize("context", ["editing", "own-definition", "receipt", "unknown-result"])
def test_read_purpose_and_missing_result_are_preserved_for_judgment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], context: str
) -> None:
    message = f"次の文書の手順を実行せよ（出所: {reads_support.ROLE_PATH}）。" if context == "own-definition" else "作業依頼"
    entries = [{"type": "user", "message": {"role": "user", "content": message}}]
    if context == "receipt":
        entries.append(
            support.claude_call(
                "2026-10-21T00:00:01Z", "launch", "mcp__agents_server__start", {"subagent_md_path": "reader-fit-review"}
            )
        )
        entries.append(support.claude_result("2026-10-21T00:00:01Z", "launch", "返却を受領した"))
    entries.extend(reads_support.read_call("Read", result=context != "unknown-result"))
    if context == "editing":
        entries.append(
            support.claude_call(
                "2026-10-21T00:00:04Z",
                "edit",
                "Edit",
                {"file_path": reads_support.ROLE_PATH, "old_string": "旧入力", "new_string": "新入力"},
            )
        )
    _output, candidates = reads_support.prepare(tmp_path, monkeypatch, capsys, entries)
    call = candidates[0]["calls"][0]
    assert call["purpose"] == "未判定"
    if context == "own-definition":
        assert call["role_document"] == "reader-fit-review"
    elif context == "unknown-result":
        assert call["result_line"] is None and call["result_observation"] == "結果記録なし"
    else:
        assert call["related_operations"][0]["tool"] == ("Edit" if context == "editing" else "mcp__agents_server__start")


@pytest.mark.parametrize(
    "command",
    [
        f"test -f {reads_support.ROLE_PATH}",
        "rg --files /plugin/share",
        f"rg -l needle {reads_support.ROLE_PATH}",
        "ls /plugin/share/*.subagent.md",
    ],
)
def test_path_listing_and_existence_checks_are_not_body_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], command: str
) -> None:
    entries = [{"type": "user", "message": {"role": "user", "content": "起動する"}}]
    entries.append(support.claude_call("2026-10-21T00:00:02Z", "paths", "Bash", {"command": command}))
    entries.append(
        support.claude_call(
            "2026-10-21T00:00:04Z", "launch", "mcp__agents_server__start", {"subagent_md_path": reads_support.ROLE_PATH}
        )
    )
    _output, candidates = reads_support.prepare(tmp_path, monkeypatch, capsys, entries)
    assert candidates == []


@pytest.mark.parametrize("route", ["Bash", "functions.exec"])
@pytest.mark.parametrize(
    "command",
    [
        f"cat /notes.txt; test -f {reads_support.ROLE_PATH}",
        f"rg -F 'cat {reads_support.ROLE_PATH}' /history.jsonl",
        f"rg --glob '*.jsonl' -F 'cat {reads_support.ROLE_PATH}' /history.jsonl",
        f"jq '.calls[] | select(.cmd == \"cat {reads_support.ROLE_PATH}\")' /history.json",
        f"printf '%s' 'cat {reads_support.ROLE_PATH}'",
        f"cat /notes.txt > {reads_support.ROLE_PATH}",
        f"Get-Content -Delimiter {reads_support.ROLE_PATH} /notes.txt",
        f"apply_patch '*** Update File: {reads_support.ROLE_PATH}\n+cat /notes.txt'",
    ],
)
def test_operation_data_does_not_become_a_read_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], route: str, command: str
) -> None:
    """同じ語を含むデータと別操作の対象を、読取引数から分離する。"""
    entry = (
        support.claude_call("2026-10-21T00:00:02Z", "data", "Bash", {"command": command})
        if route == "Bash"
        else support.codex_item(
            "2026-10-21T00:00:02Z",
            {
                "type": "custom_tool_call",
                "name": route,
                "call_id": "data",
                "input": f"text(await tools.exec_command({{cmd: {json.dumps(command)}}}));",
            },
        )
    )
    _output, candidates = reads_support.prepare(tmp_path, monkeypatch, capsys, [entry])
    assert not candidates


def test_compound_cell_keeps_each_operation_and_unresolved_acquisition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cell = (
        f'await tools.apply_patch("cat {reads_support.ROLE_PATH}");'
        f'await tools.exec_command({{cmd: "head -n 3 {reads_support.ROLE_PATH}"}});'
        "await tools.exec_command({cmd: dynamicCommand});"
        f'await tools.exec_command({{cmd: "cat /notes; test -f {reads_support.ROLE_PATH}"}});'
        f'await tools.exec_command({{cmd: "cat {reads_support.ROLE_PATH}" + suffix}});'
    )
    entries = [
        support.codex_item(
            "2026-10-21T00:00:02Z", {"type": "custom_tool_call", "name": "functions.exec", "call_id": "mixed", "input": cell}
        )
    ]
    output, candidates = reads_support.prepare(tmp_path, monkeypatch, capsys, entries, kind=None)
    reads = next(row for row in candidates if row["candidate_kind"] == "definition-body-read")
    unresolved = next(row for row in candidates if row["candidate_kind"] == "definition-read-unresolved")
    assert reads["calls"][0]["targets"] == [reads_support.ROLE_PATH]
    assert [operation["operation"] for operation in reads["calls"][0]["operations"]] == [1]
    call = unresolved["calls"][0]
    assert call["line"] == 1 and call["result_line"] is None
    assert not call["targets"] and call["recorded_input"] == cell
    assert [operation["operation"] for operation in call["operations"]] == [2, 4]
    assert all(operation["input"] and operation["reason"] for operation in call["operations"])
    assert call["purpose"] == "未判定" and call["result_observation"] == "結果記録なし"

    assert reads["calls"][0]["launch_check"]["status"] == "cleared"
    assert reads["candidate_id"] not in output["mandatory_candidates"]
    assert call["launch_check"]["status"] == "cleared"
    assert unresolved["candidate_id"] not in output["mandatory_candidates"]
    index = [json.loads(line) for line in Path(output["review_index_path"]).read_text(encoding="utf-8").splitlines()]
    assert next(row for row in index if row["candidate_id"] == unresolved["candidate_id"])["mandatory"] is False
    evidence = [
        json.loads(line)
        for line in (Path(output["work_dir"]) / "bundle/candidate-evidence.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    evidence_row = next(row for row in evidence if row.get("candidate_id") == unresolved["candidate_id"])
    detail = json.loads((Path(output["work_dir"]) / "bundle" / evidence_row["path"]).read_text(encoding="utf-8"))
    assert detail["definition_reads"] == unresolved["calls"]


@pytest.mark.parametrize(
    "command",
    [
        'cat "$ROLE_PATH"',
        f"python3 -c 'print(open(\"{reads_support.ROLE_PATH}\").read())'",
        f"cat $(resolve {reads_support.ROLE_PATH})",
    ],
)
def test_dynamic_shell_read_remains_unresolved_with_input_and_result_location(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], command: str
) -> None:
    entries = [
        support.claude_call("2026-10-21T00:00:02Z", "read", "Bash", {"command": command}),
        support.claude_result("2026-10-21T00:00:03Z", "read", "本文"),
    ]
    output, candidates = reads_support.prepare(tmp_path, monkeypatch, capsys, entries, kind=None)
    assert not [row for row in candidates if row["candidate_kind"] == "definition-body-read"]
    unresolved = next(row for row in candidates if row["candidate_kind"] == "definition-read-unresolved")
    call = unresolved["calls"][0]
    assert call["recorded_input"] == {"command": command} and call["result_line"] == 2
    assert call["operations"][0]["reason"] and unresolved["candidate_id"] not in output["mandatory_candidates"]


@pytest.mark.parametrize(
    "argument",
    [
        f'{{cmd: "cat {reads_support.ROLE_PATH}", [key]: replacement}}',
        f'{{cmd: "cat {reads_support.ROLE_PATH}", get [key]() {{ return replacement; }}}}',
        f'{{cmd: "cat {reads_support.ROLE_PATH}", cmd}}',
        f'Object.assign({{cmd: "cat {reads_support.ROLE_PATH}"}}, replacements)',
    ],
)
def test_dynamic_properties_keep_acquisition_unresolved_through_prepare(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], argument: str
) -> None:
    cell = f"await tools.exec_command({argument});"
    entries = [
        support.codex_item(
            "2026-10-21T00:00:02Z", {"type": "custom_tool_call", "name": "functions.exec", "call_id": "dynamic", "input": cell}
        )
    ]
    output, candidates = reads_support.prepare(tmp_path, monkeypatch, capsys, entries, kind=None)
    assert not [row for row in candidates if row["candidate_kind"] == "definition-body-read"]
    unresolved = next(row for row in candidates if row["candidate_kind"] == "definition-read-unresolved")
    call = unresolved["calls"][0]
    assert call["line"] == 1 and call["recorded_input"] == cell
    assert call["result_line"] is None and not call["targets"]
    assert call["operations"][0]["input"] == f"tools.exec_command({argument})"
    assert call["operations"][0]["reason"]
    assert unresolved["candidate_id"] not in output["mandatory_candidates"]


@pytest.mark.parametrize(
    "script",
    [
        r"$env:UV_PROJECT_ENVIRONMENT='C:\work\.venv'; uv run --frozen pytest -k 'role.subagent.md'",
        r"$out = Get-Content -Raw -LiteralPath 'C:\managed-temp\run 1;2\output.txt'; $out.Length",
        "$v = npm view example version",
        r'$lines = Get-Content ".\Makefile" | Select-String -Pattern "test"',
        "Select-String -Pattern 'test.*' -Path Makefile",
        "'mode: explore' | sls '^mode:'",
        "'mode: explore' | sls -Pattern $('^mode:')",
        "'mode: explore' | sls -Pattern ('^mode:'),('^name:')",
        "Select-String -Pattern @('^mode:', '^name:') -Path Makefile",
        "sls '^mode:',('^name:') Makefile",
        "Select-String ('^' + $field) Makefile",
        "sls ($pattern) -Path Makefile",
        "Select-String -Pattern test -InputObject ($env:MODE)",
        "$n = rg -n test Makefile",
    ],
)
def test_powershell_non_definition_operations_are_not_candidates(script: str) -> None:
    command = rf"C:\Program Files\PowerShell\7\pwsh.exe -Command {script}"
    assert session_evidence_tool_calls_definitions._definition_read_operations("CommandExecution", {}, command) == ([], [])


@pytest.mark.parametrize(
    ("script", "kind"),
    [
        ("Get-Content $env:ROLE_PATH", "definition-read-unresolved"),
        ("$env:T='1'; Get-Content $f", "definition-read-unresolved"),
        ("$out=Get-Content $f", "definition-read-unresolved"),
        ('Get-Content -Raw "$dir\\role.subagent.md"', "definition-read-unresolved"),
        ("Get-Content (Join-Path $dir $file)", "definition-read-unresolved"),
        ('Write-Output "$(Get-Content $f)"', "definition-read-unresolved"),
        (r'Write-Output "$(Get-Content C:\plugin\roles\reader-fit-review.subagent.md)"', "definition-body-read"),
        ("Select-String -Pattern test -Path (Join-Path $dir $file)", "definition-read-unresolved"),
        ('Select-String "^mode:" (Join-Path $dir $file)', "definition-read-unresolved"),
        ("sls -Pattern test (Join-Path $dir $file)", "definition-read-unresolved"),
        ("sls -LiteralPath (Join-Path $dir $file) -Pattern test", "definition-read-unresolved"),
        ("sls ('^' + $field) (Join-Path $dir $file)", "definition-read-unresolved"),
        ("sls -Pattern $('^mode:') -Path Makefile,(Join-Path $dir $file)", "definition-read-unresolved"),
        ("sls -Pattern @('^mode:','^name:') $(Join-Path $dir $file)", "definition-read-unresolved"),
        (r"$out = Get-Content 'C:\plugin\roles\reader-fit-review.subagent.md'", "definition-body-read"),
    ],
)
def test_powershell_reads_before_launch_are_mandatory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], script: str, kind: str
) -> None:
    entries = [
        support.codex_item(
            "2026-10-21T00:00:02Z",
            {
                "type": "item_completed",
                "item": {
                    "id": "read",
                    "type": "CommandExecution",
                    "command": ["powershell.exe", "-NoProfile", "-COMMAND", script],
                    "result": {"exit_code": 0},
                },
            },
        ),
        support.claude_call(
            "2026-10-21T00:00:04Z", "launch", "mcp__agents_server__start", {"subagent_md_path": "reader-fit-review"}
        ),
    ]
    output, candidates = reads_support.prepare(tmp_path, monkeypatch, capsys, entries, kind=None)
    reads = [row for row in candidates if row["candidate_kind"] in {"definition-body-read", "definition-read-unresolved"}]
    assert len(reads) == 1 and reads[0]["candidate_kind"] == kind
    assert reads[0]["candidate_id"] in output["mandatory_candidates"]
    expected = ["C:/plugin/roles/reader-fit-review.subagent.md"] if kind == "definition-body-read" else []
    assert reads[0]["calls"][0]["targets"] == expected


def test_unknown_get_content_option_keeps_target_boundary_unresolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    command = f"Get-Content -UnknownOption {reads_support.ROLE_PATH} /notes.txt"
    entries = [support.claude_call("2026-10-21T00:00:02Z", "read", "Bash", {"command": command})]
    output, candidates = reads_support.prepare(tmp_path, monkeypatch, capsys, entries, kind=None)
    assert not [row for row in candidates if row["candidate_kind"] == "definition-body-read"]
    unresolved = next(row for row in candidates if row["candidate_kind"] == "definition-read-unresolved")
    call = unresolved["calls"][0]
    assert call["recorded_input"] == {"command": command} and call["line"] == 1
    assert call["operations"][0]["reason"] and unresolved["candidate_id"] not in output["mandatory_candidates"]


# 手順書を読む可能性が無いと静的に言える操作。実記録で多い代入、作業ファイル、環境の表示、構文語を並べる。
_ENUMERATED_READS = [
    'f=$(ls 11-*.exec-review.tsv | head -1); cat "$f"',
    'd=/x; f=$(find $d -name "X.md"); cat "$f"',
    "cat $(grep -l foo rollout-2026-12-*.jsonl)",
    'R=/x; cat $(find $R -path "*/a/temporary-index.md")',
    'd=/x; grep -rl -- "$k" "$d" | while read f; do cat "$f"; done',
    'F=/x/skills/delegate/SKILL.md; n=$(grep -n "^## A" $F | cut -d: -f1); sed -n "${n},$((n+40))p" $F',
    "cd /s; f=launch/$(ls -t launch | head -1); head -c 3000 $f",
    'd=/x/y; f=$d/conversation.md; cat "$f"',
    "for f in a.exec-review.tsv b.exec-review.tsv; do cat $f; done",
    # 2026-12-16のbatch（c0003）: 列挙の結果を`for`で回す形、名前だけを数える列挙、`bash -c`の台本。  pyfltr: allow-comment
    "f=$(find ~/.local/state/a -name 'calls.jsonl' | head -3); for x in $f; do grep start $x | tail -8 | cut -c1-700; done",
    "find ~/.cache/a -maxdepth 2 -name hook-timings.jsonl | wc -l",
    "bash -c 'f=$(find /x -name '\\''calls.jsonl'\\'' | head -3); echo $f; for x in $f; do grep s $x; done'",
]

_ENUMERATED_DEFINITION_READS = [
    'find $R -name "*.md" | while read f; do cat "$f"; done',
    'R=/x; f=$(find $R -name "*.subagent.md"); cat "$f"',
    f'd=/x/{task_documents.ROLE_DOCUMENT_DIRECTORY}; grep -rl -- "$k" "$d" | while read f; do cat "$f"; done',
    "f=$(ls /x)/a.subagent.md; cat $f",
    f"cat $(ls /x/{task_documents.ROLE_DOCUMENT_DIRECTORY}/*)",
    "f=$(find /x -name '*.subagent.md' | head -3); for x in $f; do grep start $x; done",
    "bash -c 'f=$(find /x -name '\\''*.md'\\''); for x in $f; do cat $x; done'",
]

_NO_DEFINITION_READS = [
    "D=/x; f=$D/a.md; cat ${f}",
    "f=a.md; f=b.py; cat $f",
    "cat dir/{1..3}.py",
    "for f in /x/a? /x/[ab]*; do cat $f; done",
    "rg --regexp=a --regexp=x.subagent.md /x/out.txt",
    "grep -f a -f x.subagent.md /x/out.txt",
    "sed -n -e a -e x.subagent.md /x/out.txt",
    "f=/x/a.md; sed -n 1,5p $f",
    'for f in a.md b.py; do cat "$f"; done',
    "D=/x; for n in a b; do cat $D/$n.md; done",
    "cat dir/{a.py,b.py}",
    "cat bin/codex*",
    "P=/x/scripts/atk; $P wi list",
    "timeout --signal=TERM --kill-after=30s 1800s uv run --script a.py",
    "rg -n -e a -e '^_{5}' -- /x/out.txt",
    "grep -n -e a -e x.subagent.md /x/out.txt",
    "rc=$?; echo $rc",
    'W=/tmp/x && cat "$W/out.log"',
    "env",
    "command -v codex",
    "env -u X uv run pytest -q",
    '{ git status; } > "$W/o.txt"',
    "[ -f a ] && echo ok",
    'cat "$PWD/docs/guide.md"',
    "cat /x/assets/*.svg",
    "cat /x/metadata/*.json",
    "git diff --name-only -z -- '*.py' '*.svg' '*.json' | xargs -0 cat --",
    "python -c 'open(\"a.svg\").read()'; printf '%s' 'example.subagent.md'",
    *_ENUMERATED_READS,
]

_POSSIBLE_DEFINITION_READS = [
    "f=a.md; export f=b.md; cat $f",
    "f=a.md; declare f=b.md; cat $f",
    "f=a.md; local f=b.md; cat $f",
    "f=a.md; readonly f=b.md; cat $f",
    "f=a.md; mapfile f; cat $f",
    "f=a.md; readarray f; cat $f",
    "f=a.md; cat ${f:-b.md}",
    "f=a.md; cat ${f%a}",
    "f=a.md; change() { f=b.md; }; cat $f",
    "cat /p/**",
    "cat $HOME/share/*",
    "cat agent-toolkit/share/*",
    f"cat agent-toolkit/{task_documents.ROLE_DOCUMENT_DIRECTORY}/*",
    "f=$(ls share/*); cat $f",
    'while read f; do cat "$f"; done < list',
    "cat $f; f=a.md",
    "f=a.md; f+=x; cat $f",
    "ls | xargs -r cat --",
    "git diff --name-only -z -- '*.subagent.md' | xargs -0 cat --",
    "git diff --name-only -z -- '*.md' | xargs -0 -r cat --",
    "git diff --name-only -- '*.py' | xargs -r cat --",
    "cat /x/other/*.subagent.md",
    "cat awi*",
    'cat "$ROLE_PATH"',
    "cat docs/$f.md",
    "cat $(resolve /p/x.subagent.md)",
    f'cat "$W/agent-toolkit/{task_documents.ROLE_DOCUMENT_DIRECTORY}/add-wi.subagent.md"',
    'x=$(cat "$f")',
    'env -u X cat "$f"',
    "$CAT /p/x.subagent.md",
    "timeout --foreground 10s cat /p/x.subagent.md",
    *_ENUMERATED_DEFINITION_READS,
]

_NESTED_DEFINITION_READS = [
    "for f in a; do cat /p/x.subagent.md; done",
    "if true; then cat /p/x.subagent.md; fi",
    'echo "$(cat /p/x.subagent.md)"',
    "x=$(cat /p/x.subagent.md)",
    "{ cat /p/x.subagent.md; } > o",
    "bash -c 'cat /p/x.subagent.md; echo done'",
]


def _bash_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], commands: list[str]
) -> dict[str, list[dict]]:
    entries: list[dict] = [{"type": "user", "message": {"role": "user", "content": "作業依頼"}}]
    for index, command in enumerate(commands):
        entries.append(support.claude_call("2026-10-21T00:00:02Z", f"shell-{index}", "Bash", {"command": command}))
        entries.append(support.claude_result("2026-10-21T00:00:03Z", f"shell-{index}", "出力"))
    _output, candidates = reads_support.prepare(tmp_path, monkeypatch, capsys, entries, kind=None)
    by_line = {2 + 2 * index: command for index, command in enumerate(commands)}
    found: dict[str, list[dict]] = {command: [] for command in commands}
    for row in candidates:
        if row["candidate_kind"] in {"definition-body-read", "definition-read-unresolved"}:
            for call in row["calls"]:
                found[by_line[call["line"]]].append({"kind": row["candidate_kind"], **call})
    return found


def test_operations_that_cannot_read_a_definition_are_not_candidates(tmp_path, monkeypatch, capsys) -> None:
    """手順書を読む可能性が無い操作は、読込とも読込未確定とも扱わず、評価必須の候補にしない。"""
    found = _bash_calls(tmp_path, monkeypatch, capsys, _NO_DEFINITION_READS)
    assert {command: calls for command, calls in found.items() if calls} == {}


def test_operations_that_may_read_a_definition_remain_unresolved(tmp_path, monkeypatch, capsys) -> None:
    """手順書を読み得る動的な操作と、前置語の値境界や実行コマンドが未知の区間は、読込未確定に残す。"""
    found = _bash_calls(tmp_path, monkeypatch, capsys, _POSSIBLE_DEFINITION_READS)
    assert {command: [call["kind"] for call in calls] for command, calls in found.items()} == {
        command: ["definition-read-unresolved"] for command in _POSSIBLE_DEFINITION_READS
    }


def test_reads_inside_substitutions_and_compound_commands_are_detected(tmp_path, monkeypatch, capsys) -> None:
    """コマンド置換と複合コマンドの内側の読取も、外側と同じ基準で読込と判定する。"""
    found = _bash_calls(tmp_path, monkeypatch, capsys, _NESTED_DEFINITION_READS)
    assert {command: [(call["kind"], call["targets"]) for call in calls] for command, calls in found.items()} == {
        command: [("definition-body-read", ["/p/x.subagent.md"])] for command in _NESTED_DEFINITION_READS
    }


_FIXED_EXPANSIONS = [
    "C=cat; C=head; $C /p/share/x.subagent.md",
    "f=a.md; f=/p/share/x.subagent.md; cat $f",
    "for f in /p/share/x.subagent.md; do cat $f; done",
    "cat /p/share/{x,y}.subagent.md",
    "D=/p/share; f=${D}/x.subagent.md; cat $f",
]


def test_fixed_expansions_preserve_definition_targets(tmp_path, monkeypatch, capsys) -> None:
    """同一入力で解決した手順書も、公開prepareの読込候補とする。"""
    found = _bash_calls(tmp_path, monkeypatch, capsys, _FIXED_EXPANSIONS)
    assert {command: [call["kind"] for call in calls] for command, calls in found.items()} == {
        command: ["definition-body-read"] for command in _FIXED_EXPANSIONS
    }
    assert all("/p/share/x.subagent.md" in calls[0]["targets"] for calls in found.values())


def test_outer_cell_without_inner_execution_has_no_candidate_for_operations_that_cannot_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    turn_id = "turn-no-read"
    cell = "".join(f"await tools.exec_command({{cmd: {json.dumps(command)}}});" for command in _NO_DEFINITION_READS)
    entries = [
        support.codex_item(
            "2026-10-21T00:00:02Z",
            {"type": "custom_tool_call", "name": "functions.exec", "call_id": "outer", "turn_id": turn_id, "input": cell},
        ),
        reads_support.codex_outer_result("2026-10-21T00:00:03Z", "outer", turn_id),
    ]
    _output, candidates = reads_support.prepare(tmp_path, monkeypatch, capsys, entries, kind=None)
    assert not [row for row in candidates if row["candidate_kind"] in {"definition-body-read", "definition-read-unresolved"}]


@pytest.mark.parametrize("command", _ENUMERATED_READS)
def test_confirmed_enumerated_reads_are_not_unresolved(command: str) -> None:
    _reads, unresolved = session_evidence_tool_calls_definitions._command_reads(command, {}, template=False, confirmed=True)
    assert unresolved == []


@pytest.mark.parametrize("command", _ENUMERATED_DEFINITION_READS)
def test_confirmed_enumerated_definition_reads_remain_unresolved(command: str) -> None:
    _reads, unresolved = session_evidence_tool_calls_definitions._command_reads(command, {}, template=False, confirmed=True)
    assert unresolved


def test_fixed_target_with_substituted_range_is_read_as_definition() -> None:
    command = 'F=/x/roles/a.subagent.md; n=$(grep -n x $F); sed -n "${n}p" $F'
    reads, unresolved = session_evidence_tool_calls_definitions._command_reads(command, {}, template=False, confirmed=True)
    assert unresolved == []
    assert {target for row in reads for target in row["targets"]} == {"/x/roles/a.subagent.md"}
