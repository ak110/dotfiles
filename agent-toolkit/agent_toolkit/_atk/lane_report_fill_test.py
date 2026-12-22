"""担当が省いた報告の欄を、実際に統合した所有登録とGitから補うことを確かめる。  pyfltr: allow-comment"""

from __future__ import annotations

import json
import pathlib
from typing import Any

import pytest

from agent_toolkit._atk import lane_integration_steps, lane_report
from agent_toolkit._testing import git_repository, wi_entry_files
from agent_toolkit._testing.lane_integration_support import _integration_args, _integration_selection
from agent_toolkit._testing.lane_support import _create, _invoke

_WI = "20261023-000000-001.md"
_DOCUMENT = ".claude/skills/example/SKILL.md"


def _reported(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], record: dict[str, Any], **fields: Any
) -> lane_report.LaneReport:
    source = tmp_path / "report.json"
    source.write_text(json.dumps({"summary": "要約", **fields}), encoding="utf-8")
    code, saved, error = _invoke(capsys, "report", "--record", record["record_path"], "--file", str(source))
    assert code == 0, error
    return lane_report.read_report(pathlib.Path(saved["report"]))


@pytest.mark.parametrize("ending", ["adopt", "reject", "deferred"])
def test_reports_take_registered_values_from_the_lane(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], ending: str
) -> None:
    repo, selected, record = _create(tmp_path, monkeypatch, capsys)
    _integration_selection(selected, monkeypatch, repo)
    worktree = pathlib.Path(record["worktree"])
    (worktree / _DOCUMENT).parent.mkdir(parents=True)
    (worktree / _DOCUMENT).write_text("# 手順\n", encoding="utf-8")
    (worktree / "calc.py").write_text("", encoding="utf-8")
    head = git_repository.commit_all(worktree, f"実装\n\nWI: {_WI}")

    planned = _reported(tmp_path, capsys, record, phase="plan_ready", merge=True)
    assert (planned.lane_id, planned.head, planned.wis) == (record["lane"], head, (_WI,))

    row: dict[str, Any] = {"name": _WI, "commands": [["atk", "wi", ending, _WI]] if ending in {"adopt", "reject"} else []}
    if ending == "deferred":
        wi_entry_files.append_observation_resume(tmp_path / "notes", _WI, head)
    manifest = tmp_path / "integration.json"
    manifest.write_text(json.dumps({"wis": [row], "processed_wis": [_WI] if row["commands"] else []}), encoding="utf-8")
    run = lane_integration_steps.integration_command
    monkeypatch.setattr(
        lane_integration_steps,
        "integration_command",
        lambda *args, **kwargs: None if args[2].startswith("wis:") else run(*args, **kwargs),
    )
    code, integrated, error = _invoke(capsys, *_integration_args(record, repo, manifest, head))
    assert code == 0 and integrated["phase"] == "finalized", error

    report = _reported(tmp_path, capsys, record, phase="integrated", merge=True)
    assert (report.head, report.integrated_head) == (head, head)
    assert report.outcome is not None
    assert report.outcome.model_dump() == {
        "plans": (),
        "adopted": (_WI,) if ending == "adopt" else (),
        "rejected": (_WI,) if ending == "reject" else (),
        "deferred": ({"awi": _WI, "commit": head},) if ending == "deferred" else (),
        "agent_docs": (_DOCUMENT,),
        "agent_docs_total": (_DOCUMENT,),
    }

    given = _reported(tmp_path, capsys, record, phase="integrated", outcome={"agent_docs": []})
    assert given.outcome is not None and given.outcome.agent_docs == ()
    assert given.outcome.adopted == report.outcome.adopted
