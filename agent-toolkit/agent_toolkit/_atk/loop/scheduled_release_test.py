import json
import subprocess
import time
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

from agent_toolkit._atk import publication_mark
from agent_toolkit._atk.loop import launches, retention, supervisor_records
from agent_toolkit._atk.loop import scheduled_release as schedule
from agent_toolkit._common import agents_db, antigravity_cli
from agent_toolkit._testing import git_repository, scheduled_release_support


def test_skip_requires_candidate_evidence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    evidence = {"exit": 1, "cutoff": "cut", "candidate": None, "reason": "変更なし"}
    assert schedule.verdict(tmp_path, "master", "cut", evidence, {}) == "候補なし（変更なし）"
    assert schedule.verdict(tmp_path, "master", "other", evidence, {}) is None
    evidence["exit"] = 2
    assert schedule.verdict(tmp_path, "master", "cut", evidence, {}) is None
    candidate = {"exit": 0, "cutoff": "cut", "candidate": "abc", "ci_run": "url"}
    result = {"candidate": "abc", "outcome": "未公開"}
    assert schedule.verdict(tmp_path, "master", "cut", candidate, result) is None
    monkeypatch.setattr(schedule, "_ancestor", lambda repo, commit, head: commit == "cause")
    result.update(outcome="regression", wi="issue", cause="cause", fix="fix")
    assert "既知の退行" in (schedule.verdict(tmp_path, "master", "cut", candidate, result) or "")
    result["fix"] = "cause"
    assert schedule.verdict(tmp_path, "master", "cut", candidate, result) is None


def test_publication_retries_after_busy_and_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    scheduled_release_support.configure(tmp_path)
    monkeypatch.setattr(schedule.publication_scope, "repositories", lambda: {"repo": {"path": str(tmp_path)}})
    monkeypatch.setattr(schedule.publisher, "get_publisher", lambda name: schedule.publisher.here())
    monkeypatch.setattr(schedule, "_busy", Mock(side_effect=[["task"], [], []]))
    monkeypatch.setattr(schedule, "_published", lambda *_args: None)
    ops = Mock()
    ops.start.side_effect = [supervisor_records.Launch("failed"), supervisor_records.Launch("started", "publication")]
    ops.info.return_value = supervisor_records.SessionInfo("running")
    for offset in (0, 1, 3, 4):
        schedule.advance(tmp_path, ops, "owner", 1797779137 + offset * 61)
    assert ops.start.call_count == 2
    assert ops.start.call_args.args[1]["role"] == "publication"
    assert ops.start.call_args.args[1]["claude_quota_override"]
    assert "判定中" in schedule.history(tmp_path)[0]
    args = ops.start.call_args.args[1]["params"]
    assert "developへの取り込みとプッシュを許可する" in args["プロジェクト固有の公開後の操作"]
    receipt = Path(args["引き継ぎ記録先"]).with_name("candidate.json")
    cutoff = _cutoff(tmp_path, 1797779137)
    receipt.write_text(json.dumps({"cutoff": cutoff, "candidate": None, "exit": 1, "reason": "公開済み"}), encoding="utf-8")
    successor = Mock()
    successor.info.return_value = supervisor_records.SessionInfo("completed")
    for offset in (5, 6):
        schedule.advance(tmp_path, successor, "owner", 1797779137 + offset * 61)
    successor.start.assert_not_called()
    assert "候補なし（公開済み）" in schedule.history(tmp_path)[0]


_NOW = time.mktime((2026, 12, 21, 2, 1, 0, 0, 0, -1))


@pytest.fixture(name="repo")
def _repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    repo = git_repository.init_repository(
        tmp_path / "repo", files={"pyproject.toml": scheduled_release_support.PYPROJECT}, commit_message="初回"
    )
    _git(repo, "update-ref", "refs/remotes/origin/master", "HEAD")
    monkeypatch.setattr(schedule.publication_scope, "repositories", lambda: {"repo": {"path": str(repo)}})
    monkeypatch.setattr(schedule.publisher, "get_publisher", lambda name: schedule.publisher.here())
    monkeypatch.setattr(schedule.children, "atk", lambda *_a, **_kw: _listing([]))
    return repo


def _cutoff(repo: Path, now: float) -> str:
    release = schedule.process_loop_release.settings(repo)
    assert release is not None
    return schedule._iso(release.last_cutoff(now)[0])


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


def _listing(rows: list[dict[str, str]]) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], 0, json.dumps({"sessions": rows}), "")


def _rows(directory: Path) -> list[dict[str, object]]:
    return list(json.loads((directory / "scheduled-releases.json").read_text(encoding="utf-8")).values())


class _Submitted:
    def __init__(self, directory: Path, launch: supervisor_records.Launch) -> None:
        self.directory = directory
        self.launch = launch
        self.keys: list[str] = []
        self.arguments: list[dict[str, object]] = []

    def start(self, key: str, arguments: dict[str, object]) -> supervisor_records.Launch:
        self.keys.append(key)
        self.arguments.append(arguments)
        path = self.directory / "launch" / f"start-{launches.request_id('owner', key)}.json"
        path.parent.mkdir(exist_ok=True)
        path.write_text("{}", encoding="utf-8")
        return self.launch


def test_timed_out_command_is_recorded_and_retried(tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    del repo
    run, late = schedule.git.run, True

    def timed_out(args: list[str], **kwargs: Any) -> Any:
        if late:
            raise subprocess.TimeoutExpired(["git", *args], 10)
        return run(args, **kwargs)

    monkeypatch.setattr(schedule.git, "run", timed_out)
    ops = _Submitted(tmp_path, supervisor_records.Launch("started", "publication"))
    schedule.advance(tmp_path, Mock(start=ops.start), "owner", _NOW)
    [row] = _rows(tmp_path)
    assert "TimeoutExpired" in str(row["status"]) and row["retry"] == _NOW + 60 and not ops.keys

    late = False
    schedule.advance(tmp_path, Mock(start=ops.start), "owner", _NOW + 61)
    assert len(ops.keys) == 1


def test_timeout_while_checking_the_result_keeps_the_backoff(
    tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del repo
    ops = _Submitted(tmp_path, supervisor_records.Launch("started", "publication"))
    operations = Mock(start=ops.start)
    schedule.advance(tmp_path, operations, "owner", _NOW)
    operations.info.return_value = supervisor_records.SessionInfo("completed")
    monkeypatch.setattr(schedule, "verdict", Mock(side_effect=subprocess.TimeoutExpired(["git"], 10)))
    schedule.advance(tmp_path, operations, "owner", _NOW + 61)
    [row] = _rows(tmp_path)
    assert row["failures"] == 1 and row["retry"] == _NOW + 61 + 120
    assert "結果の記録不備を確認" in str(row["status"])


def test_repeated_launch_failures_back_off_then_stop_with_the_reason(tmp_path: Path, repo: Path) -> None:
    del repo
    ops = _Submitted(tmp_path, supervisor_records.Launch("failed", detail="StartInputError: labelの形式が違う\n次の操作: 直す"))
    started = []
    for second in range(0, 3 * 3600, 60):
        count = len(ops.keys)
        schedule.advance(tmp_path, Mock(wraps=ops, start=ops.start), "owner", _NOW + second)
        if len(ops.keys) > count:
            started.append(second)
    assert started == [0, 120, 360, 840, 1800, 3600]
    (row,) = _rows(tmp_path)
    assert row["stopped"] and not row.get("done")
    (line,) = schedule.history(tmp_path)
    assert "未処理" in line and "6回失敗" in line and "labelの形式が違う" in line
    assert "「docs/scheduled.md」" in line
    assert not list(tmp_path.glob("release-*")) and not list((tmp_path / "launch").iterdir())


def test_draining_place_continues_only_a_release_whose_worker_started(tmp_path: Path, repo: Path) -> None:
    del repo
    ops = Mock(info=lambda _session: supervisor_records.SessionInfo("running"))
    ops.start.return_value = supervisor_records.Launch("started", "first")
    schedule.advance(tmp_path, ops, "owner", _NOW, draining=True)
    assert not ops.start.called and schedule.active(tmp_path) == [], "終了待ちの間は新しい便を始めない"

    schedule.advance(tmp_path, ops, "owner", _NOW)
    (row,) = _rows(tmp_path)
    assert schedule.active(tmp_path) == [row["slot"]]
    ops.info = lambda _session: supervisor_records.SessionInfo("failed")
    for offset in range(61, 600, 61):
        schedule.advance(tmp_path, ops, "owner", _NOW + offset, draining=True)
    assert ops.start.call_count > 1, "始まった便は、担当が落ちても後任が仕上げる"
    ops.start.reset_mock()
    schedule.advance(tmp_path, ops, "owner", _NOW + 6 * 3600, draining=True)
    assert len(_rows(tmp_path)) == 1


def test_quota_shortage_waits_for_the_release_without_counting(tmp_path: Path, repo: Path) -> None:
    del repo
    at = schedule._iso(_NOW + 4 * 3600)
    excluded = [{"engine": "agy", "reason": antigravity_cli.QUOTA_REASON_PREFIX, "resets_at": at}]
    launch = supervisor_records.Launch("failed", failure={"kind": "quota_exhausted", "excluded": excluded})
    ops = _Submitted(tmp_path, launch)
    schedule.advance(tmp_path, Mock(start=ops.start), "owner", _NOW)
    schedule.advance(tmp_path, Mock(start=ops.start), "owner", _NOW + 1800)
    (row,) = _rows(tmp_path)
    assert len(ops.keys) == 1 and "failures" not in row
    assert schedule.display_time.format_display_iso(at) in str(row["status"]) and "利用枠" in str(row["status"])


@pytest.mark.parametrize(("branch", "done"), [("release/2026-12-21-03", True), ("release/2026-12-21-urgent-0300", False)])
def test_slot_published_by_another_worker_is_not_launched(tmp_path: Path, repo: Path, branch: str, done: bool) -> None:
    _git(repo, "checkout", "-q", "-b", "work")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "採番")
    _git(repo, "checkout", "-q", "-b", "merged", "origin/master")
    _git(repo, "merge", "-q", "--no-ff", "-m", f"Merge pull request #404 from ak110/{branch}", "work")
    _git(repo, "update-ref", "refs/remotes/origin/master", "HEAD")
    ops = _Submitted(tmp_path, supervisor_records.Launch("started", "publication"))
    schedule.advance(tmp_path, Mock(start=ops.start), "owner", _NOW)
    assert bool(ops.keys) is not done
    assert (f"公開済み {_git(repo, 'rev-parse', 'HEAD')}" in schedule.history(tmp_path)[0]) is done
    assert bool(_rows(tmp_path)[0].get("done")) is done


@pytest.mark.parametrize(
    ("label", "publishes", "elapsed", "launched"),
    [
        pytest.param("post-release-844", None, 0, True, id="公開後の確認の担当"),
        pytest.param("task", "repo", 0, False, id="同じリポジトリを公開中"),
        pytest.param("release-0300", "other", 0, True, id="別のリポジトリを公開中"),
        pytest.param("task", "repo", 24 * 3600, True, id="公開の途中で止まったまま続く担当"),
    ],
)
def test_only_a_worker_publishing_the_same_repository_blocks_the_launch(
    tmp_path: Path,
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    label: str,
    publishes: str | None,
    elapsed: float,
    launched: bool,
) -> None:
    info = Mock(cwd=str(repo), launch_info=Mock(task_role=None, prompt=""))
    monkeypatch.setattr(schedule.publication_workers.session_registry, "resolve", lambda _session: Mock(resume_info=info))
    rows = [{"session_id": "child", "label": label, "status": "running"}]
    monkeypatch.setattr(schedule.children, "atk", lambda *_a, **_kw: _listing(rows))
    if publishes:
        other = git_repository.init_repository(tmp_path / "other", files={"a": "b"}, commit_message="初回")
        tree = tmp_path / "release-tree"
        _git({"repo": repo, "other": other}[publishes], "worktree", "add", "--detach", str(tree))
        with monkeypatch.context() as child:
            child.setenv(agents_db.AGENT_ENV, "child")
            publication_mark.begin(tree)
    now = time.time()
    monkeypatch.setattr(publication_mark.time, "time", lambda: now + elapsed)
    ops = _Submitted(tmp_path, supervisor_records.Launch("started", "publication"))
    schedule.advance(tmp_path, Mock(start=ops.start), "owner", _NOW)
    assert bool(ops.keys) is launched
    assert (f"公開担当の終了待ち: {label}" in schedule.history(tmp_path)[0]) is not launched


def test_older_slot_is_left_to_the_next_one(tmp_path: Path, repo: Path) -> None:
    del repo
    failed = _Submitted(tmp_path, supervisor_records.Launch("failed", detail="起動を受け付けなかった"))
    schedule.advance(tmp_path, Mock(start=failed.start), "owner", _NOW)
    later = _Submitted(tmp_path, supervisor_records.Launch("started", "publication"))
    schedule.advance(tmp_path, Mock(start=later.start), "owner", _NOW + 6 * 3600)
    old, new = _rows(tmp_path)
    assert old["done"] and "見送り" in str(old["status"]) and "起動を受け付けなかった" in str(old["status"])
    assert new["session"] == "publication" and len(later.keys) == 1
    assert schedule.display_time.format_display_iso(str(new["slot"])) in str(old["status"])
    assert schedule.display_time.format_display_time(_NOW + 120) in str(old["status"])


def test_pending_release_stays_with_its_repository(tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    other = scheduled_release_support.configure(tmp_path / "other")
    repos = {"repo": {"path": str(repo)}, "other": {"path": str(other)}}
    monkeypatch.setattr(schedule.publication_scope, "repositories", lambda: repos)
    monkeypatch.setattr(schedule, "_published", lambda *_args: None)
    ops = Mock()
    ops.start.return_value = supervisor_records.Launch("full")
    schedule.advance(tmp_path, ops, "owner", _NOW)
    before = _rows(tmp_path)
    assert len(before) == 1
    (repo / "pyproject.toml").unlink()
    ops.start.reset_mock()
    schedule.advance(tmp_path, ops, "owner", _NOW + 61)
    ops.start.assert_not_called()
    schedule.advance(tmp_path, ops, "owner", _NOW + 6 * 3600)
    assert _rows(tmp_path)[:1] == before
    assert ops.start.call_args.args[1]["cwd"] == str(other)


def test_sweep_removes_expired_attempts_but_keeps_the_open_slot(tmp_path: Path) -> None:
    supervisor = tmp_path / "supervisor"
    for name in ("release-1-0", "release-2-0"):
        (supervisor / name).mkdir(parents=True)
        (supervisor / name / "candidate.json").touch()
    (supervisor / "scheduled-releases.json").write_text(json.dumps({"1": {"done": True}, "2": {}}), encoding="utf-8")
    later = (supervisor / "release-1-0").stat().st_mtime + retention.RETENTION_SECONDS + 60
    kept = schedule.open_records(supervisor)
    assert retention.sweep(tmp_path, later - 120, kept, None, print) == []
    assert retention.sweep(tmp_path, later, kept, None, print) == [supervisor / "release-1-0"]
    assert (supervisor / "release-2-0" / "candidate.json").exists()


@pytest.mark.parametrize("state", ["interrupted", "pending"])
def test_older_slot_with_a_worker_or_an_undecided_launch_is_continued(tmp_path: Path, repo: Path, state: str) -> None:
    del repo
    cutoff = _NOW - 60 + 5 * 3600
    status = {"first": "failed"}
    ops = Mock(info=lambda session: supervisor_records.SessionInfo(status.get(session, "running")))
    if state == "interrupted":
        ops.start.return_value = supervisor_records.Launch("started", "first")
        schedule.advance(tmp_path, ops, "owner", _NOW)
        base = tmp_path / ops.start.call_args.args[0]
        (base / "progress.json").write_text(json.dumps({"reason": "検収中", "step": "工程8"}), encoding="utf-8")
    else:
        ops.start.return_value = supervisor_records.Launch("pending")
        schedule.advance(tmp_path, ops, "owner", cutoff - 30)
    ops.start.side_effect = lambda key, _arguments: supervisor_records.Launch("started", f"session-{key}")
    for offset in range(30, 600, 61):
        schedule.advance(tmp_path, ops, "owner", cutoff + offset)
    old, new = _rows(tmp_path)
    assert str(old["session"]).startswith("session-release-") and not old.get("done")
    assert old["session"] != new["session"]


def test_a_worker_starting_after_a_long_queue_can_still_publish_the_slot(tmp_path: Path, repo: Path) -> None:
    del repo
    ops = _Submitted(tmp_path, supervisor_records.Launch("pending"))
    waited = 3 * supervisor_records.LAUNCH_TIMEOUT_SECONDS
    for second in range(0, waited, 61):
        schedule.advance(tmp_path, Mock(start=ops.start), "owner", _NOW + second)
    (line,) = schedule.history(tmp_path)
    assert "起動待ち" in line and "失敗" not in line
    assert (tmp_path / ops.keys[0]).is_dir() and len(list((tmp_path / "launch").iterdir())) == 1

    ops.launch = supervisor_records.Launch("started", "publication")
    schedule.advance(tmp_path, Mock(start=ops.start), "owner", _NOW + waited + 61)
    assert len(set(ops.keys)) == 1, "同じ試行の起動だけを照会する"
    (row,) = _rows(tmp_path)
    assert row["session"] == "publication" and row["attempt"] == 0 and "failures" not in row


def test_a_launch_refused_while_full_yields_to_a_publication_started_meanwhile(
    tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del repo
    ops = _Submitted(tmp_path, supervisor_records.Launch("full"))
    schedule.advance(tmp_path, Mock(start=ops.start), "owner", _NOW)
    monkeypatch.setattr(schedule, "_busy", lambda *_args: ["task"])
    schedule.advance(tmp_path, Mock(start=ops.start), "owner", _NOW + 61)
    (row,) = _rows(tmp_path)
    assert len(ops.keys) == 1 and "終了待ち" in str(row["status"]) and row["attempt"] == 0
    monkeypatch.setattr(schedule, "_busy", lambda *_args: [])
    ops.launch = supervisor_records.Launch("started", "publication")
    schedule.advance(tmp_path, Mock(start=ops.start), "owner", _NOW + 122)
    assert _rows(tmp_path)[0]["session"] == "publication" and len(set(ops.keys)) == 1


def test_reason_keeps_the_end_of_a_long_response(tmp_path: Path, repo: Path) -> None:
    del repo
    detail = f"起動を受け付けなかった: 終了1: {'経過の行 ' * 120}RuntimeError: 実際の原因"
    ops = _Submitted(tmp_path, supervisor_records.Launch("failed", detail=detail))
    schedule.advance(tmp_path, Mock(start=ops.start), "owner", _NOW)
    (line,) = schedule.history(tmp_path)
    assert "起動を受け付けなかった" in line and "RuntimeError: 実際の原因" in line


def _ending_publisher(directory: Path, progress: dict[str, str]) -> Mock:
    def start(key: str, arguments: dict[str, dict[str, str]]) -> supervisor_records.Launch:
        base = Path(arguments["params"]["引き継ぎ記録先"]).parent
        assert base == directory / key
        (base / "progress.json").write_text(json.dumps(progress), encoding="utf-8")
        return supervisor_records.Launch("started", key)

    return Mock(start=Mock(side_effect=start), info=lambda _session: supervisor_records.SessionInfo("completed"))


def test_a_publisher_ending_for_the_same_reason_backs_off_then_stops(tmp_path: Path, repo: Path) -> None:
    del repo
    ops = _ending_publisher(tmp_path, {"reason": "GitHubの認証が切れている", "step": "工程6の公開"})
    for second in range(0, 3 * 3600, 60):
        schedule.advance(tmp_path, ops, "owner", _NOW + second)
    assert ops.start.call_count == 6
    (row,) = _rows(tmp_path)
    assert row["stopped"] and not row.get("done")
    (line,) = schedule.history(tmp_path)
    assert "None" not in line
    assert "6回終わった" in line and "GitHubの認証が切れている" in line and "工程6の公開" in line


def test_a_publisher_making_progress_is_counted_from_the_start(tmp_path: Path, repo: Path) -> None:
    del repo
    progress = {"reason": "CIの失敗", "step": "工程4"}
    ops = _ending_publisher(tmp_path, progress)
    second = 0
    while ops.start.call_count < 5:
        schedule.advance(tmp_path, ops, "owner", _NOW + second)
        second += 60
    progress["step"] = "工程6"
    count = 0
    while ops.start.call_count < 10:
        schedule.advance(tmp_path, ops, "owner", _NOW + second)
        second += 60
        count += 1
        assert count < 300, "再開位置が進んだ後は、続けて起動する"
    assert not _rows(tmp_path)[0].get("stopped")


def test_ci_failed_outcome_finishes_without_relaunching_and_stays_distinct_from_regression(tmp_path: Path, repo: Path) -> None:
    candidate = _git(repo, "rev-parse", "HEAD")
    cutoff = _cutoff(repo, _NOW)
    failed_ci = "https://github.com/ak110/dotfiles/actions/runs/52072821336"

    def start(key: str, arguments: dict[str, dict[str, str]]) -> supervisor_records.Launch:
        base = Path(arguments["params"]["引き継ぎ記録先"]).parent
        (base / "candidate.json").write_text(
            json.dumps({"cutoff": cutoff, "exit": 0, "candidate": candidate, "ci_run": "https://example.invalid/ci/1"}),
            encoding="utf-8",
        )
        (base / "result.json").write_text(
            json.dumps({"outcome": "ci_failed", "candidate": candidate, "ci_run": failed_ci}),
            encoding="utf-8",
        )
        return supervisor_records.Launch("started", key)

    ops = Mock(start=Mock(side_effect=start), info=lambda _session: supervisor_records.SessionInfo("completed"))
    schedule.advance(tmp_path, ops, "owner", _NOW)
    schedule.advance(tmp_path, ops, "owner", _NOW + 61)
    schedule.advance(tmp_path, ops, "owner", _NOW + 300)

    assert ops.start.call_count == 1
    (row,) = _rows(tmp_path)
    assert row["done"] is True
    status = str(row["status"])
    assert "CI失敗で候補除外" in status
    assert "既知の退行" not in status
    assert candidate in status and failed_ci in status


def test_verdict_distinguishes_released_regression_and_ci_failed(tmp_path: Path, repo: Path) -> None:
    cause = _git(repo, "rev-parse", "HEAD")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "候補")
    candidate = _git(repo, "rev-parse", "HEAD")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "リリース")
    head = _git(repo, "rev-parse", "HEAD")
    _git(repo, "update-ref", "refs/remotes/origin/master", head)
    evidence = {"exit": 0, "cutoff": "cut", "candidate": candidate, "ci_run": "https://example.invalid/ci/1"}

    released = schedule.verdict(repo, "master", "cut", evidence, {"outcome": "released", "candidate": candidate, "head": head})
    assert released is not None and released.startswith(f"公開済み {head}")

    regression = schedule.verdict(
        repo,
        "master",
        "cut",
        evidence,
        {
            "outcome": "regression",
            "candidate": candidate,
            "wi": "20261227-000000-001.md",
            "cause": cause,
            "fix": None,
            "unfixed": "未修正",
        },
    )
    assert regression is not None and regression.startswith("既知の退行 ")

    ci_failed = schedule.verdict(
        repo, "master", "cut", evidence, {"outcome": "ci_failed", "candidate": candidate, "ci_run": "52072821336"}
    )
    assert ci_failed is not None and ci_failed.startswith("CI失敗で候補除外")
    assert candidate in ci_failed and "52072821336" in ci_failed and "既知の退行" not in ci_failed
    assert (
        schedule.verdict(repo, "master", "cut", evidence, {"outcome": "ci_failed", "candidate": candidate, "ci_run": "  "})
        is None
    )
    assert (
        schedule.verdict(repo, "master", "cut", evidence, {"outcome": "ci_failed", "candidate": cause, "ci_run": "52072821336"})
        is None
    )
    del tmp_path


def test_temporary_interruption_still_resumes_on_next_poll(tmp_path: Path, repo: Path) -> None:
    candidate = _git(repo, "rev-parse", "HEAD")
    cutoff = _cutoff(repo, _NOW)

    def start(key: str, arguments: dict[str, dict[str, str]]) -> supervisor_records.Launch:
        base = Path(arguments["params"]["引き継ぎ記録先"]).parent
        if key.endswith("-0"):
            (base / "candidate.json").write_text(
                json.dumps({"cutoff": cutoff, "exit": 0, "candidate": candidate, "ci_run": "https://example.invalid/ci/1"}),
                encoding="utf-8",
            )
            (base / "progress.json").write_text(
                json.dumps({"reason": "一時中断", "step": "工程4のCI確認"}),
                encoding="utf-8",
            )
        return supervisor_records.Launch("started", key)

    ops = Mock(start=Mock(side_effect=start), info=lambda _session: supervisor_records.SessionInfo("completed"))
    schedule.advance(tmp_path, ops, "owner", _NOW)
    schedule.advance(tmp_path, ops, "owner", _NOW + 61)
    assert not _rows(tmp_path)[0].get("done")
    schedule.advance(tmp_path, ops, "owner", _NOW + 61 + 121)
    assert ops.start.call_count == 2
