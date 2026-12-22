import json
import pathlib

import pytest

from agent_toolkit._common import task_documents


def _document(tmp_path: pathlib.Path, block: str) -> pathlib.Path:
    path = tmp_path / "role.subagent.md"
    path.write_text(f"# 担当\n\n## 入力\n\n```text\n{block}\n```\n", encoding="utf-8")
    return path


def test_invalid_launch_target_reports_contract_and_repair(tmp_path: pathlib.Path) -> None:
    roles = task_documents.role_document_directory(tmp_path)
    roles.mkdir(parents=True)
    contract = roles / "task.parent.md"
    contract.write_text("# 起動\n\n```text\n起動対象: ../other.subagent.md\n```\n", encoding="utf-8")
    with pytest.raises(ValueError) as captured:
        task_documents.launch_contract_documents(tmp_path)
    message = str(captured.value)
    assert str(contract) in message and "../other.subagent.md" in message
    assert "次の操作:" in message and "修正してください" in message


@pytest.mark.parametrize(("value", "expected"), [("あり", True), ("なし", False)])
def test_worktree_write_declaration_is_read(tmp_path: pathlib.Path, value: str, expected: bool) -> None:
    declaration = task_documents.read_declaration_unchecked(
        _document(tmp_path, f"必須入力名: 対象\nmode: explore\n作業ツリーへの書込: {value}")
    )

    assert isinstance(declaration, task_documents.TaskDocumentDeclaration)
    assert declaration.writes_worktree is expected
    assert declaration.launch_kind == "explore"


@pytest.mark.parametrize(
    ("block", "reason"),
    [
        ("必須入力名: 対象", "`作業ツリーへの書込: <あり|なし>`の行を追加する"),
        ("必須入力名: 対象\n作業ツリーへの書込: 不明", "`作業ツリーへの書込:`の値が不正です: 不明"),
        ("必須入力名: 対象\n作業ツリーへの書込: 不明", "受理する値は`あり`か`なし`"),
    ],
)
def test_missing_or_invalid_worktree_write_is_a_format_violation(tmp_path: pathlib.Path, block: str, reason: str) -> None:
    path = _document(tmp_path, block)

    declaration = task_documents.read_declaration_unchecked(path)

    assert isinstance(declaration, str)
    assert reason in declaration and str(path) in declaration


@pytest.mark.parametrize("references_first", [False, True])
def test_launched_task_document_round_trips_the_task_header(tmp_path: pathlib.Path, references_first: bool) -> None:
    document = task_documents.role_document_directory(tmp_path) / "exec.subagent.md"
    prompt = task_documents.task_prompt_header(document) + (
        "\n本文\n入力:\n対象: 内容"
        if references_first
        else "\n役割: exec\n入力:\n対象: 内容" + task_documents.TASK_PROMPT_REFERENCES + "本文"
    )

    assert task_documents.launched_task_document(prompt) == document


@pytest.mark.parametrize("legacy", [False, True])
def test_task_prompt_inputs_preserves_old_and_front_loaded_inputs(legacy: bool) -> None:
    inputs = "対象:\n  内容\n  入力:\n  ## 手順・参照資料\n  末尾\n任意: 値"
    references = "# 手順\n入力:\n対象: 手順内の別値"
    prompt = (
        references + "\n入力:\n" + inputs
        if legacy
        else "役割: exec\n入力:\n" + inputs + task_documents.TASK_PROMPT_REFERENCES + references
    )
    assert task_documents.task_prompt_inputs(prompt) == {
        "対象": "内容\n入力:\n## 手順・参照資料\n末尾",
        "任意": "値",
    }


@pytest.mark.parametrize(
    "first_line",
    [
        "次の文書を読んで比べよ: /plugin/skills/sample/roles/exec.subagent.md",
        "/plugin/skills/sample/roles/exec.subagent.md の手順を実行せよ。",
        "次の文書の手順を実行せよ（出所: skills/sample/roles/exec.subagent.md）。",
        "次の文書の手順を実行せよ（出所: /plugin/skills/sample/roles/README.md）。",
    ],
)
def test_launched_task_document_ignores_other_first_lines(first_line: str) -> None:
    assert task_documents.launched_task_document(first_line + "\n本文") is None


@pytest.mark.parametrize("frontmatter", [False, True])
def test_path_lists_declaration_preserves_both_document_formats(tmp_path: pathlib.Path, frontmatter: bool) -> None:
    """frontmatterと保持された旧宣言から同じ複数パスの契約を取得する。"""
    entry = {"instruction": "修正せよ", "required": ["表"], "path_lists": ["表"]}
    path = _document(
        tmp_path,
        "必須入力名: 対象\n作業ツリーへの書込: あり\n継続入力: " + json.dumps(entry, ensure_ascii=False),
    )
    if frontmatter:
        path.write_text(
            "---\nmode: delegate\nmodel_type: high_tier\nusage: execute\nrequired_inputs: [対象]\n"
            "writes_worktree: true\ncontinuations:\n  - " + json.dumps(entry, ensure_ascii=False) + "\n---\n",
            encoding="utf-8",
        )
    declaration = task_documents.read_declaration_unchecked(path)
    assert isinstance(declaration, task_documents.TaskDocumentDeclaration)
    assert declaration.continuations[0].path_lists == ("表",)
    assert not declaration.continuations[0].paths


@pytest.mark.parametrize("path_lists", ["表", ["宣言外"]])
def test_legacy_path_lists_reject_invalid_declaration(tmp_path: pathlib.Path, path_lists: str | list[str]) -> None:
    entry = {"instruction": "修正せよ", "required": ["表"], "path_lists": path_lists}
    path = _document(
        tmp_path,
        "必須入力名: 対象\n作業ツリーへの書込: あり\n継続入力: " + json.dumps(entry, ensure_ascii=False),
    )
    declaration = task_documents.read_declaration_unchecked(path)
    assert isinstance(declaration, str)
    assert "継続入力の書式が不正" in declaration


@pytest.mark.parametrize("heads,valid", [(["状態:"], False), ("状態:", False), (["状態: drafted"], True)])
def test_result_heads_require_complete_values(tmp_path, heads, valid):
    path = tmp_path / "role.subagent.md"
    path.write_text(
        "---\n"
        + json.dumps(
            {
                "mode": "delegate",
                "model_type": "execute",
                "writes_worktree": False,
                "required_inputs": [],
                "result_heads": heads,
            }
        )
        + "\n---\n",
        encoding="utf-8",
    )
    result = task_documents.read_declaration_unchecked(path)
    assert isinstance(result, task_documents.TaskDocumentDeclaration) is valid


def test_unchanged_declaration_is_parsed_once_and_an_edited_one_is_read_again(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """待ちの確認のたびに読む宣言は、本文が同じ間は解析し直さない。  pyfltr: allow-comment"""
    path = tmp_path / "role.subagent.md"
    body = "---\nmode: explore\nwrites_worktree: false\nmodel_type: explore\nrequired_inputs: [対象]\nresult_heads: [{}]\n---\n"
    path.write_text(body.format("調査完了"), encoding="utf-8")
    parsed: list[str] = []
    safe_load = task_documents.yaml.safe_load
    monkeypatch.setattr(task_documents.yaml, "safe_load", lambda text: parsed.append(text) or safe_load(text))

    first = task_documents.read_declaration_unchecked(path)
    assert isinstance(first, task_documents.TaskDocumentDeclaration) and first.result_heads == ("調査完了",)
    assert task_documents.read_declaration_unchecked(path) == first and len(parsed) == 1

    path.write_text(body.format("確認完了"), encoding="utf-8")
    edited = task_documents.read_declaration_unchecked(path)
    assert isinstance(edited, task_documents.TaskDocumentDeclaration) and edited.result_heads == ("確認完了",)
