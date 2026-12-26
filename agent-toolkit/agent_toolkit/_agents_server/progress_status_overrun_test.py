import json

import pytest

from agent_toolkit import atk
from agent_toolkit._agents_server import progress_evidence, progress_evidence_lifecycle, progress_findings, progress_status
from agent_toolkit._atk.config_settings import ConfiguredRepository
from agent_toolkit._atk.wi import assignments, listing
from agent_toolkit._atk.wi.readiness import ReadinessResult


@pytest.mark.parametrize("broken", [None, "json", "schema", "empty_wis", "processed_wis", "label", "legacy_shape"])
def test_status_identifies_overrun_lane_registrations(tmp_path, monkeypatch, capsys, broken):
    repo = ConfiguredRepository("github.com/example/test", tmp_path, tmp_path / ".git", "develop")
    root = tmp_path / "lanes"
    records = root / "scope"
    records.mkdir(parents=True)

    held, vacant, running, released, foreign_live = (f"20261215-000000-{index:03d}.md" for index in range(1, 6))

    def write(label, names, **values):
        record = {
            "lane": label,
            "common_dir": str(repo.common_dir),
            "base_branch": "develop",
            "worktree": str(tmp_path / label),
            "ready": True,
            "wis": names,
            "session_id": "fixture-owner",
        }
        record.update(values)
        (records / f"{label}.json").write_text(json.dumps(record), encoding="utf-8")

    normal, late = (f"20261215-000000-{index:03d}.md" for index in (6, 7))
    slow, slower = (f"20261215-000000-{index:03d}.md" for index in (8, 9))
    write("lane-16", [normal, late])
    write("lane-17", [slow, slower])
    write("lane-01", [held])
    write("lane-02", [running])
    write("lane-03", [vacant], common_dir=str(tmp_path / "foreign"))
    write("lane-04", [vacant, foreign_live], base_branch="master")
    write("lane-05", [released], processed_wis=[released])
    write("lane-06", [released], recovery={"phase": "done"})
    write("lane-07", [released], ready=False)
    write("lane-15", [released], recovery={"phase": "done"}, worktree=str(tmp_path / "lane-02"))
    (records / "lane-08.json").write_text(
        json.dumps(
            {
                "lane": "lane-08",
                "common_dir": str(repo.common_dir),
                "base_branch": "develop",
                "selection": {"lane_wis": [released], "processed_wis": [], "integrated": True},
            }
        ),
        encoding="utf-8",
    )
    if broken == "json":
        (records / "lane-09.json").write_text("{", encoding="utf-8")
    elif broken == "schema":
        write("lane-10", "invalid")
    elif broken == "empty_wis":
        write("lane-11", "")
    elif broken == "processed_wis":
        write("lane-12", [released], processed_wis=released)
    elif broken == "label":
        write("lane-13", [released], display_lane=[123])
    elif broken == "legacy_shape":
        (records / "lane-14.json").write_text(
            json.dumps(
                {
                    "lane": "lane-14",
                    "common_dir": str(repo.common_dir),
                    "base_branch": "develop",
                    "selection": {"lane_wis": "", "processed_wis": []},
                }
            ),
            encoding="utf-8",
        )

    scope = listing.RepositorySnapshot(repo, (), ReadinessResult(), tmp_path)
    queue = listing.ProgressWiSnapshot((), (scope,), (repo,))
    assigned = progress_evidence.Assignments(
        complete=True,
        lane_records={
            (repo.key, "batch"): progress_evidence.LaneEvidence("lane-16", frozenset({normal, late})),
            (repo.key, "long"): progress_evidence.LaneEvidence("lane-17", frozenset({slow, slower})),
            (repo.key, "running-session"): progress_evidence.LaneEvidence("lane-02", frozenset({running})),
            (repo.key, "wrong-session"): progress_evidence.LaneEvidence("lane-04", frozenset({foreign_live})),
            (repo.key, "old-processed-session"): progress_evidence.LaneEvidence("lane-05", frozenset({released})),
            (repo.key, "old-recovered-session"): progress_evidence.LaneEvidence("lane-06", frozenset({released})),
        },
        lane_worktrees={
            (repo.key, "batch"): tmp_path / "lane-16",
            (repo.key, "long"): tmp_path / "lane-17",
            (repo.key, "running-session"): tmp_path / "lane-02",
            (repo.key, "wrong-session"): tmp_path / "lane-04",
            (repo.key, "old-processed-session"): tmp_path / "lane-05",
            (repo.key, "old-recovered-session"): tmp_path / "lane-06",
        },
    )
    observed = progress_findings.ScopeEvidence(
        ready=set(),
        unassigned=set(),
        live_lanes={"batch", "long", "running-session", "wrong-session", "old-processed-session", "old-recovered-session"},
        unattended=(),
        overruns=(
            (
                *((wi, 50, 10, 3) for wi in (held, vacant, running, released, foreign_live)),
                (normal, 11, 10, 3),
                (late, 20, 10, 3),
                (slow, 21, 10, 3),
                (slower, 29, 10, 3),
            ),
            (),
        ),
    )
    monkeypatch.setattr(assignments, "lanes_root", lambda: root)
    monkeypatch.setattr(progress_status.listing, "status_snapshot", lambda *_args, **_kwargs: queue)
    monkeypatch.setattr(progress_status, "_coordinator", lambda: ("fixture-coordinator", {}))
    monkeypatch.setattr(progress_status.session_state, "read_state", lambda _session: {})
    monkeypatch.setattr(progress_evidence, "assignments", lambda *_args, **_kwargs: assigned)
    monkeypatch.setattr(progress_findings, "inspect_scope", lambda *_args: observed)
    monkeypatch.setattr(progress_evidence_lifecycle, "worktree_activity", lambda *_args: {})
    monkeypatch.setattr(progress_evidence_lifecycle, "publication_problems", lambda *_args: ())
    for member in ("_sessions", "_versions", "_released_leftovers", "_resources"):
        monkeypatch.setattr(progress_status, member, lambda *_args, **_kwargs: None)

    def status_as_agent(agent):
        monkeypatch.setattr(progress_status, "is_agent_environment", lambda: agent)
        with pytest.raises(SystemExit) as result:
            atk.main(["status"], home=tmp_path)
        assert result.value.code == 0
        return capsys.readouterr().out

    snapshot = json.loads(status_as_agent(True))
    rows = {row["wi"]: row for row in snapshot["attention"] if row["kind"] == "time_overrun"}
    longest = rows.pop(slower)
    assert (longest["batch_size"], longest["elapsed_seconds"]) == (2, 29)
    assert rows.keys() == {held, vacant, running, released, foreign_live}
    assert rows[held]["lanes"] == [{"lane": "lane-01", "session_id": "fixture-owner", "state": "retained"}]
    assert rows[running]["lanes"] == [{"lane": "lane-02", "session_id": "running-session", "state": "active"}]
    for wi in (vacant, released, foreign_live):
        assert rows[wi]["lanes"] == []
        assert rows[wi]["lane_assignment"] == ("unknown" if broken else "unassigned")
    assert {(row["elapsed_seconds"], row["median_seconds"]) for row in rows.values()} == {(50, 10)}

    text = status_as_agent(False)
    assert f"{slower}（経過29秒、中央値10秒×2件、lane-17）" in text
    assert f"{held}（経過50秒、中央値10秒、lane-01（保持登録・稼働未確認））" in text
    assert f"{running}（経過50秒、中央値10秒、lane-02）" in text
    expected = "レーン未確認" if broken else "レーンなし"
    assert f"{vacant}（経過50秒、中央値10秒、{expected}）" in text
