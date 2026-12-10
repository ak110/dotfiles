import json

import improvement_intake
import pytest


def test_capture_retry_and_explicit_decision(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(improvement_intake, "state_dir", lambda: tmp_path / "state")
    body = tmp_path / "input.json"
    report = {"target_repo": "github.com/example/repo", "intent": "試験", "observation": "停止した", "impact": "結果が出ない"}

    def capture(observation):
        body.write_text(json.dumps({**report, "observation": observation}), encoding="utf-8")
        assert improvement_intake.main(["capture", "--body-file", str(body)]) == 0
        return json.loads(capsys.readouterr().out)["id"]

    first = capture("停止した")
    assert capture("停止した") == first
    second = capture("別の入力でも停止した")
    assert second != first
    query = ["list", "--target-repo", report["target_repo"]]
    assert improvement_intake.main(query) == 0
    assert all("decision" not in row for row in json.loads(capsys.readouterr().out))
    update = [
        "decide",
        "--id",
        first,
        "--id",
        second,
        "--status",
        "covered",
        "--wi",
        "20261122-000000-001.md",
        "--reason",
        "既存の項目に観測範囲がある",
    ]
    assert improvement_intake.main(update) == 0
    assert improvement_intake.main(update) == 0
    capsys.readouterr()
    assert improvement_intake.main(query) == 0
    rows = json.loads(capsys.readouterr().out)
    assert {row["id"] for row in rows} == {first, second}
    assert {row["decision"]["wi"] for row in rows} == {"20261122-000000-001.md"}


def test_capture_failed_write_is_not_reported_as_saved(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(improvement_intake, "state_dir", lambda: tmp_path / "state")

    def fail(*_args, **_kwargs):
        raise OSError("観測用の保存障害")

    monkeypatch.setattr(improvement_intake, "atomic_write", fail)
    body = tmp_path / "input.json"
    body.write_text('{"target_repo":"repo","intent":"試験","observation":"停止","impact":"遅延"}', encoding="utf-8")
    assert improvement_intake.main(["capture", "--body-file", str(body)]) == 2
    captured = capsys.readouterr()
    assert not captured.out
    assert "完了できない" in captured.err


@pytest.mark.parametrize("invalid", ["{ private fixture", "9" * 8000])
def test_invalid_draft_and_saved_state_have_distinct_recovery(tmp_path, monkeypatch, capsys, invalid):
    monkeypatch.setattr(improvement_intake, "state_dir", lambda: tmp_path)
    body = tmp_path / "input.json"
    body.write_text(invalid, encoding="utf-8")
    assert improvement_intake.main(["capture", "--body-file", str(body)]) == 2
    error = capsys.readouterr().err
    assert "JSON原稿に直して受付を再実行" in error and invalid not in error
    (tmp_path / "improvement-intake.json").write_bytes(body.read_bytes())
    assert improvement_intake.main(["list", "--target-repo", "repo"]) == 2
    error = capsys.readouterr().err
    assert "原本を保全し、破損前の正常な受付記録から復元" in error and invalid not in error


def test_list_matches_repository_notations_and_reads_all_or_undecided(tmp_path, monkeypatch, capsys):
    from agent_toolkit._testing import git_repository

    monkeypatch.setattr(improvement_intake, "state_dir", lambda: tmp_path / "state")
    worktree = tmp_path / "repo"
    worktree.mkdir()
    git_repository.init_repository(worktree, initial_branch="main")
    git_repository.git_output(worktree, "remote", "add", "origin", "https://github.com/Example/Repo.git")
    body = tmp_path / "input.json"

    def capture(target_repo, observation):
        report = {"target_repo": target_repo, "intent": "試験", "observation": observation, "impact": "遅延"}
        body.write_text(json.dumps(report), encoding="utf-8")
        assert improvement_intake.main(["capture", "--body-file", str(body)]) == 0
        return json.loads(capsys.readouterr().out)

    by_url = capture("github.com/example/repo", "URLで受付")
    by_path = capture(str(worktree), "パスで受付")
    short = capture("example/repo", "ホストの無い表記")
    other = capture("github.com/example/other", "別のリポジトリ")
    assert by_path["report"]["target_repo"] == "github.com/example/repo"
    assert short["report"]["target_repo"] == "example/repo"

    def listed(*options):
        assert improvement_intake.main(["list", *options]) == 0
        return {row["id"] for row in json.loads(capsys.readouterr().out)}

    for notation in ("github.com/example/repo", str(worktree), "https://github.com/example/repo.git"):
        assert listed("--target-repo", notation) == {by_url["id"], by_path["id"]}
    assert listed() == {by_url["id"], by_path["id"], short["id"], other["id"]}

    for identifier, status, wi in ((by_url["id"], "covered", "20261122-000000-001.md"), (other["id"], "waiting", None)):
        decide = ["decide", "--id", identifier, "--status", status, "--reason", "根拠", *(["--wi", wi] if wi else [])]
        assert improvement_intake.main(decide) == 0
    capsys.readouterr()
    assert listed("--undecided") == {by_path["id"], short["id"], other["id"]}
    assert listed("--undecided", "--target-repo", str(worktree)) == {by_path["id"]}


def test_list_shows_capture_and_decision_times(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(improvement_intake, "state_dir", lambda: tmp_path / "state")
    times = iter(["2026-12-10T10:00:00+09:00", "2026-12-10T11:00:00+09:00", "2026-12-10T12:00:00+09:00"])
    monkeypatch.setattr(improvement_intake, "_now", lambda: next(times))
    body = tmp_path / "input.json"
    body.write_text(
        json.dumps({"target_repo": "github.com/example/repo", "intent": "試験", "observation": "止まる", "impact": "遅れる"}),
        encoding="utf-8",
    )
    assert improvement_intake.main(["capture", "--body-file", str(body)]) == 0
    identifier = json.loads(capsys.readouterr().out)["id"]
    assert improvement_intake.main(["capture", "--body-file", str(body)]) == 0
    assert json.loads(capsys.readouterr().out)["captured_at"] == "2026-12-10T10:00:00+09:00"
    decide = ["decide", "--id", identifier, "--status", "waiting", "--reason", "保留"]
    assert improvement_intake.main(decide) == 0
    capsys.readouterr()
    path = tmp_path / "state" / "improvement-intake.json"
    records = json.loads(path.read_text(encoding="utf-8"))
    records["legacy"] = {
        "report": {"target_repo": "github.com/example/repo"},
        "decision": {"status": "waiting", "reason": "旧", "wi": None},
    }
    path.write_text(json.dumps(records), encoding="utf-8")
    assert improvement_intake.main(["list"]) == 0
    rows = {row["id"]: row for row in json.loads(capsys.readouterr().out)}
    assert rows[identifier]["captured_at"] == "2026-12-10T10:00:00+09:00"
    assert rows[identifier]["decision"]["decided_at"] == "2026-12-10T12:00:00+09:00"
    assert rows["legacy"]["captured_at"] is None and rows["legacy"]["decision"]["decided_at"] is None
