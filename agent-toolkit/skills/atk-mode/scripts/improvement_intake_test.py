import json
import re
import shlex

import improvement_intake
import pytest
from agent_toolkit._atk.loop import intake_status, supervisor_lines
from agent_toolkit._common import state_paths


def _rows(output):
    return [json.loads(line) for line in output.splitlines()]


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
    assert all("decision" not in row for row in _rows(capsys.readouterr().out))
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
    rows = _rows(capsys.readouterr().out)
    assert {row["id"] for row in rows} == {first, second}
    assert {row["decision"]["wi"] for row in rows} == {"20261122-000000-001.md"}


def test_capture_accepts_the_fields_that_automatic_intake_writes(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(improvement_intake, "state_dir", lambda: tmp_path)
    body = tmp_path / "input.json"
    body.write_text('{"observation":"停止した","origin":"worker","evidence":"events/1.md"}', encoding="utf-8")
    assert improvement_intake.main(["capture", "--body-file", str(body)]) == 0
    identifier = json.loads(capsys.readouterr().out)["id"]
    assert improvement_intake.main(["list", "--undecided"]) == 0
    assert [row["id"] for row in _rows(capsys.readouterr().out)] == [identifier]
    assert improvement_intake.main(["decide", "--id", identifier, "--status", "discarded", "--reason", "済み"]) == 0


@pytest.mark.parametrize("notice", [True, False], ids=["notice", "end"])
def test_every_disposition_can_be_recorded_with_the_command_in_the_delivered_message(tmp_path, monkeypatch, capsys, notice):
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(improvement_intake, "state_dir", lambda: tmp_path)
    identifiers = intake_status.capture_unsorted("worker", [("気付いた改善点: 遅い", "events/1.md")])
    kind = {"notice": True} if notice else {"status": "completed"}
    line = supervisor_lines.item_line({"id": "a", "session": "worker", "improvement_ids": identifiers, **kind})
    (listed,) = re.findall(r"改善点の受付ID.*?: (.+)", line)
    (command,) = re.findall(r"`atk run-script improvement-intake -- (decide [^`]+)`", line)
    values = {
        "<受付ID>": listed,
        "<根拠>": "確かめた",
        "<WIのファイル名>": "20261122-000000-001.md",
        "<時差付きISO 8601>": "2027-01-01T09:00:00+09:00",
        "<契機の識別子>": "release-1",
    }
    forms = [
        ("waiting", "--review-at <時差付きISO 8601>"),
        ("waiting", "--review-event <契機の識別子>"),
        ("discarded", ""),
        ("covered", "--wi <WIのファイル名>"),
        ("registered", "--wi <WIのファイル名>"),
    ]
    for status, option in forms:
        assert f"`{status}`" in line and option in line
        filled = f"{command} {option}".replace("<区分>", status)
        for placeholder, value in values.items():
            filled = filled.replace(placeholder, shlex.quote(value))
        assert improvement_intake.main(shlex.split(filled)) == 0
        assert json.loads(capsys.readouterr().out)["status"] == status


def test_capture_names_every_field_to_fix(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(improvement_intake, "state_dir", lambda: tmp_path)
    body = tmp_path / "input.json"
    body.write_text('{"summary":"private fixture","intent":" ","impact":3}', encoding="utf-8")
    assert improvement_intake.main(["capture", "--body-file", str(body)]) == 2
    error = capsys.readouterr().err
    assert "足りない項目: observation" in error
    assert "項目: intent, impact" in error
    assert "知らない項目: summary" in error
    assert "private fixture" not in error


def test_the_example_in_capture_help_is_saved_as_is(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(improvement_intake, "state_dir", lambda: tmp_path)
    with pytest.raises(SystemExit):
        improvement_intake.main(["capture", "--help"])
    shown = capsys.readouterr().out
    body = tmp_path / "input.json"
    body.write_text(shown[shown.index("{") :], encoding="utf-8")
    assert improvement_intake.main(["capture", "--body-file", str(body)]) == 0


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
    assert "そのファイルを残し、破損前の正常な受付記録から復元" in error and invalid not in error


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
        return {row["id"] for row in _rows(capsys.readouterr().out)}

    for notation in ("github.com/example/repo", str(worktree), "https://github.com/example/repo.git"):
        assert listed("--target-repo", notation) == {by_url["id"], by_path["id"]}
    assert listed() == {by_url["id"], by_path["id"], short["id"], other["id"]}

    for identifier, status, wi in ((by_url["id"], "covered", "20261122-000000-001.md"), (other["id"], "waiting", None)):
        decide = ["decide", "--id", identifier, "--status", status, "--reason", "根拠", *(["--wi", wi] if wi else [])]
        assert improvement_intake.main(decide) == 0
    capsys.readouterr()
    assert listed("--contains", "URLで受付") == {by_url["id"]}
    assert listed("--contains", "001.md") == {by_url["id"]}
    assert listed("--contains", ".*") == set()
    assert listed("--contains", "受付", "--undecided", "--target-repo", str(worktree)) == {by_path["id"]}
    assert listed("--undecided") == {by_path["id"], short["id"], other["id"]}
    assert listed("--undecided", "--target-repo", str(worktree)) == {by_path["id"]}


def test_report_without_repository_is_listed_only_without_a_repository_filter(tmp_path, monkeypatch, capsys):
    from agent_toolkit._testing import git_repository

    monkeypatch.setattr(improvement_intake, "state_dir", lambda: tmp_path / "state")
    worktree = git_repository.init_repository(tmp_path / "repo", origin="https://github.com/example/repo.git")
    body = tmp_path / "input.json"
    body.write_text('{"observation": "停止した"}', encoding="utf-8")
    assert improvement_intake.main(["capture", "--body-file", str(body)]) == 0
    identifier = json.loads(capsys.readouterr().out)["id"]
    monkeypatch.chdir(worktree)

    for options, expected in ((["--target-repo", "github.com/example/repo"], []), ([], [identifier])):
        assert improvement_intake.main(["list", *options]) == 0
        assert [row["id"] for row in _rows(capsys.readouterr().out)] == expected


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
    rows = {row["id"]: row for row in _rows(capsys.readouterr().out)}
    assert rows[identifier]["captured_at"] == "2026-12-10T10:00:00+09:00"
    assert rows[identifier]["decision"]["decided_at"] == "2026-12-10T12:00:00+09:00"
    assert rows["legacy"]["captured_at"] is None and rows["legacy"]["decision"]["decided_at"] is None


def test_waiting_conditions_and_recorded_event_are_read_without_changing_the_decision(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(improvement_intake, "state_dir", lambda: tmp_path)
    path = tmp_path / "improvement-intake.json"
    report = {"target_repo": "github.com/example/repo"}
    path.write_text(json.dumps({key: {"report": report} for key in ("event", "past", "future", "unset")}), encoding="utf-8")

    def command(*args):
        assert improvement_intake.main(list(args)) == 0
        output = capsys.readouterr().out
        return _rows(output) if args[0] == "list" else json.loads(output)

    def decide(key, *options):
        return command("decide", "--id", key, "--status", "waiting", "--reason", "根拠", *options)

    generation = decide("event", "--review-event", "mr:project/42")["reconsideration"]["generation"]
    decide("past", "--review-at", "2000-01-01T00:00:00Z")
    decide("future", "--review-at", "2090-01-01T00:00:00+09:00")
    decide("unset")

    def listed(scope="--undecided"):
        return {row["id"]: row for row in command("list", scope)}

    assert listed().keys() == {"past", "unset"}

    assert {row: item["reconsideration_state"] for row, item in listed("--open").items()} == {
        "event": "pending",
        "past": "ready",
        "future": "pending",
        "unset": "unset",
    }
    assert listed()["past"]["decision"]["reconsideration"] == {"kind": "time", "at": "2000-01-01T00:00:00+00:00"}
    record = ("record-event", "--id", "event", "--generation", generation, "--event", "mr:project/42")
    command(*record, "--evidence", "audit:123")
    first = listed()["event"]["decision"]["reconsideration"]
    assert first["evidence"] == "audit:123"
    assert command(*record, "--evidence", "audit:124")["reconsideration"] == first
    assert decide("event")["reconsideration"] == first
    assert decide("event", "--review-event", "mr:project/42")["reconsideration"] == first
    event = listed()["event"]
    assert event["reconsideration_state"] == "ready"
    assert event["decision"]["status"] == "waiting" and event["decision"]["wi"] is None
    assert event["decision"]["reconsideration"] == first
    decide("event", "--review-event", "mr:project/43")
    assert "event" not in listed()
    assert listed("--open")["event"]["reconsideration_state"] == "pending"


@pytest.mark.parametrize(
    "args",
    [
        ["record-event", "--id", "two", "--generation", "a" * 32, "--event", "mr:project/42", "--evidence", "audit:123"],
        ["record-event", "--id", "one", "--generation", "a" * 32, "--event", "mr:project/42", "--evidence", "根拠の本文"],
        ["decide", "--id", "one", "--status", "discarded", "--reason", "根拠", "--review-event", "mr:project/42"],
        ["decide", "--id", "one", "--status", "waiting", "--reason", "根拠", "--review-at", "2026-12-17T10:00:00"],
    ],
)
def test_invalid_reconsideration_is_rejected_before_any_record_is_written(tmp_path, monkeypatch, capsys, args):
    monkeypatch.setattr(improvement_intake, "state_dir", lambda: tmp_path)
    report = {"target_repo": "github.com/example/repo"}
    records = {
        key: {
            "report": report,
            "decision": {
                "status": "waiting",
                "wi": None,
                "reconsideration": {"kind": "event", "event": incident, "generation": "a" * 32},
            },
        }
        for key, incident in (("one", "mr:project/42"), ("two", "mr:project/43"))
    }
    path = tmp_path / "improvement-intake.json"
    before = json.dumps(records)
    path.write_text(before, encoding="utf-8")
    assert improvement_intake.main(args) == 2
    assert "完了できない" in capsys.readouterr().err
    assert path.read_text(encoding="utf-8") == before


@pytest.mark.parametrize("replacement", ["different_event", "closed"])
def test_stale_event_cannot_set_a_reopened_wait_even_with_the_same_clock_and_identifier(
    tmp_path, monkeypatch, capsys, replacement
):
    monkeypatch.setattr(improvement_intake, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(improvement_intake, "_now", lambda: "2026-12-17T10:00:00Z")
    path = tmp_path / "improvement-intake.json"
    path.write_text('{"same":{"report":{"target_repo":"github.com/example/repo"}}}', encoding="utf-8")

    def decide(*options):
        assert improvement_intake.main(["decide", "--id", "same", "--reason", "根拠", *options]) == 0
        return json.loads(capsys.readouterr().out)

    event = ("--status", "waiting", "--review-event", "mr:project/42")
    first = decide(*event)
    if replacement == "closed":
        decide("--status", "discarded")
    else:
        decide("--status", "waiting", "--review-event", "mr:project/43")
    reopened = decide(*event)
    old_generation = first["reconsideration"]["generation"]
    current_generation = reopened["reconsideration"]["generation"]
    assert reopened["decided_at"] == first["decided_at"] and old_generation != current_generation

    record = ["record-event", "--id", "same", "--event", "mr:project/42", "--evidence", "audit:123", "--generation"]
    before = path.read_bytes()
    assert improvement_intake.main([*record, old_generation]) == 2
    assert "世代が一致しない" in capsys.readouterr().err and path.read_bytes() == before
    assert improvement_intake.main([*record, current_generation]) == 0
    assert json.loads(capsys.readouterr().out)["reconsideration"]["generation"] == current_generation


def test_bulk_decide_returns_each_effective_condition_when_preserved_conditions_differ(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(improvement_intake, "state_dir", lambda: tmp_path)
    path = tmp_path / "improvement-intake.json"
    records = {key: {"report": {"target_repo": "github.com/example/repo"}} for key in ("one", "two")}
    path.write_text(json.dumps(records), encoding="utf-8")
    for key, event in (("one", "mr:project/42"), ("two", "mr:project/43")):
        assert (
            improvement_intake.main(["decide", "--id", key, "--status", "waiting", "--reason", "根拠", "--review-event", event])
            == 0
        )
    capsys.readouterr()
    assert improvement_intake.main(["decide", "--id", "one", "--id", "two", "--status", "waiting", "--reason", "追記"]) == 0
    outcome = json.loads(capsys.readouterr().out)
    effective = {key: item["decision"]["reconsideration"] for key, item in json.loads(path.read_text(encoding="utf-8")).items()}
    assert "reconsideration" not in outcome and outcome["reconsiderations"] == effective


@pytest.mark.parametrize(
    ("option", "repeat"),
    [
        ("--id", "two"),
        ("--generation", "b" * 32),
        ("--event", "mr:project/43"),
        ("--evidence", "audit:456"),
        ("--id", "one"),
    ],
)
def test_record_event_refuses_repeated_singleton_options_before_opening_storage(monkeypatch, capsys, option, repeat):
    def forbidden():
        pytest.fail("重複のある入力を保存先へ渡さない")

    monkeypatch.setattr(improvement_intake, "state_dir", forbidden)
    args = [
        "record-event",
        "--id",
        "one",
        "--generation",
        "a" * 32,
        "--event",
        "mr:project/42",
        "--evidence",
        "audit:123",
        f"{option}={repeat}",
    ]
    with pytest.raises(SystemExit) as exc:
        improvement_intake.main(args)
    assert exc.value.code == 2
    captured = capsys.readouterr()
    assert not captured.out
    assert f"{option}は1回だけ指定する" in captured.err


def test_unsorted_improvements_are_listed_and_decided_together(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(improvement_intake, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    intake_status.capture_unsorted(
        "worker", [("- 気付いた改善点: 検査が遅い", "events/1.md"), ("気付いた改善点: 表が古い", "events/1.md")]
    )
    assert intake_status.unsorted_count() == 2
    assert improvement_intake.main(["list", "--undecided"]) == 0
    rows = _rows(capsys.readouterr().out)
    assert [row["report"]["observation"] for row in rows] == ["- 気付いた改善点: 検査が遅い", "気付いた改善点: 表が古い"]
    assert improvement_intake.main(["list", "--target-repo", "github.com/example/repo"]) == 0
    assert not capsys.readouterr().out
    ids = [argument for row in rows for argument in ("--id", row["id"])]
    assert improvement_intake.main(["decide", *ids, "--status", "discarded", "--reason", "既に直っている"]) == 0
    assert intake_status.unsorted_count() == 0
    assert (
        improvement_intake.main(
            ["decide", *ids, "--status", "waiting", "--reason", "後日", "--review-at", "2090-01-01T00:00:00Z"]
        )
        == 0
    )
    capsys.readouterr()
    assert improvement_intake.main(["list", "--undecided"]) == 0
    output = capsys.readouterr()
    assert not output.out
    assert "2件" in output.err and "--open" in output.err
