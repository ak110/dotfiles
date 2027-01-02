from __future__ import annotations

import argparse
import json
import pathlib

import pytest
from agent_toolkit._agents_server import launch_requests
from agent_toolkit._atk import review_table, run_script
from agent_toolkit._common import session_registry, task_documents
from agent_toolkit._testing import git_repository, review_bodies
from agent_toolkit._testing.review_table_support import repair_decision

_ROLES_DIR = task_documents.role_document_directory(pathlib.Path(__file__).resolve().parents[3])


def _dispatch(args: list[str]) -> int:
    return run_script.dispatch(argparse.Namespace(script_name="delegation-prompt", script_args=args))


def _generate(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], request: dict) -> tuple[int, dict]:
    input_path = tmp_path / "委譲 要求.json"
    input_path.write_text(json.dumps(request, ensure_ascii=False), encoding="utf-8")
    result = _dispatch(["--input", str(input_path)])
    captured = capsys.readouterr()
    return result, json.loads(captured.out if result == 0 else captured.err)


@pytest.mark.parametrize(
    ("role", "required", "optional"),
    [
        ("exec-review", ["レビュー基準", "引き継ぎ記録先"], "WI記録"),
        ("add-wi", ["投入する要求", "引き継ぎ記録先"], "投入経路"),
    ],
)
def test_inputs_lists_role_inputs_and_parent_contract(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], role: str, required: list[str], optional: str
) -> None:
    result, guidance = _generate(tmp_path, capsys, {"kind": "inputs", "subagent_md_path": role})
    assert result == 0
    assert set(guidance) == {
        "kind",
        "role",
        "required_inputs",
        "optional_inputs",
        "required_inputs_when",
        "continuations",
        "input_contracts",
    }
    assert guidance["kind"] == "inputs"
    assert guidance["role"] == role
    assert guidance["required_inputs"] == required
    assert optional in guidance["optional_inputs"]
    assert guidance["required_inputs_when"] == []
    assert guidance["input_contracts"] == [{"path": str(_ROLES_DIR / f"{role}.parent.md"), "section": "入力"}]


@pytest.mark.parametrize(
    "command",
    [
        ("--kind", "inputs", "{role}"),
        ("--role", "{role}", "--kind", "inputs"),
        ("--kind", "inputs", "--role", "{role}"),
    ],
)
@pytest.mark.parametrize("as_path", [False, True])
def test_argument_inputs_match_the_json_contract(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], command: tuple[str, ...], as_path: bool
) -> None:
    role = str(_ROLES_DIR / "exec-review.subagent.md") if as_path else "exec-review"
    code, expected = _generate(tmp_path, capsys, {"kind": "inputs", "subagent_md_path": role})
    assert code == 0
    assert _dispatch([value.format(role=role) for value in command]) == 0
    captured = capsys.readouterr()
    assert not captured.err
    assert json.loads(captured.out) == expected


@pytest.mark.parametrize(
    "args",
    [
        ["--kind", "initial", "exec-review"],
        ["--role", "exec-review", "--kind", "continuation"],
        ["--role", "exec-review"],
        ["--kind", "inputs"],
        ["--kind", "inputs", "exec-review", "--role", "exec-review"],
        ["--input", "{path}", "--kind", "inputs", "exec-review"],
        ["--role", "exec-review", "--input", "{path}"],
        ["--input", "{path}", "--input={path}"],
        ["--kind", "initial", "--kind", "inputs", "exec-review"],
        ["--kind", "inputs", "--kind", "inputs", "exec-review"],
        ["--role", "exec-review", "--role", "add-wi", "--kind", "inputs"],
        ["--role=exec-review", "--role=exec-review", "--kind=inputs"],
        ["--kin", "inputs", "exec-review"],
        ["--rol", "exec-review", "--kind", "inputs"],
        ["--in", "{path}"],
    ],
)
def test_argument_inputs_report_conflicting_or_missing_arguments(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], args: list[str]
) -> None:
    request_file = tmp_path / "正規の JSON.json"
    request_file.write_text('{"kind":"inputs","subagent_md_path":"exec-review"}', encoding="utf-8")
    assert _dispatch([value.format(path=request_file) for value in args]) == 2
    captured = capsys.readouterr()
    assert not captured.out
    assert "--input" in captured.err and "--kind inputs" in captured.err


def test_explicit_json_option_still_accepts_an_equals_value(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, schema = _generate(tmp_path, capsys, {"kind": "inputs", "subagent_md_path": "exec-review"})
    assert code == 0
    assert _dispatch([f"--input={tmp_path / '委譲 要求.json'}"]) == 0
    captured = capsys.readouterr()
    assert not captured.err and json.loads(captured.out) == schema


def test_argument_inputs_use_the_same_role_path_validation(capsys: pytest.CaptureFixture[str]) -> None:
    assert _dispatch(["--kind", "inputs", "roles/exec-review.subagent.md"]) == 1
    captured = capsys.readouterr()
    assert not captured.out
    failure = json.loads(captured.err)
    assert "役割名に区切り文字" in failure["error"]
    assert "atk run-script delegation-prompt -- --kind inputs <役割名>" in failure["next_action"]


def test_inputs_returns_declared_continuation_inputs(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    result, guidance = _generate(tmp_path, capsys, {"kind": "inputs", "subagent_md_path": "exec-review"})
    assert result == 0
    assert guidance["continuations"] == [
        {
            "instruction": "再レビューせよ",
            "required_inputs": ["round"],
            "optional_inputs": ["対象HEAD", "WI記録", "rewrite_map", "検証結果のファイル"],
        }
    ]
    result, guidance = _generate(tmp_path, capsys, {"kind": "inputs", "subagent_md_path": "ui-ux-review"})
    assert result == 0
    assert guidance["continuations"] == []


def test_inputs_accepts_all_launchable_roles(capsys: pytest.CaptureFixture[str]) -> None:
    from agent_toolkit._common.agents_server_tools import LIGHT_ROLES

    all_roles = [*sorted(LIGHT_ROLES), *launch_requests._accepted_role_names()]
    assert len(all_roles) > len(LIGHT_ROLES)
    for role in all_roles:
        assert _dispatch(["--kind", "inputs", role]) == 0
        captured = capsys.readouterr()
        assert not captured.err
        guidance = json.loads(captured.out)
        assert guidance["kind"] == "inputs"
        assert guidance["role"] == role
        if role in LIGHT_ROLES:
            assert guidance["required_inputs"] == []
            assert guidance["optional_inputs"] == []
            assert guidance["input_contracts"] == []
            assert "名前付き入力はなく" in guidance["note"]
            if role == "shell":
                assert "--command" in guidance["note"]
            else:
                assert "依頼本文だけを渡す" in guidance["note"]
        else:
            assert "note" not in guidance
    assert _dispatch(["--kind", "inputs", "missing-role"]) == 1
    captured = capsys.readouterr()
    assert not captured.out
    assert "役割名に対応する文書が無い" in json.loads(captured.err)["error"]


def test_inputs_uses_the_requested_version_and_returns_conditions(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "plugin バージョン"
    manifest = root / ".claude-plugin" / "plugin.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text('{"name": "agent-toolkit", "version": "0.0.1"}', encoding="utf-8")
    roles = task_documents.role_document_directory(root)
    roles.mkdir(parents=True)
    role = roles / "exec-review.subagent.md"
    role.write_text(
        "---\nmode: delegate\nmodel_type: review\nwrites_worktree: false\n"
        "required_inputs: [種別]\noptional_inputs: [資料]\n"
        "required_inputs_when:\n- when: {種別: 特別}\n  inputs: [資料]\n"
        "---\n\n役割本文は入力案内に含めない。\n",
        encoding="utf-8",
    )
    parent = roles / "exec-review.parent.md"
    parent.write_text("# 親契約\n\n```text\n起動対象: exec-review.subagent.md\n```\n\n## 渡す入力\n", encoding="utf-8")
    result, guidance = _generate(tmp_path, capsys, {"kind": "inputs", "subagent_md_path": str(role)})
    assert result == 0
    assert guidance == {
        "kind": "inputs",
        "role": "exec-review",
        "required_inputs": ["種別"],
        "optional_inputs": ["資料"],
        "required_inputs_when": [{"when": {"種別": "特別"}, "inputs": ["資料"]}],
        "continuations": [],
        "input_contracts": [{"path": str(parent.resolve()), "section": "渡す入力"}],
    }
    assert _dispatch(["--role", str(role), "--kind", "inputs"]) == 0
    assert json.loads(capsys.readouterr().out) == guidance


@pytest.mark.parametrize(
    ("fields", "diagnostic"),
    [
        ({}, "role"),
        ({"subagent_md_path": "missing-role"}, "役割名に対応する文書が無い"),
        ({"subagent_md_path": "roles/exec-review.subagent.md"}, "役割名に区切り文字"),
        ({"subagent_md_path": "exec-review", "extra_params": {"レビュー基準": "非公開の入力値"}}, "だけを渡す"),
        ({"subagent_md_path": "exec-review", "prompt": None}, "だけを渡す"),
        ({"subagent_md_path": "exec-review", "params": "非公開の入力値"}, "params"),
    ],
)
def test_inputs_rejects_invalid_requests_without_echoing_input_values(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], fields: dict, diagnostic: str
) -> None:
    result, failure = _generate(tmp_path, capsys, {"kind": "inputs", **fields})
    assert result == 1
    assert diagnostic in failure["error"]
    assert "非公開の入力値" not in failure["error"]
    assert "再実行" in failure["next_action"]


def test_start_and_builtin_prompt_share_input_contract(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert run_script.dispatch(argparse.Namespace(script_name="delegation-prompt", script_args=["--help"])) == 0
    help_text = capsys.readouterr().out
    assert all(field in help_text for field in ("inputs", "initial", "role", "params", "--input"))
    (tmp_path / "lane-01.json").write_text('{"lane": "lane-01", "base_branch": "develop"}\n', encoding="utf-8")
    params = {
        "担当種別": "レーン担当",
        "引き継ぎ記録先": str(tmp_path / "引継ぎ 記録.md"),
        "所有登録": str(tmp_path / "lane-01.json"),
        "統合先worktree": str(tmp_path),
        "統合先branch": "develop",
        "再開位置": r"C:\資料 フォルダー\計画.md",
        "固有指示": "最初の要求\n\n追加の条件",
    }
    result, generated = _generate(tmp_path, capsys, {"kind": "initial", "subagent_md_path": "exec", "extra_params": params})
    assert result == 0
    assert generated["kind"] == "initial"
    document = _ROLES_DIR / "exec.subagent.md"
    assert generated["prompt"].splitlines()[0] == f"{document}の手順を実行せよ。"
    assert task_documents.parse_named_inputs(generated["prompt"].splitlines()[1:]) == params
    assert "固有指示:\n  最初の要求\n  \n  追加の条件" in generated["prompt"]
    whole = tmp_path / "work-contract.md"
    whole.write_text("目的: 入力契約の共有を確かめる\n", encoding="utf-8")
    _, server_prompt, _, _ = launch_requests.task_document_request("exec", params, whole_contract_path=str(whole))
    assert task_documents.task_prompt_inputs(server_prompt) == params
    invalid = {"引き継ぎ記録先": params["引き継ぎ記録先"]}
    result, failure = _generate(tmp_path, capsys, {"kind": "initial", "role": "exec", "params": invalid})
    assert result == 1
    assert failure["error"]
    with pytest.raises(ValueError):
        launch_requests.task_document_request("exec", invalid, whole_contract_path=str(whole))


def test_continuation_uses_existing_launch_record(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert run_script.dispatch(argparse.Namespace(script_name="delegation-prompt", script_args=["--help"])) == 0
    help_text = "".join(capsys.readouterr().out.split())
    assert all(field in help_text for field in ("continuation", "history_file", "instruction", "params", "prompt"))
    document = _ROLES_DIR / "exec-review.subagent.md"
    history_path = tmp_path / "既存記録.json"
    history_path.write_text(
        json.dumps({"prompt": f"{document}の手順を実行せよ。", "followup_prompts": ["再レビューせよ\nround: 2"]}),
        encoding="utf-8",
    )
    result, generated = _generate(
        tmp_path,
        capsys,
        {
            "kind": "continuation",
            "history_file": str(history_path),
            "instruction": "再レビューせよ",
            "params": {"round": 3},
        },
    )
    assert result == 0
    assert generated == {"kind": "continuation", "prompt": "再レビューせよ\nround: 3"}
    body = "再レビューせよ\nround: 4\n検証結果: 成功"
    result, generated = _generate(tmp_path, capsys, {"kind": "continuation", "history_file": str(history_path), "prompt": body})
    assert (result, generated["prompt"]) == (0, body)


@pytest.mark.parametrize(
    "heading_form",
    [
        "{document}の手順を実行せよ。",
        "{document} の手順を実行せよ。",
        "`{document}`の手順を実行せよ。",
        "{document}の手順を実行せよ",
        " `{document}` の手順を実行せよ ",
        None,
    ],
)
def test_continuation_checks_named_launch_inputs(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], heading_form: str | None
) -> None:
    document = _ROLES_DIR / "exec-review.subagent.md"
    plan = tmp_path / "計画.md"
    history = tmp_path / "既存記録.json"
    request = {
        "kind": "continuation",
        "history_file": str(history),
        "instruction": "再レビューせよ",
        "extra_params": {"round": "3"},
    }
    if heading_form is not None:
        heading = heading_form.format(document=document)
        history.write_text(json.dumps({"prompt": heading}), encoding="utf-8")
        assert _generate(tmp_path, capsys, request) == (0, {"kind": "continuation", "prompt": "再レビューせよ\nround: 3"})
        references = ""
    else:
        heading = task_documents.task_prompt_header(document) + "\n入力:"
        references = task_documents.TASK_PROMPT_REFERENCES + "# 手順"
    launch_prompt = f"{heading}\n計画: {plan}"
    history.write_text(json.dumps({"prompt": launch_prompt + references}), encoding="utf-8")
    assert _generate(tmp_path, capsys, request) == (0, {"kind": "continuation", "prompt": "再レビューせよ\nround: 3"})
    history.write_text(json.dumps({"prompt": launch_prompt + "\n不正な入力" + references}), encoding="utf-8")
    result, failure = _generate(tmp_path, capsys, request)
    assert result == 1
    assert "不正な入力" in failure["error"]


def test_continuation_rejects_extra_text_on_launch_heading(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    document = _ROLES_DIR / "exec-review.subagent.md"
    history = tmp_path / "既存記録.json"
    history.write_text(json.dumps({"prompt": f"{document}の手順を実行せよ。別の指示"}), encoding="utf-8")
    result, failure = _generate(
        tmp_path,
        capsys,
        {
            "kind": "continuation",
            "history_file": str(history),
            "instruction": "再レビューせよ",
            "params": {"round": 3},
        },
    )
    assert result == 1
    assert "入力本文" in failure["error"]
    assert "別の指示" in failure["error"]


@pytest.mark.parametrize("registry", [False, True])
@pytest.mark.parametrize("directory", ["plans", "wi-processing-lists"])
def test_continuation_resolves_ci_table_in_target_repository(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, registry: bool, directory: str
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    config = tmp_path / "custom-claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    repo = git_repository.init_repository(tmp_path / "対象", commit_message="対象の基点")
    full = git_repository.git_output(repo, "rev-parse", "HEAD")
    short = git_repository.git_output(repo, "rev-parse", "--short=7", "HEAD")
    table = config / directory / f"ci-{short}.exec-review.tsv"
    table.parent.mkdir(parents=True)
    review_table.init(table)
    review_table.add(table, "2", "exec-review", "module.py:10", "指摘")
    document = _ROLES_DIR / "exec-review.subagent.md"
    prompt = f"`{document}` の手順を実行せよ\nCI記録: 修正結果\n修正系列の開始時のHEAD: {full}"
    if registry:
        info = session_registry.ResumeInfo(
            "codex", str(repo), None, None, None, "delegate", 0, "completed", session_registry.LaunchInfo(prompt=prompt)
        )
        resolution = session_registry.SessionResolution(session_registry.Resolution.TERMINAL, resume_info=info)
        monkeypatch.setattr(session_registry, "resolve", lambda _, **_options: resolution)
        source = {"session_id": "既存セッション"}
    else:
        history = tmp_path / "既存記録.json"
        history.write_text(json.dumps({"prompt": prompt}), encoding="utf-8")
        source = {"history_file": str(history)}
    monkeypatch.chdir(tmp_path)
    request = {"kind": "continuation", **source, "instruction": "再レビューせよ", "extra_params": {"round": "3"}}
    if not registry:
        result, failure = _generate(tmp_path, capsys, request)
        assert result == 1
        assert "HEADを解決できない" in failure["error"]
        assert "対象のGit作業ツリー" in failure["next_action"]
        monkeypatch.chdir(repo)
    result, failure = _generate(tmp_path, capsys, request)
    assert result == 1
    assert str(table) in failure["error"]
    assert "row-id 1" in failure["error"]
    assert "atk review-table respond" in failure["next_action"]


@pytest.mark.parametrize("record_kind", ["session", "legacy"])
@pytest.mark.parametrize("saved_cwd", ["absent", "empty", "absolute"])
@pytest.mark.parametrize("mode", ["ci", "nonci-wi", "nonci-other"])
@pytest.mark.parametrize("caller_inside", [False, True], ids=["outside", "inside"])
def test_history_file_cwd_matrix(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    record_kind: str,
    saved_cwd: str,
    mode: str,
    caller_inside: bool,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    repo = git_repository.init_repository(tmp_path / "対象", commit_message="対象の基点")
    full = git_repository.git_output(repo, "rev-parse", "HEAD")
    short = git_repository.git_output(repo, "rev-parse", "--short=7", "HEAD")
    ci_inputs = f"CI記録: 合成の結果\n修正系列の開始時のHEAD: {full}"
    inputs = {
        "ci": ci_inputs,
        "nonci-wi": "レビュー基準: WI\nWI記録: 合成のWI",
        "nonci-other": ci_inputs,
    }[mode]
    document = _ROLES_DIR / ("exec.subagent.md" if mode == "nonci-other" else "exec-review.subagent.md")
    launch = f"{task_documents.task_prompt_header(document)}\n入力:\n{inputs}"
    record: dict[str, object] = {"prompt": launch}
    if record_kind == "session":
        record.update({"engine": "codex", "status": "completed", "followup_prompts": []})
    if saved_cwd != "absent":
        record["cwd"] = str(repo) if saved_cwd == "absolute" else ""
    history = tmp_path / "履歴.json"
    history.write_text(json.dumps(record), encoding="utf-8")
    instruction = "レビュー指摘の対応をせよ" if mode == "nonci-other" else "再レビューせよ"
    findings = tmp_path / "指摘.exec-review.tsv"
    if mode == "nonci-other":
        review_table.init(findings)
        capsys.readouterr()
    params = {"レビュー指摘管理表": str(findings)} if mode == "nonci-other" else {"round": "3"}
    request = {
        "kind": "continuation",
        "history_file": str(history),
        "instruction": instruction,
        "extra_params": params,
    }
    monkeypatch.chdir(repo if caller_inside else tmp_path)
    if mode == "ci" and not caller_inside and saved_cwd != "absolute":
        result, failure = _generate(tmp_path, capsys, request)
        assert result == 1
        assert "HEADを解決できない" in failure["error"]
        assert "対象のGit作業ツリー" in failure["next_action"]
        return

    expected = f"{instruction}\nレビュー指摘管理表: {findings}" if mode == "nonci-other" else "再レビューせよ\nround: 3"
    success = (0, {"kind": "continuation", "prompt": expected})
    assert _generate(tmp_path, capsys, request) == success
    if mode == "ci":
        table = tmp_path / ".claude" / "plans" / f"ci-{short}.exec-review.tsv"
        table.parent.mkdir(parents=True, exist_ok=True)
        review_table.init(table)
        review_table.add(table, "2", "exec-review", "module.py:10", "指摘")
        result, failure = _generate(tmp_path, capsys, request)
        assert result == 1
        assert str(table) in failure["error"]
        assert "row-id 1" in failure["error"]
        assert "atk review-table respond" in failure["next_action"]
        review_table.record_decision(table, 1, repair_decision("不採用", scope="通常利用での実害"))
        review_table.respond(table, "2", "exec-review", "module.py:10", "指摘", "", review_bodies.reason_body("対応不要"))
        capsys.readouterr()
        assert _generate(tmp_path, capsys, request) == success


@pytest.mark.parametrize("cwd", ["相対パス", None])
def test_history_file_checks_invalid_saved_cwd_only_for_ci(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], cwd: str | None
) -> None:
    document = _ROLES_DIR / "exec-review.subagent.md"
    history = tmp_path / "セッション記録.json"
    heading = f"{task_documents.task_prompt_header(document)}\n入力:"
    request = {
        "kind": "continuation",
        "history_file": str(history),
        "instruction": "再レビューせよ",
        "extra_params": {"round": "3"},
    }
    record = {"prompt": f"{heading}\nレビュー基準: WI", "cwd": cwd}
    history.write_text(json.dumps(record), encoding="utf-8")
    assert _generate(tmp_path, capsys, request) == (0, {"kind": "continuation", "prompt": "再レビューせよ\nround: 3"})
    record["prompt"] = f"{heading}\nCI記録: 結果\n修正系列の開始時のHEAD: 1234567"
    history.write_text(json.dumps(record), encoding="utf-8")
    result, failure = _generate(tmp_path, capsys, request)
    assert result == 1
    assert "記録のcwdには対象作業ツリーの絶対パス" in failure["error"]


@pytest.mark.parametrize("multiple", [False, True])
def test_continuation_accepts_all_plan_tables(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], multiple: bool
) -> None:
    document = _ROLES_DIR / "exec.subagent.md"
    tables = [tmp_path / "計画1.tsv", tmp_path / "計画2 の表.tsv"]
    for table in tables:
        table.write_text("", encoding="utf-8")
    history = tmp_path / "history.json"
    history.write_text(json.dumps({"prompt": f"{document}の手順を実行せよ。"}), encoding="utf-8")
    value = json.dumps([str(table) for table in tables], ensure_ascii=False) if multiple else str(tables[0])
    request = {
        "kind": "continuation",
        "history_file": str(history),
        "instruction": "レビュー指摘の対応をせよ",
        "extra_params": {"レビュー指摘管理表": value},
    }
    result, generated = _generate(tmp_path, capsys, request)
    assert result == 0
    assert generated["prompt"] == f"レビュー指摘の対応をせよ\nレビュー指摘管理表: {value}"
    missing = str(tmp_path / "存在しない.tsv")
    invalid_values = [
        (json.dumps([str(tables[0]), missing]), missing),
        ('["relative.tsv"]', "relative.tsv"),
        ("[null]", "None"),
        ("[123]", "123"),
        ("[]", "[]"),
        ("[", "["),
        (json.dumps([str(tmp_path)]), str(tmp_path)),
    ]
    for invalid, rejected in invalid_values:
        result, failure = _generate(tmp_path, capsys, {**request, "extra_params": {"レビュー指摘管理表": invalid}})
        assert result == 1
        assert rejected in failure["error"]
        assert "最小の再実行形" in failure["next_action"]
