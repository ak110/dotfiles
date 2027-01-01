from __future__ import annotations

import json
import os
import pathlib
import re
import shlex
import subprocess
import sys
import typing
from collections.abc import Iterator

import pytest

from agent_toolkit._agents_server import (
    antigravity,
    claude_options,
    codex_instructions,
    launch_prompts,
    opencode,
    plugin_root,
    result_contract,
    session_errors,
)
from agent_toolkit._agents_server.state import LaunchKind
from agent_toolkit._common import delegated_session, output_policy, plugin_roots, runtime_environment, task_documents
from agent_toolkit._testing.agents_server_claude_support import _capture_options


@pytest.mark.skipif(os.name == "nt", reason="POSIXシェルによる実行の受入例")
def test_python_runtime_information_runs_json_without_python_on_path(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    executable = tmp_path / "Python's runtime with spaces"
    executable.symlink_to(sys.executable)
    monkeypatch.setattr(sys, "executable", str(executable))
    instructions = launch_prompts.python_runtime_instructions()
    prefix = "POSIX shellでの起動部分: "
    command = next(line.removeprefix(prefix) for line in instructions.splitlines() if line.startswith(prefix))
    code = 'import json; print(json.loads("[3, 7]")[1])'
    result = subprocess.run(
        ["/bin/sh", "-c", command + " -c " + shlex.quote(code)],
        env={"PATH": str(tmp_path)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0
    assert result.stdout == "7\n"
    assert not result.stderr


@pytest.mark.parametrize("existing", [False, True])
def test_plugin_resource_instructions_reject_invalid_toolkit_root(tmp_path: pathlib.Path, existing: bool) -> None:
    root = tmp_path / "toolkit"
    if existing:
        root.mkdir()
    with pytest.raises(plugin_roots.PluginRootError, match="agent-toolkitの実在するskills"):
        launch_prompts.plugin_resource_instructions(root, "codex", str(tmp_path))


def _toolkit(root: pathlib.Path, version: str) -> pathlib.Path:
    (root / ".claude-plugin").mkdir(parents=True)
    (root / ".claude-plugin" / "plugin.json").write_text(
        f'{{"name": "agent-toolkit", "version": "{version}"}}', encoding="utf-8"
    )
    return root


@pytest.mark.parametrize(
    ("dirname", "manifest", "expected"),
    [
        ("agent-basics", True, "agent-basics plugin version: 1.54.0.10257"),
        ("1.54.0.10257", True, None),
        ("agent-basics", False, None),
    ],
)
def test_resource_notice_adds_version_only_for_unversioned_readable_installation(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, dirname: str, *, manifest: bool, expected: str | None
) -> None:
    toolkit = tmp_path / "agent-toolkit"
    (toolkit / "skills").mkdir(parents=True)
    basics = tmp_path / dirname
    if manifest:
        (basics / ".claude-plugin").mkdir(parents=True)
        (basics / ".claude-plugin/plugin.json").write_text('{"name":"agent-basics","version":"1.54.0.10257"}', encoding="utf-8")
    monkeypatch.setattr(plugin_roots, "resolve_plugin_root", lambda *_args: basics)

    lines = launch_prompts.plugin_resource_instructions(toolkit, "codex", str(tmp_path)).splitlines()

    index = lines.index(f"agent-basics plugin root: {basics}")
    versions = [line for line in lines if line.startswith("agent-basics plugin version:")]
    assert versions == ([] if expected is None else [expected])
    if expected is not None:
        assert lines[index + 1] == expected


_SERVER_ROOT = pathlib.Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("starting", [True, False], ids=["start", "continue"])
@pytest.mark.parametrize(
    ("caller_version", "delegated", "expected"),
    [
        ("2.305.2", False, "caller"),
        ("9999.0.0", False, "caller"),
        ("same", False, None),
        (None, False, None),
        ("relative", False, "unknown"),
        ("missing", False, "unknown"),
        ("2.305.2", True, None),
    ],
    ids=["older-caller", "newer-caller", "same-version", "no-caller-cli", "relative-root", "missing-root", "delegated-caller"],
)
def test_resource_instructions_name_caller_launcher_on_version_skew(
    tmp_path: pathlib.Path, starting: bool, caller_version: str | None, delegated: bool, expected: str | None
) -> None:
    server_version = plugin_roots.installed_plugin_version(_SERVER_ROOT, "agent-toolkit")
    assert server_version is not None
    environment = {}
    caller = tmp_path / "caller"
    if caller_version == "relative":
        environment[delegated_session.CALLER_PLUGIN_ROOT_ENV] = "caller"
    elif caller_version == "missing":
        environment[delegated_session.CALLER_PLUGIN_ROOT_ENV] = str(caller)
    elif caller_version is not None:
        _toolkit(caller, server_version if caller_version == "same" else caller_version)
        environment[delegated_session.CALLER_PLUGIN_ROOT_ENV] = str(caller)
    if delegated:
        environment[delegated_session.OWNER_SESSION_ENV] = "parent"
    with runtime_environment.bind(runtime_environment.CallerContext(environment, tmp_path)):
        text = launch_prompts.plugin_resource_instructions(_SERVER_ROOT, "claude", str(tmp_path), starting=starting)
    assert "draft-wi:" not in text
    if expected is None:
        assert 'kind="caller-runtime"' not in text
        return
    assert 'kind="caller-runtime"' in text
    server_command, _note = launch_prompts.plugin_environment.launcher_command(_SERVER_ROOT)
    if expected == "caller":
        caller_command, _note = launch_prompts.plugin_environment.launcher_command(caller)
        assert f"バージョンは {caller_version}（起動部分: {caller_command}）" in text
        assert f"バージョン {server_version}" in text
        assert "合否は、委譲元の起動部分で実行した結果で決めよ" in text
    else:
        assert "委譲元のCLIのバージョンは不明" in text
        assert f"バージョン {server_version}、起動部分: {server_command}" in text
        assert "委譲元が同じ原稿・引数で実行した結果を使え" in text
        assert "委譲先の起動部分での結果だけで合否を確定したり、原稿を差し戻したりしてはいけない" in text
        assert "CLIの判定は未確認" in text
        assert "サブコマンド・引数と原稿の絶対パスを返せ" in text


def test_orchestrator_started_by_supervisor_gets_no_caller_version_notice(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    supervisor = tmp_path / "caller"
    _toolkit(supervisor, "1.0.0")
    work = tmp_path / "work"
    monkeypatch.setattr(launch_prompts.orchestrator_identity, "orchestrator_cwd", lambda: work)
    environment = {delegated_session.CALLER_PLUGIN_ROOT_ENV: str(supervisor)}
    with runtime_environment.bind(runtime_environment.CallerContext(environment, tmp_path)):
        notices = [launch_prompts.plugin_resource_instructions(_SERVER_ROOT, "claude", str(cwd)) for cwd in (work, tmp_path)]
    assert ['kind="caller-runtime"' in notice for notice in notices] == [False, True]


_MARKERS = {
    "intro": "冒頭識別",
    "notice": "通知識別",
    "constraints": "制約識別",
    "result": "返却識別",
    "fenced": "## 囲みの中の見出し識別",
    "delegation": "再委譲識別",
    "scope": "認可識別",
    "worktree": "作業ツリー識別",
    "closing": "終了識別",
    "codex-resume": "圧縮識別",
    "claude-handoff": "交代識別",
    "delegate": "通常識別",
    "explore": "探索識別",
    "shell": "実行識別",
    "write": "書込識別",
    "auto-resume": "再開識別",
    "long-cache-wait": "長い保持の待ち識別",
    "short-cache-wait": "短い保持の待ち識別",
}


def _playbook_fixture(markers: dict[str, str]) -> str:
    return f"""# 委譲先の入口

{markers["intro"]}

## 委譲を受けた担当であることの通知

{markers["notice"]}

## 判断の原則

{markers["constraints"]}

## 確認事項の即時通知

### Claude CodeのAgentツールで委譲された場合

Agent専用の SendMessage

### agents_serverで委譲された場合

atk agents notify

<!-- subagent-result-contract:start -->

## 返却形式の受け渡し

{markers["result"]}

```text
{markers["fenced"]}
```

{launch_prompts.WAIT_STATEMENT_START}のみ、最終行を`待機中: <識別子>`として終えてよい。

<!-- subagent-result-contract:end -->

## 委譲時の厳守事項

{markers["delegation"]}

### 作業対象と認可

{markers["scope"]}

### 作業ツリーの扱い

{markers["worktree"]}

## 返却と終了

{markers["closing"]}

### Codexの自動圧縮

{markers["codex-resume"]}

### Claude Codeの容量通知と交代

{markers["claude-handoff"]}

## Codexの組み込みの委譲で始めた場合

作業の前に読む。

## 起動の種類ごとの役割

### 通常の委譲

{markers["delegate"]}

### 探索

{markers["explore"]}

### 実行

{markers["shell"]}

### 書込

{markers["write"]}

### 自動再開

{markers["auto-resume"]}

### キャッシュの保持が1時間の担当の待ち方

{markers["long-cache-wait"]}

### キャッシュの保持が5分の担当の待ち方

{markers["short-cache-wait"]}
"""


@pytest.fixture(name="playbook")
def _playbook(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[pathlib.Path]:
    path = tmp_path / "subagent.md"
    path.write_text(_playbook_fixture(_MARKERS), encoding="utf-8")
    monkeypatch.setattr(launch_prompts, "SUBAGENT_PLAYBOOK", path)
    launch_prompts._playbook_lines.cache_clear()
    yield path
    launch_prompts._playbook_lines.cache_clear()


_KINDS: tuple[LaunchKind, ...] = ("delegate", "explore", "shell", "write")


@pytest.mark.usefixtures("agents_server_isolation", "playbook")
def test_launch_kinds_reach_sdk_with_their_sections(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    captured = _capture_options(monkeypatch)
    for kind in _KINDS:
        claude_options._build_options(str(tmp_path), "model", "medium", launch_kind=kind)
        delivered = captured["system_prompt"]
        assert isinstance(delivered, str)
        assert delivered.count(_MARKERS["notice"]) == 1, kind
        assert delivered.count(_MARKERS["constraints"]) == 1, kind
        assert delivered.count(_MARKERS["result"]) == 1, kind
        assert _MARKERS["fenced"] in delivered, kind
        assert _MARKERS["auto-resume"] in delivered, kind
        assert delivered.count(_MARKERS[kind]) == 1, kind
        for other in set(_KINDS) - {kind}:
            assert _MARKERS[other] not in delivered, (kind, other)
        for whole_only in ("intro", "closing"):
            assert (_MARKERS[whole_only] in delivered) is (kind == "delegate"), (kind, whole_only)
        assert (launch_prompts.EXPLORE_CAPABILITIES in delivered) is (kind == "explore"), kind


@pytest.mark.usefixtures("agents_server_isolation", "playbook")
@pytest.mark.parametrize("kind", _KINDS)
def test_every_backend_delivers_the_same_launch_body(
    kind: LaunchKind, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(opencode.host_homes, "claude_config_dir", lambda: tmp_path / "claude")
    captured = _capture_options(monkeypatch)
    claude_options._build_options(str(tmp_path), "model", "medium", launch_kind=kind)
    codex = codex_instructions.codex_instruction_fields(kind)
    delivered = {
        "claude": captured["system_prompt"],
        "codex": codex["developerInstructions"],
        "opencode": opencode.system_prompt(kind),
        "agy": antigravity._system_prompt(kind),
    }
    for engine, prompt in delivered.items():
        assert isinstance(prompt, str)
        assert prompt.count(_MARKERS["scope"]) == 1, engine
        for adjacent in ("delegation", "worktree"):
            assert (_MARKERS[adjacent] in prompt) is (kind == "delegate"), (engine, adjacent)
        if engine != "codex":
            assert prompt.count(launch_prompts.launch_prompt(kind, auto_resume=engine != "agy")) == 1, engine
            assert "WebFetch・WebSearch" not in prompt
        assert (launch_prompts.WAIT_STATEMENT_START in prompt) is (engine != "agy"), engine
        assert prompt.count(antigravity.SCRIPT_INPUT_NOTICE) == (engine == "agy"), engine
    assert codex["baseInstructions"] == _MARKERS["notice"]
    developer = codex["developerInstructions"]
    assert _MARKERS["notice"] not in developer
    assert launch_prompts.NOTICE_HEADING not in developer
    assert developer.count(_MARKERS["constraints"]) == 1
    assert developer.count(_MARKERS[kind]) == 1
    assert developer.count(_MARKERS["result"]) == 1
    assert developer.count(_MARKERS["codex-resume"]) == 1
    assert developer.count(_MARKERS["auto-resume"]) == 1
    for marker in ("claude-handoff", "long-cache-wait", "short-cache-wait"):
        assert _MARKERS[marker] not in developer
    assert ("WebFetch・WebSearch" in developer) is (kind == "explore")
    for engine, prompt in delivered.items():
        assert isinstance(prompt, str)
        assert prompt.count(output_policy.CODEX_WAITING) == (engine == "codex"), engine
        if engine == "claude":
            assert (_MARKERS["claude-handoff"] in prompt) is (kind == "delegate")
    assert launch_prompts.base_instructions() == _MARKERS["notice"]


@pytest.mark.parametrize(
    ("removed", "message"),
    [
        ("## 委譲を受けた担当であることの通知", "##「委譲を受けた担当であることの通知」が無い"),
        ("### 作業対象と認可", "###「作業対象と認可」が無い"),
        ("### 探索", "###「探索」が無い"),
        ("<!-- subagent-result-contract:end -->", "subagent-result-contract"),
    ],
)
def test_missing_heading_or_marker_fails_with_source_and_heading(playbook: pathlib.Path, removed: str, message: str) -> None:
    playbook.write_text(_playbook_fixture(_MARKERS).replace(removed, ""), encoding="utf-8")
    with pytest.raises(session_errors.ActionableRuntimeError) as raised:
        launch_prompts.launch_prompt("explore")
    assert str(playbook) in str(raised.value)
    assert message in str(raised.value)


@pytest.mark.parametrize("kind", _KINDS)
def test_distributed_playbook_assembles_every_launch_kind(kind: LaunchKind) -> None:
    launch_prompts._playbook_lines.cache_clear()
    body = launch_prompts.launch_prompt(kind)
    assert body.count(launch_prompts.base_instructions()) == 1
    assert body.count("## " + launch_prompts.PRINCIPLES_HEADING) == 1
    scope = launch_prompts._body(3, "作業対象と認可", within=launch_prompts._section(2, "委譲時の厳守事項"))
    assert body.count(scope) == 1
    assert body.count(launch_prompts.result_contract()) == 1
    assert "## 返却形式の受け渡し" in launch_prompts.result_contract()
    assert "## " + launch_prompts.ROLES_HEADING not in body
    assert launch_prompts.auto_resume_notice()


# test-copy-contract: 起動側とフック側の区分を比べ、スキルを使わない軽量の委譲先へスキルの起動を案内する不整合を防ぐ。
def test_lightweight_launch_kinds_match_hook_copy() -> None:
    assert delegated_session.LIGHTWEIGHT_LAUNCH_KINDS == launch_prompts.LIGHTWEIGHT_LAUNCH_KINDS


def test_explore_prohibition_excludes_own_work_contract_and_named_record() -> None:
    exception = "起動の通知が示す自分の起動依頼と作業契約、依頼が絶対パスで名指しした記録先への書き込みは、この禁止に含まない"
    launch_prompts._playbook_lines.cache_clear()
    delivered = launch_prompts.launch_prompt("explore")
    assert exception in delivered
    assert "読むだけにし" in delivered


def test_initial_skill_ranges_reconstruct_both_distributions() -> None:
    text = launch_prompts.plugin_resource_instructions(_SERVER_ROOT, "codex", str(_SERVER_ROOT), starting=True)
    for root in (_SERVER_ROOT, _SERVER_ROOT.parent / "agent-basics"):
        prefix = root.name + ": "
        skills = {path.parent.name: path.read_bytes() for path in (root / "skills").glob("*/SKILL.md")}
        large = {name for name, data in skills.items() if len(data) > 24_000}
        matched = [line.removeprefix(prefix) for line in text.splitlines() if line.startswith(prefix)]
        if not large:
            assert not matched
            continue
        assert len(matched) == 1
        ranges = dict(entry.split(":") for entry in matched[0].split())
        assert ranges and ranges.keys() == large
        for name, ends in ranges.items():
            lines = skills[name].splitlines(keepends=True)
            parts = []
            start = 0
            for end in map(int, ends.split(",")):
                assert start < end <= len(lines)
                parts.append(b"".join(lines[start:end]))
                assert len(parts[-1]) <= 24_000
                start = end
            assert b"".join(parts) == skills[name]


@pytest.mark.parametrize("role", ["exec-review", "add-wi", "wi-draft-review", "process-loop-audit"])
def test_codex_role_launches_receive_the_reading_unit_notice_once(role: str) -> None:
    declaration = task_documents.read_declaration(task_documents.require_role_document(_SERVER_ROOT, role))
    assert not isinstance(declaration, str)
    text = launch_prompts.plugin_resource_instructions(
        _SERVER_ROOT, "codex", str(_SERVER_ROOT), starting=True, launch_kind=declaration.launch_kind
    )
    assert text.count("長いskills/*/SKILL.mdの区間末尾行を示す") == 1
    assert text.count('// @exec: {"max_output_tokens":20000}') == 1
    assert "表に載る条件は長さだけで、必読の指定ではない" in text
    for host in ("claude", "agy"):
        other = launch_prompts.plugin_resource_instructions(
            _SERVER_ROOT, host, str(_SERVER_ROOT), starting=True, launch_kind=declaration.launch_kind
        )
        assert "区間末尾行" not in other


def test_reading_ranges_follow_installed_versions_with_bounded_storage(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    toolkit = _toolkit(tmp_path / "toolkit", "1.0.0")
    monkeypatch.setattr(plugin_roots, "resolve_plugin_root", lambda *_args: tmp_path / "basics")
    skill = toolkit / "skills/example/SKILL.md"
    skill.parent.mkdir(parents=True)
    manifest = toolkit / ".claude-plugin/plugin.json"
    line = ("例" * 7999 + "a\r\n").encode()
    skill.write_bytes(line)
    assert "example:" not in launch_prompts.plugin_resource_instructions(toolkit, "codex", str(tmp_path), starting=True)
    cache = launch_prompts._reading_ranges
    capacity = cache.cache_info().maxsize
    assert capacity is not None
    for number in range(1, capacity + 3):
        manifest.write_text(f'{{"name":"agent-toolkit","version":"1.0.{number}"}}', encoding="utf-8")
        skill.write_bytes(b"\n" * number + line + b"x")
        text = launch_prompts.plugin_resource_instructions(toolkit, "codex", str(tmp_path), starting=True)
        assert f"example:{number},{number + 1},{number + 2}" in text
        misses = cache.cache_info().misses
        assert launch_prompts.plugin_resource_instructions(toolkit, "codex", str(tmp_path), starting=True) == text
        assert cache.cache_info().misses == misses
    assert cache.cache_info().currsize == capacity


def test_excessive_line_does_not_offer_partial_ranges(tmp_path: pathlib.Path) -> None:
    skill = tmp_path / "SKILL.md"
    skill.write_bytes(b"x\n" + b"x" * 24_001 + b"\nx")
    assert not launch_prompts._reading_ends(skill)


@pytest.mark.parametrize("codex", [False, True])
def test_immediate_notification_uses_only_the_launch_kinds_supported_channel(*, codex: bool) -> None:
    prompt = launch_prompts.launch_prompt("delegate", codex=codex)
    assert "atk agents notify" in prompt
    assert "完了報告へ含める" in prompt
    assert "未設定" in prompt
    assert "SendMessage" not in prompt
    assert 'to: "main"' not in prompt
    original = launch_prompts.SUBAGENT_PLAYBOOK.read_text(encoding="utf-8")
    assert "Claude Codeの`Agent`ツールの委譲先だけが" in original
    assert '`SendMessage`（`to: "main"`）' in original
    native = original.partition("### Claude CodeのAgentツールで委譲された場合")[2].partition("### agents_server")[0]
    assert native.index("`AGENT_TOOLKIT_OWNER_SESSION`の有無だけ") < native.index("`atk agents notify`で送る")
    assert native.index("`atk agents notify`で送る") < native.index("未設定の場合に限り") < native.index("`SendMessage`")
    assert "送信失敗は未送達が確実なときだけ再送する。" in native
    assert "環境変数はプロンプトには現れない" in original
    assert "値は表示も記録もせず" in original
    for kind in ("explore", "shell", "write"):
        lightweight = launch_prompts.launch_prompt(kind, codex=codex)
        assert "SendMessage" not in lightweight
        assert "atk agents notify" not in lightweight


@pytest.mark.parametrize("variant", ["missing", "duplicate", "reversed", "outside", "empty-server"])
def test_delegate_notification_rejects_malformed_native_notice_without_affecting_lightweight(
    playbook: pathlib.Path, variant: str
) -> None:
    native = "### Claude CodeのAgentツールで委譲された場合"
    server = "### agents_serverで委譲された場合"
    original = playbook.read_text(encoding="utf-8")
    match variant:
        case "missing":
            changed = original.replace(native, "### 別の見出し")
        case "duplicate":
            changed = original.replace(native, f"{native}\n\n重複\n\n{native}")
        case "reversed":
            changed = original.replace(native, "### 仮見出し").replace(server, native).replace("### 仮見出し", server)
        case "empty-server":
            changed = original.replace("atk agents notify", "")
        case _:
            changed = original.replace(native, f"## 別の節\n\n{native}")
    playbook.write_text(changed, encoding="utf-8")

    with pytest.raises(session_errors.ActionableRuntimeError, match="起動の本文を取り出すファイル"):
        launch_prompts.launch_prompt("delegate")
    for kind in ("explore", "shell", "write"):
        assert "atk agents notify" not in launch_prompts.launch_prompt(kind)


@pytest.mark.parametrize("kind", _KINDS)
def test_antigravity_is_only_told_not_to_end_its_turn_while_waiting(kind: LaunchKind) -> None:
    prompt = antigravity._system_prompt(kind)
    assert launch_prompts.PUBLIC_WAIT_NOTICE in prompt
    rest = prompt.replace(launch_prompts.PUBLIC_WAIT_NOTICE, "")
    assert "待機中: <" not in rest + result_contract.initial_result_guidance(kind, None, "agy")
    for engine in ("claude", "codex", "opencode"):
        guidance = result_contract.initial_result_guidance("delegate", None, engine)
        assert guidance.endswith("待機中: <実行識別子>")


def _project_skill(directory: pathlib.Path, name: str) -> pathlib.Path:
    path = directory / ".claude/skills" / name / "SKILL.md"
    path.parent.mkdir(parents=True)
    path.write_text("---\nname: x\n---\n", encoding="utf-8")
    return path


@pytest.mark.parametrize(
    ("host", "launch_kind", "listed"),
    [("codex", "delegate", True), ("agy", "delegate", True), ("codex", "explore", False), ("claude", "delegate", False)],
)
def test_project_skill_paths_reach_engines_that_do_not_discover_them(
    tmp_path: pathlib.Path, host: str, launch_kind: LaunchKind, listed: bool
) -> None:
    outside = _project_skill(tmp_path, "outside")
    repository = tmp_path / "repo"
    (repository / ".git").mkdir(parents=True)
    review = _project_skill(repository, "code-review")
    shadowed = _project_skill(repository, "verify")
    cwd = repository / "sub"
    nearer = _project_skill(cwd, "verify")

    text = launch_prompts.plugin_resource_instructions(_SERVER_ROOT, host, str(cwd), starting=True, launch_kind=launch_kind)

    lines = text.splitlines()
    assert (f"code-review: {review}" in lines) is listed
    assert (f"verify: {nearer}" in lines) is listed
    assert str(shadowed) not in text
    assert str(outside) not in text


@pytest.mark.parametrize("host", ["codex", "agy"])
def test_project_skills_the_host_reads_by_itself_are_not_listed_again(tmp_path: pathlib.Path, host: str) -> None:
    repository = tmp_path / "repo"
    (repository / ".git").mkdir(parents=True)
    native = _project_skill(repository, "verify")
    only_claude = _project_skill(repository, "code-review")
    shared = repository / ".agents/skills/verify"
    shared.mkdir(parents=True)
    (shared / "SKILL.md").write_text(native.read_text(encoding="utf-8"), encoding="utf-8")

    text = launch_prompts.plugin_resource_instructions(_SERVER_ROOT, host, str(repository), starting=True)
    assert f"code-review: {only_claude}" in text.splitlines()
    assert str(native) not in text

    (shared.parent / "code-review").mkdir()
    (shared.parent / "code-review/SKILL.md").write_text("---\nname: x\n---\n", encoding="utf-8")
    text = launch_prompts.plugin_resource_instructions(_SERVER_ROOT, host, str(repository), starting=True)
    assert "プロジェクトのスキル" not in text


def _launched(host: str, cwd: pathlib.Path, launch_kind: LaunchKind = "delegate") -> str:
    return launch_prompts.plugin_resource_instructions(_SERVER_ROOT, host, str(cwd), starting=True, launch_kind=launch_kind)


def test_claude_rules_reach_codex_without_a_search(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = tmp_path / "home/.claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    repository = tmp_path / "group/repo"
    cwd = repository / "sub"
    (repository / ".git").mkdir(parents=True)
    cwd.mkdir()
    absent = _launched("codex", cwd)
    assert "実在するものはない。" in absent and str(tmp_path) not in absent

    read = [
        config / "CLAUDE.md",
        repository / ".claude/rules/nested/style.md",
        repository / "CLAUDE.local.md",
        tmp_path / "group/CLAUDE.md",
    ]
    shadowed = repository / "CLAUDE.md"
    for path in (*read, shadowed, repository / "AGENTS.md"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("規範\n", encoding="utf-8")
    lines = _launched("codex", cwd).splitlines()
    assert {str(path) for path in read} <= set(lines)
    assert str(shadowed) not in lines
    for host, kind in (("claude", "delegate"), ("codex", "explore")):
        assert "Codexが自分で読まない" not in _launched(host, cwd, typing.cast(LaunchKind, kind))


def test_linked_claude_rules_are_listed_once(tmp_path: pathlib.Path) -> None:
    repository, shared = tmp_path / "repo", tmp_path / "shared"
    rules = repository / ".claude/rules"
    (rules / "local").mkdir(parents=True)
    (repository / ".git").mkdir()
    shared.mkdir()
    for path in (rules / "local/direct.md", shared / "shared.md", tmp_path / "single.md"):
        path.write_text("規範\n", encoding="utf-8")
    try:
        (rules / "linked").symlink_to(shared, target_is_directory=True)
        (rules / "single.md").symlink_to(tmp_path / "single.md")
        (shared / "loop").symlink_to(rules, target_is_directory=True)
        (rules / "again").symlink_to(rules, target_is_directory=True)
    except OSError:
        pytest.skip("リンクを作る権限がない")
    lines = _launched("codex", repository).splitlines()
    for name in ("direct.md", "shared.md", "single.md"):
        assert len([line for line in lines if line.startswith(str(repository)) and line.endswith(name)]) == 1


_RUN_TO_END_SCREEN = """
const replies = [{session_id: 7, output: "a"}, {session_id: 7, output: "b"}, {exit_code: 3, output: "c"}];
const calls = [], shown = [];
const reply = name => async args => { calls.push([name, args.session_id ?? args.cmd]); return replies.shift(); };
const tools = {exec_command: reply("exec_command"), write_stdin: reply("write_stdin")};
const text = value => shown.push(value.output);
await eval(process.argv[1])("make test");
console.log(JSON.stringify({calls, shown}));
"""


@pytest.mark.parametrize("source", ["launch_notice", "host_skill"])
def test_codex_function_keeps_waiting_in_the_same_cell_until_the_command_ends(source: str) -> None:
    skill = (plugin_root.SERVER_PLUGIN_ROOT / "skills" / "host-codex" / "SKILL.md").read_text(encoding="utf-8")
    body = output_policy.CODEX_WAITING if source == "launch_notice" else skill
    form = re.search(r"async cmd=>\{.*\}\}", body)
    assert form is not None
    result = subprocess.run(
        ["node", "--input-type=module", "-e", _RUN_TO_END_SCREEN, form[0]],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    assert json.loads(result.stdout) == {
        "calls": [["exec_command", "make test"], ["write_stdin", 7], ["write_stdin", 7]],
        "shown": ["a", "b", "c"],
    }


def test_builtin_codex_reading_step_is_not_sent_to_server_launches() -> None:
    launch_prompts._playbook_lines.cache_clear()
    step = "作業の前に`agent-toolkit:host-codex/SKILL.md`"
    assert step in launch_prompts.SUBAGENT_PLAYBOOK.read_text(encoding="utf-8")
    assert step not in launch_prompts.launch_prompt("delegate")


def test_project_without_skills_adds_no_notice(tmp_path: pathlib.Path) -> None:
    text = launch_prompts.plugin_resource_instructions(_SERVER_ROOT, "codex", str(tmp_path), starting=True)
    assert "プロジェクトのスキル" not in text
