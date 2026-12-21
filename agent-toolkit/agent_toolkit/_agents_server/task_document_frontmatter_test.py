import json
from pathlib import Path

import pytest
import yaml

from agent_toolkit._agents_server import launch_requests
from agent_toolkit._common import task_documents
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing.task_document_contract import validate_frontmatter


def _document(tmp_path: Path, name: str, settings: dict) -> Path:
    manifest = tmp_path / ".claude-plugin/plugin.json"
    manifest.parent.mkdir(exist_ok=True)
    manifest.write_text(json.dumps({"name": "agent-toolkit"}), encoding="utf-8")
    path = task_documents.role_document_directory(tmp_path) / f"{name}.subagent.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "---\n"
        + yaml.safe_dump(settings, allow_unicode=True, sort_keys=False)
        + "---\n\n# 単発の確認\n\n入力を読んで結果を返す。\n",
        encoding="utf-8",
    )
    return path


def _settings() -> dict:
    return {
        "mode": "explore",
        "model_type": "chores_fast",
        "usage": "chores",
        "required_inputs": ["対象"],
        "optional_inputs": ["観点"],
        "writes_worktree": False,
        "continuations": [{"instruction": "追加確認", "required": ["追加の対象"]}],
    }


def test_new_role_launches_without_role_name_mapping(tmp_path: Path) -> None:
    path = _document(tmp_path, "new-lightweight-check", _settings())
    model, prompt, mode, handoff = launch_requests.task_document_request(
        str(path), {"対象": "今回の成果物", "観点": "参照の到達性"}
    )
    assert (model, mode, handoff) == ("chores_fast", "explore", None)
    assert "対象: 今回の成果物" in prompt and "観点: 参照の到達性" in prompt
    assert 'kind="work-contract"' not in prompt and "引き継ぎ記録先:" not in prompt
    assert (
        launch_requests.continuation_prompt(prompt, (), instruction="追加確認", extra_params={"追加の対象": "追加成果物"})
        == "追加確認\n追加の対象: 追加成果物"
    )
    with pytest.raises(ValueError, match="必須欠落"):
        launch_requests.continuation_prompt(prompt, (), instruction="追加確認", extra_params={})


def test_continuation_rejection_names_required_and_optional_inputs(tmp_path: Path) -> None:
    settings = _settings()
    settings["continuations"][0]["optional"] = ["任意の観点"]
    path = _document(tmp_path, "followup-fields", settings)
    _, prompt, _, _ = launch_requests.task_document_request(str(path), {"対象": "成果"})
    with pytest.raises(ActionableError, match="宣言外の項目・行=.*未定義") as rejected:
        launch_requests.continuation_prompt(prompt, (), instruction="追加確認", extra_params={"未定義": "説明"})
    assert "追加の対象" in rejected.value.next_action
    assert "任意で渡せる項目: 任意の観点" in rejected.value.next_action


@pytest.mark.parametrize("inputs, expected", [({}, "必須入力が欠け"), ({"対象": "x", "説明": "y"}, "宣言していない")])
def test_frontmatter_inputs_are_checked_before_launch(tmp_path: Path, inputs: dict, expected: str) -> None:
    path = _document(tmp_path, "input-check", _settings())
    with pytest.raises(ValueError, match=expected):
        launch_requests.task_document_request(str(path), inputs)


def _conditional_settings() -> dict:
    return {
        **_settings(),
        "required_inputs": ["担当種別"],
        "optional_inputs": ["記録", "観点"],
        "required_inputs_when": [{"when": {"担当種別": "統合あり"}, "inputs": ["記録"]}],
    }


@pytest.mark.parametrize(
    "inputs, missing",
    [
        ({"担当種別": "統合あり"}, "記録"),
        ({"担当種別": "統合あり", "観点": "到達性"}, "記録"),
        ({"担当種別": "統合なし"}, None),
        ({"担当種別": "統合あり（補足）"}, None),
        ({"担当種別": "統合あり", "記録": "/abs/record.json"}, None),
    ],
)
def test_conditional_required_inputs_are_checked_before_launch(tmp_path: Path, inputs: dict, missing: str | None) -> None:
    path = _document(tmp_path, "conditional-check", _conditional_settings())
    if missing is None:
        _model, prompt, _mode, _handoff = launch_requests.task_document_request(str(path), inputs)
        assert all(f"{name}: {value}" in prompt for name, value in inputs.items())
        return
    with pytest.raises(ValueError, match=rf"必須入力が欠けています: {missing};"):
        launch_requests.task_document_request(str(path), inputs)


def test_conditional_required_inputs_reach_generated_input_contract(tmp_path: Path) -> None:
    """起動側の入力契約へ、条件と条件付きの必須入力名を生成する。"""
    path = _document(tmp_path, "conditional-check", _conditional_settings())
    body = task_documents.input_contract_body(path)
    assert "- 条件付きの必須入力名（`担当種別`が`統合あり`の時）: `記録`" in body.splitlines()
    assert "- 任意入力名: `記録`、`観点`" in body.splitlines()


@pytest.mark.parametrize(
    "value",
    [
        {"when": {"担当種別": "統合あり"}, "inputs": ["記録"]},
        [{"when": {"担当種別": "統合あり"}, "inputs": ["未宣言"]}],
        [{"when": {"未宣言": "統合あり"}, "inputs": ["記録"]}],
        [{"when": {}, "inputs": ["記録"]}],
        [{"when": {"担当種別": True}, "inputs": ["記録"]}],
        [{"when": "担当種別", "inputs": ["記録"]}],
        [{"when": {"担当種別": "統合あり"}, "inputs": []}],
        [{"when": {"担当種別": "統合あり"}, "inputs": ["記録", "記録"]}],
        [{"when": {"担当種別": "統合あり"}, "inputs": "記録"}],
        [{"when": {"担当種別": "統合あり"}}],
        [{"when": {"担当種別": "統合あり"}, "inputs": ["記録"], "condition": "補足"}],
    ],
)
def test_invalid_conditional_required_inputs_are_rejected(tmp_path: Path, value: object) -> None:
    settings = _conditional_settings()
    settings["required_inputs_when"] = value
    path = _document(tmp_path, "conditional-check", settings)
    declaration = validate_frontmatter(path, path.read_text(encoding="utf-8"))
    assert isinstance(declaration, str) and "frontmatter" in declaration
    with pytest.raises(ValueError, match="frontmatter"):
        launch_requests.task_document_request(str(path), {"担当種別": "統合あり", "記録": "/abs/record.json"})


@pytest.mark.parametrize(
    "field, value",
    [
        ("mode", "unknown"),
        ("model_type", ""),
        ("usage", "unknown"),
        ("required_inputs", "対象"),
        ("optional_inputs", ["対象"]),
        ("writes_worktree", "false"),
        ("unexpected", True),
        ("continuations", [{"instruction": "追加確認", "paths": ["未宣言"]}]),
    ],
)
def test_static_validation_detects_invalid_definitions(tmp_path: Path, field: str, value: object) -> None:
    settings = _settings()
    settings[field] = value
    path = _document(tmp_path, "refine-prompt", settings)
    declaration = validate_frontmatter(path, path.read_text(encoding="utf-8"))
    assert isinstance(declaration, str) and "frontmatter" in declaration


def test_duplicate_frontmatter_key_is_rejected(tmp_path: Path) -> None:
    path = _document(tmp_path, "refine-prompt", _settings())
    path.write_text(
        path.read_text(encoding="utf-8").replace("mode: explore", "mode: explore\nmode: delegate"), encoding="utf-8"
    )
    result = validate_frontmatter(path, path.read_text(encoding="utf-8"))
    assert isinstance(result, str) and "重複" in result


@pytest.mark.parametrize("text", ["---\nmode: [\n---\n", "---\nmode: explore\n", "---\nmode: explore\n---\n"])
def test_unreadable_frontmatter_does_not_fall_back_to_legacy(tmp_path: Path, text: str) -> None:
    path = _document(tmp_path, "refine-prompt", _settings())
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ValueError, match="frontmatter"):
        launch_requests.task_document_request(str(path), {"対象": "x"})


def test_legacy_role_rejects_launch_and_keeps_saved_continuation_readable(tmp_path: Path) -> None:
    path = _document(tmp_path, "refine-prompt", _settings())
    path.write_text(
        "# 旧版の単発評価\n\n## 入力\n\n```text\n必須入力名: 対象プロンプト,シナリオ\n"
        "mode: explore\n作業ツリーへの書込: なし\n"
        '継続入力: {"instruction":"追加確認","required":["対象"]}\n```\n',
        encoding="utf-8",
    )
    with pytest.raises(ActionableError, match="no model_type declaration: refine-prompt.subagent.md"):
        launch_requests.task_document_request(str(path), {"対象プロンプト": "評価対象", "シナリオ": "単発評価"})
    saved_prompt = task_documents.task_prompt_header(path)
    assert (
        launch_requests.continuation_prompt(saved_prompt, (), instruction="追加確認", extra_params={"対象": "追加"})
        == "追加確認\n対象: 追加"
    )
