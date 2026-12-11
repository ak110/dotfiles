from __future__ import annotations

import json
import pathlib

import pytest

from agent_toolkit._plan import locations
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.lane_integration_support import (
    _integration_args,
    _integration_selection,
    _write_empty_finalization_manifest,
)
from agent_toolkit._testing.lane_support import _create, _invoke


@pytest.mark.parametrize("processed", [None, [], ["20261023-000000-001.md"]])
def test_review_table_is_archived_once_only_when_wis_are_processed(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], processed: list[str] | None
) -> None:
    repo, selected, record = _create(tmp_path, monkeypatch, capsys)
    _integration_selection(selected, monkeypatch, repo)
    notes = git_repository.init_repository(tmp_path / "notes", commit_message="WIを保存")
    before = git_repository.git_output(notes, "rev-parse", "HEAD")
    worktree = pathlib.Path(record["worktree"])
    (worktree / "feature").write_text("実装", encoding="utf-8")
    head = git_repository.commit_all(worktree, "feat: 実装")
    table = locations.working_plans_root() / f"wi-{record['initial_head'][:12]}-20261023-000000-001.exec-review.tsv"
    table.parent.mkdir(parents=True, exist_ok=True)
    original = b"review table\n"
    table.write_bytes(original)
    manifest = _write_empty_finalization_manifest(tmp_path)
    data = json.loads(manifest.read_text(encoding="utf-8"))
    if processed is not None:
        data["processed_wis"] = processed
    manifest.write_text(json.dumps(data), encoding="utf-8")
    for _ in range(2):
        code, result, error = _invoke(capsys, *_integration_args(record, repo, manifest, head))
        assert code == 0 and result["phase"] == "finalized", error
        assert git_repository.git_output(repo, "rev-parse", "HEAD") == head
        assert result["completed"].count("wi-review-archive") == int(processed != [])
    saved = list(notes.glob(f"plans/*/*/{table.name}"))
    if processed == []:
        assert table.read_bytes() == original and saved == []
        assert git_repository.git_output(notes, "rev-parse", "HEAD") == before
    else:
        assert not table.exists() and len(saved) == 1
        assert saved[0].read_bytes() == original
        assert git_repository.git_output(notes, "rev-list", "--count", f"{before}..HEAD") == "1"
