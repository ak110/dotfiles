import re
import tomllib
from pathlib import Path

import pytest
import sync_generated_files as subject
from agent_toolkit._agents_server.launch_requests import validate_start_inputs
from agent_toolkit._common import agents_server_tools, context_policy, task_documents
from agent_toolkit._testing.delegation_contract_support import _generated_input_errors
from agent_toolkit._testing.git_repository import init_repository


def test_runs_all_generators_in_order(monkeypatch) -> None:
    called: list[str] = []

    def fake_run(path: str) -> int:
        called.append(path)
        return 0

    monkeypatch.setattr(subject, "run_generator", fake_run)
    monkeypatch.setattr(subject, "sync_quality_principles", lambda: called.append("quality"))
    monkeypatch.setattr(subject, "sync_return_contracts", lambda: called.append("returns"))
    monkeypatch.setattr(subject, "sync_input_contracts", lambda: called.append("inputs"))
    monkeypatch.setattr(subject, "sync_context_settings", lambda: called.append("context"))
    assert subject.main([]) == 0
    assert called == ["quality", "returns", "inputs", "context", *subject.GENERATORS]


def test_aggregates_failures_without_stopping(monkeypatch, capsys) -> None:
    called: list[str] = []

    def fake_run(path: str) -> int:
        called.append(path)
        return int(path in subject.GENERATORS[::2])

    monkeypatch.setattr(subject, "run_generator", fake_run)
    monkeypatch.setattr(subject, "sync_quality_principles", lambda: None)
    monkeypatch.setattr(subject, "sync_return_contracts", lambda: None)
    monkeypatch.setattr(subject, "sync_input_contracts", lambda: None)
    monkeypatch.setattr(subject, "sync_context_settings", lambda: None)
    assert subject.main([]) == 1
    assert called == list(subject.GENERATORS)
    raw = capsys.readouterr().err
    errors = _formatter_errors(raw)
    assert {error["file"] for error in errors} == set(subject.GENERATORS[::2])
    assert all(error["message"].startswith("生成に失敗。") for error in errors)


@pytest.mark.parametrize(
    ("arguments", "generator_exit", "expected"),
    [(["--fail-on-change"], 0, 1), ([], 0, 0), (["--fail-on-change"], 1, 1)],
)
def test_sync_reports_only_changes_it_made(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    arguments: list[str],
    generator_exit: int,
    expected: int,
) -> None:
    repo = init_repository(
        tmp_path,
        files={
            "unrelated.txt": "original",
            "役割 文書.txt": "before",
            "generated.txt": "before",
            "restored.txt": "canonical",
            "removed.txt": "obsolete",
        },
        commit_message="生成物の旧版を保存",
    )
    (repo / "unrelated.txt").write_text("work in progress", encoding="utf-8")
    (repo / "役割 文書.txt").write_text("stale", encoding="utf-8")
    (repo / "restored.txt").write_text("stale", encoding="utf-8")

    def update_contracts() -> None:
        (repo / "役割 文書.txt").write_text("canonical", encoding="utf-8")

    def update_generated(_path: str) -> int:
        (repo / "generated.txt").write_text("canonical", encoding="utf-8")
        (repo / "restored.txt").write_text("canonical", encoding="utf-8")
        (repo / "added.txt").write_text("new", encoding="utf-8")
        (repo / "removed.txt").unlink(missing_ok=True)
        return generator_exit

    monkeypatch.setattr(subject, "REPO_ROOT", repo)
    monkeypatch.setattr(subject, "sync_quality_principles", update_contracts)
    monkeypatch.setattr(subject, "sync_return_contracts", lambda: None)
    monkeypatch.setattr(subject, "sync_input_contracts", lambda: None)
    monkeypatch.setattr(subject, "sync_context_settings", lambda: None)
    monkeypatch.setattr(subject, "run_generator", update_generated)
    assert subject.main(arguments) == expected
    output = capsys.readouterr().err
    assert (repo / "役割 文書.txt").read_text(encoding="utf-8") == "canonical"
    assert (repo / "generated.txt").read_text(encoding="utf-8") == "canonical"

    if generator_exit:
        assert "生成に失敗" in output
        assert "同期で生成物を更新" not in output
    elif arguments:
        assert [
            error["file"] for error in _formatter_errors(output) if error["message"].startswith("同期で生成物を更新。")
        ] == [
            "added.txt",
            "generated.txt",
            "removed.txt",
            "restored.txt",
            "役割 文書.txt",
        ]
        assert "uv run --frozen python scripts/sync_generated_files.py" in output
        assert subject.main(arguments) == 0
        assert not capsys.readouterr().err
    else:
        assert not output


def _formatter_errors(output: str) -> list[dict[str, str]]:
    config = tomllib.loads((Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(encoding="utf-8"))
    pattern = config["tool"]["pyfltr"]["custom-commands"]["sync-generated-files"]["error-pattern"]
    return [match.groupdict() for line in output.splitlines() if (match := re.fullmatch(pattern, line))]


@pytest.mark.parametrize(
    ("function", "arguments", "message"),
    [
        ("sync_quality_principles", [], "契約本文の同期に失敗"),
        ("_worktree_changes", ["--fail-on-change"], "同期の差分確認に失敗"),
    ],
)
def test_formatter_receives_failure_as_diagnostic(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], function: str, arguments: list[str], message: str
) -> None:
    def fail(*_args: object) -> None:
        raise OSError("同期テスト")

    monkeypatch.setattr(subject, function, fail)
    assert subject.main(arguments) == 1
    [error] = _formatter_errors(capsys.readouterr().err)
    assert error["file"] == "scripts/sync_generated_files.py"
    assert error["severity"] == "error"
    assert error["message"].startswith(message)
    assert "次の操作:" in error["message"]


@pytest.mark.parametrize("arguments,code", [(["--help"], 0), (["--check"], 2), (["--unknown"], 2), (["extra"], 2)])
def test_input_is_handled_before_generation(monkeypatch, capsys, arguments, code) -> None:
    calls = []
    monkeypatch.setattr(subject.subprocess, "run", lambda *args, **kwargs: calls.append(args))
    monkeypatch.setattr(subject, "sync_quality_principles", lambda: calls.append("quality"))
    monkeypatch.setattr(subject, "sync_return_contracts", lambda: calls.append("returns"))
    monkeypatch.setattr(subject, "sync_input_contracts", lambda: calls.append("inputs"))
    monkeypatch.setattr(subject, "sync_context_settings", lambda: calls.append("context"))
    with pytest.raises(SystemExit) as error:
        subject.main(arguments)
    assert error.value.code == code
    assert not calls
    output = capsys.readouterr()
    assert output.out if code == 0 else output.err


@pytest.mark.parametrize("embedded", [False, True])
@pytest.mark.parametrize(
    "required,optional",
    [
        ("必須,追加", "任意"),
        ("", ""),
        ("改名", "任意,追加"),
        ("必須", "改名"),
        ("必須", ",".join(f"長い任意入力の項目{index}" for index in range(20))),
    ],
)
def test_input_contract_tracks_declaration_changes(tmp_path: Path, embedded: bool, required: str, optional: str) -> None:
    """新役割の全入力の追加・削除・改名を同期し、内部手順と入力説明を保つ。"""
    plugin = tmp_path / "agent-toolkit"
    source = task_documents.role_document_directory(plugin) / "new-role.subagent.md"
    source.parent.mkdir(parents=True)
    original = (
        "---\nmode: explore\nmodel_type: chores\nrequired_inputs: [必須]\n"
        "optional_inputs: [任意]\nwrites_worktree: false\n---\n# 新役割\n\n内部手順。\n"
    )
    source.write_text(original, encoding="utf-8")
    target = (
        plugin / "skills/example/SKILL.md"
        if embedded
        else task_documents.role_document_directory(plugin) / "new-role.parent.md"
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        "# 呼出側\n\n## 契約\n\n```text\n起動対象: new-role.subagent.md\n```\n\n"
        "<!-- input-contract:new-role:start -->\n旧一覧\n<!-- input-contract:new-role:end -->\n\n入力値の説明。\n",
        encoding="utf-8",
    )
    assert _generated_input_errors(plugin)
    subject.sync_input_contracts(tmp_path)
    assert not _generated_input_errors(plugin)
    first = target.read_bytes()
    subject.sync_input_contracts(tmp_path)
    assert target.read_bytes() == first
    source.write_text(
        original.replace("required_inputs: [必須]", f"required_inputs: [{required}]").replace(
            "optional_inputs: [任意]", f"optional_inputs: [{optional}]"
        ),
        encoding="utf-8",
    )
    assert _generated_input_errors(plugin)
    subject.sync_input_contracts(tmp_path)
    assert not _generated_input_errors(plugin)
    text = target.read_text(encoding="utf-8")
    assert task_documents.INPUT_CONTRACT_NOTICE in text
    assert "起動の準備で`<役割名>.subagent.md`の本文は読まず" in text
    assert "入力値の説明。" in text and "内部手順。" not in text
    assert "この役割自身への定型の継続指示はない。" in text
    for label, names in (("必須入力名", required), ("任意入力名", optional)):
        if names:
            listed = [line for line in text.splitlines() if line.startswith(f"- {label}: ")]
            assert re.findall(r"`([^`]+)`", "\n".join(listed)) == names.split(",")
            assert all(len(line) <= 114 for line in listed)
        elif label == "任意入力名":
            assert "任意入力名:" not in text
    target.write_text(text.replace("必須入力名:", "任意入力名:"), encoding="utf-8")
    assert _generated_input_errors(plugin)


def test_input_contract_detects_a_changed_continuation(tmp_path: Path) -> None:
    plugin = tmp_path / "agent-toolkit"
    roles = task_documents.role_document_directory(plugin)
    roles.mkdir(parents=True)
    source = roles / "test-role.subagent.md"
    source.write_text(
        "---\nmode: delegate\nmodel_type: review\nwrites_worktree: false\nrequired_inputs: []\n"
        "continuations:\n- instruction: 証拠を確認せよ\n  required: [証拠]\n  optional: [備考]\n---\n# 担当\n",
        encoding="utf-8",
    )
    target = roles / "test-role.parent.md"
    target.write_text(
        "# 呼出側\n\n```text\n起動対象: test-role.subagent.md\n```\n\n"
        "<!-- input-contract:test-role:start -->\n<!-- input-contract:test-role:end -->\n",
        encoding="utf-8",
    )
    subject.sync_input_contracts(tmp_path)
    assert not _generated_input_errors(plugin)
    generated = target.read_text(encoding="utf-8")
    assert "  - `証拠を確認せよ`\n    - 必須: `証拠`\n    - 任意: `備考`" in generated
    source.write_text(source.read_text(encoding="utf-8").replace("optional: [備考]", "optional: [条件]"), encoding="utf-8")
    assert _generated_input_errors(plugin)
    subject.sync_input_contracts(tmp_path)
    assert not _generated_input_errors(plugin)
    assert "    - 任意: `条件`" in target.read_text(encoding="utf-8")


@pytest.mark.parametrize("mode", task_documents.LAUNCH_KINDS)
def test_input_contract_names_whole_contract_only_for_normal_launch(tmp_path: Path, mode: str) -> None:
    """通常起動の生成契約だけが全体作業契約の準備と公開入力を案内し、軽量の起動には前提を加えない。"""
    source = task_documents.role_document_directory(tmp_path) / "new-role.subagent.md"
    source.parent.mkdir(parents=True)
    source.write_text(
        f"---\nmode: {mode}\nmodel_type: chores\nrequired_inputs: [必須]\nwrites_worktree: false\n---\n# 新役割\n",
        encoding="utf-8",
    )
    body = task_documents.input_contract_body(source)
    assert ("whole_contract_path" in body) == (mode == "delegate")
    assert "準備はこの契約の入力一覧で完結する" not in body


def test_wi_draft_review_generated_arguments_match_start() -> None:
    roles = task_documents.role_document_directory(subject.REPO_ROOT / "agent-toolkit")
    role = "wi-draft-review"
    document = (roles / f"{role}.parent.md").read_text(encoding="utf-8")
    section = document.split(f"<!-- input-contract:{role}:start -->", 1)[1].split(f"<!-- input-contract:{role}:end -->", 1)[0]
    preparation = section.split("通常起動", 1)[1].split("\n\n", 1)[0]
    role_inputs = {
        name: "値"
        for line in section.splitlines()
        if line.startswith("- 必須入力名: ")
        for name in re.findall(r"`([^`]+)`", line)
    }
    keys = list(dict.fromkeys(re.findall(r"`([a-z_]+)`", preparation)))
    assert "`agents_server.start`" in preparation
    assert keys == ["subagent_md_path", "extra_params", "mode", "whole_contract_path"]
    assert "`mode`は省略" in preparation
    explicit = re.search(r"`mode: (\w+)`", preparation)
    assert explicit is not None
    arguments = {
        keys[0]: str(roles / f"{role}.subagent.md"),
        keys[1]: role_inputs,
        keys[3]: str(roles / "whole-contract.md"),
    }
    implicit = agents_server_tools.start_mode("start", arguments)
    assert implicit is not None
    validate_start_inputs(implicit, **arguments)
    declared = agents_server_tools.start_mode("start", {"mode": explicit[1], **arguments})
    assert declared == implicit
    validate_start_inputs(declared, **arguments)
    with pytest.raises(ValueError, match="受理しない.*extra_params.*subagent_md_path"):
        validate_start_inputs("delegate", prompt="依頼", **arguments)


def test_input_sync_checks_all_boundaries_before_writing(tmp_path: Path) -> None:
    """後続の生成境界が欠けても、先行契約を変更しない。"""
    plugin = tmp_path / "agent-toolkit"
    roles = task_documents.role_document_directory(plugin)
    roles.mkdir(parents=True)
    for role in ("first", "last"):
        (roles / f"{role}.subagent.md").write_text(
            "---\nmode: explore\nmodel_type: chores\nrequired_inputs: []\nwrites_worktree: false\n---\n",
            encoding="utf-8",
        )
        (roles / f"{role}.parent.md").write_text(
            f"# 起動\n\n```text\n起動対象: {role}.subagent.md\n```\n"
            + (
                "<!-- input-contract:first:start -->\n旧一覧\n<!-- input-contract:first:end -->"
                if role == "first"
                else "境界なし"
            ),
            encoding="utf-8",
        )
    first = roles / "first.parent.md"
    before = first.read_bytes()
    with pytest.raises(ValueError, match="入力生成境界"):
        subject.sync_input_contracts(tmp_path)
    assert first.read_bytes() == before


def test_quality_source_updates_every_delivery_target(tmp_path: Path) -> None:
    for _, key, title, _ in subject.QUALITY_TARGETS:
        source = tmp_path / subject.quality_source_path(key)
        source.parent.mkdir(parents=True, exist_ok=True)
        previous = source.read_text(encoding="utf-8") if source.exists() else "# 品質\n\n## 前置き\n\n前置き本文。\n"
        source.write_text(f"{previous}\n## {title}\n\n{title}の本文。\n\n## 配送対象外\n\n対象外。\n", encoding="utf-8")
    targets: dict[Path, list[str]] = {}
    for relative, key, _, _ in subject.QUALITY_TARGETS:
        targets.setdefault(tmp_path / relative, []).append(key)
    for path, keys in targets.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        blocks = "\n".join(
            f"<!-- {subject.quality_marker(key)}:{key}:start -->\n旧本文。\n<!-- {subject.quality_marker(key)}:{key}:end -->"
            for key in keys
        )
        path.write_text(f"# 固有規範\n\n認可本文。\n{blocks}\n末尾の規約。\n", encoding="utf-8")

    subject.sync_quality_principles(tmp_path)

    for relative, _, title, _ in subject.QUALITY_TARGETS:
        text = (tmp_path / relative).read_text(encoding="utf-8")
        assert f"{title}の本文。" in text
        assert "認可本文。" in text and text.endswith("末尾の規約。\n")
        assert "前置き本文。" not in text and "対象外。" not in text and "旧本文。" not in text
    relative, key, title, _ = subject.QUALITY_TARGETS[0]
    source = tmp_path / subject.quality_source_path(key)
    source.write_text(source.read_text(encoding="utf-8").replace(f"{title}の本文。", "改訂した本文。"), encoding="utf-8")
    subject.sync_quality_principles(tmp_path)
    assert "改訂した本文。" in (tmp_path / relative).read_text(encoding="utf-8")


def test_quality_sync_failure_stops_downstream_generation(monkeypatch, capsys) -> None:
    """品質核を同期できないときは、旧本文の配布物を生成する前に原因を返す。"""

    def fail() -> None:
        raise ValueError("factsの生成境界が一意でない")

    calls: list[str] = []
    monkeypatch.setattr(subject, "sync_quality_principles", fail)
    monkeypatch.setattr(subject, "run_generator", calls.append)
    assert subject.main([]) == 1
    assert not calls
    assert "factsの生成境界が一意でない" in capsys.readouterr().err


@pytest.mark.parametrize("relative,key,title,level", subject.QUALITY_TARGETS)
def test_real_split_quality_sources_preserve_generated_body(tmp_path, monkeypatch, relative, key, title, level) -> None:
    monkeypatch.setattr(subject, "QUALITY_TARGETS", ((relative, key, title, level),))
    source_relative = subject.quality_source_path(key)
    source = tmp_path / source_relative
    source.parent.mkdir(parents=True)
    source.write_bytes((subject.REPO_ROOT / source_relative).read_bytes())
    target = tmp_path / relative
    target.parent.mkdir(parents=True)
    before = (subject.REPO_ROOT / relative).read_text(encoding="utf-8")
    target.write_text(before, encoding="utf-8")
    subject.sync_quality_principles(tmp_path)
    after = target.read_text(encoding="utf-8")
    start = f"<!-- {subject.quality_marker(key)}:{key}:start -->"
    end = f"<!-- {subject.quality_marker(key)}:{key}:end -->"
    before_prefix, before_block = before.split(start)
    before_body, before_suffix = before_block.split(end)
    after_prefix, after_block = after.split(start)
    after_body, after_suffix = after_block.split(end)
    assert (after_prefix, after_suffix) == (before_prefix, before_suffix)

    expected = re.sub(r"<!-- 生成元: [^\n]+ -->", "", before_body)
    actual = re.sub(r"<!-- 生成元: [^\n]+ -->", "", after_body)
    assert re.sub(r"\n[ \t]*", "", actual) == re.sub(r"\n[ \t]*", "", expected)
    assert f"<!-- 生成元: {source_relative}「{title}」。手動編集しない。 -->" in after
    subject.sync_quality_principles(tmp_path)
    assert target.read_text(encoding="utf-8") == after


def test_return_targets_cover_all_roles_and_declared_callers() -> None:
    plugin = subject.REPO_ROOT / "agent-toolkit"
    sources = {path.name.removesuffix(".subagent.md"): path for path in task_documents.role_documents(plugin)}
    targets = {role: relative for role, relative, _title, _level in subject.RETURN_TARGETS}
    assert len(targets) == len(subject.RETURN_TARGETS)
    assert targets.keys() == sources.keys()
    declared: dict[str, list[str]] = {}
    for contract, role in task_documents.launch_contract_documents(plugin):
        declared.setdefault(role, []).append(contract.relative_to(plugin).as_posix())
    for role in sources:
        assert declared.get(role) == [targets[role]], role


@pytest.mark.parametrize("role,relative,title,level", subject.RETURN_TARGETS)
def test_return_contract_sync_tracks_output_only(tmp_path, monkeypatch, role, relative, title, level) -> None:
    monkeypatch.setattr(subject, "RETURN_TARGETS", ((role, relative, title, level),))
    plugin = tmp_path / "agent-toolkit"
    source = task_documents.role_document_directory(plugin) / f"{role}.subagent.md"
    target = plugin / relative
    source.parent.mkdir(parents=True)
    target.parent.mkdir(parents=True, exist_ok=True)
    (source.parent / "common-contract.md").write_text("# 共通契約\n", encoding="utf-8")
    output = (
        "```text\n固有欄: 旧値\n## 逐語の見出し\n```\n\n"
        "### 解釈\n\n`common-contract.md`と[共通契約](common-contract.md#共通契約)を参照する。\n"
    )
    source.write_text(
        "# 役割\n\n## 内部手順\n\n非公開の手順。\n\n## 出力\n\n" + output + "\n## 内部の後処理\n\n内部記録。\n",
        encoding="utf-8",
    )
    target.write_text(
        f"# 呼出側\n\n<!-- return-contract:{role}:start -->\n旧契約\n<!-- return-contract:{role}:end -->\n",
        encoding="utf-8",
    )
    subject.sync_return_contracts(tmp_path)
    first = target.read_bytes()
    assert "固有欄: 旧値" in first.decode()
    assert "非公開の手順" not in first.decode()
    assert "内部準備" not in first.decode()
    assert "内部記録" not in first.decode()
    assert "## 逐語の見出し" in first.decode()
    assert "#" * (level + 1) + " 解釈" in first.decode()
    reference = subject.relocate_path("common-contract.md#共通契約", source, target)
    assert f"[共通契約]({reference})" in first.decode()
    subject.sync_return_contracts(tmp_path)
    assert target.read_bytes() == first
    source.write_text(
        source.read_text(encoding="utf-8").replace("固有欄: 旧値", "固有欄: 改訂値\n追加固有欄: 追加値"), encoding="utf-8"
    )
    subject.sync_return_contracts(tmp_path)
    assert "固有欄: 改訂値" in target.read_text(encoding="utf-8")
    assert "追加固有欄: 追加値" in target.read_text(encoding="utf-8")
    after_output = target.read_bytes()
    source.write_text(source.read_text(encoding="utf-8").replace("非公開の手順", "改訂した内部手順"), encoding="utf-8")
    subject.sync_return_contracts(tmp_path)
    assert target.read_bytes() == after_output


def test_return_sync_invalid_boundary_does_not_write_any_target(tmp_path, monkeypatch) -> None:
    targets = subject.RETURN_TARGETS[:2]
    monkeypatch.setattr(subject, "RETURN_TARGETS", targets)
    for role, relative, _title, _level in targets:
        source = task_documents.role_document_directory(tmp_path / "agent-toolkit") / f"{role}.subagent.md"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text("## 出力\n返却形式。\n", encoding="utf-8")
        target = tmp_path / "agent-toolkit" / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"<!-- return-contract:{role}:start -->\n<!-- return-contract:{role}:end -->", encoding="utf-8")
    last = tmp_path / "agent-toolkit" / targets[-1][1]
    last.write_text("境界なし", encoding="utf-8")
    first = tmp_path / "agent-toolkit" / targets[0][1]
    before = first.read_bytes()
    with pytest.raises(ValueError, match="生成境界が一意でない"):
        subject.sync_return_contracts(tmp_path)
    assert first.read_bytes() == before


def _return_block(text: str, role: str) -> str:
    return text.split(f"<!-- return-contract:{role}:start -->")[1].split(f"<!-- return-contract:{role}:end -->")[0]


def test_real_return_contracts_generate_in_isolated_fixture(tmp_path) -> None:
    """実在の全役割文書と呼出側から返却契約を生成し、再実行で変わらず、出力節だけを運ぶことを確かめる。"""
    skills = subject.REPO_ROOT / "agent-toolkit/skills"
    for path in skills.rglob("*.md"):
        target = tmp_path / path.relative_to(subject.REPO_ROOT)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(path.read_bytes())
    plugin = tmp_path / "agent-toolkit"
    targets = {role: plugin / relative for role, relative, _title, _level in subject.RETURN_TARGETS}
    subject.sync_return_contracts(tmp_path)
    first = {path: path.read_bytes() for path in targets.values()}
    subject.sync_return_contracts(tmp_path)
    assert first == {path: path.read_bytes() for path in targets.values()}
    for role, path in targets.items():
        generated = _return_block(path.read_text(encoding="utf-8"), role)
        assert generated.strip(), role
        assert "required_inputs:" not in generated, role

    role = "exec-review"
    source = task_documents.require_role_document(plugin, role)
    target = targets[role]
    original = source.read_text(encoding="utf-8")
    added = original.replace("## 出力\n", "## 出力\n\n追加固有欄: 節先頭の返却値\n", 1)
    source.write_text(added + "\n## 内部の追加節\n\n追加した内部手順。\n", encoding="utf-8")
    subject.sync_return_contracts(tmp_path)
    after_addition = target.read_text(encoding="utf-8")
    assert "追加固有欄: 節先頭の返却値" in after_addition
    assert "追加した内部手順" not in after_addition

    source.write_text(added.replace("追加固有欄: 節先頭の返却値", "改めた固有欄: 節先頭の返却値"), encoding="utf-8")
    subject.sync_return_contracts(tmp_path)
    updated = target.read_text(encoding="utf-8")
    assert "改めた固有欄: 節先頭の返却値" in updated
    assert "追加固有欄" not in updated
    after_wording_change = target.read_bytes()
    subject.sync_return_contracts(tmp_path)
    assert target.read_bytes() == after_wording_change


def test_return_sync_rejects_worker_procedure_in_output(tmp_path, monkeypatch) -> None:
    role, relative, title, level = subject.RETURN_TARGETS[0]
    monkeypatch.setattr(subject, "RETURN_TARGETS", ((role, relative, title, level),))
    source = task_documents.role_document_directory(tmp_path / "agent-toolkit") / f"{role}.subagent.md"
    source.parent.mkdir(parents=True)
    target = tmp_path / "agent-toolkit" / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(f"<!-- return-contract:{role}:start -->\n<!-- return-contract:{role}:end -->\n", encoding="utf-8")
    before = target.read_bytes()
    form = "## 出力\n\n```text\n状態: completed\n```\n\n欄が無い時は「なし」と書く。\n"
    source.write_text(form + "未読の資料は返却前に回収する。\n", encoding="utf-8")
    with pytest.raises(ValueError, match="担当の作業手順"):
        subject.sync_return_contracts(tmp_path)
    assert target.read_bytes() == before
    source.write_text(form, encoding="utf-8")
    subject.sync_return_contracts(tmp_path)
    assert "状態: completed" in target.read_text(encoding="utf-8")


def test_input_contract_rejects_worker_procedure_in_caller_input(tmp_path: Path) -> None:
    source = task_documents.role_document_directory(tmp_path) / "new-role.subagent.md"
    source.parent.mkdir(parents=True)
    header = (
        "---\nmode: delegate\nmodel_type: chores\nrequired_inputs: [比較先]\nwrites_worktree: false\n---\n# 役割\n\n## 入力\n\n"
    )
    procedure = "入力の記載によらず、自分でも比較先を探す。\n"
    source.write_text(
        header + "<!-- caller-input:start -->\n- `比較先`: 比べる画面。\n" + procedure + "<!-- caller-input:end -->\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="担当の作業手順"):
        task_documents.input_contract_body(source)
    source.write_text(
        header + "<!-- caller-input:start -->\n- `比較先`: 比べる画面。\n<!-- caller-input:end -->\n\n" + procedure,
        encoding="utf-8",
    )
    assert "自分でも" not in task_documents.input_contract_body(source)


@pytest.mark.parametrize("matching", [True, False])
def test_input_contract_of_continuation_role_points_to_continuation(tmp_path: Path, matching: bool) -> None:
    roles = task_documents.role_document_directory(tmp_path)
    roles.mkdir(parents=True)
    (roles / "owner.subagent.md").write_text(
        "---\nmode: delegate\nmodel_type: execute\nrequired_inputs: [担当]\nwrites_worktree: true\n"
        "continuations:\n- instruction: 後段開始\n  required: [区分]\n  optional: [証拠]\n---\n# 継続元\n",
        encoding="utf-8",
    )
    (roles / "owner.parent.md").write_text("# 継続元の起動\n", encoding="utf-8")
    optional = "[証拠]" if matching else "[]"
    target = roles / "later.subagent.md"
    target.write_text(
        f"---\nmode: delegate\nmodel_type: execute\nrequired_inputs: [区分]\noptional_inputs: {optional}\n"
        "writes_worktree: true\n---\n# 後段\n",
        encoding="utf-8",
    )
    body = task_documents.input_contract_body(target)
    assert ("instruction: 後段開始" in body) is matching
    assert ("owner.parent.md" in body) is matching
    assert ("whole_contract_path" in body) is not matching


def test_context_settings_follow_policy_without_changing_other_values(monkeypatch, tmp_path: Path) -> None:
    paths = (
        ("share/claude_settings_json_managed.json", '"autoCompactWindow": 500000', '"autoCompactWindow": 525000'),
        (
            ".chezmoi-source/dot_codex/modify_private_config.toml",
            '"model_auto_compact_token_limit" 265000',
            '"model_auto_compact_token_limit" 260000',
        ),
        ("share/user.env", "AGY_CLI_AUTO_COMPACT_OVERRIDE=500K", "AGY_CLI_AUTO_COMPACT_OVERRIDE=525K"),
    )
    originals = {}
    for relative, original, _ in paths:
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        originals[relative] = (subject.REPO_ROOT / relative).read_text(encoding="utf-8")
        assert original in originals[relative]
        target.write_text(originals[relative], encoding="utf-8")
    monkeypatch.setattr(context_policy, "HOST_FALLBACK_TOKENS", 525_000)
    monkeypatch.setattr(context_policy, "CODEX_FALLBACK_TOKENS", 260_000)
    subject.sync_context_settings(tmp_path)
    subject.sync_context_settings(tmp_path)
    for relative, original, generated in paths:
        assert (tmp_path / relative).read_text(encoding="utf-8") == originals[relative].replace(original, generated)
