import argparse
import datetime
import hashlib
import json
import os
import pathlib
import types

import pytest

from agent_toolkit._atk import run_script, run_skill_batch, run_skill_batch_failures, run_skill_batch_lines, weekly_schedule
from agent_toolkit._atk.wi import add
from agent_toolkit._common import (
    agents_db,
    host_homes,
    session_activity,
    session_review,
    session_review_analysis,
    session_review_lines,
    state_paths,
)
from agent_toolkit._testing import git_repository

pytestmark = pytest.mark.usefixtures("own_process_tree")

_SUPERVISOR = "supervisor"
_AT = "2026-12-24T00:00:00Z"
_NOW = datetime.datetime(2026, 12, 25, tzinfo=datetime.UTC).timestamp()


@pytest.fixture(autouse=True)
def _process_loop(monkeypatch):
    state = state_paths.state_dir() / "process-loop" / "supervisor" / "state.json"
    state.parent.mkdir(parents=True)
    state.write_text(json.dumps({"supervisor_id": _SUPERVISOR}), encoding="utf-8")
    monkeypatch.setattr(session_activity, "living_root_session_ids", lambda **_: frozenset())
    git_repository.init_repository(pathlib.Path(os.environ["AGENT_TOOLKIT_PRIVATE_NOTES"]))


def _claude(text: str, kind: str = "assistant") -> str:
    message = {"role": kind, "content": [{"type": "text", "text": text}]}
    return json.dumps({"type": kind, "timestamp": _AT, "message": message}, ensure_ascii=False) + "\n"


def _transcript(name: str, *lines: str) -> pathlib.Path:
    path = host_homes.claude_config_dir() / "projects" / "-work" / f"{name}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(lines), encoding="utf-8")
    return path


def _agent(name: str, *, owner: str = _SUPERVISOR, cwd: str = "/work", trial: bool = False, notice: str = "") -> None:
    environment = session_review.evaluation_subject_environment({}) if trial else {}
    with agents_db.connect() as connection:
        connection.execute(
            "INSERT INTO agents(id,owner_root,owner_writer,cwd,caller,plugin_root,state,conv_id,created_at,updated_at)"
            " VALUES(?,?,'w',?,?,'p','done',?,?,?)",
            (f"a2-{name}", owner, cwd, json.dumps({"environment": environment}), name, _AT, _AT),
        )
        connection.execute("INSERT INTO conversations(conv_id,agent_id) VALUES(?,?)", (name, f"a2-{name}"))
        if notice:
            body = f'<atk-auto source="agents-notify" kind="delivery" from="delegate:a2-{name}">\n{notice}\n</atk-auto>'
            connection.execute(
                "INSERT INTO messages(agent_id,kind,body,created_at) VALUES(?,'notice',?,?)",
                (f"a2-{name}", json.dumps({"body": body}), _AT),
            )


def _texts() -> set[str]:
    return {line["text"] for line in session_review_lines.load()["lines"].values()}


def test_collects_lines_only_from_agents_started_by_the_process_loop(tmp_path) -> None:
    _agent("lane", notice="連絡です。\n気付いた改善点: 通知だけに書いた")
    _agent("reviewer", cwd=str(tmp_path / "managed-temp" / "review"))
    _agent("trial", trial=True)
    _agent("manual", owner="user-session")
    lane = _transcript(
        "lane",
        _claude("気付いた改善点: ユーザーの発話の引用", "user"),
        _claude("途中です。\n気付いた改善点:\n- 一つ目\n- 二つ目\n\n気付いた改善点: なし"),
        _claude("振り返り候補: 見返して気付いた\n気付いた改善点: `一つ目`"),
    )
    subagent = lane.with_suffix("") / "subagents" / "agent-1.jsonl"
    subagent.parent.mkdir(parents=True)
    subagent.write_text(_claude("気付いた改善点: 内部の担当"), encoding="utf-8")
    _transcript("reviewer", _claude("気付いた改善点: 一時領域のレビュー"))
    _transcript("trial", _claude("気付いた改善点: 評価用の試行"))
    _transcript("manual", _claude("気付いた改善点: 手動の会話"))
    run_skill_batch_lines.collect(now=_NOW)
    expected = {
        "気付いた改善点: 通知だけに書いた",
        "気付いた改善点: 一つ目",
        "気付いた改善点: 二つ目",
        "振り返り候補: 見返して気付いた",
        "気付いた改善点: 内部の担当",
        "気付いた改善点: 一時領域のレビュー",
    }
    assert _texts() == expected

    with lane.open("a", encoding="utf-8") as stream:
        stream.write(_claude("気付いた改善点: 後から書いた") + _claude("気付いた改善点: 書きかけ").rstrip("\n"))
    run_skill_batch_lines.collect(now=_NOW)
    assert _texts() == {*expected, "気付いた改善点: 後から書いた"}
    with lane.open("a", encoding="utf-8") as stream:
        stream.write("\n")
    run_skill_batch_lines.collect(now=_NOW)
    assert "気付いた改善点: 書きかけ" in _texts()


def test_imports_lines_of_reviewed_conversations_once() -> None:
    runs = session_review.directory() / "runs"

    def run(name: str, status: str, started_at: str) -> None:
        prepared = {
            "session_id": name,
            "improvement_lines": ["気付いた改善点:", f"気付いた改善点: {name}の改善"],
            "reflection_candidate_lines": [f"振り返り候補: {name}の候補"],
        }
        session_review.write(runs / f"{name}.json", {"status": status, "started_at": started_at, "prepared": [prepared]})

    run("old", "completed", "2026-12-15T23:59:00+09:00")
    run("done", "completed", "2026-12-16T00:00:00+09:00")
    run("failed", "failed", "2026-12-20T00:00:00+09:00")
    run_skill_batch_lines.collect(now=_NOW)
    assert _texts() == {"気付いた改善点: doneの改善", "振り返り候補: doneの候補"}
    run("later", "completed", "2026-12-21T00:00:00+09:00")
    run_skill_batch_lines.collect(now=_NOW)
    assert len(_texts()) == 2


def test_handled_lines_are_closed_with_the_place_that_handles_them(monkeypatch) -> None:
    monkeypatch.setattr(run_skill_batch_lines, "_BACKLOG_LIMIT", 1)
    _agent("lane")
    own = "振り返り候補: 対象の会話にある候補"
    lines = ["受付にある改善点", "同じ文がWIの本文にもある改善点の説明", "残る改善点その1", "残る改善点その2"]
    _transcript("lane", *(_claude(f"気付いた改善点: {line}") for line in lines))
    receipt = {"a" * 64: {"report": {"observation": f"気付いた改善点: {lines[0]}"}, "decision": {}}}
    session_review.write(state_paths.state_dir() / "improvement-intake.json", receipt)
    [awi] = add.add_entries(
        pathlib.Path(os.environ["AGENT_TOOLKIT_PRIVATE_NOTES"]),
        messages=[f"# 題名\n\n観測:\n{lines[1][:9]}\n{lines[1][9:]}\n"],
        target_repo="https://example.com/team/repo",
        source="session-review",
        now=datetime.datetime.fromtimestamp(_NOW, datetime.UTC),
    )
    run_skill_batch_lines.collect(now=_NOW)
    prepared = [{"session_id": "one", "reflection_candidate_lines": [own]}]
    ids = run_skill_batch_lines.select(prepared, backlog=True, now=_NOW)
    ledger = session_review_lines.load()
    assert [ledger["lines"][identifier]["text"].partition(": ")[2] for identifier in ids] == [
        "対象の会話にある候補",
        lines[1],
        lines[2],
    ]
    table = "\n".join(session_review_lines.table(ids))
    assert f"| 処置済み | {pathlib.Path(awi).name}に同じ文がある |" in table
    waiting = {ledger["lines"][identifier]["text"] for identifier in session_review_lines.undecided(ledger)}
    assert waiting == {own, *(f"気付いた改善点: {line}" for line in lines[2:])}


def _args() -> argparse.Namespace:
    os.environ[session_review.LAUNCH_ENV] = "a" * 32
    path = session_review.directory() / "launches" / f"{'a' * 32}.json"
    session_review.write(path, {"status": "starting", "host": "claude", "event": "SessionStart"})
    return argparse.Namespace(skill="agent-toolkit:review-session", args="batch", timeout=60, target_repo=None, work_dir=None)


def _state(*arguments: str) -> int:
    return run_script.dispatch(argparse.Namespace(script_name="session-review-state", script_args=list(arguments)))


def _finish() -> int:
    return _state("finish")


@pytest.mark.cpu_limit(2.0, reason="モデル呼出しは代用し、実Gitの報告保存だけを実行する。")
def test_batch_without_waiting_conversations_decides_every_line(monkeypatch, capsys) -> None:
    notes = pathlib.Path(os.environ["AGENT_TOOLKIT_PRIVATE_NOTES"])
    _agent("lane")
    _transcript("lane", _claude("気付いた改善点: 採否を付ける改善点"))
    refused = []

    def execute(args: argparse.Namespace) -> int:
        manifest = pathlib.Path(args.batch_manifest)
        writer = session_review.BatchWriter(manifest)
        assert writer.load().targets == []
        monkeypatch.setenv("AGENT_TOOLKIT_RUN_SKILL_ID", args.run_id)
        monkeypatch.setenv(session_review.BATCH_ENV, args.batch_manifest)
        add.add_entries(
            notes,
            messages=["---\nrun_skill_report: true\n---\n# 振り返り結果\n\n1行を確かめた。\n"],
            target_repo=args.target_repo,
            source="run-skill",
            now=datetime.datetime.now(datetime.UTC),
            entry_type="uwi",
            scope=session_review.BATCH_SCOPE,
            question_type="post-approval",
        )
        analysis = session_review_analysis.ensure(writer)
        text = analysis.read_text(encoding="utf-8")
        for cells in ("|  |  |", "| 採用 | 登録した |", "| 見送り | なし |", "| 検討中 | 後で決める |"):
            analysis.write_text(text.replace("|  |  |", cells), encoding="utf-8")
            refused.append(_finish())
        analysis.write_text(text.replace("|  |  |", "| 見送り | 登録の基準に当たらない |"), encoding="utf-8")
        return _finish()

    assert run_skill_batch.dispatch(_args(), execute) == 0, capsys.readouterr().err
    assert refused == [1, 1, 1, 1]
    [line] = session_review_lines.load()["lines"].values()
    assert line.get("decision") == {"status": "見送り", "reason": "登録の基準に当たらない"}

    for path in (session_review.directory() / "runs").glob("*.json"):
        session_review.write(path, {**session_review.read(path), "started_at": "2026-01-01T00:00:00+09:00"})
    assert run_skill_batch.dispatch(_args(), lambda _args: pytest.fail("評価済みの行だけで起動した")) == 0


def test_manual_review_completes_only_after_every_line_is_decided(tmp_path, capsys) -> None:
    record = _transcript("manual", _claude("気付いた改善点: 手動で評価する"))
    digest = hashlib.sha256(record.read_text(encoding="utf-8").rstrip("\n").encode()).hexdigest()
    scope = tmp_path / "scope.json"
    session_review.write(
        scope, {"version": 1, "records": {"manual": {"path": str(record), "through_line": 1, "digest": digest}}}
    )
    saved = tmp_path / "prepare.json"
    prepared = {"host": "claude", "session_id": "manual", "scope_path": str(scope), "work_dir": str(tmp_path)}
    session_review.write(saved, {**prepared, "improvement_lines": ["気付いた改善点: 手動で評価する"]})
    complete = ("complete", "--prepared", str(saved))

    assert _state(*complete) == 1
    assert "採否が空" in capsys.readouterr().err
    assert session_review.previous_scope({"host": "claude", "session_id": "manual"}) is None
    table = tmp_path / "lines.md"
    empty = table.read_text(encoding="utf-8")
    table.write_text(empty.replace("|  |  |", "| 採用 | 登録した |"), encoding="utf-8")
    assert _state(*complete) == 1
    assert "登録したWI名がない" in capsys.readouterr().err
    table.write_text(empty.replace("|  |  |", "| 見送り | 登録の基準に当たらない |"), encoding="utf-8")
    assert _state(*complete) == 0
    assert session_review_lines.undecided(session_review_lines.load()) == []


def test_failed_lines_wait_until_the_failure_is_handled(monkeypatch) -> None:
    monkeypatch.setattr(session_review, "auto_start_due", lambda *, now: True)
    monkeypatch.setattr(weekly_schedule, "enabled", lambda _work: False)
    _agent("lane")
    _transcript("lane", _claude("気付いた改善点: 失敗の後も残る改善点"))
    calls = []

    def execute(args: argparse.Namespace) -> int:
        calls.append(session_review.read(pathlib.Path(args.batch_manifest))["line_ids"])
        return 3

    assert run_skill_batch.dispatch(_args(), execute) == 3
    assert not run_skill_batch_failures.lines_due(now=_NOW)
    assert run_skill_batch.dispatch(_args(), execute) == 0
    assert len(calls) == 1
    monkeypatch.setattr(run_skill_batch_failures, "failure_blocks", lambda *_args, **_kwargs: False)
    assert run_skill_batch_failures.lines_due(now=_NOW)
    assert run_skill_batch.dispatch(_args(), execute) == 3
    assert calls[0] == calls[1]


def test_unsaved_failure_report_of_lines_is_saved_on_the_next_start(monkeypatch) -> None:
    monkeypatch.setattr(session_review, "auto_start_due", lambda *, now: True)
    _agent("lane")
    _transcript("lane", _claude("気付いた改善点: 報告に失敗した後も残る改善点"))
    save = run_skill_batch_failures.save_failure_report  # noqa: SLF001
    monkeypatch.setattr(run_skill_batch_failures, "save_failure_report", lambda *_a, **_k: False)
    assert run_skill_batch.dispatch(_args(), lambda _args: 3) == 3
    assert run_skill_batch_failures.lines_due(now=_NOW)
    monkeypatch.setattr(run_skill_batch_failures, "save_failure_report", save)
    assert run_skill_batch.dispatch(_args(), lambda _args: pytest.fail("報告の前に再試行した")) == 1
    failure = session_review_lines.load().get("failure")
    assert failure is not None and failure["reported"]
    assert not run_skill_batch_failures.lines_due(now=_NOW)


def test_collection_failure_does_not_stop_other_reviews(monkeypatch) -> None:
    def broken(*, now: float) -> None:
        raise ValueError(f"壊れた記録 {now}")

    monkeypatch.setattr(run_skill_batch_lines, "collect", broken)
    assert run_skill_batch.dispatch(_args(), lambda _args: pytest.fail("対象が無い")) == 1
    launch = session_review.directory() / "launches" / f"{'a' * 32}.json"
    assert session_review.read(launch)["status"] == "starting"

    transcript = _transcript("one", _claude("依頼", "user"))
    event = {"hook_event_name": "SessionStart", "session_id": "one", "transcript_path": str(transcript)}
    monkeypatch.delenv(session_review.LAUNCH_ENV)
    assert session_review.record(event, host="claude")
    monkeypatch.setattr(session_activity, "review_activity", lambda *_a, **_k: types.SimpleNamespace(has_activity=False))
    calls = []
    assert run_skill_batch.dispatch(_args(), lambda args: calls.append(args) or 3) == 3
    assert len(calls) == 1
