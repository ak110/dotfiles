from __future__ import annotations

import argparse
import datetime
import json
import os
import pathlib
import re
from typing import Any

import pytest

from agent_toolkit import atk
from agent_toolkit._agents_server import commands, delegation_ownership, shared_layout, shared_roots, state, status_rows
from agent_toolkit._atk import environment
from agent_toolkit._common import session_activity, session_registry, state_paths
from agent_toolkit._testing import legacy_status_files
from agent_toolkit._testing.agents_server_commands_support import _write_root_sessions


@pytest.mark.usefixtures("session_environment")
def test_agents_list_returns_diagnostic_fields_without_prompt(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AI_AGENT", "1")
    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "list"])

    payload = json.loads(capsys.readouterr().out)
    session = payload["sessions"][0]
    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "list", "--json"])
    detailed = json.loads(capsys.readouterr().out)["sessions"][0]
    # 2回の実行の間に秒が進むことがある。 pyfltr: allow-comment(外部制約)
    elapsed = {key: detailed[key] for key in ("seconds_since_activity", "display_status")}
    assert detailed == {
        **session,
        **elapsed,
        "model": "model",
        "effort": "medium",
        "last_action": "Bash: git status",
        "created_at": "2026-09-12T00:00:00+00:00",
        "started_at": "2026-09-13T00:00:00+00:00",
    }
    assert session == {
        "session_id": "session-1",
        "status": "running",
        "label": "調査レーン",
        "cwd": "/worktree",
        "engine": "codex",
        "result_available": False,
        "seconds_since_activity": session["seconds_since_activity"],
        "display_status": f"idle({session['seconds_since_activity']}s)",
    }


@pytest.mark.usefixtures("session_environment")
def test_agents_list_shows_tree_outside_agent_environment(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    for name in environment.AGENT_ENVIRONMENT_VARIABLES:
        monkeypatch.delenv(name, raising=False)

    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "list"])

    output = capsys.readouterr().out
    assert len(output.splitlines()) > 1
    assert "root root-session" in output
    assert "└─ session-1" in output
    assert "調査レーン" in output
    assert "調査せよ" not in output
    assert re.search(r" · idle\(\d+s\)$", output.splitlines()[-1].rstrip())


@pytest.mark.parametrize("watch", [False, True])
def test_agents_list_shows_living_childless_roots(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], watch: bool
) -> None:
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)
    identity = session_registry.ProcessIdentity.of(os.getpid())
    assert identity is not None
    session_activity.record_activity(
        {"session_id": "root-alone", "hook_event_name": "SessionStart"},
        process=session_activity.HostProcess("codex", identity),
        state_root=tmp_path,
    )
    parser = argparse.ArgumentParser()
    commands.build_parser(parser)
    args = parser.parse_args(["list", *(["--watch"] if watch else [])])

    def stop_watch(_seconds: float, **_kwargs: Any) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(commands.sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(commands.time, "sleep", stop_watch)
    assert commands.dispatch(args, environment={}) == 0
    assert "root root-alone" in capsys.readouterr().out
    for process in (
        session_registry.ProcessIdentity(identity.pid, identity.create_time - 1, "other-generation"),
        session_registry.ProcessIdentity(2147483647, 1),
    ):
        session_activity.record_activity(
            {"session_id": "root-alone", "hook_event_name": "SessionStart"},
            process=session_activity.HostProcess("codex", process),
            state_root=tmp_path,
        )
        assert commands.dispatch(args, environment={}) == 0
        assert "root root-alone" not in capsys.readouterr().out


def test_agents_list_human_tree_omits_empty_roots_without_liveness_evidence(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    for key in ("CLAUDE_CODE_SESSION_ID", "AGENT_TOOLKIT_OWNER_SESSION", "CODEX_THREAD_ID"):
        monkeypatch.delenv(key, raising=False)
    for name in environment.AGENT_ENVIRONMENT_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    timestamps = {"started_at": "2026-09-30T00:00:00+00:00", "updated_at": "2026-09-30T00:00:00+00:00"}
    _write_root_sessions(tmp_path, "root-running", [{"session_id": "session-running", "status": "running", **timestamps}])
    _write_root_sessions(tmp_path, "root-empty", [])
    _write_root_sessions(tmp_path, "root-done", [{"session_id": "session-done", "status": "completed", **timestamps}])
    base = tmp_path / "agents-server"
    for reserved in ("aliases", "compaction", "sessions"):
        (base / reserved).mkdir()
        (base / reserved / "entry.json").write_text(json.dumps({"version": 1, "sessions": []}), encoding="utf-8")

    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "list"])
    default_output = capsys.readouterr().out
    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "list", "--include-terminated"])
    terminated_output = capsys.readouterr().out

    headings = {line for line in default_output.splitlines() if line.startswith("root ")}
    assert headings == {"root root-running"}
    headings = {line for line in terminated_output.splitlines() if line.startswith("root ")}
    assert headings == {"root root-running", "root root-done"}
    assert "session-done" in terminated_output


def test_agents_list_human_tree_reports_no_sessions(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    for key in ("CLAUDE_CODE_SESSION_ID", "AGENT_TOOLKIT_OWNER_SESSION", "CODEX_THREAD_ID"):
        monkeypatch.delenv(key, raising=False)
    for name in environment.AGENT_ENVIRONMENT_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    _write_root_sessions(tmp_path, "root-empty", [])
    (tmp_path / "agents-server" / "aliases").mkdir()

    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "list"])

    assert capsys.readouterr().out == "セッションはありません\n"


def test_compact_list_distinguishes_waiting_and_api_retries(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "root-session")
    monkeypatch.setenv("AI_AGENT", "1")
    monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    workers = [state.SessionState(session_id=f"worker-{n}", cwd="/worktree") for n in range(10)]
    workers[0].set_progress("待機中: a2-child")
    workers[1].record_api_error("retry", 503)
    workers[2].set_progress("子を待つ。\n待機中: a2-child")
    workers[3].set_progress("調査中。" * 30 + "\n待機中: a2-child")
    workers[4].set_progress("調査中。")
    workers[5].set_progress("待機中: a2-child")
    workers[5].record_tool_use_start("id", "Bash")
    old = (datetime.datetime.now(datetime.UTC) - datetime.timedelta(minutes=10)).isoformat()
    for worker in workers:
        worker.updated_at = worker.output_updated_at = old
    rows = [dict(status_rows._serialize_session(worker)) for worker in workers]
    _write_root_sessions(state_paths.state_dir(), "root-session", rows)
    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "list"])
    result = {row["session_id"]: row for row in json.loads(capsys.readouterr().out)["sessions"]}
    assert result.keys() == {row["session_id"] for row in rows}
    for n in (0, 2, 3):
        assert result[f"worker-{n}"]["display_status"] == "waiting"
    for n in (4, 5):
        assert result[f"worker-{n}"]["display_status"].startswith("idle(")
    assert result["worker-1"]["api_error"]["http_status"] == 503


def test_agents_list_returns_empty_for_confirmed_root(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "root-session")
    monkeypatch.setenv("AI_AGENT", "1")
    monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    shared_layout.status_directory("root-session", tmp_path).mkdir(parents=True)

    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "list"])

    assert json.loads(capsys.readouterr().out) == {"sessions": []}


def test_agents_list_uses_explicit_alias_and_isolates_other_roots(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "current-session")
    monkeypatch.setenv("AI_AGENT", "1")
    monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    for root_session_id, remote_session_id in (("root-a", "session-a"), ("root-b", "session-b")):
        directory = shared_layout.status_directory(root_session_id, tmp_path)
        directory.mkdir(parents=True)
        (directory / "root.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "sessions": [{"session_id": remote_session_id, "status": "running"}],
                }
            ),
            encoding="utf-8",
        )
    shared_roots.write_root_alias("current-session", "root-a", tmp_path)

    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "list"])

    payload = json.loads(capsys.readouterr().out)
    assert [session["session_id"] for session in payload["sessions"]] == ["session-a"]


@pytest.mark.parametrize("use_alias", [False, True])
def test_list_and_show_follow_only_the_transferred_writer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], *, use_alias: bool
) -> None:
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    monkeypatch.setenv("AI_AGENT", "1")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "successor")
    for key in ("AGENT_TOOLKIT_OWNER_SESSION", "CODEX_THREAD_ID"):
        monkeypatch.delenv(key, raising=False)
    active = {"session_id": "live", "status": "running", "label": "actual"}
    consumed = {"session_id": "collected", "status": "completed"}
    unrelated = {"session_id": "other", "status": "running"}
    _write_root_sessions(tmp_path, "successor", [{**active, "label": "unrelated-current"}])
    _write_root_sessions(tmp_path, "old-a", [active, unrelated], host_session_id="origin-a")
    _write_root_sessions(tmp_path, "old-a", [{**active, "label": "unrelated-writer"}], host_session_id="other-writer")
    _write_root_sessions(tmp_path, "old-b", [consumed], host_session_id="origin-b")
    if use_alias:
        directory = shared_layout.status_directory("old-a", tmp_path)
        normal = directory / "origin-a.json"
        payload = json.loads(normal.read_text(encoding="utf-8"))
        payload["writer_process"] = {"pid": os.getpid()}
        (directory / f"origin-a-p{os.getpid()}.json").write_text(json.dumps(payload), encoding="utf-8")
        payload["sessions"] = [{**active, "label": "wrong-pid"}]
        (directory / f"origin-a-p{os.getpid() + 1}.json").write_text(json.dumps(payload), encoding="utf-8")
        normal.unlink()
    for name, root, owner in (
        ("live", "old-a", "origin-a"),
        ("pending", "old-b", "origin-b"),
        ("collected", "old-b", "origin-b"),
    ):
        delegation_ownership.move(name, previous=owner, successor="successor", source=(root, f"{owner}.json"), root=tmp_path)
    for root, writer, turn in (("old-b", "origin-b", 2), ("old-b", "other-writer", 1), ("another-root", "origin-b", 1)):
        result = {
            "status": "completed",
            "owner_status_file": f"{writer}.json",
            "turn_seq": turn,
            "finalized_at": datetime.datetime.now(datetime.UTC).isoformat(),
            "agent_message": f"{root}/{writer}",
        }
        legacy_status_files.publish_result(shared_layout.results_directory(root, tmp_path) / "pending.json", result)

    for flags, expected in [
        ([], {"live", "pending"}),
        (["--include-terminated"], {"live", "pending", "collected"}),
        (["--all"], {"live", "pending", "collected"}),
        (["--all", "--json"], {"live", "pending", "collected"}),
    ]:
        with pytest.raises(SystemExit, match="^0$"):
            atk.main(["agents", "list", *flags])
        result = {row["session_id"]: row for row in json.loads(capsys.readouterr().out)["sessions"]}
        assert result.keys() == expected
        assert result["live"]["label"] == "actual"
        assert result["pending"]["result_available"] is True
    with pytest.raises(SystemExit, match="^0$"):
        atk.main(["agents", "show", "live"])
    assert json.loads(capsys.readouterr().out)["label"] == "actual"
    with pytest.raises(SystemExit, match="^0$"):
        atk.main(["agents", "show", "pending"])
    assert json.loads(capsys.readouterr().out)["agent_message"] == "old-b/origin-b"
    with pytest.raises(SystemExit, match="^0$"):
        atk.main(["agents", "show", "collected"])
    assert json.loads(capsys.readouterr().out)["result_available"] is False
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "origin-b")
    with pytest.raises(SystemExit, match="^2$"):
        atk.main(["agents", "show", "pending"])
    assert "移譲済み" in capsys.readouterr().err
