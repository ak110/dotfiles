"""progress_self_check.py の通常記録・観測・受領照合のテスト。  pyfltr: allow-comment"""

import json
import uuid
from types import SimpleNamespace

import pytest

from agent_toolkit._agents_server import progress_evidence, progress_evidence_lifecycle
from agent_toolkit._common import session_registry


def test_freeform_assignment_does_not_hide_progress_counts(tmp_path, monkeypatch):
    first, second, third = (f"20261201-110001-00{number}.md" for number in range(1, 4))
    launches = {
        "single": (None, f"## 目的\n{first}"),
        "multiple": (None, f"## 目的\n{second} と {third} と {second}"),
        "unnamed": (None, "## 目的\n助言する"),
        "malformed": ("exec.subagent.md", "起動\n入力:\n## 目的"),
        "review": ("reader-fit-review.subagent.md", "起動\n入力:\n対象: 画面\n"),
    }

    def resolve(session):
        role, prompt = launches[session]
        return SimpleNamespace(
            owner_root_session_id="owner",
            state=session_registry.Resolution.RUNNING,
            resume_pending=False,
            live_executors=[SimpleNamespace(pid=123)],
            resume_info=SimpleNamespace(
                cwd=str(tmp_path), launch_info=session_registry.LaunchInfo(task_role=role, prompt=prompt)
            ),
        )

    common = tmp_path / ".git"
    result = progress_evidence.Assignments(complete=True)
    scan = progress_evidence._AssignmentScan(
        result, "owner", dict.fromkeys(launches), {}, 0.0, lambda *_: None, target_keys=((common, "repo"),)
    )
    monkeypatch.setattr(session_registry, "resolve", resolve)
    monkeypatch.setattr(progress_evidence_lifecycle, "publication_common", lambda _path: common)
    for session in launches:
        progress_evidence._assigned_session(scan, session, {"owner_agent_id": "main"}, tmp_path)
    assert result.complete
    assert result.unassigned_sessions == 2
    assert {name for name in (first, second, third) if result.for_wi("repo", name)} == {first, second, third}
    assert not (result.targets or result.receipts or result.selection or result.lane_pending)


def _session_id() -> str:
    return str(uuid.uuid4())


def test_progress_uses_prepared_registration_and_branch_settings_without_reloading(tmp_path, monkeypatch):
    from agent_toolkit._atk import config, config_repositories  # pylint: disable=import-outside-toplevel
    from agent_toolkit._atk.wi import listing  # pylint: disable=import-outside-toplevel
    from agent_toolkit.atk_test import _setup_notes, _write_awi_file  # pylint: disable=import-outside-toplevel

    sid = _session_id()
    notes = _setup_notes(tmp_path)
    from agent_toolkit._testing import git_repository  # pylint: disable=import-outside-toplevel

    git_repository.init_repository(notes, commit_message="隔離したWIキュー")
    name = "20261123-140000-001.md"
    _write_awi_file(notes, name, source="implement")
    git_repository.commit_all(notes, "WIを確定")
    repo_id = "github.com/example/foo"
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    registered = tuple(
        config.ConfiguredRepository(repo_id, tmp_path, tmp_path / ".git", branch, "develop") for branch in ("develop", "master")
    )
    registered_branches = {repo_id: config_repositories.BranchSettings(("develop", "master"), "develop", {})}

    def unexpected():
        pytest.fail("取得済みの設定を読み直した")

    monkeypatch.setattr(config, "resolve_configured_repositories", unexpected)
    monkeypatch.setattr(config, "repository_branch_settings", unexpected)
    progress = listing.progress_wi_snapshot(
        sid, include_current=True, registered=registered, branch_settings=registered_branches
    )
    assert progress is not None and progress.new_wis is None
    assert progress.registered == registered
    assert [tuple(row.readiness.ready) for row in progress.repositories] == [(name,), ()]


def test_progress_receipt_uses_formal_plan_fields_not_quoted_or_comment_lines(tmp_path):
    from agent_toolkit._agents_server.wait_journal import assignment_wis  # pylint: disable=import-outside-toplevel

    first = "20261129-003252-001.md"
    second = "20261129-003433-001.md"
    third = "20261129-004455-001.md"
    unrelated = "20261129-004455-002.md"
    report = tmp_path / "reports" / "lane-01-1-plan_ready.json"
    report.parent.mkdir()
    report.write_text(
        json.dumps(
            {
                "lane_id": "lane-01",
                "phase": "plan_ready",
                "head": "0" * 40,
                "summary": "計画を作った",
                "merge": True,
                "wis": [first, second, third],
            }
        ),
        encoding="utf-8",
    )
    body = f"計画検査完了  \r\n報告: {report}  \r\n\r\n```text\r\nAWI: {unrelated}\r\n```"
    assert assignment_wis(body) == {first, second, third}
    assert not assignment_wis(f"計画検査完了\n報告: {tmp_path / 'missing.json'}")
    assert not assignment_wis(f"```\n受領WI: {first}\n```")
    assert not assignment_wis(f"結果: 引き継ぎ例\n担当なし: {first}")
