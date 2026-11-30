"""委譲契約の主題別不変条件を検証する。"""

import pathlib
import re

import pytest
from agent_toolkit._agents_server import launch_prompts, launch_requests_inputs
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
    document_references,
    line_references,
    read_contract,
    read_contract_section,
    read_trigger_rows,
    section_text,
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


@pytest.mark.parametrize(
    ("source", "line_prefix", "role"),
    [
        ("draft-wi/references/draft-semantic-review.md", "- 付随型の`起草結果`", "add-wi"),
        ("draft-wi/references/draft-semantic-review.md", "専念型の結果は", "wi-draft-review"),
        ("delegate/roles/reader-fit-review.parent.md", "申告の形式と対象集合は", "exec-review"),
        ("draft-wi/SKILL.md", "担当の返却は", "add-wi"),
    ],
)
def test_return_references_resolve_to_generated_contract(source: str, line_prefix: str, role: str) -> None:
    root = pathlib.Path(__file__).resolve().parent
    skills = root / "skills"
    source_path = skills / source
    (line,) = [line for line in source_path.read_text(encoding="utf-8").splitlines() if line.strip().startswith(line_prefix)]
    (target,) = line_references(line, source_path, root)
    assert target == skills / "delegate/roles" / f"{role}.parent.md"
    generated = target.read_text(encoding="utf-8").split(f"<!-- return-contract:{role}:start -->", 1)[1]
    generated = generated.split(f"<!-- return-contract:{role}:end -->", 1)[0]
    assert any(f"「{heading.removeprefix('## ')}」" in line for heading in generated.splitlines() if heading.startswith("## "))


def test_wi_draft_review_stage_and_continuation_contract() -> None:
    root = pathlib.Path(__file__).resolve().parent
    declaration = task_documents.read_declaration(root / "skills/delegate/roles/wi-draft-review.subagent.md")
    assert isinstance(declaration, task_documents.TaskDocumentDeclaration)
    assert set(declaration.required) == {"要求原本", "引き継ぎ記録先"}
    assert set(declaration.optional) == {"確認段階", "方針", "原稿", "起動発話の位置", "調査原本", "ユーザー向け部分"}
    continuation, rejudgment = declaration.continuations
    assert continuation.instruction == "本文確認"
    assert rejudgment.instruction == "再判定せよ"
    assert set(rejudgment.required) == {"指摘の扱い"}
    assert set(rejudgment.paths) == {"指摘の扱い", "原稿", "方針", "ユーザー向け部分", "dry-run出力"}
    assert set(continuation.required) == {"原稿", "要求原本"}
    assert set(continuation.paths) == set(continuation.required) | {"調査原本", "ユーザー向け部分"}
    # 継続の指示は起動契約だけが定め、投入前レビューを選ぶ手順書は起動契約を名指しする。
    assert "本文確認" in (root / "skills/delegate/roles/wi-draft-review.parent.md").read_text(encoding="utf-8")
    for name in ("skills/add-awi-by-user/SKILL.md", "skills/draft-wi/references/wi-drafting-inputs.md"):
        content = (root / name).read_text(encoding="utf-8")
        assert "`agent-toolkit:delegate/roles/wi-draft-review.parent.md`" in content, name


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


def test_exec_review_returns_condition_verdicts_and_owns_final_evidence() -> None:
    root = pathlib.Path(__file__).resolve().parent
    review = (root / "skills/delegate/roles/exec-review.subagent.md").read_text(encoding="utf-8")
    receiving = read_contract_section(
        root / "skills/delegate/roles/exec-review.parent.md",
        root,
        "../../exec-review/SKILL.md",
        "返却を受領する前",
        "完成条件証拠の受領確認",
    )
    recording = (root / "skills/exec-review/references/review-record.md").read_text(encoding="utf-8")
    launchers = [
        root / "skills" / "delegate" / "roles" / "exec.parent.md",
        root / "skills" / "write-plan" / "SKILL.md",
        root / "skills" / "process-wi" / "references" / "process-wi-single-lane.md",
        root / "skills" / "process-wi" / "references" / "process-wi-ci-fix.md",
    ]

    declaration = task_documents.read_declaration_unchecked(root / "skills/delegate/roles/exec-review.subagent.md", review)
    assert isinstance(declaration, task_documents.TaskDocumentDeclaration)
    assert declaration.required == ("レビュー基準", "引き継ぎ記録先")
    for path in launchers:
        content = path.read_text(encoding="utf-8")
        assert "検証結果" in content and "未判定検証記録" not in content, path
    assert "レビューHEAD: " in review

    assert "agent_message_path" in receiving and "レビューHEAD" in receiving
    assert "判定結果と根拠を記述するのは実行レビュー担当のみ" in review
    assert "判定と根拠は実行レビュー担当だけが記入し" in recording
    for content in (review, recording):
        assert "完成条件<N>: 達成|未達|根拠不足" in content


def test_handoff_path_mentions_match_delegation_document_set() -> None:
    """引き継ぎ記録先を持つ文書集合を`<役割名>.parent.md`・`<役割名>.subagent.md`と共通契約から導出する。

    軽量種別の`<役割名>.subagent.md`の委譲先はファイルを書けない1工程の担当であり、引き継ぎ記録を持たないため集合から除く。
    """
    plugin_root = pathlib.Path(__file__).resolve().parent
    skills = plugin_root / "skills"
    roles = skills / "delegate" / "roles"
    parents = scan_files(__file__, "parents")
    recipients = scan_files(__file__, "recipients")

    def label(path: pathlib.Path) -> str:
        # スキルの文書は同じ`SKILL.md`が並ぶため、スキルからの相対パスで呼ぶ。 pyfltr: allow-comment
        return path.name if path.parent == roles else path.relative_to(skills).as_posix()

    shared = [
        skills / name
        for name in (
            "delegate/references/subagent.md",
            "delegate/SKILL.md",
            "delegate/references/delegation-recovery.md",
            "host-claude-code/SKILL.md",
            "host-codex/SKILL.md",
            "work-contract/SKILL.md",
            "atk-mode/SKILL.md",
            "run-commands/SKILL.md",
        )
    ]
    markdown = {label(path): path.read_text(encoding="utf-8") for path in sorted({*shared, *parents, *recipients})}
    lightweight = {path.name for path in recipients if _declaration(path).launch_kind in ("explore", "write", "shell")}
    parent_names = {
        path.name for path in parents if not set(_marker_values(path, _LAUNCH_TARGET_PREFIX, recipient=False)[0]) <= lightweight
    }
    recipient_names = {path.name for path in recipients} - lightweight
    contract_names = {name for name, content in markdown.items() if "### 多段工程の引き継ぎ記録" in content}
    # 現行要求の記録仕様（作業契約）と、起動・後任の起動で記録先を渡す委譲の手順書も引き継ぎ契約を持つ。
    contract_names |= {"work-contract/SKILL.md", "delegate/SKILL.md", "delegate/references/delegation-recovery.md"}
    expected_names = parent_names | recipient_names | contract_names
    # 入力・統合の各判断で読む規範資料も、同じ役割の引き継ぎ契約を所有する。
    receipt = "process-wi/references/lane-receipt.md"
    markdown["exec.parent.md"] = read_contract(roles / "exec.parent.md", plugin_root, (f"../../{receipt}", "統合"))
    markdown[receipt] = (skills / receipt).read_text(encoding="utf-8")
    startup = read_contract_section(
        roles / "exec-review.parent.md", plugin_root, "../../exec-review/SKILL.md", "起動の入力を決める前", "起動"
    )
    markdown["exec-review.parent.md"] += "\n" + startup
    markdown["exec-review/SKILL.md「起動」"] = startup
    expected_names |= {receipt, "exec-review/SKILL.md「起動」"}
    # レーン統合の役割文書は、統合の入力を定める形式の定義と合わせて引き継ぎ契約を持つ。
    markdown["lane-integration.subagent.md"] = "\n".join(
        (skills / name).read_text(encoding="utf-8")
        for name in ("delegate/roles/lane-integration.subagent.md", "process-wi/references/lane-integration-format.md")
    )
    actual_names = {name for name, content in markdown.items() if "引き継ぎ記録先" in content}

    assert actual_names == expected_names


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
    root = pathlib.Path(__file__).resolve().parent.parent
    collected = [
        path
        for path in scan_files(__file__)
        if re.search(r"^# 再発防止セルフチェック観点", path.read_text(encoding="utf-8"), flags=re.MULTILINE)
    ]
    assert root / "agent-toolkit/skills/exec-review/references/recurrence-self-check-items.md" in collected
    for path in collected:
        items = re.split(r"^## ", path.read_text(encoding="utf-8"), flags=re.MULTILINE)[1:]
        assert items, f"{path}: 観点の項目が無い"
        for item in items:
            name = item.splitlines()[0]
            for label in ("- 対象条件:", "- 確認内容:", "- 根拠規範:"):
                assert label in item, f"{path}「{name}」: {label}が無い（観点ファイル以外がH1を使っていないか確かめる）"


def test_deferral_record_reaches_termination_classes_without_integration_documents() -> None:
    root = pathlib.Path(__file__).resolve().parent
    skills = root / "skills"
    definition = (skills / "process-wi/references/process-wi-lanes.md").resolve()
    receipt = skills / "process-wi/references/lane-receipt.md"
    integration = {
        path.resolve()
        for path in (
            receipt,
            skills / "delegate/roles/exec.parent.md",
            skills / "process-wi/references/lane-integration-format.md",
        )
    }
    routes = {}
    for name in (
        "delegate/roles/exec-review.subagent.md",
        "exec-review/references/review-record.md",
        "exec-review/references/review-record-verdicts.md",
    ):
        routes[name] = document_references(skills / name, root)
        assert not routes[name] & integration, name
    assert definition in routes["delegate/roles/exec-review.subagent.md"]
    assert section_text(definition, "採否の確定と終了区分").strip()
    # 実際に統合する担当は、統合の受領の手順を起動・受領契約として読む。
    guidance = launch_requests_inputs._input_contract_guidance(  # noqa: SLF001  # pylint: disable=protected-access
        skills / "delegate/roles/lane-integration.subagent.md"
    )
    assert f"`{receipt.resolve()}`「統合の指示と受領」" in guidance
