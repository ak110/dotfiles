"""委譲契約の主題別不変条件を検証する。"""

import pathlib
import re

import pytest
from agent_toolkit._agents_server import launch_prompts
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
    """返却生成の対象表にない起動契約も、入力宣言との同期を保つ。"""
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
    """起動契約の読込表と読む時機の箇条は委譲先を先読みさせない。同じ担当の直接実行は別経路とする。"""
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
    """`draft_review_rounds.py`が再判定として数える継続の指示を、投入前レビューの役割が宣言する。  pyfltr: allow-comment"""
    root = pathlib.Path(__file__).resolve().parent
    declaration = task_documents.read_declaration(task_documents.require_role_document(root, "wi-draft-review"))
    assert isinstance(declaration, task_documents.TaskDocumentDeclaration), declaration
    assert "再判定せよ" in {continuation.instruction for continuation in declaration.continuations}


def test_distributed_roles_have_model_types() -> None:
    _assert_role_models_registered(pathlib.Path(__file__).resolve().parent)


@pytest.mark.parametrize("rename", [False, True])
def test_unregistered_added_or_renamed_role_reports_filename(tmp_path: pathlib.Path, rename: bool) -> None:
    """登録済みの集合は確認に合格し、文書だけの追加・改名は不足する名前を示して失敗する。"""
    roles = task_documents.role_document_directory(tmp_path)
    roles.mkdir(parents=True)
    registered_name = next(iter(launch_prompts.TASK_MODEL_TYPES))
    registered = roles / registered_name
    registered.write_text("# 登録済みの役割\n", encoding="utf-8")
    _assert_role_models_registered(tmp_path)
    missing = roles / "unregistered-role.subagent.md"
    if rename:
        registered.rename(missing)
    else:
        missing.write_text("# 未登録の役割\n", encoding="utf-8")
    with pytest.raises(AssertionError, match=r"未登録の役割文書: unregistered-role\.subagent\.md"):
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
    """`<役割名>.parent.md`が`` - `<項目名>`: ``で渡すと定める項目は、起動対象か読込表で読む文書が宣言した入力名である。

    宣言外の項目を渡す委譲元の手順は、`agents_server`の`start`が起動を拒否するため成立しない。
    全ての`<役割名>.subagent.md`の宣言が読めること（不正な`mode:`を含まないこと）も同時に確かめる。
    """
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
    """全ての`<役割名>.subagent.md`が作業ツリーへの書込を宣言し、宣言を読める。

    `atk lane integrate`の稼働判定は、宣言を読めない役割の担当を書込主体として数え、統合を止める。
    起動対象を持たない役割文書も判定の対象になるため、起動関係からではなく全文書を列挙して確かめる。
    """
    documents = scan_files(__file__, "recipients")
    errors = [
        declaration for document in documents if isinstance(declaration := task_documents.read_declaration(document), str)
    ]

    assert documents
    assert not errors, "\n".join(errors)


def test_fixed_reply_formats_limit_reply_to_declared_lines(tmp_path: pathlib.Path) -> None:
    """固定の返却形式を持つ全`<役割名>.subagent.md`は、`## 出力`節で返却をその形式の行に限る。

    限定の語が無いと、委譲先が規定行の前後へ要約などを加え、受領側が返却形式だけの再送を求める往復が増える。
    `text`ブロックを持たない`## 出力`節は自由な形で返す設計であり、判定の対象から外す。
    """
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


def test_recurrence_viewpoint_heading_marks_only_viewpoint_files() -> None:
    collected = [
        path
        for path in scan_files(__file__)
        if re.search(r"^# 再発防止セルフチェック観点", path.read_text(encoding="utf-8"), flags=re.MULTILINE)
    ]
    for path in collected:
        items = re.split(r"^## ", path.read_text(encoding="utf-8"), flags=re.MULTILINE)[1:]
        assert items, f"{path}: 観点の項目が無い"
        for item in items:
            name = item.splitlines()[0]
            for label in ("- 対象条件:", "- 確認内容:", "- 根拠規範:"):
                assert label in item, f"{path}「{name}」: {label}が無い（観点ファイル以外がH1を使っていないか確かめる）"


# test-copy-contract: 配布する再発防止観点は、本文の適用条件と根拠資料の出所を同じ項目の組で持つ契約。
def test_distributed_recurrence_viewpoints_have_conditions_and_sources() -> None:
    skills = pathlib.Path(__file__).resolve().parent / "skills/exec-review"
    text = (skills / "SKILL.md").read_text(encoding="utf-8")
    section = text.split("\n## 再発防止観点の確認\n", 1)[1].split("\n## ", 1)[0]
    items = re.split(r"^### ", section, flags=re.MULTILINE)[1:]
    assert items
    for item in items:
        for label in ("- 対象条件:", "- 確認内容:"):
            assert label in item, f"SKILL.md「{item.splitlines()[0]}」: {label}が無い"
    sources = re.split(
        r"^## ", (skills / "references/recurrence-self-check-items.md").read_text(encoding="utf-8"), flags=re.MULTILINE
    )[1:]
    for source in sources:
        assert "- 根拠規範:" in source, f"recurrence-self-check-items.md「{source.splitlines()[0]}」: 根拠規範が無い"
    assert [item.splitlines()[0] for item in items] == [source.splitlines()[0] for source in sources]
