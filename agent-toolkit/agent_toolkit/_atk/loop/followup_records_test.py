import json
import pathlib

import pytest

from agent_toolkit._atk.loop import followup_records, periodic_commands
from agent_toolkit._atk.wi import sync
from agent_toolkit._testing import git_repository


def test_save_and_recheck(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    notes = git_repository.init_repository(tmp_path / "notes", initial_branch="main", commit_message="initial")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    project = "github.com/example/app"
    root = git_repository.init_repository(tmp_path / "app", origin=f"https://{project}.git")
    source = tmp_path / "changes.json"
    show = ["--project-dir", str(root)]
    save = [*show, "--save", str(source)]
    item = {"result": "適用済み", "checked_on": "2026-12-20", "note": "確認"}
    source.write_text(json.dumps({"project": project, "items": {"one": item, "two": item}}), encoding="utf-8-sig")
    assert followup_records.main(save) == 0
    assert "ローカルだけ" in capsys.readouterr().out
    assert followup_records.main(show) == 0
    record = json.loads(capsys.readouterr().out)
    assert periodic_commands._unchecked(["one", "two"], record["items"], "2027-01-01", lambda _: False) == []
    upstream = git_repository.init_bare_repository(tmp_path / "shared.git")
    git_repository.run_git(notes, "remote", "add", "origin", str(upstream))
    git_repository.run_git(notes, "push", "-u", "origin", "main")
    git_repository.run_git(notes, "remote", "set-url", "--push", "origin", str(tmp_path / "missing"))
    held = {**item, "result": "保留", "reason": "失敗", "recheck_after": "2027-01-19"}
    source.write_text(json.dumps({"project": project, "items": {"one": held}}), encoding="utf-8")
    assert followup_records.main(save) == 1
    assert "ローカル保存済み" in capsys.readouterr().err
    git_repository.run_git(notes, "remote", "set-url", "--push", "origin", str(upstream))
    assert followup_records.main(save) == 0
    assert "共有先へ同期" in capsys.readouterr().out
    data = git_repository.git_output(upstream, "show", "main:process-loop/followup-records/github.com_example_app.json")
    saved = json.loads(data)
    assert saved["items"] == {"one": held, "two": item}
    assert periodic_commands._unchecked(["one", "two"], saved["items"], "2027-01-19", lambda _: False) == ["one"]
    source.write_text(json.dumps({"project": "../other", "items": {"one": item}}), encoding="utf-8")
    assert followup_records.main(save) == 1
    assert followup_records.read_record(followup_records.record_path(notes, project), project) == saved


def test_save_overtaken_by_another_host_is_not_reported_as_shared(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    upstream = git_repository.init_bare_repository(tmp_path / "shared.git")
    notes = git_repository.init_repository(
        tmp_path / "notes", initial_branch="main", origin=str(upstream), commit_message="initial"
    )
    git_repository.run_git(notes, "push", "-u", "origin", "main")
    other = tmp_path / "other"
    git_repository.run_git(tmp_path, "clone", str(upstream), str(other))
    project = "github.com/example/app"
    root = git_repository.init_repository(tmp_path / "app", origin=f"https://{project}.git")

    def save(repository: pathlib.Path, result: str) -> int:
        source = tmp_path / f"{repository.name}.json"
        item = {"result": result, "checked_on": "2026-12-20", "note": "確認"}
        source.write_text(json.dumps({"project": project, "items": {"one": item}}), encoding="utf-8")
        with monkeypatch.context() as patch:
            patch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(repository))
            return followup_records.main(["--project-dir", str(root), "--save", str(source)])

    original = sync.push_pending_commits

    def overtaken(repository: pathlib.Path) -> int | None:
        monkeypatch.setattr(sync, "push_pending_commits", original)
        assert save(other, "適用済み") == 0
        return original(repository)

    monkeypatch.setattr(sync, "push_pending_commits", overtaken)
    assert save(notes, "不採用") == 1
    assert "共有先で成立していない" in capsys.readouterr().err
    saved = followup_records.read_record(followup_records.record_path(notes, project), project)
    assert saved["items"]["one"]["result"] == "適用済み"
