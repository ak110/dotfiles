import pathlib

import pytest
from agent_toolkit._common import task_documents
from agent_toolkit._testing.delegation_contract_support import (
    _INPUT_BULLET_PATTERN,
    _LAUNCH_TARGET_PREFIX,
    _REQUIRED_INPUT_PREFIX,
    _assert_role_models_registered,
    _declaration,
    _fixed_reply_errors,
    _generated_input_errors,
    _marker_values,
    _read_table_subagents,
)
from agent_toolkit._testing.normative_contract import (
    REFERENCE,
    read_trigger_rows,
)

from scripts.verification_scan_rules import scan_files


def test_all_launch_contract_inputs_are_generated() -> None:
    errors = _generated_input_errors(pathlib.Path(__file__).resolve().parent)
    assert not errors, "\n".join(errors)


def _early_recipient_reads(text: str, recipient: str) -> list[str]:
    return [
        condition
        for condition, materials in read_trigger_rows(text)
        if "直接実行" not in condition
        and any(ref.split("#", 1)[0].endswith(f"/{recipient}") or ref == recipient for ref in REFERENCE.findall(materials))
    ]


def test_callers_do_not_preread_launched_role_documents() -> None:
    root = pathlib.Path(__file__).resolve().parent
    sources = set(scan_files(__file__, "launch-contracts"))
    for parent, role in task_documents.launch_contract_documents(root):
        assert parent in sources
        recipient = f"{role}{task_documents.TASK_DOCUMENT_SUFFIX}"
        assert not _early_recipient_reads(parent.read_text(encoding="utf-8"), recipient), parent


@pytest.mark.parametrize(
    ("condition", "blocked"),
    [("レビューの入力資料を組む前", True), ("公開工程を直接実行する前", False)],
)
def test_caller_preread_rule_distinguishes_direct_execution(condition: str, blocked: bool) -> None:
    text = (
        f"| 時点または条件 | 全文読む資料 |\n| --- | --- |\n| {condition} | `agent-toolkit:delegate/roles/review.subagent.md` |"
    )
    assert bool(_early_recipient_reads(text, "review.subagent.md")) == blocked
    assert not _early_recipient_reads(
        "編集対象の `agent-toolkit:delegate/roles/review.subagent.md` を直す。", "review.subagent.md"
    )
    bullet = f"- {condition}は、`agent-toolkit:delegate/roles/review.subagent.md`を読む。"
    assert bool(_early_recipient_reads(bullet, "review.subagent.md")) == blocked


def test_wi_draft_review_declares_rejudgment_continuation() -> None:
    root = pathlib.Path(__file__).resolve().parent
    declaration = task_documents.read_declaration(task_documents.require_role_document(root, "wi-draft-review"))
    assert isinstance(declaration, task_documents.TaskDocumentDeclaration), declaration
    assert "再判定せよ" in {continuation.instruction for continuation in declaration.continuations}


def test_distributed_roles_have_model_types() -> None:
    _assert_role_models_registered(pathlib.Path(__file__).resolve().parent)


@pytest.mark.parametrize(
    "undeclared",
    [
        "# 宣言の無い役割\n",
        "---\nmode: explore\nrequired_inputs: []\nwrites_worktree: false\n---\n# 宣言の無い役割\n",
    ],
)
def test_role_without_model_type_reports_filename(tmp_path: pathlib.Path, undeclared: str) -> None:
    roles = task_documents.role_document_directory(tmp_path)
    roles.mkdir(parents=True)
    (roles / "declared-role.subagent.md").write_text(
        "---\nmode: explore\nmodel_type: chores_fast\nrequired_inputs: []\nwrites_worktree: false\n---\n# 宣言済みの役割\n",
        encoding="utf-8",
    )
    _assert_role_models_registered(tmp_path)
    (roles / "undeclared-role.subagent.md").write_text(undeclared, encoding="utf-8")
    with pytest.raises(AssertionError, match=r"モデル種別を宣言していない役割文書: undeclared-role\.subagent\.md"):
        _assert_role_models_registered(tmp_path)


def test_new_role_configuration_needs_no_python_registration(tmp_path: pathlib.Path) -> None:
    roles = task_documents.role_document_directory(tmp_path)
    roles.mkdir(parents=True)
    recipient = roles / "new-check.subagent.md"
    recipient.write_text(
        "---\nmode: explore\nmodel_type: chores_fast\nrequired_inputs: []\nwrites_worktree: false\n---\n# 確認\n",
        encoding="utf-8",
    )
    _assert_role_models_registered(tmp_path)
    assert _marker_values(recipient, _REQUIRED_INPUT_PREFIX, recipient=True) == ([], True)


def test_parent_input_names_are_declared_by_recipient() -> None:
    recipients = {path.name: path for path in scan_files(__file__, "recipients")}
    errors: list[str] = []
    parents = scan_files(__file__, "parents")
    launched = {target for parent in parents for target in _marker_values(parent, _LAUNCH_TARGET_PREFIX, recipient=False)[0]}
    for parent in parents:
        targets, _ = _marker_values(parent, _LAUNCH_TARGET_PREFIX, recipient=False)
        accepted: set[str] = set()
        for target in targets:
            accepted |= _declaration(recipients[target]).accepted
            for read_target in _read_table_subagents(recipients[target], launched):
                accepted |= _declaration(recipients[read_target]).accepted
        for match in _INPUT_BULLET_PATTERN.finditer(parent.read_text(encoding="utf-8")):
            if match.group("name") not in accepted:
                errors.append(f"{parent.name}: {match.group('name')}")

    assert not errors, "\n".join(errors)


def test_every_task_document_declares_worktree_write() -> None:
    documents = scan_files(__file__, "recipients")
    errors = [
        declaration for document in documents if isinstance(declaration := task_documents.read_declaration(document), str)
    ]

    assert documents
    assert not errors, "\n".join(errors)


def test_fixed_reply_formats_limit_reply_to_declared_lines(tmp_path: pathlib.Path) -> None:
    plugin_root = pathlib.Path(__file__).resolve().parent

    assert not _fixed_reply_errors(plugin_root), (
        "返却を形式の行に限る語（「形式のみを返す」など）を欠く固定返却形式: " + ", ".join(_fixed_reply_errors(plugin_root))
    )

    roles = task_documents.role_document_directory(tmp_path)
    roles.mkdir(parents=True)
    (roles / "limited.subagent.md").write_text(
        "# 委譲先\n\n## 出力\n\n次の形式だけを返す。\n\n```text\n状態: completed\n```\n", encoding="utf-8"
    )
    (roles / "unlimited.subagent.md").write_text(
        "# 委譲先\n\n## 出力\n\n次の形式で返す。\n\n```text\n状態: completed\n```\n\n## 後始末\n\nだけを返す\n",
        encoding="utf-8",
    )
    (roles / "free.subagent.md").write_text("# 委譲先\n\n## 出力\n\n指摘を返す。\n", encoding="utf-8")
    assert _fixed_reply_errors(tmp_path) == ["unlimited.subagent.md"]
