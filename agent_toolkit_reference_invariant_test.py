from __future__ import annotations

import ast
import hashlib
import json
import pathlib
import re
from collections.abc import Iterator

import pytest
from agent_toolkit._common import skill_modes

from _test_helpers import _PLUGIN_PREFIX, _tracked_source_paths
from pytools._internal import repository_references

_SKILL_INVOCATION_PATTERN = repository_references.SKILL_INVOCATION_PATTERN
_SKILL_PATH_PATTERN = repository_references.SKILL_PATH_PATTERN
_QUALIFIED_RESOURCE_PATTERN = repository_references.QUALIFIED_RESOURCE_PATTERN
_PYTHON_PATH_PATTERN = repository_references.PYTHON_PATH_PATTERN


_ATK_MODE_RETIRED_SKILLS = (
    "wi-standards",
    "user-confirmation-and-report",
    "commit",
    "report-completion",
    "workflow-overview",
    "managed-temp",
    "delegation",
)


_FIXED_AUDIT_PATH_DIGESTS = {
    pathlib.Path(
        "docs/development/audit-opus55-hosts-2026-11-15.json"
    ): "60d8eda599b255619a7c1237515ad5877d7efff03a5b8ccd43da313ec46c1563",
    pathlib.Path(
        "docs/development/audit-opus55-hosts-2026-11-15-notifications.json"
    ): "1ca1078b1bd2d06f6766056491bc008fc0babe811ff93c0227b530b276b05600",
    pathlib.Path(
        "docs/development/audit-sol-2026-11-14.json"
    ): "5c097f8e8af332499fc6c33ee13c1c10adcaa8101ba15446a1c47a402b35cab8",
}


def _is_historical_record(source: pathlib.Path) -> bool:
    return source in _FIXED_AUDIT_PATH_DIGESTS


def _names_entry_work(root: pathlib.Path, reference: str, source: pathlib.Path) -> bool:
    if source.suffix == ".md" or reference.removeprefix(f"{_PLUGIN_PREFIX}:") not in skill_modes.ENTRY_WORKS:
        return False
    content = (root / source).read_text(encoding="utf-8")
    return re.search(rf"[/$]{re.escape(reference)}(?![A-Za-z0-9_-])", content) is None


def _names_retired_skill(reference: str, skills: tuple[str, ...]) -> bool:
    return any(
        reference in (f"{_PLUGIN_PREFIX}:{skill}", f"{_PLUGIN_PREFIX}/skills/{skill}")
        or reference.startswith(f"{_PLUGIN_PREFIX}/skills/{skill}/")
        for skill in skills
    )


_DESIGN_HOSTS_AUTHORIZATION = pathlib.Path("docs/development/design-hosts-authorization.md")


_SESSION_RECORDS = pathlib.Path("agent-toolkit/agent_toolkit/_atk/session_records.py")


_ALLOWED_UNRESOLVED_REFERENCES = {
    *{
        (
            f"{_PLUGIN_PREFIX}/skills/delegate/roles/usability-review.{kind}.md",
            pathlib.Path("docs/development/audit-sol-2026-11-29.json"),
        )
        for kind in ("parent", "subagent")
    },
    (
        f"{_PLUGIN_PREFIX}/skills/exec-review/references/exec-review.md",
        pathlib.Path("docs/development/audit-sol-2026-11-29-proposals.json"),
    ),
    (
        f"{_PLUGIN_PREFIX}/skills/exec-review/references/exec-review.md",
        pathlib.Path("docs/development/audit-sol-2026-11-29.json"),
    ),
    (
        f"{_PLUGIN_PREFIX}/skills/exec-review/references/review-fix.md",
        pathlib.Path("docs/development/audit-sol-2026-11-29.json"),
    ),
    (
        f"{_PLUGIN_PREFIX}/skills/exec-review/references/review-contract.md",
        pathlib.Path("docs/development/audit-sol-2026-11-29.json"),
    ),
    (
        f"{_PLUGIN_PREFIX}/skills/exec-review/references/review-record-response.md",
        pathlib.Path("docs/development/audit-sol-2026-11-29.json"),
    ),
    (
        f"{_PLUGIN_PREFIX}/skills/exec-review/references/review-record.md",
        pathlib.Path("docs/development/audit-sol-2026-11-29.json"),
    ),
    (
        f"{_PLUGIN_PREFIX}/skills/process-wi/references/orchestration.md",
        pathlib.Path("docs/development/audit-records-norm-review-2026-11-early.md"),
    ),
    (
        f"{_PLUGIN_PREFIX}/skills/process-wi/references/lane-execution.md",
        pathlib.Path("docs/development/audit-sol-2026-11-29-trials.md"),
    ),
    (
        f"{_PLUGIN_PREFIX}/skills/process-wi/references/orchestration.md",
        pathlib.Path("docs/development/audit-sol-2026-11-29.json"),
    ),
    (
        f"{_PLUGIN_PREFIX}/skills/process-wi/references/lane-execution.md",
        pathlib.Path("docs/development/audit-sol-2026-11-29-proposals.json"),
    ),
    (
        f"{_PLUGIN_PREFIX}/skills/process-wi/references/lane-execution.md",
        pathlib.Path("docs/development/audit-sol-2026-11-29.json"),
    ),
    (f"{_PLUGIN_PREFIX}/agent_toolkit/_atk/commit.py", pathlib.Path("docs/development/audit-sol-2026-11-29.json")),
    (f"{_PLUGIN_PREFIX}/agent_toolkit/_hooks/full_reads.py", pathlib.Path("docs/development/audit-sol-2026-11-29.json")),
    (
        f"{_PLUGIN_PREFIX}/agent_toolkit/_common/periodic_recheck.py",
        pathlib.Path("docs/development/audit-sol-2026-11-29.json"),
    ),
    (
        f"{_PLUGIN_PREFIX}/agent_toolkit/_hooks/pretooluse/large_reads.py",
        pathlib.Path("docs/development/audit-sol-2026-11-29.json"),
    ),
    (
        f"{_PLUGIN_PREFIX}/agent_toolkit/_hooks/pretooluse/commit_identity.py",
        pathlib.Path("docs/development/audit-sol-2026-11-29.json"),
    ),
    (
        f"{_PLUGIN_PREFIX}/agent_toolkit/_hooks/pretooluse/commit_identity.py",
        pathlib.Path("docs/development/audit-sol-2026-11-29-proposals.json"),
    ),
    (
        f"{_PLUGIN_PREFIX}/skills/atk-mode/references/quality-standards.md",
        pathlib.Path("docs/development/audit-sol-2026-11-29.json"),
    ),
    (
        f"{_PLUGIN_PREFIX}/skills/draft-wi/references/wi-submission.md",
        pathlib.Path("docs/development/audit-sol-2026-11-29.json"),
    ),
    (
        f"{_PLUGIN_PREFIX}/skills/write-plan/references/plan-legacy-formats.md",
        pathlib.Path("docs/development/audit-sol-2026-11-29.json"),
    ),
    (
        f"{_PLUGIN_PREFIX}/skills/atk-mode/references/commit-wi-records.md",
        pathlib.Path("docs/development/audit-sol-2026-11-29.json"),
    ),
    (
        f"{_PLUGIN_PREFIX}/skills/atk-mode/playbooks/usage-guidance.md",
        pathlib.Path("docs/development/audit-sol-2026-11-29.json"),
    ),
    (
        f"{_PLUGIN_PREFIX}/skills/atk-mode/references/conduct.md",
        pathlib.Path("docs/development/audit-sol-2026-11-29.json"),
    ),
    (
        f"{_PLUGIN_PREFIX}/skills/atk-mode/references/defined-names.md",
        pathlib.Path("docs/development/audit-sol-2026-11-29.json"),
    ),
    (
        f"{_PLUGIN_PREFIX}/skills/process-wi/references/process-wi-immediate-fix.md",
        pathlib.Path("docs/development/audit-sol-2026-11-29.json"),
    ),
    (
        f"{_PLUGIN_PREFIX}/skills/delegate/roles/session-termination.parent.md",
        pathlib.Path("docs/development/audit-sol-2026-11-29.json"),
    ),
    (
        f"{_PLUGIN_PREFIX}/skills/delegate/roles/session-termination.subagent.md",
        pathlib.Path("docs/development/audit-sol-2026-11-29.json"),
    ),
    (
        f"{_PLUGIN_PREFIX}/skills/delegate/references/delegation-waiting.md",
        pathlib.Path("docs/development/audit-sol-2026-11-29.json"),
    ),
    (
        f"{_PLUGIN_PREFIX}/skills/delegate/references/advice-request.md",
        pathlib.Path("docs/development/audit-sol-2026-11-29.json"),
    ),
    (
        f"{_PLUGIN_PREFIX}/skills/report-to-user/references/main-reporting.md",
        pathlib.Path("docs/development/audit-sol-2026-11-29.json"),
    ),
    (
        f"{_PLUGIN_PREFIX}/skills/verify-changes/references/visual-parity.md",
        pathlib.Path("docs/development/audit-sol-2026-11-29.json"),
    ),
    (
        f"{_PLUGIN_PREFIX}/skills/draft-wi/references/analysis-records.md",
        pathlib.Path("docs/development/audit-sol-2026-11-29.json"),
    ),
    (
        f"{_PLUGIN_PREFIX}/skills/draft-wi/references/awi-body-completion.md",
        pathlib.Path("docs/development/audit-sol-2026-11-29.json"),
    ),
    (
        f"{_PLUGIN_PREFIX}/skills/draft-wi/references/cross-repository-submission.md",
        pathlib.Path("docs/development/audit-sol-2026-11-29.json"),
    ),
    (
        f"{_PLUGIN_PREFIX}/skills/delegate/references/delegation-prompt.md",
        pathlib.Path("docs/development/audit-sol-2026-11-29.json"),
    ),
    (
        f"{_PLUGIN_PREFIX}/skills/draft-wi/references/draft-semantic-review.md",
        pathlib.Path("docs/development/audit-sol-2026-11-29.json"),
    ),
    (
        f"{_PLUGIN_PREFIX}/skills/draft-wi/references/drafting-decisions.md",
        pathlib.Path("docs/development/audit-sol-2026-11-29.json"),
    ),
    (
        f"{_PLUGIN_PREFIX}/skills/review-session/references/review-session-triage.md",
        pathlib.Path("docs/development/audit-sol-2026-11-29.json"),
    ),
    (
        f"{_PLUGIN_PREFIX}/skills/review-session/references/review-session-batch.md",
        pathlib.Path("docs/development/audit-sol-2026-11-29.json"),
    ),
    (
        f"{_PLUGIN_PREFIX}/skills/review-session/references/report-formats-retrospective.md",
        pathlib.Path("docs/development/audit-sol-2026-11-29.json"),
    ),
    (
        f"{_PLUGIN_PREFIX}/skills/review-session/references/review-session-cost.md",
        pathlib.Path("docs/development/audit-sol-2026-11-29.json"),
    ),
    (
        f"{_PLUGIN_PREFIX}/skills/review-session/references/session-records.md",
        pathlib.Path("docs/development/audit-sol-2026-11-29.json"),
    ),
    (
        f"{_PLUGIN_PREFIX}/skills/review-session/references/review-session-cost.md",
        pathlib.Path("docs/development/audit-sol-2026-11-29-proposals.json"),
    ),
    (
        f"{_PLUGIN_PREFIX}/skills/review-session/references/session-records.md",
        pathlib.Path("docs/development/audit-sol-2026-11-29-proposals.json"),
    ),
    (
        f"{_PLUGIN_PREFIX}/skills/delegate/references/shared-resource-handoff.md",
        pathlib.Path("docs/development/audit-sol-2026-11-29.json"),
    ),
    (
        f"{_PLUGIN_PREFIX}/skills/draft-wi/references/uwi-format.md",
        pathlib.Path("docs/development/audit-sol-2026-11-29.json"),
    ),
    (
        f"{_PLUGIN_PREFIX}/skills/draft-wi/references/wi-saving.md",
        pathlib.Path("docs/development/audit-sol-2026-11-29.json"),
    ),
    (
        f"{_PLUGIN_PREFIX}/skills/delegate/references/delegation-waiting.md",
        pathlib.Path("docs/development/audit-sol-2026-11-29-proposals.json"),
    ),
    (
        f"{_PLUGIN_PREFIX}/skills/report-to-user/references/main-reporting.md",
        pathlib.Path("docs/development/audit-sol-2026-11-29-proposals.json"),
    ),
    (
        f"{_PLUGIN_PREFIX}/skills/draft-wi/references/uwi-format.md",
        pathlib.Path("docs/development/audit-sol-2026-11-29-proposals.json"),
    ),
    (f"{_PLUGIN_PREFIX}:process-wi-all-repos", _SESSION_RECORDS),
    (
        f"{_PLUGIN_PREFIX}:process-wi-all-repos",
        pathlib.Path("agent-toolkit/skills/atk-mode/scripts/session_evidence_candidates_users.py"),
    ),
    (f"{_PLUGIN_PREFIX}:session-review-batch", pathlib.Path("agent-toolkit/agent_toolkit/_common/session_review.py")),
    (f"{_PLUGIN_PREFIX}:session-review", pathlib.Path("agent-toolkit/agent_toolkit/_common/skill_modes.py")),
    (f"{_PLUGIN_PREFIX}:session-review-batch", pathlib.Path("agent-toolkit/agent_toolkit/_common/skill_modes.py")),
    (
        f"{_PLUGIN_PREFIX}:session-review",
        pathlib.Path("agent-toolkit/skills/manage-wi/references/answer-transitions.md"),
    ),
    (
        f"{_PLUGIN_PREFIX}:session-review-batch",
        pathlib.Path("agent-toolkit/skills/manage-wi/references/answer-transitions.md"),
    ),
    (f"{_PLUGIN_PREFIX}:exit-session", pathlib.Path("docs/development/audit-records-session-records.md")),
    (f"{_PLUGIN_PREFIX}:exit-session", _SESSION_RECORDS),
    (
        f"{_PLUGIN_PREFIX}/skills/atk-mode/scripts/check_plan_file.py",
        pathlib.Path("docs/development/architecture.md"),
    ),
    (
        f"{_PLUGIN_PREFIX}/agent_toolkit/_hooks/termination_evidence.py",
        pathlib.Path("docs/development/audit-records-hooks-lifecycle.md"),
    ),
    (
        f"{_PLUGIN_PREFIX}/agent_toolkit/_hooks/termination_evidence.py",
        pathlib.Path("docs/development/internals-session-state-operation-skills.md"),
    ),
    (
        f"{_PLUGIN_PREFIX}/agent_toolkit/_atk/decision_signal.py",
        pathlib.Path("docs/development/design-hooks-decision-signals.md"),
    ),
    (
        f"{_PLUGIN_PREFIX}/agent_toolkit/_hooks/pretooluse/operation_skills.py",
        pathlib.Path("scripts/review_eval_materials/session-behavior/rubric.md"),
    ),
    (
        f"{_PLUGIN_PREFIX}/agent_toolkit/_hooks/clock_claims.py",
        pathlib.Path("docs/development/audit-sol-2026-11-29.json"),
    ),
    (
        f"{_PLUGIN_PREFIX}/agent_toolkit/_hooks/improvement_status_advisor.py",
        pathlib.Path("docs/development/audit-sol-2026-11-29.json"),
    ),
    (
        f"{_PLUGIN_PREFIX}/agent_toolkit/_hooks/norm_excuse_gate.py",
        pathlib.Path("docs/development/audit-sol-2026-11-29.json"),
    ),
    (
        f"{_PLUGIN_PREFIX}/agent_toolkit/_hooks/pretooluse/intake_edit.py",
        pathlib.Path("docs/development/audit-sol-2026-11-29.json"),
    ),
    (
        f"{_PLUGIN_PREFIX}/agent_toolkit/_hooks/pretooluse/operation_skills.py",
        pathlib.Path("docs/development/audit-sol-2026-11-29.json"),
    ),
    (
        f"{_PLUGIN_PREFIX}/agent_toolkit/_hooks/termination_evidence.py",
        pathlib.Path("docs/development/audit-sol-2026-11-29.json"),
    ),
    (
        f"{_PLUGIN_PREFIX}/agent_toolkit/_hooks/termination_evidence_decisions.py",
        pathlib.Path("docs/development/audit-sol-2026-11-29.json"),
    ),
    (
        f"{_PLUGIN_PREFIX}/agent_toolkit/_hooks/termination_evidence_operations.py",
        pathlib.Path("docs/development/audit-sol-2026-11-29.json"),
    ),
    (
        f"{_PLUGIN_PREFIX}/agent_toolkit/_hooks/termination_evidence_state.py",
        pathlib.Path("docs/development/audit-sol-2026-11-29.json"),
    ),
    (
        f"{_PLUGIN_PREFIX}/skills/delegate/references/delegation-receiving.md",
        pathlib.Path("docs/development/audit-sol-2026-11-29.json"),
    ),
    (
        f"{_PLUGIN_PREFIX}/skills/review-session/references/review-session-analysis.md",
        pathlib.Path("docs/development/audit-sol-2026-11-29.json"),
    ),
    (
        f"{_PLUGIN_PREFIX}/skills/draft-wi/references/wi-drafting-inputs.md",
        pathlib.Path("docs/development/audit-sol-2026-11-29.json"),
    ),
    (
        f"{_PLUGIN_PREFIX}/skills/draft-wi/references/add-wi-inputs.md",
        pathlib.Path("docs/development/audit-sol-2026-11-29.json"),
    ),
    (
        f"{_PLUGIN_PREFIX}/skills/draft-wi/references/origin-and-approval.md",
        pathlib.Path("docs/development/audit-sol-2026-11-29.json"),
    ),
    (
        f"{_PLUGIN_PREFIX}/skills/handle-permission-denial/references/auto-mode-rule-addition.md",
        pathlib.Path("docs/development/audit-sol-2026-11-29.json"),
    ),
    (f"{_PLUGIN_PREFIX}/skills/draft-wi/references/awi-body.md", pathlib.Path("docs/development/audit-sol-2026-11-29.json")),
    (
        f"{_PLUGIN_PREFIX}/skills/confirm-with-user/references/choice-construction.md",
        pathlib.Path("docs/development/audit-sol-2026-11-29.json"),
    ),
    (
        f"{_PLUGIN_PREFIX}/skills/confirm-with-user/references/choice-construction.md",
        pathlib.Path("docs/development/audit-sol-2026-11-29-proposals.json"),
    ),
    (
        f"{_PLUGIN_PREFIX}/skills/confirm-with-user/references/delivery.md",
        pathlib.Path("docs/development/audit-sol-2026-11-29.json"),
    ),
    (f"{_PLUGIN_PREFIX}/skills/run-commands/references/hosts.md", pathlib.Path("docs/development/audit-sol-2026-11-29.json")),
    (
        f"{_PLUGIN_PREFIX}/skills/intake-request/references/omission-check.md",
        pathlib.Path("docs/development/audit-sol-2026-11-29.json"),
    ),
    (
        f"{_PLUGIN_PREFIX}/skills/write-plan/references/plan-storage.md",
        pathlib.Path("docs/development/audit-sol-2026-11-29.json"),
    ),
    (
        f"{_PLUGIN_PREFIX}/skills/publish-changes/references/publish-scope.md",
        pathlib.Path("docs/development/audit-sol-2026-11-29.json"),
    ),
    (
        f"{_PLUGIN_PREFIX}/skills/manage-wi/references/states-and-dependencies.md",
        pathlib.Path("docs/development/audit-sol-2026-11-29.json"),
    ),
    (
        f"{_PLUGIN_PREFIX}/skills/manage-wi/references/states-and-dependencies.md",
        pathlib.Path("docs/development/audit-sol-2026-11-29-proposals.json"),
    ),
    (
        f"{_PLUGIN_PREFIX}/skills/report-to-user/references/termination-evidence.md",
        pathlib.Path("docs/development/audit-sol-2026-11-29.json"),
    ),
    (
        f"{_PLUGIN_PREFIX}/skills/atk-mode/references/workflow-phases.md",
        pathlib.Path("docs/development/audit-sol-2026-11-29.json"),
    ),
    (f"{_PLUGIN_PREFIX}:realign-with-user", _DESIGN_HOSTS_AUTHORIZATION),
}


def _codex_snapshot_path(source: pathlib.Path) -> pathlib.Path | None:
    """agent-toolkit配下の原本に対応するCodex生成snapshotのパスを返す。"""
    if not source.parts or source.parts[0] != _PLUGIN_PREFIX:
        return None
    return pathlib.Path(f"{_PLUGIN_PREFIX}-codex", *source.parts[1:])


def _allowed_unresolved_references() -> set[tuple[str, pathlib.Path]]:
    allowed: set[tuple[str, pathlib.Path]] = set()
    for reference, source in _ALLOWED_UNRESOLVED_REFERENCES:
        for candidate in (source, _codex_snapshot_path(source)):
            if candidate is not None:
                allowed.add((reference, candidate))
    return allowed


def _reference_exists(root: pathlib.Path, reference: str) -> bool:
    invocation_prefix = f"{_PLUGIN_PREFIX}:"
    if reference.startswith(invocation_prefix):
        skill_name = reference.removeprefix(invocation_prefix)
        return (root / _PLUGIN_PREFIX / "skills" / skill_name / "SKILL.md").is_file()
    return (root / reference).exists()


def _unresolved_references(root: pathlib.Path, sources: list[pathlib.Path]) -> list[tuple[str, pathlib.Path]]:
    allowed = _allowed_unresolved_references()
    unresolved: list[tuple[str, pathlib.Path]] = []
    for reference, source in _collect_references(root, sources):
        if _reference_exists(root, reference):
            continue
        if _is_historical_record(source) and _names_retired_skill(reference, _ATK_MODE_RETIRED_SKILLS):
            continue
        key = (reference, source)
        if key in allowed:
            continue
        if _names_entry_work(root, reference, source):
            continue
        unresolved.append(key)
    return unresolved


def _reference_diagnostic(root: pathlib.Path, source: pathlib.Path, reference: str) -> str:
    forms = [reference]
    if reference.startswith(f"{_PLUGIN_PREFIX}/"):
        forms.append(f"{_PLUGIN_PREFIX}:/{reference.removeprefix(f'{_PLUGIN_PREFIX}/')}")
        if reference.startswith(f"{_PLUGIN_PREFIX}/skills/"):
            forms.append(f"{_PLUGIN_PREFIX}:{reference.removeprefix(f'{_PLUGIN_PREFIX}/skills/')}")
    lines = [
        str(number)
        for number, line in enumerate((root / source).read_text(encoding="utf-8").splitlines(), 1)
        if any(form in line for form in forms)
    ]
    location = f"{source}:" + (f"{','.join(lines)}:" if lines else "")
    if _names_retired_skill(reference, _ATK_MODE_RETIRED_SKILLS):
        return f"{location} 廃止したスキル参照 {reference}。agent-toolkit:atk-mode/SKILL.md「場面とスキル」から移設先を選ぶ。"
    if reference == f"{_PLUGIN_PREFIX}/share/session-conversation-extraction.md":
        return (
            f"{location} 廃止した参照 {reference}。"
            "agent-toolkit:work-contract/references/continuing-work.md「会話の少量取得」へ置き換える。"
        )
    return f"{location} 参照先が存在しない: {reference}。現行のパスへ置き換える。"


_REFERENCE_SHARDS = 4


@pytest.mark.cpu_limit(
    2.0, reason="配布規範の全参照の1/4を実ファイルへ解決し、欠落と曖昧さを検出する全量検査の1片（全体でLinux CI CPU2.004秒）"
)
@pytest.mark.parametrize("shard", range(_REFERENCE_SHARDS))
def test_agent_toolkit_references_resolve(shard: int) -> None:
    """追跡する全ファイルの参照が実在する資源へ解決する。参照元を分けた1片を検査する。  pyfltr: allow-comment

    全量を1つの試験で検査すると約1,300のテストのAST解析で単独3〜4秒かかり、負荷下で10秒の上限を超えた。
    既知の失効参照の数を含めて判定は参照元のファイルごとに閉じるため、参照元を分けても検査する内容は変わらない。
    """
    root = pathlib.Path(__file__).resolve().parent
    all_sources = _tracked_source_paths(root)
    assert any(path.parts[0] == ".claude" for path in all_sources)
    sources = all_sources[shard::_REFERENCE_SHARDS]
    unresolved = [
        _reference_diagnostic(root, source, reference)
        for reference, source in dict.fromkeys(_unresolved_references(root, sources))
    ]
    assert not unresolved, "\n".join(unresolved)


def test_qualified_resources_in_reading_table_and_docstring(tmp_path: pathlib.Path) -> None:
    skill = tmp_path / _PLUGIN_PREFIX / "skills" / "sample"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("# 入口\n", encoding="utf-8")
    present = f"{_PLUGIN_PREFIX}:sample/SKILL.md"
    missing = f"{_PLUGIN_PREFIX}:sample/removed.md"
    document = pathlib.Path("source.md")
    module = pathlib.Path("source.py")
    tests = pathlib.Path("source_test.py")
    (tmp_path / document).write_text(f"| 読む | `{present}` |\n", encoding="utf-8")
    (tmp_path / module).write_text(f'"""規定は`{missing}`を参照する。"""\n', encoding="utf-8")
    (tmp_path / tests).write_text(f'"""検証する。"""\ncase = "{missing}"\n', encoding="utf-8")
    assert _unresolved_references(tmp_path, [document, module, tests]) == [
        (f"{_PLUGIN_PREFIX}/skills/sample/removed.md", module)
    ]


def test_moved_root_resource_names_its_replacement(tmp_path: pathlib.Path) -> None:
    source = pathlib.Path("source.md")
    old = "share/session-conversation-extraction.md"
    (tmp_path / source).write_text(f"# 案内\n\n`{_PLUGIN_PREFIX}:/{old}`を参照する。\n", encoding="utf-8")
    reference = f"{_PLUGIN_PREFIX}/{old}"
    assert _unresolved_references(tmp_path, [source]) == [(reference, source)]
    diagnostic = _reference_diagnostic(tmp_path, source, reference)
    assert diagnostic.startswith(f"{source}:3: 廃止した参照 {reference}。")
    assert "work-contract/references/continuing-work.md「会話の少量取得」へ置き換える" in diagnostic


def test_existing_references_resolve(tmp_path: pathlib.Path) -> None:
    skill = tmp_path / _PLUGIN_PREFIX / "skills" / "present"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: present\n---\n", encoding="utf-8")
    root_test = skill.parent / "contract_test.py"
    root_test.write_text("", encoding="utf-8")
    source = pathlib.Path("source.md")
    (tmp_path / source).write_text(
        f"{_PLUGIN_PREFIX}:present\n{_PLUGIN_PREFIX}/skills/present/SKILL.md\n{_PLUGIN_PREFIX}/skills/contract_test.py\n",
        encoding="utf-8",
    )

    assert not _unresolved_references(tmp_path, [source])

    root_test.unlink()
    assert _unresolved_references(tmp_path, [source]) == [(f"{_PLUGIN_PREFIX}/skills/contract_test.py", source)]


def test_entry_work_names_resolve_only_outside_documents(tmp_path: pathlib.Path) -> None:
    reference = f"{_PLUGIN_PREFIX}:review-session"
    code = pathlib.Path("scope.py")
    document = pathlib.Path("guide.md")
    for relative in (code, document):
        (tmp_path / relative).write_text(f'SCOPE = "{reference} batch"\n', encoding="utf-8")
    slash = pathlib.Path("slash_notice.py")
    (tmp_path / slash).write_text(f'NOTICE = "`/{reference} batch`を実行せよ"\n', encoding="utf-8")
    dollar = pathlib.Path("dollar_notice.py")
    (tmp_path / dollar).write_text(f'NOTICE = "`${reference}`を起動せよ"\n', encoding="utf-8")

    assert _unresolved_references(tmp_path, [code, document, slash, dollar]) == [
        (reference, document),
        (reference, slash),
        (reference, dollar),
    ]


def test_duration_node_ids_are_not_current_skill_invocations(tmp_path: pathlib.Path) -> None:
    reference = f"{_PLUGIN_PREFIX}:fixture-only"
    record = pathlib.Path("agent-toolkit/agent_toolkit/_testing/test_durations.json")
    (tmp_path / record).parent.mkdir(parents=True)
    (tmp_path / record).write_text(json.dumps({f"example_test.py::test_legacy[{reference}]": 1.0}), encoding="utf-8")
    current = pathlib.Path("current.md")
    (tmp_path / current).write_text(reference, encoding="utf-8")

    assert _unresolved_references(tmp_path, [record, current]) == [(reference, current)]


def test_codex_snapshot_accepts_known_legacy_references(tmp_path: pathlib.Path) -> None:
    source = _codex_snapshot_path(_SESSION_RECORDS)
    assert source is not None
    target = tmp_path / source
    target.parent.mkdir(parents=True)
    legacy = f"{_PLUGIN_PREFIX}:exit-session"
    startup = f"{_PLUGIN_PREFIX}:process-wi-all-repos\n" * 2
    target.write_text(startup + legacy, encoding="utf-8")

    assert not _unresolved_references(tmp_path, [source])


def test_python_reference_templates_and_globs_are_ignored(tmp_path: pathlib.Path) -> None:
    source = pathlib.Path("source.md")
    (tmp_path / source).write_text(
        "\n".join(
            [
                f"{_PLUGIN_PREFIX}/agent_toolkit/*.py",
                f"{_PLUGIN_PREFIX}/agent_toolkit/<name>.py",
                f"{_PLUGIN_PREFIX}/skills/*/scripts/",
            ]
        ),
        encoding="utf-8",
    )

    assert not _unresolved_references(tmp_path, [source])


def _is_test_code(relative: pathlib.Path) -> bool:
    return relative.suffix == ".py" and (relative.name.endswith("_test.py") or "_testing" in relative.parts)


def _statements(body: list[ast.stmt]) -> Iterator[ast.stmt]:
    """入れ子の文を全て返す。docstringを持つ定義は文にしか現れないため、式の部分木は辿らない。  pyfltr: allow-comment"""
    for node in body:
        yield node
        for field in ("body", "orelse", "finalbody"):
            yield from _statements(getattr(node, field, []))
        for clause in (*getattr(node, "handlers", []), *getattr(node, "cases", [])):
            yield from _statements(clause.body)


def _docstrings(content: str) -> str:
    module = ast.parse(content)
    return "\n".join(
        ast.get_docstring(node) or ""
        for node in (module, *_statements(module.body))
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    )


def _collect_references(root: pathlib.Path, sources: list[pathlib.Path]) -> list[tuple[str, pathlib.Path]]:
    references: list[tuple[str, pathlib.Path]] = []
    for relative in sources:
        # キーは実行案内ではなく、旧入力や架空の起動名も含むpytest node IDである。
        if relative == pathlib.Path("agent-toolkit/agent_toolkit/_testing/test_durations.json"):
            continue
        content = (root / relative).read_text(encoding="utf-8")
        if _is_test_code(relative):
            # テストは架空の配置を作るため、本文のパスは検査せず、説明（docstring）の参照だけを検査する。
            content = _docstrings(content)
        is_fixed_audit = relative in _FIXED_AUDIT_PATH_DIGESTS
        if not is_fixed_audit and _PLUGIN_PREFIX not in content:
            continue
        references.extend((match.group(), relative) for match in _SKILL_INVOCATION_PATTERN.finditer(content))
        paths = [match.group().rstrip("/") for match in _SKILL_PATH_PATTERN.finditer(content)]
        paths.extend(match.group() for match in _PYTHON_PATH_PATTERN.finditer(content))
        if is_fixed_audit:
            record = json.loads(content)
            commit = record.get("target_commit") or record["対象版"]
            snapshot = "\n".join([commit, *sorted(set(paths))])
            assert hashlib.sha256(snapshot.encode()).hexdigest() == _FIXED_AUDIT_PATH_DIGESTS[relative], (
                f"{relative}: 対象版または参照パスの集合が変わったため、対象版 {commit} のGitツリーと照合してください"
            )
        else:
            references.extend((path, relative) for path in paths)
            for match in _QUALIFIED_RESOURCE_PATTERN.finditer(content):
                resource = match[1]
                prefix = _PLUGIN_PREFIX if resource.startswith("/") else f"{_PLUGIN_PREFIX}/skills"
                references.append((f"{prefix}/{resource.lstrip('/')}", relative))
    return references
