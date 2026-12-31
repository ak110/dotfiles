from __future__ import annotations

import dataclasses
import datetime
import json
import os
import pathlib
import subprocess
import time
import types
from collections.abc import Callable, Sequence
from os import getpid
from typing import Any, cast

import pytest

from agent_toolkit._atk import config_settings, config_usage_view, git_sync_lock, sync_record
from agent_toolkit._atk.environment import is_agent_environment
from agent_toolkit._atk.git_sync_lock import repo_lock
from agent_toolkit._atk.loop import children, dotfiles_update, periodic, periodic_commands, quota_recovery, snapshot
from agent_toolkit._atk.loop.supervisor_records import DELIVERY_DEADLINE_SECONDS, CommandResult
from agent_toolkit._atk.loop.supervisor_test import NOW as START
from agent_toolkit._atk.loop.supervisor_test import FakeOps, _started
from agent_toolkit._atk.loop_state import state_file
from agent_toolkit._atk.wi import entry_index, listing_candidates
from agent_toolkit._common import inherited_venv, storage_locations
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.atk_support import _write_awi_file
from agent_toolkit._testing.process_loop_snapshot_support import git, init_notes, write_wi

NOW = 1_797_552_000.0
SINCE = NOW - periodic.INTERVAL_SECONDS
_REAL_ATK = children.atk
REPO = "github.com/example/app"


class _Atk:
    def __init__(self) -> None:
        self.responses: dict[tuple[str, ...], tuple[int, str, str]] = {}
        self.calls: list[list[str]] = []

    def reply(self, command: str, output: Any, code: int = 0, *, stderr: str = "") -> None:
        text = output if isinstance(output, str) else json.dumps(output, ensure_ascii=False)
        self.responses[tuple(command.split())] = (code, text, stderr)

    def __call__(self, args: Sequence[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(args))
        response = next(value for key, value in self.responses.items() if tuple(args[: len(key)]) == key)
        return subprocess.CompletedProcess(list(args), *response)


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
    ("update", "handoff", "matched"),
    [
        (dotfiles_update.UpdateResult("up_to_date", candidate="a" * 40), False, True),
        (dotfiles_update.UpdateResult("no_candidate", selection="no_candidate"), False, False),
        (dotfiles_update.UpdateResult("no_candidate", selection="error"), True, False),
        (dotfiles_update.UpdateResult("updated", candidate="a" * 40, versions="match", seconds=1.0), True, True),
        (dotfiles_update.UpdateResult("updated", candidate="a" * 40, versions="mismatch", seconds=1.0), True, False),
        (dotfiles_update.UpdateResult("failed", candidate="a" * 40, reason="終了1"), True, False),
        (dotfiles_update.UpdateResult("failed", candidate="a" * 40, exit_code=1, versions="match", seconds=1.0), True, False),
    ],
    ids=lambda value: value if isinstance(value, bool) else f"{value.status}-{value.selection or value.versions}",
)
def test_dotfiles_update(
    context: periodic_commands.Context,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    update: dotfiles_update.UpdateResult,
    handoff: bool,
    matched: bool,
) -> None:
    (tmp_path / "dotfiles" / ".git").mkdir(parents=True)
    monkeypatch.setattr(storage_locations, "home", lambda: tmp_path)
    attempts: list[set[str]] = []
    applied_heads: list[str | None] = []

    def apply_update(_repo: pathlib.Path, *, attempted: set[str], applied: str | None) -> dotfiles_update.UpdateResult:
        applied_heads.append(applied)
        attempts.append(attempted)
        return update

    monkeypatch.setattr(dotfiles_update, "apply_update", apply_update)
    monkeypatch.setattr(dotfiles_update, "saved_log", lambda *_args: "記録なし")
    assert periodic_commands.execute("dotfiles-update", context).handoff is handoff
    periodic_commands.execute("dotfiles-update", context)
    again = {"a" * 40} if update.versions == "mismatch" else set()
    assert attempts == [set(), again], "不一致が残る候補の更新と再起動を繰り返さない"
    assert applied_heads == [None, "a" * 40 if matched else None]
    assert bool(list((context.directory / "commands").glob("dotfiles-output-*"))) is (update.seconds is not None)


def test_dotfiles_update_output_includes_the_step_times(
    context: periodic_commands.Context, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "dotfiles" / ".git").mkdir(parents=True)
    monkeypatch.setattr(storage_locations, "home", lambda: tmp_path)
    result = dotfiles_update.UpdateResult(
        "updated",
        candidate="a" * 40,
        exit_code=0,
        versions="match",
        seconds=70.0,
        output="## 標準出力\n完了: 更新 1 件",
        request="own-request",
    )
    monkeypatch.setattr(dotfiles_update, "apply_update", lambda _repo, **_known: result)
    calls: list[list[str]] = []

    def run(argv: list[str], _cwd: pathlib.Path, _timeout: float) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, "[1/2] 環境の準備 (68.6秒)\npassword=fake-log-credential\n", "")

    real = dotfiles_update.saved_log
    monkeypatch.setattr(
        dotfiles_update, "saved_log", lambda repo, request: real(repo, request, run=run, command="fixture-update")
    )
    assert periodic_commands.execute("dotfiles-update", context).handoff
    assert calls == [["fixture-update", "logs", "--request", "own-request"]]
    (path,) = (context.directory / "commands").glob("dotfiles-output-*.txt")
    text = path.read_text(encoding="utf-8")
    (digest,) = (context.directory / "commands").glob("dotfiles-digest-*.txt")
    assert "- 環境の準備: 68.6" in digest.read_text(encoding="utf-8")
    assert "完了: 更新 1 件" in text and "環境の準備 (68.6秒)" in text and "fake-log-credential" not in text


@pytest.mark.parametrize(
    ("request_id", "code", "stdout"),
    [(None, 0, "別の実行"), ("own", 1, "別の実行"), ("own", 0, "")],
    ids=["no-id", "failed", "empty"],
)
def test_an_unidentified_log_is_not_replaced_by_another_run(
    tmp_path: pathlib.Path, request_id: str | None, code: int, stdout: str
) -> None:
    def run(argv: list[str], _cwd: pathlib.Path, _timeout: float) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, code, stdout, "開始記録がない")

    log = dotfiles_update.saved_log(tmp_path, request_id, run=run, command="fixture-update")
    assert "特定できない" in log and "別の実行" not in log


def test_dotfiles_update_output_is_kept_for_comparison_with_earlier_runs(
    context: periodic_commands.Context, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "dotfiles" / ".git").mkdir(parents=True)
    monkeypatch.setattr(storage_locations, "home", lambda: tmp_path)
    monkeypatch.setattr(dotfiles_update, "saved_log", lambda *_args: "記録なし")
    texts = []
    for turn in range(12):
        result = dotfiles_update.UpdateResult(
            "updated", candidate=f"{turn:040x}", exit_code=0, versions="match", seconds=100.0 + turn, output=f"警告: {turn}回目"
        )
        monkeypatch.setattr(dotfiles_update, "apply_update", lambda _repo, result=result, **_known: result)
        handed = periodic_commands.execute("dotfiles-update", dataclasses.replace(context, now=context.now + turn * 1800))
        assert handed.handoff
        texts.append(handed.text)
    files = sorted((context.directory / "commands").glob("dotfiles-output-*.txt"))
    assert len(files) == 10
    assert "警告: 11回目\n" in files[-1].read_text(encoding="utf-8")
    digests = sorted((context.directory / "commands").glob("dotfiles-digest-*.txt"))
    assert len(digests) == 10
    requests = sorted((context.directory / "commands").glob("dotfiles-request-*.txt"))
    assert len(requests) == 10
    assert str(requests[-1]) in texts[-1] and str(files[-1]) in texts[-1] and "所要111秒" in texts[-1]
    assert not any(str(path) in texts[-1] for path in files[:-1]), "前の回の全文は担当に渡さない"
    shown = digests[-1].read_text(encoding="utf-8")
    assert requests[-1].read_text(encoding="utf-8").endswith(shown), "短い回は、担当がファイルを開かずに読める"
    assert str(files[-1]) in shown and "前の回（9回）になかった行\n\nなし" in shown
    assert "- 全体: 111 | 110 109 108 107 106 105 104 103 102" in shown


@pytest.mark.parametrize(
    ("count", "code", "handoff", "urgent"), [(0, 0, False, False), (2, 0, True, True), (0, 1, True, False), (1, 1, True, True)]
)
def test_alerts(context: periodic_commands.Context, atk: _Atk, count: int, code: int, handoff: bool, urgent: bool) -> None:
    message = f"CI失敗監視: 対象={REPO} AWI投入={count}件"
    atk.reply(
        "wi check-alerts --configured-repos",
        "" if code else f"成功: {message}",
        code,
        stderr=f"失敗: {message} 取得不能=1種別" if code else "",
    )
    result = periodic_commands.execute("alerts", context)
    assert (result.handoff, result.urgent) == (handoff, urgent)
    if count:
        assert f"CI失敗のAWIを{count}件登録した" in result.text


def _entry(name: str, **metadata: Any) -> entry_index.IndexedEntry:
    row = types.SimpleNamespace(
        text=metadata.pop("text", ""), state=metadata.pop("state", "inbox"), metadata=metadata, path=pathlib.Path(name)
    )
    return cast(entry_index.IndexedEntry, row)


def _status_row(target: str, waiting: int, used: int, limit: int) -> dict[str, Any]:
    return {"target": target, "divisions": {listing_candidates.UNASSIGNED: waiting}, "lanes": {"used": used, "limit": limit}}


class _Queue:
    def __init__(self, atk: _Atk, monkeypatch: pytest.MonkeyPatch) -> None:
        self.status: dict[str, Any] = {"attention": [], "unconfirmed": [], "repositories": []}
        self.entries: list[entry_index.IndexedEntry] = []
        self.readable = True
        self.queue: dict[str, Any] = {"repositories": [], "unassigned": {"回答済みUWI": {"count": 0}}, "high": {}}
        self.queue["neglect_candidates"] = {}
        self.queue["undecided"] = []
        self.queue["answered_uwi"] = []
        self.ready: set[str] = set()
        self.atk = atk
        monkeypatch.setattr(snapshot, "scan_entries", lambda _notes: self.entries if self.readable else None)
        monkeypatch.setattr(snapshot, "scan_queue", self._scan)
        monkeypatch.setattr(config_usage_view, "startable", lambda _stage: True)
        monkeypatch.setattr(snapshot, "queue_lines", lambda *_args: ["未割当の内訳"])

    def _scan(self, *_args: Any, actionable: set[str], **_kwargs: Any) -> dict[str, Any]:
        actionable.update(self.ready)
        return self.queue

    def due(self, name: str) -> None:
        self.entries.append(_entry(name, cooldown_until=_iso(SINCE + 60)))
        self.ready.add(name)

    def neglect(self, name: str) -> None:
        self.entries.append(_entry(name))
        self.queue["neglect_candidates"][name] = listing_candidates.UNASSIGNED

    def run(self, context: periodic_commands.Context, *, reconcile: int = 0) -> Any:
        if (waiting := self.queue["neglect_candidates"]) and not (context.directory / state_file.NAME).exists():
            idle = {name: {"idle": 5 * 3600 + 40 * 60, "quota": 0.0} for name in waiting}
            history = {"at": time.time() - 1800, "startable": True, "entries": idle}
            (context.directory / state_file.NAME).write_text(json.dumps({"neglect": history}), encoding="utf-8")
        self.atk.reply("wi reconcile-remote", "", reconcile)
        self.atk.reply("status --pull --json", self.status)
        return periodic_commands.execute("queue", context)


@pytest.fixture(name="queue")
def _queue(atk: _Atk, worktree: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> _Queue:
    del worktree
    return _Queue(atk, monkeypatch)


def _iso(stamp: float) -> str:
    return datetime.datetime.fromtimestamp(stamp, datetime.UTC).isoformat()


def test_queue_is_quiet_when_nothing_needs_a_decision(context: periodic_commands.Context, queue: _Queue, atk: _Atk) -> None:
    queue.status["attention"] = [{"kind": "publication_pending"}]
    queue.status["unconfirmed"] = [{"source": "sessions"}]
    queue.status["repositories"] = [_status_row(REPO, 3, 3, 3)]
    queue.entries = [
        _entry("held.md", state="hold", cooldown_until=_iso(SINCE + 60)),
        _entry("seen.md", cooldown_until=_iso(SINCE - 60)),
        _entry("founded.md", cooldown_until=_iso(NOW + 600), cooldown_reason="外部の回復を待つ"),
    ]
    assert not queue.run(context).handoff
    assert atk.calls[0] == ["wi", "reconcile-remote"]


def _pending(*alerts: int, reviews: Sequence[int] = (), patched: str | None = "2.0.0", revision: str = "a") -> dict[str, Any]:
    rows = [{"number": number, "first_patched_version": patched, "category": "manifest_present"} for number in alerts]
    return {
        "reviews": [{"pr": 1, "databaseId": ident} for ident in reviews],
        "threads": [],
        "dependabot": {"status": "available", "alerts": rows, "revision": revision * 40},
    }


@pytest.mark.usefixtures("worktree")
def test_reviews_are_told_once_until_something_new_appears(context: periodic_commands.Context, atk: _Atk) -> None:
    def run(hours: float, output: Any, code: int = 0, *, stderr: str = "") -> CommandResult:
        atk.reply("review-audit pending", output, code, stderr=stderr)
        return periodic_commands.execute("reviews", dataclasses.replace(context, now=NOW + hours * 3600))

    assert not run(0, _pending()).handoff
    first = run(1, _pending(217, 218))
    assert first.handoff and "example/appのCopilotとDependabotの報告が2件ある（新しいもの2件）" in first.text
    assert '"number": 217' in first.text, "監査の担当へ渡す内容を含む"
    assert not run(2, _pending(217, 218)).handoff
    assert not run(3, _pending(218)).handoff, "監査が1件ずつ判定を済ませる間は知らせ直さない"
    assert not run(4, _pending()).handoff
    assert not run(5, _pending(217, 218, revision="b")).handoff, "既定ブランチが進んで未判定に戻っても知らせ直さない"
    assert "2件ある（新しいもの1件）" in run(6, _pending(218, 219)).text, "件数が同じでも別の報告は知らせる"
    assert run(7, _pending(219, patched="3.0.0")).handoff, "修正済みのバージョンが変われば知らせる"
    assert run(8, _pending(219, patched="3.0.0", reviews=[11])).handoff
    assert not run(31, _pending(219, patched="3.0.0")).handoff
    assert run(32, _pending(219, patched="3.0.0")).handoff, "判定されないまま24時間たてば知らせ直す"

    failed = run(33, "", 1, stderr="API rate limit exceeded (request 1A2B)")
    assert failed.handoff and "review-audit pending" in failed.text
    assert not run(34, "", 1, stderr="API rate limit exceeded (request 3C4D)").handoff
    assert not run(35, _pending(219, patched="3.0.0")).handoff
    assert not run(36, "", 1, stderr="API rate limit exceeded").handoff, "失敗と回復を繰り返しても、起こすのは24時間に1回"
    assert run(57, "", 1, stderr="API rate limit exceeded").handoff


@pytest.mark.parametrize("slow", ["first", "middle", "last"])
def test_a_slow_repository_does_not_hide_the_reports_of_the_others(
    context: periodic_commands.Context, monkeypatch: pytest.MonkeyPatch, slow: str
) -> None:
    names = ["first", "middle", "last"]
    settings = {f"github.com/example/{name}": {"process_loop": True, "path": "/repo"} for name in names}
    monkeypatch.setattr(config_settings, "repository_settings", lambda **_kwargs: settings)

    def answer(args: Sequence[str], *, timeout: float, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if args[-1].endswith(slow):
            raise subprocess.TimeoutExpired(list(args), timeout)
        return subprocess.CompletedProcess(list(args), 0, json.dumps(_pending(217)), "")

    monkeypatch.setattr(children, "atk", answer)
    text = periodic_commands.execute("reviews", context).text
    assert all(f"example/{name}の" in text for name in names if name != slow)
    assert f"--repo=example/{slow}が失敗した" in text
    assert not periodic_commands.execute("reviews", dataclasses.replace(context, now=NOW + 3600)).handoff


@pytest.mark.usefixtures("worktree")
def test_reviews_are_read_from_the_file_an_agent_environment_saves(
    context: periodic_commands.Context, atk: _Atk, tmp_path: pathlib.Path
) -> None:
    saved = tmp_path / "output.txt"
    saved.write_text(json.dumps(_pending(217)), encoding="utf-8")
    atk.reply("review-audit pending", f'保存先: {saved}\n行数: 1\n{{"counts": {{"dependabot": 1}}}}\n')
    result = periodic_commands.execute("reviews", context)
    assert result.handoff and str(saved) in result.text and "1件ある" in result.text


def test_queue_tells_a_recovered_quota_even_when_nothing_else_needs_a_decision(
    context: periodic_commands.Context, queue: _Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert not queue.run(context).handoff
    monkeypatch.setattr(quota_recovery, "observe", lambda *_args: ["Claudeの週の枠 weekly_all（使用率 96%→3%）"])
    result = queue.run(context)
    assert result.handoff and result.subject is None and "利用枠が戻った: Claudeの週の枠" in result.text


@pytest.mark.parametrize("finished", [False, True])
def test_queue_tells_an_expired_cooldown_only_after_its_dependency_ends(
    context: periodic_commands.Context, atk: _Atk, finished: bool
) -> None:
    before, due = "20261207-100000-001.md", "20261207-100000-002.md"
    folder = context.notes / "2026" / "12"
    folder.mkdir(parents=True)
    common = f"target_repo: {REPO}\ntype: awi\n"
    write_wi(folder / before, frontmatter=f"{common}state: {'adopted' if finished else 'processing'}", body="# 先行")
    waiting = f"{common}state: inbox\ndepends_on: [{before}]\ncooldown_until: '{_iso(SINCE + 60)}'"
    write_wi(folder / due, frontmatter=waiting, body="# 後続")
    git_repository.init_repository(context.notes, initial_branch="main")
    git_repository.commit_all(context.notes, "queue")
    atk.reply("wi reconcile-remote", "")
    atk.reply("status --pull --json", {"attention": [], "unconfirmed": [], "repositories": []})

    result = periodic_commands.execute("queue", context)

    assert (f"期限を迎えた項目が1件ある: {due}" in result.text) is finished, result.text
    assert finished or not result.handoff, result.text


_QUEUE_CASES: dict[str, Callable[[_Queue], None]] = {
    "要対応": lambda queue: queue.status["attention"].append({"kind": "next_assignment"}),
    "未確認": lambda queue: queue.status["unconfirmed"].append({"source": "lanes"}),
    "回答済みUWI": lambda queue: queue.queue["unassigned"]["回答済みUWI"].update(count=1),
    "期限を迎えた項目": lambda queue: queue.due("due.md"),
    "根拠のない冷却期限": lambda queue: queue.entries.append(_entry("cool.md", cooldown_until=_iso(NOW + 60))),
    "進められるのに担当がいない時間が6時間以上": lambda queue: queue.neglect("idle.md"),
    "行き先を決めていないAWIが1件ある: any.md": lambda queue: queue.queue["undecided"].append("any.md"),
    "読めない": lambda queue: setattr(queue, "readable", False),
}


def _overrun(elapsed: int, wi: str = "slow.md") -> dict[str, Any]:
    return {"kind": "time_overrun", "target": REPO, "wi": wi, "elapsed_seconds": elapsed, "median_seconds": elapsed // 9}


def _surplus(share: int) -> dict[str, Any]:
    return {"kind": "surplus_idle", "engine": "claude", "description": f"週の枠が{share}.5%余る"}


def test_queue_names_the_same_subject_while_only_the_measured_values_move(
    context: periodic_commands.Context, queue: _Queue
) -> None:
    queue.status["unconfirmed"] = [{"source": "lanes", "reason": "3件を読めない"}]
    queue.neglect("idle.md")
    subjects = []
    for step in (1, 2):
        queue.status["attention"] = [_overrun(9000 * step), _surplus(10 * step)]
        queue.status["unconfirmed"][0]["reason"] = f"{step}件を読めない"
        subjects.append(queue.run(context, reconcile=1).subject)
    assert subjects[0] is not None and subjects[0] == subjects[1]


def _reconciled(context: periodic_commands.Context, queue: _Queue, atk: _Atk, wi: str, seconds: str) -> str | None:
    queue.run(context)
    atk.reply("wi reconcile-remote", "", 1, stderr=f"ms@stheno（{wi}）: 応答なし（{seconds}秒、残り3.5s、2026-12-30 08:17）")
    return periodic_commands.execute("queue", context).subject


def test_queue_tells_apart_the_wis_of_a_failed_reconciliation(
    context: periodic_commands.Context, queue: _Queue, atk: _Atk
) -> None:
    first = _reconciled(context, queue, atk, "20261230-003058-293.md", "30.5")
    assert first is not None and "20261230-003058-293.md" in first
    assert _reconciled(context, queue, atk, "20261230-003058-293.md", "41") == first
    assert _reconciled(context, queue, atk, "20261230-003058-294.md", "30.5") != first


@pytest.mark.parametrize(
    ("before", "after", "same"),
    [("残り30%", "残り41.5%", True), ("lane-01が3件", "lane-01が4件", True), ("lane-01が3件", "lane-02が3件", False)],
)
def test_measured_numbers_are_ignored_but_names_are_not(before: str, after: str, same: bool) -> None:
    rows = [periodic_commands._same_target({"kind": "x", "description": text}) for text in (before, after)]
    assert (rows[0] == rows[1]) is same


_NEW_TARGETS: dict[str, Callable[[_Queue], None]] = {
    "別のWIの超過": lambda queue: queue.status["attention"].append(_overrun(9000, "other.md")),
    "未確認": lambda queue: queue.status["unconfirmed"].append({"source": "lanes"}),
    "同じ件数の別の回答済みUWI": lambda queue: queue.queue.update(answered_uwi=["new-answer.md"]),
    "放置": lambda queue: queue.neglect("idle.md"),
    "high": lambda queue: (queue.entries.append(_entry("high.md")), queue.queue["high"].update({"high.md": "未割当"}))[0],
    "行き先": lambda queue: queue.queue["undecided"].append("any.md"),
    "根拠のない冷却期限": lambda queue: queue.entries.append(_entry("cool.md", cooldown_until=_iso(NOW + 60))),
}


@pytest.mark.parametrize("label", _NEW_TARGETS)
def test_queue_names_another_subject_when_a_target_is_added(
    context: periodic_commands.Context, queue: _Queue, label: str
) -> None:
    queue.status["attention"] = [_overrun(9000)]
    queue.queue["unassigned"]["回答済みUWI"].update(count=1)
    queue.queue["answered_uwi"] = ["old-answer.md"]
    before = queue.run(context).subject
    _NEW_TARGETS[label](queue)
    after = queue.run(context)
    assert before is not None and after.handoff and after.subject not in (None, before)


def test_queue_always_hands_over_what_it_cannot_compare(context: periodic_commands.Context, queue: _Queue, atk: _Atk) -> None:
    queue.due("due.md")
    expired = queue.run(context)
    assert expired.handoff and expired.subject is None
    queue.readable = False
    assert queue.run(context).subject is None
    queue.readable = True
    atk.reply("status --pull --json", "", 1)
    failed = periodic_commands.execute("queue", context)
    assert failed.handoff and failed.subject is None


def test_queue_leaves_a_few_waiting_wis_to_the_running_lanes(context: periodic_commands.Context, queue: _Queue) -> None:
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
    queue.status["repositories"][1]["lanes"]["surplus"] = {"used": 1, "limit": 2}
    counts = queue.run(context).queue_counts
    text = supervisor_lines.item_line({"id": "test", "periodic": "queue", "queue_counts": counts})
    assert "repo@develop 使用中1、上限1、未割当8。" in text
    assert "repo@master 使用中0、上限1、未割当0、余り枠のレーンの使用中1、余り枠のレーンの上限2。" in text


def test_queue_gathers_the_repositories_without_work_into_one_line(context: periodic_commands.Context, queue: _Queue) -> None:
    from agent_toolkit._atk.loop import supervisor_lines

    queue.status["repositories"] = [
        _status_row("busy", 0, 1, 1),
        _status_row("waiting", 0, 0, 1),
        _status_row("quiet", 0, 0, 1),
        _status_row("calm", 0, 0, 1),
    ]
    queue.status["repositories"][1]["divisions"][listing_candidates.WAITING] = 2
    text = supervisor_lines.item_line({"id": "test", "periodic": "queue", "queue_counts": queue.run(context).queue_counts})
    assert "busy 使用中1" in text and "waiting 使用中0、上限1、未割当0、先行の処理待ち2。" in text
    assert "ほか2リポジトリは未割当0件・稼働なし" in text and "quiet" not in text and "calm" not in text


@pytest.mark.parametrize("label", _QUEUE_CASES)
def test_queue_hands_over_each_kind_of_target(context: periodic_commands.Context, queue: _Queue, label: str) -> None:
    _QUEUE_CASES[label](queue)
    result = queue.run(context)
    (reason,) = [line for line in result.text.splitlines() if line.startswith("- ")]
    assert result.handoff and label in reason


def test_queue_reads_what_the_status_child_actually_prints(
    context: periodic_commands.Context, queue: _Queue, atk: _Atk, monkeypatch: pytest.MonkeyPatch
) -> None:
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


@pytest.mark.parametrize(("candidates", "code", "handoff"), [([], 0, False), ([{"unit": "atk-serve"}], 0, True), ([], 1, True)])
def test_operations(context: periodic_commands.Context, atk: _Atk, candidates: list[Any], code: int, handoff: bool) -> None:
    atk.reply("ops check", [{"repo": REPO, "status": "ok", "candidates": candidates}], code)
    assert periodic_commands.execute("operations", context).handoff is handoff


def test_operations_shows_only_the_sources_to_look_at(context: periodic_commands.Context, atk: _Atk) -> None:
    rows = [
        {"name": "quiet", "status": "ok", "candidates": []},
        {"name": "calm", "status": "ok", "candidates": []},
        {"name": "found", "status": "ok", "candidates": [{"kind": "error"}]},
        {"name": "broken", "status": "unavailable", "candidates": []},
    ]
    atk.reply("ops check", rows, 1, stderr="照会の診断")
    text = periodic_commands.execute("operations", context).text
    assert json.dumps(rows[2:], ensure_ascii=False) in text and "照会の診断" in text
    assert "quiet" not in text and "calm" not in text and "正常で候補のない観測元: 2件" in text
    atk.reply("ops check", "JSONではない出力", 1)
    assert "JSONではない出力" in periodic_commands.execute("operations", context).text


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


def test_main_writes_the_result_for_the_supervisor(
    context: periodic_commands.Context, atk: _Atk, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PYTHONPATH", "/release/agent-toolkit")
    monkeypatch.setenv(inherited_venv.LAUNCH_RESTORE_KEY, json.dumps({"PYTHONPATH": [None, "/release/agent-toolkit"]}))
    atk.reply("ops check", [])
    path = tmp_path / "result.json"
    arguments = ["operations", "--directory", str(context.directory), "--supervisor-id", "sup", "--since", "1.5"]
    assert periodic_commands.main([*arguments, "--result", str(path)]) == 0
    assert json.loads(path.read_text(encoding="utf-8"))["handoff"] is False
    assert "PYTHONPATH" not in os.environ


def test_contended_status_reads_the_committed_candidates_then_syncs(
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
    received_at = 1_700_000_000.0
    with repo_lock(context.notes):
        sync_record.write(context.notes, "synced", fetched_at=received_at)
        local = _write_awi_file(context.notes, scratch, target_repo=REPO)
        git_repository.run_git(context.notes, "fetch")
        assert git_repository.git_output(context.notes, "rev-parse", "FETCH_HEAD") == published
        result = queue.run(context)
        assert git_repository.git_output(context.notes, "rev-parse", "HEAD") == before
        assert local.is_file()
        local.unlink()
    (first,) = outputs
    assert first.returncode == 0
    reference = json.loads(first.stdout)
    freshness = reference["freshness"]
    assert freshness["wi_queue"] == "local_lock_deferred"
    assert freshness["wi_queue_revision"] == before != published
    assert datetime.datetime.fromisoformat(freshness["wi_fetch_at"]).timestamp() == pytest.approx(received_at, rel=0, abs=0.01)
    lock = freshness["wi_queue_lock"]
    assert lock["code"] == "repo_lock_timeout" and lock["phase"] == "status_snapshot"
    assert lock["lock_wait_seconds"] >= 0 and f"PID {getpid()}" in lock["lock_holder"]
    (repo,) = reference["repositories"]
    assert repo["local_ready_inbox"] == [committed]
    assert not any(row["source"] == "wi_queue" for row in reference["unconfirmed"])
    assert result.deferred and not result.handoff and "repo_lock_timeout" in result.text

    assert not queue.run(context).deferred
    after = git_repository.git_output(context.notes, "rev-parse", "HEAD")
    last = json.loads(outputs[-1].stdout)
    assert outputs[-1].returncode == 0 and after == published
    assert last["freshness"]["wi_queue"] == "pulled"
    assert "wi_queue_lock" not in last["freshness"]
    assert datetime.datetime.fromisoformat(last["freshness"]["wi_fetch_at"]).timestamp() > received_at
    assert [row["divisions"]["未割当"] for row in last["repositories"]] == [2]


@pytest.mark.parametrize("waiting", [False, True])
def test_a_round_met_by_a_held_lock_is_repeated_until_it_looks_at_every_item(
    tmp_path: pathlib.Path, context: periodic_commands.Context, queue: _Queue, monkeypatch: pytest.MonkeyPatch, waiting: bool
) -> None:
    ops = FakeOps(tmp_path)
    supervisor, orchestrator = _started(tmp_path, ops)
    due = START + periodic.INTERVAL_SECONDS
    clock = due
    rounds: list[float] = []

    def start(_ident: str, key: str, since: float) -> None:
        rounds.append(clock)
        ops.results[key] = queue.run(dataclasses.replace(context, since=since, now=clock))

    def step(at: float) -> None:
        nonlocal clock
        clock = at
        periodic.record(supervisor.directory, orchestrator, [key for key in periodic.KEYS if key != "queue"], at=at)
        supervisor.step(at, "gen-1")

    monkeypatch.setattr(ops, "start_command", start)
    periodic.record_command(supervisor.directory, "queue", START)
    queue.status["freshness"] = {"wi_queue": "local_lock_deferred", "wi_queue_lock": {"code": "repo_lock_timeout"}}
    if waiting:
        for name, until in (("before.md", due - 60), ("between.md", due + 45)):
            queue.entries.append(_entry(name, cooldown_until=_iso(until)))
            queue.ready.add(name)
    step(due)
    step(due + 30)
    ops.status[orchestrator] = "completed"
    queue.status["freshness"] = {"wi_queue": "pulled"}
    if waiting:
        queue.status["attention"] = [{"kind": "surplus_idle", "engine": "claude"}]
    step(due + 60)
    assert not supervisor.state.pending and not ops.sent
    step(due + 90)
    assert rounds == [due, due + 30, due + 60]
    assert periodic.read(supervisor.directory)["queue"] == due + 60
    step(due + 90 + DELIVERY_DEADLINE_SECONDS)
    assert len(ops.sent) == int(waiting)
    for _, text in ops.sent:
        assert "期限を迎えた項目が2件ある: before.md、between.md" in text and "surplus_idle" in text

    queue.status["attention"] = []
    ops.status[orchestrator] = "completed"
    following = due + 60 + periodic.INTERVAL_SECONDS
    step(following)
    step(following + 30)
    assert rounds[3:] == [following] and not supervisor.state.pending, "知らせた期限を次の回で繰り返さない"


def test_a_held_lock_does_not_repeat_an_unchanged_result(tmp_path: pathlib.Path) -> None:
    ops = FakeOps(tmp_path)
    supervisor, _ = _started(tmp_path, ops)
    same = CommandResult(True, "同じ対象", subject="A")
    made = []
    for result in (same, CommandResult(False, deferred=True), same):
        supervisor.state.periodic_runs["queue"] = {"id": f"queue-{len(made)}", "at": START, "since": SINCE, "lost": False}
        supervisor._finish_command("queue", result)
        made.append(len(supervisor.state.pending))
    assert made == [1, 1, 1]


def test_queue_counts_adoptions_up_to_the_synced_commit(context: periodic_commands.Context, queue: _Queue) -> None:
    notes = init_notes(context.notes.parent, int(context.now))
    counts = queue.run(context).queue_counts
    assert counts["処理量"] == 2 and counts["観測時刻"] == int(context.now)
    name = "20261207-111500-001.md"
    write_wi(notes / "2026" / "12" / name, frontmatter=f"target_repo: {REPO}\ntype: awi\nstate: adopted", body="# 通常")
    git(notes, "add", ".")
    git(notes, "commit", "-m", f"chore: process {name} (adopted)", env={"GIT_COMMITTER_DATE": f"@{int(NOW) - 90}"})
    assert queue.run(context).queue_counts["処理量"] == 3


def test_queue_counts_for_the_next_delivery(context: periodic_commands.Context, queue: _Queue) -> None:
    queue.status["attention"] = [{"kind": "time_overrun"}, {"kind": "processing_long"}]
    queue.queue["unassigned"].update({"通常": {"count": 7}, "マージ用": {"count": 4}})
    queue.neglect("idle.md")
    assert queue.run(context).queue_counts == {
        "要対応": 2,
        "未割当通常": 7,
        "未割当マージ用": 4,
        "処理量": None,
        "放置": 1,
    }


def test_a_failing_remote_reconciliation_does_not_stop_the_neglect_count(
    context: periodic_commands.Context, queue: _Queue
) -> None:
    queue.neglect("idle.md")
    result = queue.run(context, reconcile=1)
    assert "reconcile-remoteが失敗した" in result.text and "idle.md（6.2時間）" in result.text
    assert result.queue_counts["放置"] == 1 and result.neglect["names"] == ["idle.md"]
