from types import SimpleNamespace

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
            phase=session_registry.Phase.RUNNING,
            live_executors=[SimpleNamespace(pid=123)],
            resume_info=SimpleNamespace(
                cwd=str(tmp_path), launch_info=session_registry.LaunchInfo(task_role=role, prompt=prompt)
            ),
        )

    common = tmp_path / ".git"
    result = progress_evidence.Assignments(complete=True)
    scan = progress_evidence._AssignmentScan(result, "owner", dict.fromkeys(launches), {}, 0.0, target_keys=((common, "repo"),))
    monkeypatch.setattr(session_registry, "resolve", resolve)
    monkeypatch.setattr(progress_evidence_lifecycle, "publication_common", lambda _path: common)
    for session in launches:
        progress_evidence._assigned_session(scan, session, {"owner_agent_id": "main"})
    assert result.complete
    assert {name for name in (first, second, third) if result.for_wi("repo", name)} == {first, second, third}
    assert not (result.targets or result.receipts or result.lane_pending)
