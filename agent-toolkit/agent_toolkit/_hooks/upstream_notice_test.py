import json

from agent_toolkit._agents_server import agents_wait, delegation_ownership, shared_layout, shared_roots, wait_run
from agent_toolkit._common import file_lock, state_paths
from agent_toolkit._hooks import notice, upstream_notice
from agent_toolkit._testing.agents_wait_support import _write_own_status
from agent_toolkit._testing.posttooluse_support import _run


def test_announces_names_once_without_consuming_after_transfer(tmp_path, monkeypatch):
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    monkeypatch.setenv("AGENT_TOOLKIT_DELEGATED_SESSION", "1")
    monkeypatch.setattr(
        shared_roots, "resolve_wait_identity", lambda *_args: shared_roots.StatusFileIdentity("next", "root.json", None)
    )
    state: dict[str, object] = {}
    monkeypatch.setattr(upstream_notice, "read_state", lambda _session_id: state)
    monkeypatch.setattr(notice, "update_state", lambda _session_id, update: update(state))
    folder = shared_layout.notices_directory("former", tmp_path)
    folder.mkdir(parents=True)
    for sender in ("announced", "waiting", "unrelated"):
        path = folder / f"{sender}.event.json"
        path.write_text(
            json.dumps({"version": 1, "session_id": sender, "body": "機密の本文", "sent_at": "2026-11-29T00:00:00+00:00"}),
            encoding="utf-8",
        )
        if sender != "unrelated":
            assert delegation_ownership.move(sender, previous="former", successor="next", source=("former", "root.json"))
    monkeypatch.setattr(upstream_notice.handoff_wait, "active_targets", lambda *_args: {"waiting"})
    payload = {"session_id": "next"}
    notice.begin_delivery()
    first = upstream_notice.observe(payload, "next")
    assert "announced" in first and "atk agents wait" in first and "1件" in first
    assert all(text not in first for text in ("機密の本文", "waiting", "unrelated"))
    assert (folder / "announced.event.json").exists()
    notice.record_delivery(first)
    assert upstream_notice.observe(payload, "next") == ""
    (folder / "announced.fresh.json").write_text("別の本文", encoding="utf-8")
    second = upstream_notice.observe(payload, "next")
    assert "announced" in second and "1件" in second and "別の本文" not in second


def _own_child(state_root, sender, body):
    status = shared_layout.status_directory("parent", state_root)
    results = shared_layout.results_directory("parent", state_root)
    results.mkdir(parents=True, exist_ok=True)
    rows = json.loads((status / "root.json").read_text(encoding="utf-8"))["sessions"] if (status / "root.json").exists() else []
    _write_own_status(results, [*rows, {"session_id": sender, "owner_status_file": "root.json"}])
    (results / f"{sender}.json").write_text(json.dumps({"status": "completed", "agent_message": "結果"}), encoding="utf-8")
    folder = shared_layout.notices_directory("parent", state_root)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{sender}.1.json").write_text(
        json.dumps(
            {
                "version": 1,
                "session_id": sender,
                "sent_at": "2026-11-29T00:00:00Z",
                "body": body,
                "owner_status_file": "root.json",
            }
        ),
        encoding="utf-8",
    )
    return folder / f"{sender}.1.json"


def _hook(tmp_path):
    payload = {
        "session_id": "parent",
        "hook_event_name": "PostToolUse",
        "tool_name": "Read",
        "tool_input": {},
        "tool_response": "",
    }
    result = _run(payload, state_dir=tmp_path / "tmp")
    assert result.returncode == 0, result.stderr
    return result.stdout


def test_hook_announces_own_inbox_until_wait_collects(tmp_path, monkeypatch, capsys):
    state_root = tmp_path / "state"
    monkeypatch.setenv("XDG_STATE_HOME", str(state_root))
    (tmp_path / "tmp").mkdir()
    state_root = state_paths.state_dir()
    notice_file = _own_child(state_root, "child", "機密の本文")
    first = _hook(tmp_path)
    assert "上り通知" in first and "child" in first and "1件" in first and "atk agents wait" in first
    assert "機密の本文" not in first
    assert notice_file.exists()
    second = _hook(tmp_path)
    assert "child" not in second
    monkeypatch.setattr(agents_wait, "is_agent_environment", lambda: False)
    assert agents_wait.wait_for_result(environment={"CLAUDE_CODE_SESSION_ID": "parent"}, state_root=state_root) == 0
    assert "機密の本文" in capsys.readouterr().out
    assert not notice_file.exists()
    assert "上り通知" not in _hook(tmp_path)


def test_hook_summarizes_many_senders_without_consuming_their_notices(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    (tmp_path / "tmp").mkdir()
    state_root = state_paths.state_dir()
    notice_files = [_own_child(state_root, f"sender-{i}", "本文") for i in range(6)]

    rendered = _hook(tmp_path)
    assert "sender-0" in rendered and "sender-5" not in rendered
    assert "ほか1担当" in rendered and "atk agents wait" in rendered
    assert all(path.is_file() for path in notice_files)
    assert "上り通知" not in _hook(tmp_path)


def test_hook_skips_senders_of_a_running_wait_and_announces_others(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    (tmp_path / "tmp").mkdir()
    state_root = state_paths.state_dir()
    for sender in ("waited", "other"):
        _own_child(state_root, sender, "本文")
    runs = shared_layout.status_directory("parent", state_root) / "wait-results" / "root.json"
    runs.mkdir(parents=True)
    (runs / "running.json").write_text(
        wait_run.RunningRun(run_id="running", targets=["waited"]).model_dump_json(), encoding="utf-8"
    )
    (runs / "current.json").write_text(wait_run.CurrentRun(run_id="running").model_dump_json(), encoding="utf-8")
    lock = shared_layout.status_directory("parent", state_root) / "wait-locks" / "root.json.lock"
    lock.parent.mkdir(parents=True)
    lock.touch()
    with lock.open("r+b") as handle:
        file_lock.acquire_lock(handle)
        during = _hook(tmp_path)
        file_lock.release_lock(handle)
    assert "other" in during and "waited" not in during
    after = _hook(tmp_path)
    assert "waited" in after and "other" not in after
