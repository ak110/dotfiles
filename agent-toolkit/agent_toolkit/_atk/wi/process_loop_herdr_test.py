import subprocess

from agent_toolkit._atk.wi import process_loop_herdr


def test_herdr_metadata_accepts_success_without_json(monkeypatch):
    arguments = ("pane", "report-metadata", "w1:p1", "--source", "test")

    def run(argv, **kwargs):
        assert argv == ["herdr", *arguments]
        assert kwargs["timeout"] == 2
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(process_loop_herdr.process_tree, "run_with_timeout", run)
    assert process_loop_herdr.HerdrWatch("herdr", "w1:p1", {})._call(*arguments) == {}


def test_herdr_notification_requires_continuous_block_and_does_not_repeat(monkeypatch):
    calls = []
    agent_status = "blocked"
    state_change_seq = 1

    def call(*args):
        calls.append(args)
        if args[:2] == ("status", "--json"):
            return {"server": {"running": True}}
        if args[:2] == ("agent", "get"):
            return {"result": {"agent": {"agent_status": agent_status, "state_change_seq": state_change_seq}}}
        return {"result": {}}

    observer = process_loop_herdr.HerdrWatch("herdr", "w1:p1", {})
    monkeypatch.setattr(observer, "_call", call)
    monkeypatch.setattr(process_loop_herdr, "_lane_count", lambda _: 2)
    for now in (0, 599, 600, 900):
        observer.observe(now, "root", refresh_metadata=False)
    notices = [args for args in calls if args[:2] == ("notification", "show")]
    assert len(notices) == 1
    assert "w1:p1" in notices[0][-1]
    tokens = [args for args in calls if args[:2] == ("pane", "report-metadata")]
    assert len(tokens) == 1 and tokens[0][2] == "w1:p1"
    assert {"atk_process=巡回", "atk_lanes=2"}.issubset(tokens[0])

    agent_status = "idle"
    observer.observe(910, "root", refresh_metadata=False)
    agent_status = "blocked"
    observer.observe(920, "root", refresh_metadata=False)
    observer.observe(1520, "root", refresh_metadata=False)
    assert sum(args[:2] == ("notification", "show") for args in calls) == 2

    state_change_seq = 5
    observer.observe(1600, "root", refresh_metadata=False)
    observer.observe(2199, "root", refresh_metadata=False)
    assert sum(args[:2] == ("notification", "show") for args in calls) == 2
    observer.observe(2200, "root", refresh_metadata=False)
    assert sum(args[:2] == ("notification", "show") for args in calls) == 3


def test_herdr_report_disables_on_missing_server_and_logs_once(monkeypatch):
    log = []
    commands = []

    def call(*args):
        commands.append(args)
        return {"server": {"running": False}}

    observer = process_loop_herdr.HerdrWatch("herdr", "w1:p1", {})
    monkeypatch.setattr(observer, "_call", call)
    monkeypatch.setattr(process_loop_herdr.process_loop_log, "append", lambda *args, **_kw: log.append(args))
    observer.observe(0, "root", refresh_metadata=False)
    observer.observe(900, "root", refresh_metadata=False)
    assert observer.failed and log == [("herdr_observation_failed",)]
    assert commands == [("status", "--json")]


def test_lane_count_uses_unique_ready_worktrees_and_reports_missing_data(monkeypatch):
    from agent_toolkit._common.status_reader import SessionSnapshot

    sessions = {
        "running": {"status": "running", "cwd": "ready"},
        "duplicate": {"status": "running", "cwd": "ready"},
        "unprepared": {"status": "running", "cwd": "unprepared"},
        "not-running": {"status": "completed", "cwd": "idle"},
        "not-a-lane": {"status": "running", "cwd": "other"},
    }
    snapshot = SessionSnapshot(sessions=sessions)
    rows = {
        "errors": [],
        "records": [
            {"record": {"worktree": "ready", "ready": True}},
            {"record": {"worktree": "unprepared", "ready": False}},
            {"record": {"worktree": "idle", "ready": True}},
        ],
    }
    monkeypatch.setattr(process_loop_herdr.status_reader, "load_root", lambda _: snapshot)
    monkeypatch.setattr(process_loop_herdr.lane_records, "list_resources", lambda: rows)
    assert process_loop_herdr._lane_count("root") == 1  # pylint: disable=protected-access
    snapshot.sessions.clear()
    assert process_loop_herdr._lane_count("root") == 0  # pylint: disable=protected-access
    snapshot.failures.append("読取不能")
    assert process_loop_herdr._lane_count("root") is None  # pylint: disable=protected-access


def test_outside_herdr_does_not_resolve_executable(monkeypatch):
    def unexpected(*_args, **_kwargs):
        raise AssertionError("herdrの外で実行ファイルを探した")

    monkeypatch.setattr(process_loop_herdr.shutil, "which", unexpected)
    assert process_loop_herdr.HerdrWatch.detect({}) is None
