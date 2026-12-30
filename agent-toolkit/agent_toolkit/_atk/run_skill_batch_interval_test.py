import argparse
import datetime
import io
import json
import pathlib
import sys
import types

import pytest

from agent_toolkit import atk, hook
from agent_toolkit._atk import (
    managed_temp,
    run_script,
    run_skill,
)
from agent_toolkit._atk.wi import add
from agent_toolkit._common import (
    session_activity,
    session_review,
    session_review_lines,
    session_state,
    state_paths,
)
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.review_batch_support import automatic_launch, capture_batch_launches, write_pending, write_previous
from agent_toolkit._testing.review_batch_support import hosted_review as hosted_review
from agent_toolkit._testing.review_batch_support import observed_week as observed_week
from agent_toolkit._testing.run_skill_support import prepare_and_record_batch_analysis

pytestmark = pytest.mark.usefixtures("own_process_tree")


@pytest.mark.parametrize("event", ["SessionStart", "SessionEnd"])
@pytest.mark.parametrize("codex", [False, True])
@pytest.mark.usefixtures("hosted_review")
def test_public_hook_defers_open_consultations(tmp_path, monkeypatch, event, codex):
    now = 1793400000.0
    write_previous(legacy=False, now=now, elapsed=21601)
    write_pending("ordinary")
    living = {"first", "second"}
    for session in living:
        session_state.update_state(session, lambda state: {**state, "add_awi_skill_invoked": True})
    monkeypatch.setattr(session_activity, "living_root_session_ids", lambda **kwargs: frozenset(living))
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("agent_toolkit._atk.wi.repo.resolve_repo_id_or_raise", lambda *a, **k: None)
    if codex:
        monkeypatch.setenv("CODEX_THREAD_ID", "ordinary")
    start_module = "rules_context_codex" if codex else "rules_context"
    calls = capture_batch_launches(monkeypatch)
    for closing in ("first", "second", None):
        payload = {"hook_event_name": event, "source": "startup", "session_id": "ordinary", "cwd": str(tmp_path)}
        monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(payload).encode())))
        assert hook.main([start_module if event == "SessionStart" else "session_end_cleanup"]) == 0
        assert len(calls) == (0 if living else 1)
        assert any(target["session_id"] == "ordinary" for target in session_review.pending())
        if closing is not None:
            living.remove(closing)


@pytest.mark.parametrize("manual", [False, True])
def test_public_cli_rechecks_open_consultation(monkeypatch, manual):
    write_pending("ordinary")
    session_state.update_state("consultation", lambda state: {**state, "add_awi_skill_invoked": True})
    monkeypatch.setattr(session_activity, "living_root_session_ids", lambda **kwargs: frozenset({"consultation"}))
    monkeypatch.setattr(session_activity, "review_activity", lambda *args, **kwargs: types.SimpleNamespace(has_activity=False))
    if not manual:
        launch_id = "a" * 32
        monkeypatch.setenv(session_review.LAUNCH_ENV, launch_id)
        session_review.write(session_review.directory() / "launches" / f"{launch_id}.json", {"status": "starting"})

    def prepare(*args, **kwargs):
        raise LookupError("準備まで到達")

    monkeypatch.setattr("agent_toolkit._atk.run_skill_batch._prepare", prepare)
    if manual:
        with pytest.raises(LookupError, match="準備まで到達"):
            atk.main(["run-skill", "--args", "batch", "agent-toolkit:review-session"])
    else:
        with pytest.raises(SystemExit) as result:
            atk.main(["run-skill", "--args", "batch", "agent-toolkit:review-session"])
        assert result.value.code == 0
        assert not list((session_review.directory() / "runs").glob("*.json"))
    assert session_review.pending()


@pytest.mark.parametrize("event", ["SessionStart", "SessionEnd"])
@pytest.mark.parametrize("elapsed", [21599, 21600])
@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.usefixtures("hosted_review")
def test_public_hook_checks_six_hour_boundary(tmp_path, monkeypatch, event, elapsed, legacy):
    now = 1793400000.0
    write_previous(legacy=legacy, now=now, elapsed=elapsed)
    write_pending("ordinary")
    monkeypatch.setattr("time.time", lambda: now)
    calls = capture_batch_launches(monkeypatch)
    payload = {"hook_event_name": event, "source": "startup", "session_id": "ordinary", "cwd": str(tmp_path)}
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(payload).encode())))
    monkeypatch.setattr(
        "agent_toolkit._atk.wi.repo.resolve_repo_id_or_raise", lambda *a, **k: "https://github.com/ak110/dotfiles"
    )
    assert hook.main(["rules_context" if event == "SessionStart" else "session_end_cleanup"]) == 0
    assert bool(calls) is (elapsed == 21600)


@pytest.mark.parametrize("process_loop,collected,launched", [(False, None, 0), (True, 21599, 0), (True, 21600, 1)])
@pytest.mark.usefixtures("hosted_review")
def test_public_hook_launches_for_process_loop_lines_without_waiting_conversations(
    tmp_path, monkeypatch, process_loop, collected, launched
):
    now = 1798200000.0
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr(session_activity, "living_root_session_ids", frozenset)
    if process_loop:
        session_review.write(state_paths.state_dir() / "process-loop" / "supervisor" / "state.json", {"supervisor_id": "s"})
        with session_review_lines.edit() as ledger:
            ledger["collected_at"] = now - collected
    calls = capture_batch_launches(monkeypatch)
    payload = {"hook_event_name": "SessionEnd", "session_id": "ended", "cwd": str(tmp_path)}
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(payload).encode())))
    assert hook.main(["session_end_cleanup"]) == 0
    assert not session_review.pending()
    assert len(calls) == launched


@pytest.mark.parametrize("batch", [True, False])
@pytest.mark.usefixtures("hosted_review")
def test_public_hook_records_batch_without_recursive_launch(tmp_path, monkeypatch, batch):
    if batch:
        monkeypatch.setenv(session_review.BATCH_ENV, "manifest")
    write_pending("previous-batch", batch=True)
    calls = capture_batch_launches(monkeypatch)
    payload = {
        "hook_event_name": "SessionStart",
        "source": "startup",
        "session_id": "current",
        "cwd": str(tmp_path),
        "transcript_path": str(tmp_path / "current.jsonl"),
    }
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(payload).encode())))
    monkeypatch.setattr(
        "agent_toolkit._atk.wi.repo.resolve_repo_id_or_raise", lambda *a, **k: "https://github.com/ak110/dotfiles"
    )
    assert hook.main(["rules_context"]) == 0
    current = next(item for item in session_review.pending() if item["session_id"] == "current")
    assert current["review_batch"] is batch
    assert bool(calls) is not batch


@pytest.mark.parametrize("manual", [False, True])
def test_public_cli_rechecks_interval_after_lock(monkeypatch, manual):
    now = 1793400000.0
    write_previous(legacy=False, now=now, elapsed=21599)
    write_pending("ordinary")
    monkeypatch.setattr("time.time", lambda: now)
    if not manual:
        launch_id = "a" * 32
        monkeypatch.setenv(session_review.LAUNCH_ENV, launch_id)
        session_review.write(session_review.directory() / "launches" / f"{launch_id}.json", {"status": "starting"})
    calls = []

    def execute(args, **kwargs):
        del kwargs
        calls.append(args)
        raise LookupError("準備まで到達")

    monkeypatch.setattr(run_skill, "_dispatch_once", execute)
    if manual:
        monkeypatch.setattr(session_activity, "review_activity", lambda *a, **k: types.SimpleNamespace(has_activity=False))
        monkeypatch.setattr("agent_toolkit._atk.run_skill_batch._prepare", execute)
        with pytest.raises(LookupError, match="準備まで到達"):
            atk.main(["run-skill", "--args", "batch", "agent-toolkit:review-session"])
    else:
        with pytest.raises(SystemExit) as result:
            atk.main(["run-skill", "--args", "batch", "agent-toolkit:review-session"])
        assert result.value.code == 0
    assert bool(calls) is manual


@pytest.mark.parametrize("ordinary", ["absent", "inactive", "active", "failure-unreported"])
@pytest.mark.parametrize("manual", [False, True])
def test_public_cli_selects_batch_only_with_other_eligible_targets(monkeypatch, ordinary, manual):
    write_pending("batch", batch=True)
    if ordinary != "absent":
        write_pending("ordinary")
        if ordinary == "failure-unreported":
            path = session_review.directory() / "pending" / "claude-ordinary.json"
            session_review.write(path, {**session_review.read(path), "failure_unreported": True, "failure_key": "failure"})
    if not manual:
        launch_id = "a" * 32
        monkeypatch.setenv(session_review.LAUNCH_ENV, launch_id)
        session_review.write(session_review.directory() / "launches" / f"{launch_id}.json", {"status": "starting"})

    def activity(ids, **kwargs):
        del kwargs
        return types.SimpleNamespace(has_activity=ordinary == "active" and "ordinary" in ids)

    def prepare(target, **kwargs):
        del kwargs
        raise LookupError(target["session_id"])

    monkeypatch.setattr(session_activity, "review_activity", activity)
    monkeypatch.setattr("agent_toolkit._atk.run_skill_batch._prepare", prepare)
    eligible = ordinary == "inactive" or (manual and ordinary == "failure-unreported")
    if eligible:
        with pytest.raises(LookupError, match="batch"):
            atk.main(["run-skill", "--args", "batch", "agent-toolkit:review-session"])
        manifest = session_review.read(next((session_review.directory() / "runs").glob("*.json")))
        assert {target["session_id"] for target in manifest["targets"]} == {"batch", "ordinary"}
        assert datetime.datetime.fromisoformat(manifest["started_at"]).tzinfo is not None
    else:
        with pytest.raises(SystemExit) as result:
            atk.main(["run-skill", "--args", "batch", "agent-toolkit:review-session"])
        assert result.value.code == 0
        assert not list((session_review.directory() / "runs").glob("*.json"))
    assert any(target["session_id"] == "batch" for target in session_review.pending())


@pytest.mark.parametrize("manual", [False, True])
def test_public_cli_applies_interval_to_targets_arriving_during_batch(tmp_path, monkeypatch, manual):
    write_pending("initial")
    if not manual:
        launch_id = "a" * 32
        monkeypatch.setenv(session_review.LAUNCH_ENV, launch_id)
        session_review.write(session_review.directory() / "launches" / f"{launch_id}.json", {"status": "starting"})
    scope = tmp_path / "scope.json"
    session_review.write(scope, {})
    calls = []

    def prepare(target, **kwargs):
        del kwargs
        return {"session_id": target["session_id"], "scope_path": str(scope)}

    def execute(args, **kwargs):
        del kwargs
        path = pathlib.Path(args.batch_manifest)
        manifest = session_review.read(path)
        calls.append([target["session_id"] for target in manifest["targets"]])
        session_review.write(path, {**manifest, "analysis_succeeded": True})
        return 0

    def complete(prepared, **kwargs):
        del kwargs
        (session_review.directory() / "pending" / f"claude-{prepared['session_id']}.json").unlink()
        if prepared["session_id"] == "initial":
            write_pending("later")

    monkeypatch.setattr("agent_toolkit._atk.run_skill_batch._prepare", prepare)
    monkeypatch.setattr(run_skill, "_dispatch_once", execute)
    monkeypatch.setattr(session_review, "complete", complete)
    monkeypatch.setattr("agent_toolkit._atk.wi.add.check_run_report_sync", lambda *a, **k: None)
    monkeypatch.setattr(session_activity, "review_activity", lambda *a, **k: types.SimpleNamespace(has_activity=False))
    with pytest.raises(SystemExit) as result:
        atk.main(["run-skill", "--args", "batch", "agent-toolkit:review-session"])
    assert result.value.code == 0
    assert calls == ([["initial"], ["later"]] if manual else [["initial"]])
    assert bool(session_review.pending()) is not manual


def test_public_cli_skips_batch_when_other_target_cannot_be_prepared(tmp_path, monkeypatch):
    write_pending("batch", batch=True)
    write_pending("ordinary")
    scope = tmp_path / "scope.json"
    session_review.write(scope, {})
    failures = []
    work_dir = managed_temp.create_managed_temp("review-batch")

    def prepare(target, **kwargs):
        del kwargs
        if target["session_id"] == "ordinary":
            raise ValueError("通常対象の記録がない")
        return {"session_id": target["session_id"], "scope_path": str(scope), "work_dir": str(work_dir)}

    def failure(manifest, path, reason, **kwargs):
        del manifest, kwargs
        failures.append(reason)
        writer = session_review.BatchWriter(path)
        writer.fail("failure", reason)
        writer.report_failure(synced=True)

    def unexpected(args, **kwargs):
        del args, kwargs
        raise AssertionError("バッチ記録だけではモデルを起動しない")

    monkeypatch.setattr("agent_toolkit._atk.run_skill_batch._prepare", prepare)
    monkeypatch.setattr("agent_toolkit._atk.run_skill_batch_failures.fail_batch", failure)
    monkeypatch.setattr(run_skill, "_dispatch_once", unexpected)
    monkeypatch.setattr(session_activity, "review_activity", lambda *a, **k: types.SimpleNamespace(has_activity=False))
    with pytest.raises(SystemExit) as result:
        atk.main(["run-skill", "--args", "batch", "agent-toolkit:review-session"])
    assert result.value.code == 1
    assert len(failures) == 1 and "通常対象の記録がない" in failures[0]
    assert {target["session_id"] for target in session_review.pending()} == {"batch", "ordinary"}
    assert not work_dir.exists(), "対象が残らない準備の領域はすぐ回収する"


def _run_cli():
    with pytest.raises(SystemExit) as result:
        atk.main(["run-skill", "--args", "batch", "agent-toolkit:review-session"])
    return result.value.code


@pytest.mark.usefixtures("leaf_git_commands", "hosted_review")
def test_public_cli_concurrent_launches_create_one_run(tmp_path, monkeypatch):
    notes = git_repository.init_repository(tmp_path / "reports")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))

    def record(name, *, batch=False):
        transcript = tmp_path / f"{name}.jsonl"
        transcript.write_text(
            json.dumps({"type": "user", "timestamp": "2026-10-28T00:00:00Z", "message": {"role": "user", "content": "要求"}})
            + "\n",
            encoding="utf-8",
        )
        with monkeypatch.context() as context:
            if batch:
                context.setenv(session_review.BATCH_ENV, "batch")
            else:
                context.delenv(session_review.BATCH_ENV, raising=False)
            session_review.record(
                {
                    "hook_event_name": "SessionStart",
                    "session_id": name,
                    "transcript_path": str(transcript),
                    "cwd": str(tmp_path),
                },
                host="claude",
            )
        return transcript

    record("batch", batch=True)
    transcript = record("ordinary")
    executed = []
    failures = []

    def invoke(request):
        argv, environment = request
        with monkeypatch.context() as context:
            for key in (session_review.LAUNCH_ENV, session_review.BATCH_ENV):
                context.delenv(key, raising=False)
            for key, value in environment.items():
                context.setenv(key, value)
            with pytest.raises(SystemExit) as result:
                atk.main(argv[2:])
            return result.value.code

    def execute(args, **kwargs):
        del kwargs
        path = pathlib.Path(args.batch_manifest)
        executed.append(path)
        manifest = session_review.read(path)
        assert {target["session_id"] for target in manifest["targets"]} == {"batch", "ordinary"}
        assert {prepared["session_id"] for prepared in manifest["prepared"]} == {"batch", "ordinary"}
        assert all(pathlib.Path(prepared["scope_path"]).is_file() for prepared in manifest["prepared"])
        record("later")
        assert invoke(requests[1]) == 1
        with monkeypatch.context() as context:
            context.setenv(session_review.BATCH_ENV, str(path))
            add.add_entries(
                notes,
                messages=["---\nrun_skill_report: true\n---\n# 振り返り結果\n\n確認した。"],
                target_repo="example.com/team/repo",
                source="run-skill",
                now=datetime.datetime.now(datetime.UTC),
                entry_type="uwi",
                scope=session_review.BATCH_SCOPE,
                question_type="post-approval",
            )
            prepare_and_record_batch_analysis(path)
            assert run_script.dispatch(argparse.Namespace(script_name="session-review-state", script_args=["finish"])) == 0
        return 0

    def failure(manifest, path, reason, **kwargs):
        del manifest, path, kwargs
        failures.append(reason)

    monkeypatch.setattr("agent_toolkit._atk.run_skill_batch_failures.fail_batch", failure)
    monkeypatch.setattr(run_skill, "_dispatch_once", execute)
    monkeypatch.setattr(session_activity, "review_activity", lambda *a, **k: types.SimpleNamespace(has_activity=False))
    monkeypatch.setattr("agent_toolkit._atk.wi.repo.resolve_repo_id_or_raise", lambda *a, **k: None)
    with monkeypatch.context() as context:
        requests = capture_batch_launches(context)
        for event, module in (("SessionStart", "rules_context"), ("SessionEnd", "session_end_cleanup")):
            payload = {
                "hook_event_name": event,
                "source": "startup",
                "session_id": "ordinary",
                "transcript_path": str(transcript),
                "cwd": str(tmp_path),
            }
            context.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(payload).encode())))
            assert hook.main([module]) == 0
    assert len(requests) == 2
    assert invoke(requests[0]) == 0
    assert len(executed) == 1
    assert len(list((session_review.directory() / "runs").glob("*.json"))) == 1
    assert session_review.read(executed[0])["status"] == "completed"
    second_launch = requests[1][1][session_review.LAUNCH_ENV]
    assert session_review.read(session_review.directory() / "launches" / f"{second_launch}.json")["status"] == "settled"
    assert not failures

    assert [target["session_id"] for target in session_review.pending()] == ["later"]


@pytest.mark.usefixtures("hosted_review")
def test_public_failed_run_defers_automatic_retry_but_accepts_manual(tmp_path, monkeypatch):
    write_pending("ordinary")
    scope = tmp_path / "scope.json"
    session_review.write(scope, {})
    failures = []

    def prepare(target, **kwargs):
        del kwargs
        return {"session_id": target["session_id"], "scope_path": str(scope)}

    def failure(manifest, path, reason, **kwargs):
        del manifest, kwargs
        failures.append(reason)
        writer = session_review.BatchWriter(path)
        writer.fail("failure", reason)
        writer.report_failure(synced=True)

    def failed_execution(args, **kwargs):
        del args, kwargs
        return 3

    monkeypatch.setattr("agent_toolkit._atk.run_skill_batch._prepare", prepare)
    monkeypatch.setattr("agent_toolkit._atk.run_skill_batch_failures.fail_batch", failure)
    monkeypatch.setattr(run_skill, "_dispatch_once", failed_execution)
    monkeypatch.setattr(session_activity, "review_activity", lambda *a, **k: types.SimpleNamespace(has_activity=False))
    automatic_launch(monkeypatch, "a" * 32)
    assert _run_cli() == 3
    assert len(failures) == 1
    monkeypatch.delenv(session_review.LAUNCH_ENV)
    spawned = capture_batch_launches(monkeypatch)
    payload = {"hook_event_name": "SessionStart", "source": "startup", "session_id": "next", "cwd": str(tmp_path)}
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(payload).encode())))
    monkeypatch.setattr(
        "agent_toolkit._atk.wi.repo.resolve_repo_id_or_raise", lambda *a, **k: "https://github.com/ak110/dotfiles"
    )
    assert hook.main(["rules_context"]) == 0
    assert not spawned
    assert len(failures) == 1
    reached = []

    def manual_prepare(target, **kwargs):
        del kwargs
        reached.append(target["session_id"])
        raise LookupError("準備まで到達")

    monkeypatch.setattr("agent_toolkit._atk.run_skill_batch._prepare", manual_prepare)
    with pytest.raises(LookupError, match="準備まで到達"):
        atk.main(["run-skill", "--args", "batch", "agent-toolkit:review-session"])
    assert reached
    assert "ordinary" in {target["session_id"] for target in session_review.pending()}
