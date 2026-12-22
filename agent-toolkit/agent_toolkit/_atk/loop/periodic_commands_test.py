"""定期の仕事ごとに、処置の対象がある時だけ出力を渡すことの試験。  pyfltr: allow-comment

`atk`の子の呼び出しは偽物で置き換え、Gitと記録のファイルは一時ディレクトリの実物を使う。
"""

from __future__ import annotations

import datetime
import json
import os
import pathlib
import subprocess
import types
from collections.abc import Callable, Sequence
from os import getpid
from typing import Any, cast

import pytest

from agent_toolkit._atk import config_settings, git_sync_lock, place
from agent_toolkit._atk.environment import is_agent_environment
from agent_toolkit._atk.git_sync_lock import repo_lock
from agent_toolkit._atk.loop import (
    boot_state,
    children,
    dotfiles_update,
    periodic,
    periodic_commands,
    publication_scope,
    report_history,
    snapshot,
    state_file,
)
from agent_toolkit._atk.serve import entry_index
from agent_toolkit._atk.wi import lease, listing_candidates
from agent_toolkit._atk.wi import sync as wi_sync
from agent_toolkit._atk.wi.alerts_test import _prepare_alert_submission, _saved_awis_by_heading
from agent_toolkit._common import inherited_venv, session_registry, state_paths, storage_locations
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.agents_server_commands_support import _write_root_sessions
from agent_toolkit._testing.atk_support import _write_awi_file
from agent_toolkit._testing.process_loop_snapshot_support import git, init_notes, write_wi
from agent_toolkit._testing.wi_entry_files import with_observation

NOW = 1_797_552_000.0
SINCE = NOW - periodic.INTERVAL_SECONDS
_REAL_ATK = children.atk
_REAL_SHORTFALL = snapshot.shortfall_lines
REPO = "github.com/example/app"


class _Atk:
    """`children.atk`の偽物。引数の先頭が一致する応答を返し、決めていない操作は試験を失敗させる。  pyfltr: allow-comment"""

    def __init__(self) -> None:
        self.responses: dict[tuple[str, ...], tuple[int, str]] = {}
        self.calls: list[list[str]] = []

    def reply(self, command: str, output: Any, code: int = 0) -> None:
        text = output if isinstance(output, str) else json.dumps(output, ensure_ascii=False)
        self.responses[tuple(command.split())] = (code, text)

    def __call__(self, args: Sequence[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(args))
        code, text = next(value for key, value in self.responses.items() if tuple(args[: len(key)]) == key)
        return subprocess.CompletedProcess(list(args), code, text, "")


@pytest.fixture(name="atk")
def _atk(monkeypatch: pytest.MonkeyPatch) -> _Atk:
    fake = _Atk()
    monkeypatch.setattr(children, "atk", fake)
    return fake


@pytest.fixture(name="context")
def _context(tmp_path: pathlib.Path) -> periodic_commands.Context:
    directory = tmp_path / "process-loop" / "supervisor"
    (directory / "commands").mkdir(parents=True)
    return periodic_commands.Context(directory, "sup", SINCE, NOW, tmp_path / "private-notes")


@pytest.fixture(name="worktree")
def _worktree(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    """公開先と一致した`develop`を持つ、巡回の対象の作業ツリー。  pyfltr: allow-comment"""
    remote, worktree = tmp_path / "remote.git", tmp_path / "app"
    remote.mkdir()
    worktree.mkdir()
    git(remote, "init", "--bare")
    git(worktree, "init", "-b", "develop")
    git(worktree, "commit", "--allow-empty", "-m", "first")
    git(worktree, "remote", "add", "origin", str(remote))
    date = {"GIT_COMMITTER_DATE": f"@{int(SINCE) - 60}"}
    git(worktree, "push", "-u", "origin", "develop", env=date)
    item = {"process_loop": True, "path": str(worktree), "branches": ["develop"], "default_branch": "develop", "edit": "allow"}
    monkeypatch.setattr(config_settings, "repository_settings", lambda **_kwargs: {REPO: item})
    return worktree


def test_an_unexpected_failure_is_handed_over(context: periodic_commands.Context, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(_context: periodic_commands.Context) -> Any:
        raise subprocess.TimeoutExpired("atk", 180)

    monkeypatch.setitem(periodic_commands.COMMANDS, "queue", broken)
    result = periodic_commands.execute("queue", context)
    assert result.handoff and "TimeoutExpired" in result.text


@pytest.mark.parametrize(
    ("update", "handoff"),
    [
        (dotfiles_update.UpdateResult("up_to_date", candidate="a" * 40), False),
        (dotfiles_update.UpdateResult("no_candidate", selection="no_candidate"), False),
        (dotfiles_update.UpdateResult("no_candidate", selection="error"), True),
        (dotfiles_update.UpdateResult("updated", candidate="a" * 40, versions="match"), False),
        (dotfiles_update.UpdateResult("updated", candidate="a" * 40, versions="mismatch"), True),
        (dotfiles_update.UpdateResult("failed", candidate="a" * 40, reason="終了1"), True),
    ],
    ids=lambda value: value if isinstance(value, bool) else f"{value.status}-{value.selection or value.versions}",
)
def test_dotfiles_update(
    context: periodic_commands.Context,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    update: dotfiles_update.UpdateResult,
    handoff: bool,
) -> None:
    (tmp_path / "dotfiles" / ".git").mkdir(parents=True)
    monkeypatch.setattr(storage_locations, "home", lambda: tmp_path)
    attempts: list[set[str]] = []

    def apply_update(_repo: pathlib.Path, *, attempted: set[str]) -> dotfiles_update.UpdateResult:
        attempts.append(attempted)
        return update

    monkeypatch.setattr(dotfiles_update, "apply_update", apply_update)
    assert periodic_commands.execute("dotfiles-update", context).handoff is handoff
    periodic_commands.execute("dotfiles-update", context)
    again = {"a" * 40} if update.versions == "mismatch" else set()
    assert attempts == [set(), again], "不一致が残る候補の更新と再起動を繰り返さない"


@pytest.mark.parametrize(
    ("count", "code", "handoff", "urgent"), [(0, 0, False, False), (2, 0, True, True), (0, 1, True, False), (1, 1, True, True)]
)
def test_alerts(context: periodic_commands.Context, atk: _Atk, count: int, code: int, handoff: bool, urgent: bool) -> None:
    atk.reply("wi check-alerts --configured-repos", f"成功: CI失敗監視: 対象={REPO} AWI投入={count}件", code)
    result = periodic_commands.execute("alerts", context)
    assert (result.handoff, result.urgent) == (handoff, urgent)


def _publication(atk: _Atk, *, publisher: str | None = None, lanes: str = "") -> None:
    sessions = [] if publisher is None else [{"status": publisher, "label": "publication: dotfiles"}]
    atk.reply("agents list --json", {"sessions": sessions})
    atk.reply("lane delete --list", lanes)


def test_publication_is_quiet_when_nothing_is_left(
    context: periodic_commands.Context, atk: _Atk, worktree: pathlib.Path
) -> None:
    del worktree
    rows = [{"delete_action": "retained", "worker_running": True}, {"delete_action": "recovered_absent"}]
    _publication(atk, lanes="\n".join(json.dumps(row) for row in rows))
    assert not periodic_commands.execute("publication", context).handoff


@pytest.mark.parametrize(("publisher", "handoff"), [(None, True), ("completed", True), ("running", False)])
def test_publication_hands_over_unpublished_commits_without_a_publisher(
    context: periodic_commands.Context, atk: _Atk, worktree: pathlib.Path, publisher: str | None, handoff: bool
) -> None:
    git(worktree, "commit", "--allow-empty", "-m", "second")
    _publication(atk, publisher=publisher)
    result = periodic_commands.execute("publication", context)
    assert result.handoff is handoff and (f"{REPO}:develop 1件" in result.text) is handoff


def test_the_agents_child_output_shows_the_running_publisher(
    context: periodic_commands.Context, atk: _Atk, worktree: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """スーパーバイザーの子の環境で、実際の`atk agents list`の出力から担当を読む。  pyfltr: allow-comment"""
    session = {"session_id": "publisher-1", "status": "running", "label": "publication: dotfiles", "result_available": False}
    _write_root_sessions(state_paths.state_dir(), "sup", [session])
    git(worktree, "commit", "--allow-empty", "-m", "second")
    _publication(atk)

    def run(args: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert not is_agent_environment(children.environment("sup"))
        return (_REAL_ATK if args[0] == "agents" else atk)(args, **kwargs)

    monkeypatch.setattr(children, "atk", run)
    result = periodic_commands.execute("publication", context)
    assert not result.handoff, result.text
    assert any("publisher-1" in line for line in boot_state._agents("sup", set()))  # noqa: SLF001


def test_publication_hands_over_an_unfinished_reflection(
    context: periodic_commands.Context, atk: _Atk, worktree: pathlib.Path
) -> None:
    del worktree
    pending = context.directory.parent / "publications" / "dotfiles" / "pending.md"
    pending.parent.mkdir(parents=True)
    pending.write_text("反映待ち", encoding="utf-8")
    assert list(boot_state.publications(context.directory.parent))
    _publication(atk)
    result = periodic_commands.execute("publication", context)
    assert result.handoff and "反映待ち" in result.text


@pytest.mark.parametrize(
    ("lanes", "code"),
    [
        ('{"delete_action": "removable"}', 0),
        ('{"delete_action": "retained", "worker_running": false}', 0),
        ('{"delete_action": "retained", "worker_running": false, "can_recover": true}', 0),
        ("", 1),
        ("読めない", 0),
    ],
    ids=["removable", "worker-ended", "recoverable", "failed", "broken"],
)
def test_publication_hands_over_lanes_that_are_left_or_unreadable(
    context: periodic_commands.Context, atk: _Atk, worktree: pathlib.Path, lanes: str, code: int
) -> None:
    del worktree
    _publication(atk)
    atk.reply("lane delete --list", lanes, code)
    assert periodic_commands.execute("publication", context).handoff


def _entry(name: str, **metadata: Any) -> entry_index.IndexedEntry:
    row = types.SimpleNamespace(
        text=metadata.pop("text", ""), state=metadata.pop("state", "inbox"), metadata=metadata, path=pathlib.Path(name)
    )
    return cast(entry_index.IndexedEntry, row)


def _startable(count: int) -> dict[str, Any]:
    return {
        "divisions": {listing_candidates.UNASSIGNED: count, listing_candidates.TOGETHER: 0},
        "line": f"{REPO}: 未割当{count}件",
    }


def _status_row(target: str, waiting: int, used: int, limit: int) -> dict[str, Any]:
    """`atk status --json`の対象ごとの行。区分とレーン数だけを持たせる。  pyfltr: allow-comment"""
    return {"target": target, "divisions": {listing_candidates.UNASSIGNED: waiting}, "lanes": {"used": used, "limit": limit}}


class _Queue:
    """`queue`が照会する既存の関数の結果。既定は対象が1件もない。  pyfltr: allow-comment"""

    def __init__(self, atk: _Atk, monkeypatch: pytest.MonkeyPatch) -> None:
        self.status: dict[str, Any] = {"attention": [], "unconfirmed": [], "repositories": []}
        self.entries: list[entry_index.IndexedEntry] = []
        self.readable = True
        self.queue: dict[str, Any] = {"repositories": [_startable(1)], "unassigned": {"回答済みUWI": {"count": 0}}, "high": {}}
        self.shortfall: list[str] = []
        self.reports = 0
        self.atk = atk
        monkeypatch.setattr(snapshot, "scan_entries", lambda _notes: self.entries if self.readable else None)
        monkeypatch.setattr(snapshot, "scan_queue", lambda *_args, **_kwargs: self.queue)
        monkeypatch.setattr(snapshot, "shortfall_lines", lambda *_args, **_kwargs: self.shortfall)
        monkeypatch.setattr(snapshot, "queue_lines", lambda *_args: ["未割当の内訳"])

    def run(self, context: periodic_commands.Context, *, reconcile: int = 0) -> Any:
        self.atk.reply("wi reconcile-remote", "", reconcile)
        self.atk.reply("status --pull --json", self.status)
        self.atk.reply("review-audit pending", {"counts": {"copilot": self.reports, "dependabot": 0}})
        return periodic_commands.execute("queue", context)


@pytest.fixture(name="queue")
def _queue(atk: _Atk, worktree: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> _Queue:
    del worktree
    return _Queue(atk, monkeypatch)


def _iso(stamp: float) -> str:
    return datetime.datetime.fromtimestamp(stamp, datetime.UTC).isoformat()


def test_queue_is_quiet_when_nothing_needs_a_decision(context: periodic_commands.Context, queue: _Queue, atk: _Atk) -> None:
    queue.status["attention"] = [{"kind": "publication_pending"}]
    queue.status["repositories"] = [_status_row(REPO, 3, 3, 3)]
    queue.entries = [
        _entry("held.md", state="hold", cooldown_until=_iso(SINCE + 60)),
        _entry("seen.md", cooldown_until=_iso(SINCE - 60)),
        _entry("founded.md", cooldown_until=_iso(NOW + 600), cooldown_reason="外部の回復を待つ"),
    ]
    assert not queue.run(context).handoff
    assert atk.calls[0] == ["wi", "reconcile-remote"]
    assert not any(call[0] == "review-audit" for call in atk.calls), "着手できる候補があれば照会しない"
    queue.queue["repositories"] = [_startable(0)]
    assert not queue.run(context).handoff
    assert ["review-audit", "pending", "--repo=example/app"] in atk.calls


_QUEUE_CASES: dict[str, Callable[[_Queue], None]] = {
    "要対応": lambda queue: queue.status["attention"].append({"kind": "lane_underfilled"}),
    "未確認": lambda queue: queue.status["unconfirmed"].append({"kind": "sessions"}),
    "回答済みUWI": lambda queue: queue.queue["unassigned"]["回答済みUWI"].update(count=1),
    "期限を迎えた項目": lambda queue: queue.entries.append(_entry("due.md", cooldown_until=_iso(SINCE + 60))),
    "根拠のない冷却期限": lambda queue: queue.entries.append(_entry("cool.md", cooldown_until=_iso(NOW + 60))),
    "処理量の不足": lambda queue: queue.shortfall.append("  - 処理量: 3時間で10件"),
    "読めない": lambda queue: setattr(queue, "readable", False),
    "CopilotとDependabot": lambda queue: (queue.queue.update(repositories=[_startable(0)]), setattr(queue, "reports", 2))[0],
}


def test_queue_leaves_a_few_waiting_wis_to_the_running_lanes(context: periodic_commands.Context, queue: _Queue) -> None:
    """空きレーンがあっても、`lane_capacity_idle`の指摘が無ければオーケストレーターを起こさない。  pyfltr: allow-comment"""
    queue.status["repositories"].append(_status_row(REPO, 3, 2, 3))
    result = queue.run(context)
    assert not result.handoff
    assert result.queue_counts is not None
    assert {key: result.queue_counts[key] for key in ("使用中", "上限", "未割当")} == {"使用中": 2, "上限": 3, "未割当": 3}


def test_queue_keeps_capacity_and_waiting_together_per_branch(context: periodic_commands.Context, queue: _Queue) -> None:
    from agent_toolkit._atk.loop import supervisor_lines

    queue.status["repositories"] = [
        _status_row("repo@develop", 8, 1, 1),
        _status_row("repo@master", 0, 0, 1),
    ]
    counts = queue.run(context).queue_counts
    text = supervisor_lines.item_line({"id": "test", "periodic": "queue", "queue_counts": counts})
    assert "repo@develop 使用中1、上限1、未割当8。repo@master 使用中0、上限1、未割当0。" in text


@pytest.mark.parametrize("label", _QUEUE_CASES)
def test_queue_hands_over_each_kind_of_target(context: periodic_commands.Context, queue: _Queue, label: str) -> None:
    _QUEUE_CASES[label](queue)
    result = queue.run(context)
    (reason,) = [line for line in result.text.splitlines() if line.startswith("- ")]
    assert result.handoff and label in reason


def test_queue_reads_what_the_status_child_actually_prints(
    context: periodic_commands.Context, queue: _Queue, atk: _Atk, monkeypatch: pytest.MonkeyPatch
) -> None:
    """スーパーバイザーの子の環境はエージェント環境でないので、実際の子の出力を読めることを確かめる。  pyfltr: allow-comment"""
    remote = git_repository.init_bare_repository(context.notes.parent / "notes.git")
    git_repository.init_repository(context.notes, initial_branch="main", origin=str(remote))
    _write_awi_file(context.notes, "20261123-144500-001.md", target_repo=REPO)
    git_repository.commit_all(context.notes, "initial queue")
    git_repository.run_git(context.notes, "push", "-u", "origin", "main")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(context.notes))
    checkout = git_repository.init_repository(context.notes.parent / "checkout", origin=f"https://{REPO}.git")
    item = {"edit": "allow", "path": str(checkout), "process_loop": True}
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_REPOSITORIES", json.dumps({REPO: item}))
    outputs: list[str] = []

    def run(args: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if args[0] != "status":
            return atk(args, **kwargs)
        assert not is_agent_environment(children.environment("sup"))
        result = _REAL_ATK(args, **kwargs)
        outputs.append(result.stdout)
        return result

    monkeypatch.setattr(children, "atk", run)
    queue.queue["unassigned"]["回答済みUWI"].update(count=1)
    result = queue.run(context)
    observed = json.loads(outputs[0])
    assert [row["divisions"]["未割当"] for row in observed["repositories"]] == [1]
    assert "コマンドが失敗した" not in result.text and "未割当の回答済みUWIが1件ある" in result.text


@pytest.mark.parametrize("holder_record", ["current", "old", "absent", "reused-pid", "acquired-later"])
def test_queue_retains_real_status_lock_diagnostics(
    context: periodic_commands.Context,
    queue: _Queue,
    atk: _Atk,
    monkeypatch: pytest.MonkeyPatch,
    holder_record: str,
) -> None:
    git_repository.init_repository(context.notes, initial_branch="main", files={"README.md": "notes"})
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(context.notes))
    outputs: list[subprocess.CompletedProcess[str]] = []

    def run(args: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if args[0] != "status":
            return atk(args, **kwargs)
        result = _REAL_ATK(args, **kwargs)
        outputs.append(result)
        return result

    monkeypatch.setattr(children, "atk", run)
    holder_path = pathlib.Path(f"{git_sync_lock.repo_lock_path(context.notes)}.holder")
    with git_sync_lock.LOCK_OPERATION.set("background-sync"), git_sync_lock.repo_lock(context.notes):
        if holder_record in {"old", "reused-pid", "acquired-later"}:
            record = json.loads(holder_path.read_text(encoding="utf-8"))
            if holder_record == "old":
                del record["locked_at"], record["operation"], record["identity"]
            elif holder_record == "acquired-later":
                record["locked_at"] += 60
            else:
                identity = record["identity"]
                token = identity.get("start_id")
                if token is None:
                    second = int(identity["create_time"])
                    identity["create_time"] = second + (0.75 if identity["create_time"] < second + 0.5 else 0.25)
                else:
                    stem, tick = token.rsplit(":", maxsplit=1)
                    token_time = int(tick) if stem.startswith("linux:") else float(tick)
                    identity["start_id"] = f"{stem}:{token_time + 1}"
            holder_path.write_text(json.dumps(record), encoding="utf-8")
        elif holder_record == "absent":
            holder_path.unlink()
        result = queue.run(context)

    (child,) = outputs
    assert child.returncode == 1
    observed = json.loads(child.stdout)
    assert observed["freshness"]["wi_queue"] == "unavailable"
    (issue,) = [problem for problem in observed["unconfirmed"] if problem["source"] == "wi_queue"]
    assert issue["code"] == "repo_lock_timeout"
    assert issue["phase"] == "status_snapshot"
    assert issue["lock_wait_seconds"] >= 0
    assert str(context.notes) not in json.dumps(issue, ensure_ascii=False)
    assert result.handoff and not result.urgent
    assert issue["reason"] in result.text and "repo_lock_timeout" in result.text
    if holder_record == "current":
        assert issue["holder_operation"] == "background-sync"
        assert issue["holder_observed_seconds"] >= 0
    else:
        assert "holder_operation" not in issue and "holder_observed_seconds" not in issue
    if holder_record == "absent":
        assert issue["lock_holder"] == "記録が無いため特定できない"
    else:
        assert f"PID {os.getpid()}、" in issue["lock_holder"]
    if holder_record == "reused-pid":
        assert "別の起動" in issue["lock_holder"]
    if holder_record == "old":
        assert "現在の保持者は未確認" in issue["lock_holder"]
    if holder_record == "acquired-later":
        assert "待機終了後の取得記録" in issue["lock_holder"]

    queue.run(context)
    assert len(outputs) == 2 and outputs[1].returncode == 0
    assert json.loads(outputs[1].stdout)["freshness"]["wi_queue"] == "pulled"


def test_queue_hands_over_a_failed_reconciliation(context: periodic_commands.Context, queue: _Queue) -> None:
    result = queue.run(context, reconcile=1)
    assert result.handoff and "reconcile-remote" in result.text


@pytest.fixture(name="reported")
def _reported(context: periodic_commands.Context, worktree: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    """`SINCE`に点検報告があり、その後に何も起きていない状態。  pyfltr: allow-comment"""
    rows = [{"session": "orch", "at": int(SINCE), "text": "報告", "next_release": None}]
    (context.directory / report_history.NAME).write_text(json.dumps(rows), encoding="utf-8")
    monkeypatch.setattr(snapshot, "history", lambda *_args: ({}, {"old.md": SINCE - 10}))
    monkeypatch.setattr(lease, "statuses", lambda *_args, **_kwargs: {})
    return worktree


def test_report_only_records_the_check_when_nothing_happened(
    context: periodic_commands.Context, reported: pathlib.Path
) -> None:
    del reported
    assert not periodic_commands.execute("report", context).handoff
    (row,) = report_history.read(context.directory)
    assert (row["at"], row["checked_at"], row["text"]) == (int(SINCE), int(NOW), "報告")


def _adopted(_context: periodic_commands.Context, _worktree: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(snapshot, "history", lambda *_args: ({}, {"new.md": SINCE + 10}))


def _taken(
    _context: periodic_commands.Context, _worktree: pathlib.Path, monkeypatch: pytest.MonkeyPatch, *, host: str | None = None
) -> None:
    holder = types.SimpleNamespace(
        acquired=datetime.datetime.fromtimestamp(SINCE + 10, datetime.UTC),
        place=place.Place(host) if host else place.current(),
    )
    monkeypatch.setattr(lease, "statuses", lambda *_args, **_kwargs: {"new.md": (holder, None)})


def _pushed(_context: periodic_commands.Context, worktree: pathlib.Path, _monkeypatch: pytest.MonkeyPatch) -> None:
    git(worktree, "commit", "--allow-empty", "-m", "second")
    git(worktree, "push", env={"GIT_COMMITTER_DATE": f"@{int(SINCE) + 10}"})


def _stopped(context: periodic_commands.Context, _worktree: pathlib.Path, _monkeypatch: pytest.MonkeyPatch) -> None:
    (context.directory / "state.json").write_text(json.dumps({"failures": [SINCE + 10]}), encoding="utf-8")


@pytest.mark.parametrize(("kind", "change"), [("採用", _adopted), ("着手", _taken), ("公開", _pushed), ("停止", _stopped)])
def test_report_is_handed_over_after_a_change(
    context: periodic_commands.Context,
    reported: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    change: Callable[[periodic_commands.Context, pathlib.Path, pytest.MonkeyPatch], None],
) -> None:
    change(context, reported, monkeypatch)
    result = periodic_commands.execute("report", context)
    assert result.handoff and kind in result.text
    assert "checked_at" not in report_history.read(context.directory)[0]


def _elsewhere(monkeypatch: pytest.MonkeyPatch) -> None:
    """この場所が、公開担当の場所でも、リポジトリの公開担当でもない状態。  pyfltr: allow-comment"""
    monkeypatch.setattr(publication_scope, "publishing_place", lambda: False)
    monkeypatch.setattr(publication_scope, "responsible", lambda _repo: False)


@pytest.mark.parametrize(("host", "handoff"), [("far-away-host", False), (None, True)], ids=["other-place", "here"])
def test_another_place_reports_only_its_own_starts_and_stops(
    context: periodic_commands.Context, reported: pathlib.Path, monkeypatch: pytest.MonkeyPatch, host: str | None, handoff: bool
) -> None:
    """採用と公開は公開担当の場所だけが数え、着手と停止はその場所の分だけを数える。  pyfltr: allow-comment"""
    _elsewhere(monkeypatch)
    _adopted(context, reported, monkeypatch)
    _pushed(context, reported, monkeypatch)
    _taken(context, reported, monkeypatch, host=host)
    result = periodic_commands.execute("report", context)
    assert result.handoff is handoff and ("着手" in result.text) is handoff


def test_another_place_does_not_hand_over_the_shortfall(
    context: periodic_commands.Context, queue: _Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    """3時間の採用と積み残しは全部の場所の合計なので、処理量の未達は公開担当の場所だけが伝える。  pyfltr: allow-comment"""
    _QUEUE_CASES["処理量の不足"](queue)
    _elsewhere(monkeypatch)
    assert not queue.run(context).handoff


def test_another_place_leaves_unpublished_commits_to_the_publisher(
    context: periodic_commands.Context, atk: _Atk, worktree: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    git(worktree, "commit", "--allow-empty", "-m", "second")
    _publication(atk)
    _elsewhere(monkeypatch)
    assert not periodic_commands.execute("publication", context).handoff


def test_report_is_handed_over_without_a_previous_one(context: periodic_commands.Context) -> None:
    assert periodic_commands.execute("report", context).handoff


@pytest.mark.parametrize(("candidates", "code", "handoff"), [([], 0, False), ([{"unit": "atk-serve"}], 0, True), ([], 1, True)])
def test_operations(context: periodic_commands.Context, atk: _Atk, candidates: list[Any], code: int, handoff: bool) -> None:
    atk.reply("ops check", [{"repo": REPO, "candidates": candidates}], code)
    assert periodic_commands.execute("operations", context).handoff is handoff


@pytest.mark.parametrize(
    ("status", "tasks", "code", "reason"),
    [
        ("ok", [], 0, None),
        ("unconfigured", [], 0, None),
        ("ok", ["active", "active", "running"], 0, "未着手2件、処理中1件"),
        ("ok", ["running"], 0, "未着手0件、処理中1件"),
        ("auth_required", [], 2, "再連携が必要"),
    ],
)
def test_glatasks(
    context: periodic_commands.Context, atk: _Atk, status: str, tasks: list[str], code: int, reason: str | None
) -> None:
    payload = {
        "status": status,
        "count": len(tasks),
        "tasks": [{"id": index, "status": task} for index, task in enumerate(tasks)],
    }
    atk.reply("wi glatasks check --json", payload, code)
    result = periodic_commands.execute("glatasks", context)
    assert result.handoff is (reason is not None)
    if reason:
        assert reason in result.text


@pytest.fixture(name="ledger")
def _ledger(
    tmp_path: pathlib.Path, worktree: pathlib.Path, monkeypatch: pytest.MonkeyPatch, context: periodic_commands.Context
) -> pathlib.Path:
    """項目が2つの追従一覧と、`app`を含まないプロジェクト一覧を持つホーム。  pyfltr: allow-comment"""
    del worktree
    monkeypatch.setenv("AI_AGENT", "1")
    _prepare_alert_submission(monkeypatch, context.notes)
    home = tmp_path / "home"
    ledgers = home / ".claude/skills/apply-followup-ledger/references"
    ledgers.mkdir(parents=True)
    (ledgers / "followup-ledger-a.md").write_text("- 項目ID: one\n- 項目ID: two\n", encoding="utf-8")
    rules = home / ".claude/rules"
    rules.mkdir()
    (rules / "myprojects.md").write_text("| `~/other` | 説明 |\n", encoding="utf-8")
    monkeypatch.setattr(storage_locations, "home", lambda: home)
    return home


def _followup_record(home: pathlib.Path, items: Any) -> None:
    path = home / ".local/state/dotfiles/followup-records/github.com_example_app.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"items": items}), encoding="utf-8")


def _filed(notes: pathlib.Path) -> list[str]:
    return [text for heading, text in _saved_awis_by_heading(notes).items() if periodic_commands.FOLLOWUP_TITLE in heading]


def test_followup_files_the_unchecked_items_once_without_a_handoff(
    context: periodic_commands.Context, ledger: pathlib.Path
) -> None:
    _followup_record(ledger, {"one": {"result": "適用済み"}})
    assert not periodic_commands.execute("followup", context).handoff
    (text,) = _filed(context.notes)
    shared = context.notes / periodic_commands.FOLLOWUP_RECORDS / "github.com_example_app.json"
    assert json.loads(shared.read_text(encoding="utf-8"))["items"] == {"one": {"result": "適用済み"}}
    assert f"target_repo: {REPO}" in text and "- two\n" in text and "- one\n" not in text
    assert not periodic_commands.execute("followup", context).handoff
    assert _filed(context.notes) == [text], "同じ表題のAWIが終わるまで重ねて起票しない"


def test_another_place_does_not_file_the_followup_of_a_repository_it_does_not_publish(
    context: periodic_commands.Context, ledger: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _followup_record(ledger, {"one": {"result": "適用済み"}})
    _elsewhere(monkeypatch)
    assert not periodic_commands.execute("followup", context).handoff
    assert not _filed(context.notes)


@pytest.mark.parametrize(
    ("held", "filed"),
    [
        ({"recheck_after": "2000-01-01"}, True),
        ({"recheck_after": "2999-01-01"}, False),
        ({"reason": "20261201-000000-001.mdの回答を待つ"}, True),
        ({"reason": "20261201-000000-002.mdの回答を待つ"}, False),
    ],
    ids=["due", "waiting", "answered", "unanswered"],
)
def test_followup_reopens_a_held_item_when_its_condition_is_met(
    context: periodic_commands.Context, ledger: pathlib.Path, held: dict[str, str], filed: bool
) -> None:
    for number, answer in (("001", "## 回答\n\nはい"), ("002", "## 回答")):
        write_wi(
            context.notes / f"2026/12/20261201-000000-{number}.md",
            frontmatter=f"target_repo: {REPO}\ntype: uwi\nstate: adopted\nquestion_type: pre_approval",
            body=f"# 質問\n\n{answer}",
        )
    _followup_record(ledger, {"one": {"result": "適用済み"}, "two": {"result": "保留", **held}})
    assert not periodic_commands.execute("followup", context).handoff
    assert bool(_filed(context.notes)) is filed


def test_followup_uses_the_records_shared_by_another_place(
    context: periodic_commands.Context, ledger: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """別の場所が確かめた項目は起票せず、手元の旧い記録は新しい確認だけを共有へ移して残す。  pyfltr: allow-comment"""
    shared = context.notes / periodic_commands.FOLLOWUP_RECORDS / "github.com_example_app.json"
    shared.parent.mkdir(parents=True)
    newer, older = {"result": "適用済み", "checked_on": "2026-12-02"}, {"result": "保留", "checked_on": "2026-12-01"}
    shared.write_text(json.dumps({"project": REPO, "items": {"one": older, "two": newer}}), encoding="utf-8")
    committed: list[str] = []
    monkeypatch.setattr(wi_sync.Mutation, "commit", lambda _self, _message, paths: committed.extend(paths))
    _followup_record(ledger, {"one": newer, "two": older, "three": older})
    legacy = ledger / ".local/state/dotfiles/followup-records/github.com_example_app.json"
    before = legacy.read_bytes()
    assert not periodic_commands.execute("followup", context).handoff
    record = json.loads(shared.read_text(encoding="utf-8"))
    assert record == {"project": REPO, "items": {"one": newer, "two": newer, "three": older}}
    assert legacy.read_bytes() == before and not _filed(context.notes)
    assert committed == [f"{periodic_commands.FOLLOWUP_RECORDS}/github.com_example_app.json"]
    periodic_commands.execute("followup", context)
    assert len(committed) == 1, "移し終えた記録は再び書かない"


def test_followup_hands_over_only_unreadable_sources(context: periodic_commands.Context, ledger: pathlib.Path) -> None:
    _followup_record(ledger, "壊れた記録")
    result = periodic_commands.execute("followup", context)
    assert result.handoff and "確認記録を読めない" in result.text and not _filed(context.notes)
    (ledger / ".claude/rules/myprojects.md").unlink()
    result = periodic_commands.execute("followup", context)
    assert result.handoff and "追従一覧を読めない" in result.text and not _filed(context.notes)


def test_followup_continues_where_no_sibling_project_is_listed(
    context: periodic_commands.Context, ledger: pathlib.Path
) -> None:
    (ledger / ".claude/rules/myprojects.md").write_text("# myprojects.md\n\n説明だけを置く。\n", encoding="utf-8")
    result = periodic_commands.execute("followup", context)
    assert not result.handoff and _filed(context.notes)


@pytest.mark.parametrize(
    "listed",
    ["- `D:\\VC\\_Develop\\gv`\n", "### プロジェクト一覧\n\n| 名前 |\n| --- |\n| gv |\n"],
    ids=["bullets", "unread-table"],
)
def test_followup_hands_over_when_listed_siblings_have_no_readable_checkout(
    context: periodic_commands.Context, ledger: pathlib.Path, listed: str
) -> None:
    (ledger / ".claude/rules/myprojects.md").write_text(f"# myprojects.md\n\n{listed}", encoding="utf-8")
    result = periodic_commands.execute("followup", context)
    assert result.handoff and "追従一覧を読めない" in result.text and not _filed(context.notes)


def test_main_writes_the_result_for_the_supervisor(
    context: periodic_commands.Context, atk: _Atk, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """結果を書き、起動のために足した`PYTHONPATH`を子（`update-dotfiles`など）へ渡さない。  pyfltr: allow-comment"""
    monkeypatch.setenv("PYTHONPATH", "/release/agent-toolkit")
    monkeypatch.setenv(inherited_venv.LAUNCH_RESTORE_KEY, json.dumps({"PYTHONPATH": [None, "/release/agent-toolkit"]}))
    atk.reply("ops check", [])
    path = tmp_path / "result.json"
    arguments = ["operations", "--directory", str(context.directory), "--supervisor-id", "sup", "--since", "1.5"]
    assert periodic_commands.main([*arguments, "--result", str(path)]) == 0
    assert json.loads(path.read_text(encoding="utf-8"))["handoff"] is False
    assert "PYTHONPATH" not in os.environ


def test_contended_queue_reads_the_committed_candidates_then_syncs(
    context: periodic_commands.Context, queue: _Queue, atk: _Atk, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote = git_repository.init_bare_repository(context.notes.parent / "notes.git")
    git_repository.init_repository(context.notes, initial_branch="main", origin=str(remote))
    committed, scratch, newly_published = ("20261123-144500-001.md", "20261123-144500-002.md", "20261123-144500-003.md")
    _write_awi_file(context.notes, committed, target_repo=REPO)
    git_repository.commit_all(context.notes, "initial queue")
    git_repository.run_git(context.notes, "push", "-u", "origin", "main")
    before = git_repository.git_output(context.notes, "rev-parse", "HEAD")
    source = context.notes.parent / "writer"
    git_repository.run_git(context.notes, "clone", "-b", "main", str(remote), str(source))
    _write_awi_file(source, newly_published, target_repo=REPO)
    published = git_repository.commit_all(source, "publish while reader is local")
    git(source, "push", "origin", "main")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(context.notes))
    checkout = git_repository.init_repository(context.notes.parent / "checkout", origin=f"https://{REPO}.git")
    item = {"edit": "allow", "path": str(checkout), "process_loop": True}
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_REPOSITORIES", json.dumps({REPO: item}))

    def read_status(args: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if args[0] != "status":
            return atk(args, **kwargs)
        result = _REAL_ATK(args, **kwargs)
        outputs.append(result)
        return result

    outputs: list[subprocess.CompletedProcess[str]] = []
    monkeypatch.setattr(children, "atk", read_status)
    queue.queue["unassigned"]["回答済みUWI"].update(count=1)
    with repo_lock(context.notes):
        local = _write_awi_file(context.notes, scratch, target_repo=REPO)
        git_repository.run_git(context.notes, "fetch")
        fetch = context.notes / ".git" / "FETCH_HEAD"
        fetched_at = fetch.stat().st_mtime
        assert git_repository.git_output(context.notes, "rev-parse", "FETCH_HEAD") == published
        result = queue.run(context)
        assert git_repository.git_output(context.notes, "rev-parse", "HEAD") == before
        assert fetch.stat().st_mtime == fetched_at
        assert local.is_file() and newly_published not in result.text
        local.unlink()
    (first,) = outputs
    assert first.returncode == 0
    reference = json.loads(first.stdout)
    freshness = reference["freshness"]
    assert freshness["wi_queue"] == "local_lock_deferred"
    assert freshness["wi_queue_revision"] == before != published
    assert datetime.datetime.fromisoformat(freshness["wi_fetch_at"]).timestamp() == pytest.approx(fetched_at)
    lock = freshness["wi_queue_lock"]
    assert lock["code"] == "repo_lock_timeout" and lock["phase"] == "status_snapshot"
    assert lock["lock_wait_seconds"] >= 0 and f"PID {getpid()}" in lock["lock_holder"]
    (repo,) = reference["repositories"]
    assert repo["local_ready_inbox"] == [committed]
    assert not any(row["source"] == "wi_queue" for row in reference["unconfirmed"])
    assert result.merge_wait is None and not result.urgent
    assert "ローカル確定記録" in result.text and committed in result.text
    assert "未割当の回答済みUWI" not in result.text and scratch not in result.text

    queue.run(context)
    after = git_repository.git_output(context.notes, "rev-parse", "HEAD")
    last = json.loads(outputs[-1].stdout)
    assert outputs[-1].returncode == 0 and after == published
    assert last["freshness"]["wi_queue"] == "pulled"
    assert "wi_queue_lock" not in last["freshness"]
    assert [row["divisions"]["未割当"] for row in last["repositories"]] == [2]


@pytest.mark.parametrize("other_failure", [False, True])
def test_queue_does_not_turn_a_local_reference_into_an_observation_or_wake(
    context: periodic_commands.Context, queue: _Queue, other_failure: bool
) -> None:
    queue.status["freshness"] = {"wi_queue": "local_lock_deferred", "wi_queue_revision": "a" * 40}
    queue.status["repositories"] = [{"target": REPO, "local_ready_inbox": ["committed.md"]}]
    queue.queue["unassigned"]["回答済みUWI"].update(count=1)
    queue.queue["merge_wait_entries"] = {"stale.md": "feat/candidate"}
    known = {"waiting.md": {"branch": "feat/waiting", "since": context.now - 3600, "notified": True}}
    (context.directory / state_file.NAME).write_text(
        json.dumps({"merge_wait": {"at": context.now - 1800, "entries": known}}), encoding="utf-8"
    )
    queue.entries.append(_entry("due.md", cooldown_until=_iso(SINCE + 60)))
    queue.shortfall.append("  - 処理量: 3時間で10件")
    result = queue.run(context, reconcile=int(other_failure))
    assert result.handoff is other_failure
    assert result.merge_wait is None and not result.urgent
    assert "committed.md" in result.text
    assert "最古 waiting.md、経過 60分0秒（最初の未割当観測から）。今回は照会できず、前回の観測による" in result.text
    assert ("reconcile-remote" in result.text) is other_failure
    for speculative in ("stale.md", "回答済みUWI", "due.md", "3時間で10件"):
        assert speculative not in result.text
    assert result.queue_counts["処理量"] is None and "未確認" in result.text


def test_contended_queue_counts_adoptions_at_the_reported_revision(
    context: periodic_commands.Context, queue: _Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    notes = init_notes(context.notes.parent, int(context.now))
    monkeypatch.setattr(snapshot, "shortfall_lines", _REAL_SHORTFALL)
    queue.queue["backlog_regular"] = 0
    revision = git_repository.git_output(notes, "rev-parse", "HEAD")
    normal = queue.run(context).queue_counts
    assert normal["処理量"] == 2 and normal["観測時刻"] == int(context.now)

    name = "20261207-111500-001.md"
    write_wi(notes / "2026" / "12" / name, frontmatter=f"target_repo: {REPO}\ntype: awi\nstate: adopted", body="# 通常")
    git(notes, "add", ".")
    git(notes, "commit", "-m", f"chore: process {name} (adopted)", env={"GIT_COMMITTER_DATE": f"@{int(NOW) - 90}"})
    assert queue.run(context).queue_counts["処理量"] == 3
    (notes / "2026/12/20261207-100100-001.md").unlink()
    queue.status["freshness"] = {"wi_queue": "local_lock_deferred", "wi_queue_revision": revision}
    with repo_lock(notes):
        locked = queue.run(context)
    assert not locked.handoff and locked.merge_wait is None
    assert locked.queue_counts["処理量"] == normal["処理量"]
    assert locked.queue_counts["観測時刻"] == normal["観測時刻"]
    assert locked.queue_counts.get("未達") is None
    assert "非マージ採用 2件" in locked.text and "達否保留" in locked.text
    monkeypatch.setattr(snapshot.process_loop_status, "_history_blobs", lambda *_: None)
    unreadable = queue.run(context)
    assert unreadable.queue_counts["処理量"] is None and "未確認" in unreadable.text
    queue.status["freshness"]["wi_queue_revision"] = git_repository.git_output(notes, "rev-list", "--max-parents=0", "HEAD")
    empty = queue.run(context)
    assert empty.queue_counts["処理量"] == 0 and "非マージ採用 0件" in empty.text


def test_queue_counts_for_the_next_delivery(context: periodic_commands.Context, queue: _Queue) -> None:
    queue.status["attention"] = [{"kind": "observation_deadline"}, {"kind": "processing_long"}]
    queue.queue["unassigned"].update({"通常": {"count": 7}, "マージ用": {"count": 4}})
    queue.queue["backlog_regular"] = 6
    assert queue.run(context).queue_counts == {"要対応": 2, "観測期限": 1, "未割当通常": 7, "未割当マージ用": 4, "積み残し": 6}


def test_queue_wakes_on_two_consecutive_allocation_review_failures_before_stop(
    context: periodic_commands.Context, queue: _Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_toolkit._atk import usage_control

    monkeypatch.setattr(
        usage_control,
        "projection",
        lambda *_a, **_k: {"automatic_review": {"failures": 1, "stopped": False}},
    )
    monkeypatch.setattr(usage_control, "review_notice", lambda **_k: "1回失敗")
    assert not queue.run(context).handoff

    monkeypatch.setattr(
        usage_control,
        "projection",
        lambda *_a, **_k: {"automatic_review": {"failures": 2, "stopped": False}},
    )
    monkeypatch.setattr(
        usage_control,
        "review_notice",
        lambda **_k: "期間配分の見直しが2回続けて失敗している。各回の理由: 続行できない区分: inaccessible_input",
    )
    second = queue.run(context)
    assert second.handoff
    assert "- 期間配分の見直しが続けて失敗している" in second.text
    assert "inaccessible_input" in second.text


def _owner(kind: str, session: str = "worker", host: str | None = None) -> dict[str, str]:
    here = place.current()
    return {
        "id": "a" * 32,
        "host": host or here.host,
        **({"user": here.user} if here.user else {}),
        **({"system": here.system} if here.system else {}),
        "kind": kind,
        "session": session,
        "acquired": _iso(SINCE),
    }


@pytest.mark.parametrize(
    ("division", "metadata", "lane", "reported"),
    [
        (listing_candidates.UNASSIGNED, {}, None, True),
        (listing_candidates.IN_LANE, {"state": "inbox"}, True, True),
        (listing_candidates.RESUME, {"state": "processing", "owner": _owner("process_loop")}, None, True),
        (listing_candidates.ELSEWHERE, {"state": "processing", "owner": _owner("delegate", "active")}, None, False),
        (listing_candidates.ELSEWHERE, {"state": "processing", "owner": _owner("delegate", "ended")}, None, True),
        (listing_candidates.ELSEWHERE, {"state": "processing", "owner": _owner("delegate", host="other")}, None, False),
        (listing_candidates.ELSEWHERE, {"state": "processing", "owner": _owner("conversation")}, None, False),
        (listing_candidates.IN_LANE, {"state": "processing", "owner": _owner("process_loop")}, True, False),
        (listing_candidates.IN_LANE, {"state": "processing", "owner": _owner("process_loop")}, False, True),
        (listing_candidates.IN_LANE, {"state": "processing", "owner": _owner("process_loop")}, None, False),
    ],
    ids=[
        "unassigned",
        "lane-not-started",
        "no-worker",
        "worker-active",
        "worker-ended",
        "other-place",
        "conversation",
        "lane-running",
        "lane-stopped",
        "lane-processed",
    ],
)
def test_queue_reports_high_until_a_worker_runs(
    context: periodic_commands.Context,
    queue: _Queue,
    monkeypatch: pytest.MonkeyPatch,
    division: str,
    metadata: dict[str, Any],
    lane: bool | None,
    reported: bool,
) -> None:
    """担当が動いていない間は再判定のたびに急ぎで知らせ、動いている項目と別の場所の項目は知らせない。  pyfltr: allow-comment"""
    from agent_toolkit._atk.loop import lane_presence

    rows = [] if lane is None else [{"lane": "lane-01", "worker_running": lane, "remaining_wis": ["high.md"]}]
    monkeypatch.setattr(lane_presence, "resources", lambda: (rows, False))
    phases = {"active": session_registry.Phase.RUNNING, "ended": session_registry.Phase.MISSING}
    monkeypatch.setattr(lane_presence.session_registry, "resolve", lambda session: types.SimpleNamespace(phase=phases[session]))
    queue.entries = [_entry("high.md", **metadata)]
    queue.queue["high"] = {"high.md": division}
    for _ in range(2):
        result = queue.run(context)
        assert ("priority: highのWIが1件ある: high.md" in result.text) is reported
        assert result.urgent is reported


@pytest.mark.parametrize("running,ready", [(True, True), (False, True), (False, False)])
def test_presence_after_sync(context, queue, monkeypatch, tmp_path, capsys, running, ready):
    import argparse

    from agent_toolkit._atk.loop import cli, lane_presence, report_history

    rows = [{"lane": "lane-03", "worker_running": running, "remaining_wis": ["ready.md", "observe.md"]}]
    monkeypatch.setattr(lane_presence, "resources", lambda: (rows, False))
    queue.entries = [
        _entry("ready.md"),
        _entry("observe.md", text=with_observation("# 観測\n")),
    ]

    def scan(*args, actionable, **kwargs):
        synced = ["status", "--pull", "--json"] in queue.atk.calls
        if synced == ready:
            actionable.add("ready.md")
        actionable.add("observe.md")
        return queue.queue

    monkeypatch.setattr(snapshot, "scan_queue", scan)
    result = queue.run(context)
    monkeypatch.setattr(cli.runner, "root", lambda: tmp_path)
    monkeypatch.setattr(cli, "print_throughput", lambda *args, **kwargs: None)
    monkeypatch.setattr(cli.orchestrator_status, "session_state", lambda *args: (None, None))
    monkeypatch.setattr(cli.snapshot, "merge_wait_line", lambda *args: "")
    cli.print_status(context.notes, local=True)
    out = capsys.readouterr().out
    (tmp_path / "state.json").write_text('{"orchestrator":"first"}')
    monkeypatch.setattr(cli, "_own_session", lambda: "first")
    monkeypatch.setattr(cli.snapshot, "collect", lambda: {"next_release": None})
    parser = argparse.ArgumentParser()
    cli.build_judgment_parser(parser)
    body = tmp_path / "report.md"
    body.write_text("## 進行中の変更\n画面", encoding="utf-8")
    args = parser.parse_args(["report", "--file", str(body), "--checked-at", "2026-01-01T01:02:03+09:00"])
    assert cli.cmd_judgment(args) == 0
    for text in [result.text, out, report_history.read(tmp_path)[0]["text"]]:
        assert ("担当停止" in text) == (ready and not running)
        assert "observe.md" not in text
