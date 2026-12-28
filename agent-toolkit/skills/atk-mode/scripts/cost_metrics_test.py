from __future__ import annotations

import argparse
import datetime
import errno
import json
import os
from pathlib import Path
from typing import Any

import pytest
import session_review_evidence
from agent_toolkit._atk import run_script
from agent_toolkit._common import display_time, record_metadata_scan
from agent_toolkit._git import command as git_command
from agent_toolkit._testing import git_repository, session_tree
from agent_toolkit._testing.launch_records_support import add_agent
from agent_toolkit._testing.session_evidence_support import agy_step, write_agy_log, write_jsonl
from cost_metrics import _root_sessions, _scan_sessions

_CHILD = "11111111-1111-4111-8111-111111111111"


def _claude(time: str, *, child: str | None = None) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = [
        {"timestamp": time, "type": "user", "message": {"role": "user", "content": "/process-wi"}},
        {
            "timestamp": time,
            "type": "assistant",
            "message": {
                "id": "message",
                "role": "assistant",
                "content": [],
                "usage": {
                    "input_tokens": 10,
                    "cache_creation_input_tokens": 20,
                    "cache_read_input_tokens": 30,
                    "output_tokens": 40,
                },
            },
        },
    ]
    entries.append(entries[-1])
    if child:
        entries.extend(
            [
                {
                    "timestamp": time,
                    "type": "assistant",
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "tool_use", "id": "start", "name": "mcp__agents_server__start", "input": {}}],
                    },
                },
                {
                    "timestamp": time,
                    "type": "user",
                    "message": {
                        "role": "user",
                        "content": [{"type": "tool_result", "tool_use_id": "start", "content": "完了"}],
                    },
                    "toolUseResult": {"session_id": child},
                },
            ]
        )
    return entries


def _codex(time: str, identity: str) -> list[dict[str, Any]]:
    usage = {
        "input_tokens": 100,
        "cached_input_tokens": 25,
        "output_tokens": 50,
        "reasoning_output_tokens": 30,
        "total_tokens": 150,
    }
    return [
        {"timestamp": time, "type": "session_meta", "payload": {"id": identity}},
        {
            "timestamp": time,
            "type": "event_msg",
            "payload": {"type": "token_count", "info": {"last_token_usage": usage, "total_token_usage": usage}},
        },
    ]


def _commit(repo: Path, time: str) -> None:
    git_repository.commit_all(repo, "試験データ", env={**os.environ, "GIT_AUTHOR_DATE": time, "GIT_COMMITTER_DATE": time})


@pytest.fixture(name="dataset")
def _dataset(tmp_path: Path) -> tuple[Path, Path, Path]:
    claude, codex = tmp_path / "任意のClaude記録", tmp_path / "任意のCodex記録"
    time = "2026-10-06T12:00:00+00:00"
    write_jsonl(claude / "project-a" / "parent.jsonl", _claude(time, child=_CHILD))
    write_jsonl(claude / "project-a" / "parent" / "subagents" / "agent-sub.jsonl", _claude(time))
    write_jsonl(codex / f"2026/10/06/rollout-child-{_CHILD}.jsonl", _codex(time, _CHILD))
    write_jsonl(codex / "2026/10/06/rollout-other.jsonl", _codex(time, "other"))
    repo = git_repository.init_repository(tmp_path / "notes")
    for target, kind in (
        ("adopted/same.md", "awi"),
        ("two/adopted/same.md", "awi"),
        ("adopted/question.md", "uwi"),
        ("rejected/no.md", "awi"),
    ):
        path = repo / target
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"---\ntype: '{kind}'\n---\n# 試験\n", encoding="utf-8")
    table = repo / "plans/ci/check.exec-review.tsv"
    table.parent.mkdir(parents=True)
    rows = [
        ["1", "exec-review", "場所", "指摘1", "要件", "修正", ""],
        ["5", "implementation-review", "場所", "指摘2", "詳細", "", "根拠あり"],
        ["9", "plan-conformance", "場所", "除外", "実装", "", "根拠あり"],
        ["8", "plan-review", "場所", "除外", "仕様", "", "根拠あり"],
        ["7", "independent", "場所", "除外", "実装", "", "根拠あり"],
    ]
    table.write_text(
        "".join("\t".join(json.dumps(cell, ensure_ascii=False) for cell in row) + "\n" for row in rows), encoding="utf-8"
    )
    (repo / "plans/empty.exec-review.tsv").write_text("", encoding="utf-8")
    _commit(repo, time)
    return claude, codex, repo


def _run(dataset: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str], *period: str) -> list[dict[str, Any]]:
    claude, codex, repo = dataset
    arguments = [
        "--claude-projects-dir",
        str(claude),
        "--codex-sessions-dir",
        str(codex),
        "--private-notes",
        str(repo),
        *period,
    ]
    assert run_script.dispatch(argparse.Namespace(script_name="cost-metrics", script_args=["--", *arguments])) == 0
    return [json.loads(line) for line in capsys.readouterr().out.splitlines()]


def test_claude_config_dir_selects_projects(dataset, monkeypatch, capsys):
    claude, codex, repo = dataset
    projects = claude.rename(claude.parent / "projects")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(projects.parent))
    args = ["--codex-sessions-dir", str(codex), "--private-notes", str(repo), "--since", "2026-10-05", "--until", "2026-10-12"]
    assert run_script.dispatch(argparse.Namespace(script_name="cost-metrics", script_args=args)) == 0
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert events[-1]["scan_roots"]["claude"] == str(projects)
    assert events[0]["root_session_count"]["process-wi"] == 1


def test_weekly_metrics(dataset: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str]) -> None:
    events = _run(dataset, capsys, "--since", "2026-10-05", "--until", "2026-10-13")
    first, second = [event for event in events if event["kind"] == "cost-metrics-week"]
    coverage = events[-1]
    assert [first["week"], second["week"]] == ["2026-10-05", "2026-10-12"]
    assert first["adopted_awi_count"] == 1
    assert first["root_session_count"] == {"all": 2, "process-wi": 1}
    assert first["tokens"]["all"]["total"] == {
        "input_tokens": 170,
        "cache_creation_input_tokens": 40,
        "cache_read_input_tokens": 110,
        "output_tokens": 180,
    }
    assert first["tokens_per_awi"]["process-wi"]["output_tokens"] == 130
    assert second["adopted_awi_count"] == 0
    assert second["tokens_per_awi"] == {"all": None, "process-wi": None}
    assert coverage["unresolved_delegate_count"] == 0
    assert "codex_archive" not in coverage["scan_roots"]
    automatic = _run(dataset, capsys, "--since", "2026-10-05")[0]
    fixed_until = first["first_pass"][0]["until"]
    for row in automatic["first_pass"]:
        assert datetime.datetime.fromisoformat(row["until"]) >= datetime.datetime.fromisoformat(fixed_until)
        row["until"] = fixed_until
    assert automatic == first


def test_tokens_match_stats_total(
    dataset: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    claude, codex, _ = dataset
    events = _run(dataset, capsys, "--since", "2026-10-05", "--until", "2026-10-12")
    codex_home = codex.parent / "codex-home"
    codex.rename(codex_home)
    sessions = codex_home / "sessions"
    sessions.mkdir()
    (codex_home / "2026").rename(sessions / "2026")
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    assert session_review_evidence.main([str(claude / "project-a/parent.jsonl"), "--stats"]) == 0
    total = next(
        json.loads(line)["tokens"] for line in capsys.readouterr().out.splitlines() if json.loads(line)["kind"] == "stats-total"
    )
    assert events[0]["tokens"]["process-wi"]["total"] == total


def test_session_usd_rows_use_reported_parent_and_priced_delegate(
    dataset: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    claude, codex, _ = dataset
    parent = _claude("2026-10-06T12:00:00Z", child=_CHILD)
    parent[0]["cwd"] = "/work"
    parent.append(session_tree.cost_state(14.5, "2026-10-06T12:00:00Z"))
    parent.extend(
        [
            {
                "type": "api-request-blob",
                "timestamp": "2026-10-06T12:02:00Z",
                "message": {
                    "id": "request-copy",
                    "model": "claude-opus-5-5",
                    "usage": {"input_tokens": 1000, "output_tokens": 100},
                },
            },
            {
                "type": "api-request-blob",
                "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "start", "content": "コピー"}]},
                "toolUseResult": {"session_id": "not-a-launched-session"},
            },
        ]
    )
    write_jsonl(claude / "project-a/parent.jsonl", parent)
    child_path = codex / f"2026/10/06/rollout-child-{_CHILD}.jsonl"
    child = _codex("2026-10-06T12:00:01Z", _CHILD)
    child.insert(1, {"type": "turn_context", "timestamp": "2026-10-06T12:00:01Z", "payload": {"model": "gpt-6-sol"}})
    write_jsonl(child_path, child)
    os.utime(child_path, (0, 0))
    events = _run(dataset, capsys, "--since", "2026-10-05", "--until", "2026-10-12")
    sessions = {event["session_id"]: event for event in events if event["kind"] == "cost-metrics-session"}
    assert set(sessions) == {"parent", "other"}
    assert sessions["parent"]["estimated_usd"] == pytest.approx(14.500655)
    assert sessions["parent"]["breakdown"]["claude_subagents"]["known_usd"] == 0
    assert sessions["parent"]["breakdown"]["delegates"]["known_usd"] == pytest.approx(0.000655)
    assert sessions["parent"]["cwd"] == "/work"
    assert not sessions["parent"]["incomplete"]
    assert sessions["other"]["estimated_usd"] is None
    assert sessions["other"]["unknown_responses"] == 1
    assert events[-1]["pricing"]["as_of"]
    assert events[-1]["pricing"]["sources"]
    assert events[-1]["pricing"]["formula"]


def test_coverage_reports_missing_weeks(dataset: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str]) -> None:
    claude, _, repo = dataset
    write_jsonl(claude / "project-b/missing.jsonl", _claude("2026-10-06T13:00:00Z", child="missing-child"))
    (claude / "project-b/broken.jsonl").write_bytes(b"\xff")
    (repo / "plans/broken.exec-review.tsv").write_text("不正な表", encoding="utf-8")
    _commit(repo, "2026-10-06T13:00:00Z")
    unsaved = Path.home() / ".claude/plans/current.exec-review.tsv"
    unsaved.parent.mkdir(parents=True, exist_ok=True)
    unsaved.write_text("", encoding="utf-8")
    old = claude / "project-b/old.jsonl"
    old.write_text("不正な旧記録", encoding="utf-8")
    os.utime(old, (0, 0))
    events = _run(dataset, capsys, "--since", "2026-09-28", "--until", "2026-10-12")
    assert events[0]["missing_token_records"] == {"claude": True, "codex": True}
    coverage = events[-1]
    assert coverage["by_runtime"]["claude"]["unreadable_record_count"] == 1
    assert coverage["unreadable_table_count"] == 1
    assert coverage["unsaved_table_count"] == 1
    assert coverage["unresolved_delegate_count"] == 1


def test_agy_delegate_keeps_runtime_coverage(
    dataset: tuple[Path, Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    claude, _, _ = dataset
    identity = "22222222-2222-4222-8222-222222222222"
    time = "2026-10-06T13:00:00Z"
    write_jsonl(claude / "project-b/agy-parent.jsonl", _claude(time, child=identity))
    state = tmp_path / "state"
    monkeypatch.setenv("XDG_STATE_HOME", str(state))
    write_agy_log(
        state,
        identity,
        [
            {
                "timestamp": time,
                **agy_step(1, "agent_response", "DONE", usage={"input_tokens": 3, "output_tokens": 4, "cache_read_tokens": 5}),
            }
        ],
    )
    events = _run(dataset, capsys, "--since", "2026-10-05", "--until", "2026-10-12")
    assert events[0]["tokens"]["all"]["by_runtime"]["agy"] == {
        "input_tokens": 3,
        "cache_creation_input_tokens": 0,
        "cache_read_input_tokens": 5,
        "output_tokens": 4,
    }
    assert events[-1]["by_runtime"]["agy"]["oldest_record_at"] == display_time.local_iso("2026-10-06T13:00:00+00:00")
    log = next(state.rglob(f"{identity}.jsonl"))
    log.write_bytes(b"\xff")
    failed = _run(dataset, capsys, "--since", "2026-10-05", "--until", "2026-10-12")[-1]
    assert failed["by_runtime"]["agy"]["unreadable_record_count"] == 1
    assert failed["unresolved_delegate_count"] == 1


def test_adoption_counts_rename_into_adopted(dataset: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str]) -> None:
    _, _, repo = dataset
    source = repo / "pending/moved.md"
    source.parent.mkdir(parents=True)
    source.write_text("---\ntype: awi\n---\n# 採用の移動\n", encoding="utf-8")
    _commit(repo, "2026-10-06T13:00:00Z")
    source.rename(repo / "adopted/moved.md")
    for name, extra in {
        "origin": "depends_on: [topic.md]",
        "topic": "source: implement\nmerge_branch: bundle",
        "solo": "source: implement\nmerge_branch: solo",
    }.items():
        (repo / f"adopted/{name}.md").write_text(f"---\ntype: awi\n{extra}\n---\n# 採用\n", encoding="utf-8")
    _commit(repo, "2026-10-07T13:00:00Z")
    week = _run(dataset, capsys, "--since", "2026-10-05", "--until", "2026-10-12")[0]
    assert week["adopted_awi_count"] == 4


def test_bundle_adopted_before_its_origin_is_not_counted(
    dataset: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    _, _, repo = dataset
    counts = []
    for origin_state in ("pending", "adopted"):
        (repo / origin_state).mkdir(exist_ok=True)
        (repo / f"{origin_state}/origin.md").write_text("---\ntype: awi\ndepends_on: [topic.md]\n---\n# 元\n", encoding="utf-8")
        if origin_state == "pending":
            (repo / "adopted/topic.md").write_text(
                "---\ntype: awi\nsource: implement\nmerge_branch: bundle\n---\n# 代表\n", encoding="utf-8"
            )
            _commit(repo, "2026-10-07T13:00:00Z")
        else:
            (repo / "pending/origin.md").unlink()
            _commit(repo, "2026-10-13T13:00:00Z")
        counts.append(_run(dataset, capsys, "--since", "2026-10-05", "--until", "2026-10-12")[0]["adopted_awi_count"])
    assert counts[1] == counts[0] - 1


def test_current_adoption_ignores_migration_and_body_edits(
    dataset: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    _, _, repo = dataset
    path = repo / "2026/10/20261007-120000-001.md"
    path.parent.mkdir(parents=True)
    path.write_text("---\ntype: awi\nstate: inbox\n---\n# 変更\n", encoding="utf-8")
    question = path.with_name("20261007-120000-002.md")
    question.write_text("---\ntype: uwi\nstate: inbox\n---\n質問\n", encoding="utf-8")
    _commit(repo, "2026-10-07T12:00:00Z")
    for item in (path, question):
        item.write_text(item.read_text(encoding="utf-8").replace("state: inbox", "state: adopted"), encoding="utf-8")
    _commit(repo, "2026-10-08T12:00:00Z")
    legacy = repo / "adopted/same.md"
    moved = path.with_name("same.md")
    legacy.rename(moved)
    moved.write_text("---\ntype: awi\nstate: adopted\n---\n# 移設\n", encoding="utf-8")
    _commit(repo, "2026-10-13T12:00:00Z")
    path.write_text(path.read_text(encoding="utf-8") + "本文の変更\n", encoding="utf-8")
    _commit(repo, "2026-10-14T12:00:00Z")
    first, second = [
        event
        for event in _run(dataset, capsys, "--since", "2026-10-05", "--until", "2026-10-19")
        if event["kind"] == "cost-metrics-week"
    ][:2]
    assert first["adopted_awi_count"] == 2
    assert second["adopted_awi_count"] == 0
    assert second["tokens_per_awi"] == {"all": None, "process-wi": None}


@pytest.mark.parametrize("period", [("--since", "不正"), ("--since", "2026-10-13", "--until", "2026-10-05")])
def test_invalid_period_has_next_action(period: tuple[str, ...], capsys: pytest.CaptureFixture[str]) -> None:
    assert run_script.dispatch(argparse.Namespace(script_name="cost-metrics", script_args=["--", *period])) == 2
    error = json.loads(capsys.readouterr().out)
    assert error["kind"] == "error"
    assert "次の操作" in error["next_action"]


def test_weekly_hook_notices_follow_root_week(dataset: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str]) -> None:
    claude, codex, _ = dataset
    body = '<atk-auto source="response-language" kind="block">英語主体と判定</atk-auto>'
    child = codex / f"2026/10/06/rollout-child-{_CHILD}.jsonl"
    entries = _codex("2026-10-14T12:00:00+00:00", _CHILD)
    entries.append(
        {
            "timestamp": "2026-10-14T12:00:00+00:00",
            "type": "response_item",
            "payload": {
                "type": "custom_tool_call_output",
                "call_id": "blocked",
                "output": [
                    {"type": "input_text", "text": f"Script error:\nCommand blocked by PreToolUse hook: {body}"},
                ],
            },
        }
    )
    write_jsonl(child, entries)
    parent = claude / "project-a" / "parent.jsonl"
    entries = _claude("2026-10-06T12:00:00+00:00", child=_CHILD)
    entries.append(
        {
            "timestamp": "2026-10-06T12:00:00+00:00",
            "type": "user",
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "blocked",
                        "is_error": True,
                        "content": f"<tool_use_error>{body}</tool_use_error>",
                    },
                ],
            },
        }
    )
    write_jsonl(parent, entries)
    events = _run(dataset, capsys, "--since", "2026-10-05", "--until", "2026-10-13")
    notices = [event for event in events if event["kind"] == "cost-metrics-hook-notice"]
    assert [(event["week"], event["runtime"], event["hook"], event["tag"], event["count"]) for event in notices] == [
        ("2026-10-05", "claude", "response-language", "block", 1),
        ("2026-10-05", "codex", "response-language", "block", 1),
    ]


def test_history_ignores_non_wi_yaml_and_keeps_prior_adoption(
    dataset: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    _, _, repo = dataset
    legacy = repo / "feedback/inbox/20260616-212930-001.md"
    legacy.parent.mkdir(parents=True)
    legacy.write_text("---\ncreated: 2026-06-16\ntarget: `write-plan`\n---\n旧feedback\n", encoding="utf-8")
    adopted = repo / "adopted/same.md"
    adopted.write_text(adopted.read_text(encoding="utf-8") + "本文更新\n", encoding="utf-8")
    _commit(repo, "2026-10-13T12:00:00Z")
    events = _run(dataset, capsys, "--since", "2026-10-12", "--until", "2026-10-19")
    assert events[0]["adopted_awi_count"] == 0
    assert events[-1]["kind"] == "cost-metrics-coverage"


def test_wi_history_is_read_in_one_git_process(
    dataset: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, _, repo = dataset
    folder = repo / "2026/10"
    folder.mkdir(parents=True)
    for state, time in (("inbox", "2026-10-06T13:00:00Z"), ("adopted", "2026-10-13T12:00:00Z")):
        for number in range(5):
            (folder / f"20261006-120000-00{number}.md").write_text(
                f"---\ntype: awi\nstate: {state}\n---\n# 日本語の題名\n", encoding="utf-8"
            )
        _commit(repo, time)
    calls: list[str] = []
    original = git_command.run

    def run(arguments: Any, *args: Any, **kwargs: Any) -> Any:
        calls.append(next(item for item in arguments if item in {"show", "cat-file", "log"}))
        return original(arguments, *args, **kwargs)

    monkeypatch.setattr(git_command, "run", run)
    week = _run(dataset, capsys, "--since", "2026-10-12", "--until", "2026-10-19")[0]
    assert week["adopted_awi_count"] == 5
    assert calls == ["log", "cat-file"]


def test_history_outlasts_default_query_limit_and_reports_timeout(
    dataset: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    claude, codex, repo = dataset
    limits: list[float | None] = []
    original = git_command.run

    def run(_arguments: Any, cwd: Any = None, *, timeout: float | None = None, **_kwargs: Any) -> Any:
        limits.append(timeout)
        return original(["-c", "alias.stall=!sleep 30", "stall"], cwd=cwd, capture_output=True, text=True, timeout=0.2)

    monkeypatch.setattr(git_command, "run", run)
    options = ["--since", "2026-10-12", "--claude-projects-dir", str(claude), "--codex-sessions-dir", str(codex)]
    script = argparse.Namespace(script_name="cost-metrics", script_args=["--", *options, "--private-notes", str(repo)])
    assert run_script.dispatch(script) == 2
    event = json.loads(capsys.readouterr().out)
    assert event["kind"] == "error"
    assert "時間上限" in event["text"] and str(repo) in event["text"]
    assert "負荷" in event["next_action"]
    assert limits[0] is not None and limits[0] > git_command.LOCAL_QUERY_TIMEOUT_SECONDS


def test_history_git_failure_reports_reason(
    dataset: tuple[Path, Path, Path], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    claude, codex, _ = dataset
    outside = tmp_path / "outside"
    outside.mkdir()
    options = ["--since", "2026-10-12", "--claude-projects-dir", str(claude), "--codex-sessions-dir", str(codex)]
    script = argparse.Namespace(script_name="cost-metrics", script_args=["--", *options, "--private-notes", str(outside)])
    assert run_script.dispatch(script) == 2
    assert "not a git repository" in json.loads(capsys.readouterr().out)["text"]


@pytest.mark.parametrize("invalid", ["type: awi\nstate: `adopted`", "type: awi\nstate: broken"])
def test_history_invalid_wi_identifies_path_and_commit(
    dataset: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str], invalid: str
) -> None:
    claude, codex, repo = dataset
    relative = "2026/10/20261013-120000-001.md"
    path = repo / relative
    path.parent.mkdir(parents=True)
    path.write_text(f"---\n{invalid}\n---\nAWI\n", encoding="utf-8")
    _commit(repo, "2026-10-13T12:00:00Z")
    arguments = [
        "--",
        "--since",
        "2026-10-12",
        "--until",
        "2026-10-19",
        "--claude-projects-dir",
        str(claude),
        "--codex-sessions-dir",
        str(codex),
        "--private-notes",
        str(repo),
    ]
    assert run_script.dispatch(argparse.Namespace(script_name="cost-metrics", script_args=arguments)) == 2
    event = json.loads(capsys.readouterr().out)
    assert event["kind"] == "error"
    assert relative in event["text"]
    commit = git_repository.run_git(repo, "rev-parse", "HEAD").stdout.strip()
    assert f"commit={commit}" in event["text"]


@pytest.mark.parametrize("child_time", ["2026-10-06T12:00:00Z", "2026-09-01T12:00:00Z"])
@pytest.mark.parametrize("reuse_metadata", [False, True])
def test_child_of_a_parent_before_the_period_is_counted_once(
    dataset: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str], child_time: str, reuse_metadata: bool
) -> None:
    claude, codex, _ = dataset
    parent = claude / "project-a/parent.jsonl"
    write_jsonl(parent, _claude("2026-09-01T12:00:00Z", child=_CHILD))
    os.utime(parent, (0, 0))
    write_jsonl(codex / f"2026/10/06/rollout-child-{_CHILD}.jsonl", _codex(child_time, _CHILD))
    since = datetime.datetime(2026, 10, 5, tzinfo=datetime.UTC)

    sessions, candidates, coverage = _scan_sessions({"claude": claude, "codex": codex}, since, reuse_metadata=reuse_metadata)
    assert {session.item.record_id for session in _root_sessions(sessions)} == {"codex:other", f"codex:{_CHILD}"}
    assert "parent" in candidates and _CHILD in candidates
    assert all(not session.item.records for session in sessions)
    assert coverage["by_runtime"]["claude"]["oldest_record_at"] == display_time.local_iso("2026-10-06T12:00:00+00:00")
    assert coverage["by_runtime"]["claude"]["unreadable_record_count"] == 0
    events = _run(dataset, capsys, "--since", since.isoformat(), "--until", "2026-10-12T00:00:00Z")
    week = next(event for event in events if event["kind"] == "cost-metrics-week")
    counted = [_CHILD, "other"] if child_time.startswith("2026-10") else ["other"]
    assert week["root_session_count"] == {"all": len(counted), "process-wi": 0}
    assert week["tokens"]["all"]["total"] == {
        "input_tokens": 75 * len(counted),
        "cache_creation_input_tokens": 0,
        "cache_read_input_tokens": 25 * len(counted),
        "output_tokens": 50 * len(counted),
    }
    assert [event["session_id"] for event in events if event["kind"] == "cost-metrics-session"] == counted
    assert events[-1]["unresolved_delegate_count"] == 0


@pytest.mark.parametrize(
    ("parent_time", "roots"),
    [
        ("2026-10-06T11:00:00Z", ["other", "parent"]),
        ("2026-09-01T12:00:00Z", [_CHILD, "other"]),
        (None, [_CHILD, "other"]),
    ],
    ids=["within", "before", "absent"],
)
def test_agent_cost_is_counted_once_wherever_its_parent_started(
    dataset: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str], parent_time: str | None, roots: list[str]
) -> None:
    claude, codex, _ = dataset
    (claude / "project-a/parent/subagents/agent-sub.jsonl").unlink()
    if parent_time is None:
        (claude / "project-a/parent.jsonl").unlink()
    else:
        write_jsonl(claude / "project-a/parent.jsonl", _claude(parent_time))
    write_jsonl(claude / "project-a/grandchild.jsonl", _claude("2026-10-06T13:00:00Z"))
    add_agent(None, "a2-child", "2026-10-06T21:00:00+09:00", _CHILD, launcher="parent")
    add_agent(None, "a2-grandchild", "2026-10-06T22:00:00+09:00", "grandchild", launcher=_CHILD, parent_id="a2-child")
    events = _run(dataset, capsys, "--since", "2026-10-05", "--until", "2026-10-12")
    assert sorted(event["session_id"] for event in events if event["kind"] == "cost-metrics-session") == roots
    within = parent_time is not None and parent_time.startswith("2026-10")
    assert events[0]["tokens"]["all"]["by_runtime"]["codex"]["output_tokens"] == 100
    assert events[0]["tokens"]["all"]["by_runtime"]["claude"]["output_tokens"] == (80 if within else 40)
    assert events[-1]["unresolved_delegate_count"] == 0


def test_child_of_an_older_agent_taken_over_within_the_period_is_counted_once(
    dataset: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    claude, _, _ = dataset
    write_jsonl(claude / "project-a/new-owner.jsonl", _claude("2026-10-07T12:00:00Z"))
    write_jsonl(claude / "project-a/old-agent.jsonl", _claude("2026-10-04T12:00:00Z"))
    write_jsonl(claude / "project-a/grandchild.jsonl", _claude("2026-10-06T12:00:00Z"))
    add_agent(None, "a2-old", "2026-10-04T21:00:00+09:00", "old-agent", launcher="new-owner")
    add_agent(None, "a2-grandchild", "2026-10-06T21:00:00+09:00", "grandchild", launcher="old-agent", parent_id="a2-old")
    events = _run(dataset, capsys, "--since", "2026-10-05", "--until", "2026-10-12")
    roots = {event["session_id"] for event in events if event["kind"] == "cost-metrics-session"}
    assert roots == {"parent", "other", "new-owner"}


def test_cached_ci_scan_recovers_records_without_stat_changes(dataset, monkeypatch) -> None:
    claude, codex, _ = dataset
    parent = claude / "project-a/parent.jsonl"
    current = codex / "2026/10/06/rollout-other.jsonl"
    write_jsonl(parent, _claude("2026-09-01T12:00:00Z", child=_CHILD))
    os.utime(parent, (0, 0))
    write_jsonl(claude / "project-a/owner.jsonl", _claude("2026-10-06T12:00:00Z", child="parent"))
    settled = datetime.datetime(2026, 10, 6, tzinfo=datetime.UTC).timestamp()
    for path in [*claude.rglob("*.jsonl"), *codex.rglob("*.jsonl")]:
        if path != parent:
            os.utime(path, (settled, settled))
    broken = {parent, current}
    reads: list[Path] = []
    original_open = Path.open

    def open_record(path: Path, *args, **kwargs):
        if path.suffix == ".jsonl":
            reads.append(path)
        if path in broken:
            raise OSError(errno.EIO, "一時的な読取失敗")
        return original_open(path, *args, **kwargs)

    since = datetime.datetime(2026, 10, 5, tzinfo=datetime.UTC)
    roots = {"claude": claude, "codex": codex}
    monkeypatch.setattr(Path, "open", open_record)
    sessions, _, coverage = _scan_sessions(roots, since, reuse_metadata=True)
    assert [session.item.record_id for session in _root_sessions(sessions)] == ["claude:owner", f"codex:{_CHILD}"]
    assert coverage["by_runtime"]["codex"]["unreadable_record_count"] == 1
    reads.clear()
    broken.clear()

    recovered = _scan_sessions(roots, since, reuse_metadata=True)
    assert set(reads) == {parent, current}
    ancestors = {session.identity: session.ancestors for session in recovered[0]}
    assert ancestors[_CHILD] == {"parent", "owner"} and ancestors["other"] == frozenset()
    assert recovered == _scan_sessions(roots, since)


def _count_scans(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    scanned: list[str] = []
    scan = record_metadata_scan._scan_record_metadata

    def counting(path: Path) -> record_metadata_scan._RecordMetadata:
        scanned.append(path.stem)
        return scan(path)

    monkeypatch.setattr(record_metadata_scan, "_scan_record_metadata", counting)
    return scanned


@pytest.mark.parametrize("reuse_metadata", [False, True])
def test_older_records_are_read_only_when_a_conversation_within_the_period_leads_to_them(
    dataset: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch, reuse_metadata: bool
) -> None:
    claude, codex, _ = dataset
    project = claude / "project-a"
    write_jsonl(project / "parent.jsonl", _claude("2026-10-07T12:00:00Z", child="old-first"))
    for name, child in (("old-first", "old-second"), ("old-second", _CHILD), ("old-unrelated", "missing")):
        write_jsonl(project / f"{name}.jsonl", _claude("2026-09-01T12:00:00Z", child=child))
        os.utime(project / f"{name}.jsonl", (0, 0))
    scanned = _count_scans(monkeypatch)
    since = datetime.datetime(2026, 10, 5, tzinfo=datetime.UTC)
    sessions, candidates, _ = _scan_sessions({"claude": claude, "codex": codex}, since, reuse_metadata=reuse_metadata)
    assert {session.item.record_id for session in _root_sessions(sessions)} == {"claude:parent", "codex:other"}
    assert {name for name in scanned if name.startswith("old-")} == {"old-first", "old-second"}
    assert "old-unrelated" in candidates


def test_shorter_period_keeps_the_index_of_older_records(
    dataset: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    claude, codex, _ = dataset
    write_jsonl(claude / "project-a/old.jsonl", _claude("2026-09-01T12:00:00Z"))
    written = datetime.datetime(2026, 10, 6, 13, tzinfo=datetime.UTC).timestamp()
    for path in [*claude.rglob("*.jsonl"), *codex.rglob("*.jsonl")]:
        os.utime(path, (0, 0) if path.stem == "old" else (written, written))
    roots = {"claude": claude, "codex": codex}
    whole = datetime.datetime(1970, 1, 1, tzinfo=datetime.UTC)
    first = _scan_sessions(roots, whole, reuse_metadata=True)
    scanned = _count_scans(monkeypatch)
    _scan_sessions(roots, datetime.datetime(2026, 10, 5, tzinfo=datetime.UTC), reuse_metadata=True)
    assert _scan_sessions(roots, whole, reuse_metadata=True) == first
    assert not scanned


def test_repeated_weekly_metrics_reuse_record_index(
    dataset: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    claude, codex, _ = dataset
    settled = datetime.datetime(2026, 10, 6, 13, tzinfo=datetime.UTC).timestamp()
    for path in [*claude.rglob("*.jsonl"), *codex.rglob("*.jsonl")]:
        os.utime(path, (settled, settled))
    period = ("--since", "2026-10-05", "--until", "2026-10-13")
    first = _run(dataset, capsys, *period)

    def unexpected(path: Path) -> None:
        raise AssertionError(f"変わらない記録を解析し直した: {path}")

    monkeypatch.setattr(record_metadata_scan, "_scan_record_metadata", unexpected)
    assert _run(dataset, capsys, *period) == first


def test_missing_results_flow_to_week_output(dataset: Any, capsys: pytest.CaptureFixture[str]) -> None:
    rows = _run(dataset, capsys, "--since", "2026-10-05", "--until", "2026-10-12")
    quality = [item for row in rows if row.get("kind") == "cost-metrics-week" for item in row["first_pass"]]
    assert quality
    assert {row["stage"] for row in quality} == {"review", "final-verification"}
    assert all(row["unknown_count"] > 0 and row["observed_count"] == 0 for row in quality)


def test_default_codex_roots_count_archived_delegate(
    dataset: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    claude, codex, notes = dataset
    monkeypatch.setenv("CODEX_HOME", str(codex))
    archive = codex / "archived_sessions"
    archive.mkdir()
    child = next(codex.glob("2026/10/06/rollout-child-*.jsonl"))
    child.rename(archive / child.name)
    arguments = [
        "--",
        "--since",
        "2026-10-05",
        "--until",
        "2026-10-12",
        "--claude-projects-dir",
        str(claude),
        "--private-notes",
        str(notes),
    ]
    assert run_script.dispatch(argparse.Namespace(script_name="cost-metrics", script_args=arguments)) == 0
    rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert rows[-1]["unresolved_delegate_count"] == 0
    assert rows[-1]["by_runtime"]["codex"]["oldest_record_at"] is not None
    assert rows[-1]["scan_roots"]["codex"] == str((codex / "sessions").resolve())
    assert rows[-1]["scan_roots"]["codex_archive"] == str(archive.resolve())
