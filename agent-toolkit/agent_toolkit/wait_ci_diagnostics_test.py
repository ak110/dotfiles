"""CI待機の主題別テスト。"""

from __future__ import annotations

import os
import pathlib
import signal
import subprocess
import sys
import time
from unittest import mock

import pytest

from agent_toolkit import wait_ci
from agent_toolkit._atk import wait_ci_forge
from agent_toolkit._testing.wait_ci_support import (
    _git_repository,
    _job,
    _main_args,
    _next_action,
    _run,
    _run_wait,
    _write_test_baseline,
)

__all__ = ["_git_repository"]


class TestSignalHandling:
    @pytest.mark.skipif(sys.platform == "win32", reason="WindowsのSIGTERMはPythonハンドラを呼び出さない")
    def test_sigterm_exits_with_interrupted_code(self, tmp_path: pathlib.Path, git_repository: tuple[pathlib.Path, str]):
        """SIGTERM受信時に`EXIT_INTERRUPTED`を返すことを実プロセスで確認する。

        CI照会へ到達した通知を受けてからシグナルを送る。
        ハンドラ登録前の中断と照会中の中断を分けて検証する。

        併せてstderrへ`reentrant call`が出ないことを確認する。ハンドラが`print`で
        書くと`sys.stderr`の`BufferedWriter`へ再入し得るため、その回帰を検出する。

        子プロセスは`--sha`を`git rev-parse`で解決するため、テスト用repositoryを作業ディレクトリに
        与える。共通fixtureがgitのglobal・system設定を遮断するので、本リポジトリの作業ツリーを
        使うと所有者が異なる実行環境で解決に失敗する。
        """
        repository, baseline_sha = git_repository
        baseline_path = tmp_path / "baseline.json"
        _write_test_baseline(baseline_path, sha=baseline_sha)
        arguments = [
            "--baseline",
            str(baseline_path),
            "--forge=github",
            "--repo=owner/repository",
            "--ref=refs/heads/main",
            "--source-ref=HEAD",
            f"--sha={baseline_sha}",
            "--poll-interval=5",
            "--registration-grace=30",
            "--timeout=60",
            "--subprocess-timeout=2",
        ]
        ready = tmp_path / "query.ready"
        child_code = (
            "import pathlib, threading, wait_ci\n"
            "from agent_toolkit._atk import wait_ci_forge\n"
            "def query(*_args, **_kwargs):\n"
            f"    pathlib.Path({str(ready)!r}).touch()\n"
            "    assert threading.Event().wait(30), '照会の保持上限'\n"
            "    return []\n"
            "wait_ci_forge._gh_run_list = query\n"
            f"raise SystemExit(wait_ci.main({arguments!r}))\n"
        )
        with subprocess.Popen(
            [sys.executable, "-c", child_code],
            cwd=repository,
            env={**os.environ, "PYTHONPATH": str(pathlib.Path(__file__).parent)},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        ) as proc:
            try:
                deadline = time.monotonic() + 30
                while not ready.exists():
                    assert proc.poll() is None and time.monotonic() < deadline
                    time.sleep(0.01)
                proc.send_signal(signal.SIGTERM)
                _, stderr_text = proc.communicate(timeout=15)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
        assert "reentrant call" not in stderr_text, stderr_text
        assert proc.returncode == wait_ci.EXIT_INTERRUPTED
        assert "次の操作: 同じ引数で再実行すると待機を再開できる" in stderr_text


class TestNextActionOnNonZeroExit:
    """非0の終了では、失敗の種類ごとに実在するコマンドやオプションを名指す次の操作を標準エラーへ書く。"""

    @pytest.mark.parametrize(
        ("kwargs", "expected_code", "expected_names"),
        [
            (
                {"run_list_fn": lambda _s: [_run(conclusion="failure")]},
                wait_ci.EXIT_CI_FAILED,
                ["gh run view 1", "--repo owner/repository", "--json jobs", "actions/jobs/<job ID>/logs"],
            ),
            ({"run_list_fn": lambda _s: [], "registration_grace": 100.0, "timeout": 1.0}, wait_ci.EXIT_TIMEOUT, ["--timeout"]),
            (
                {
                    "run_list_fn": lambda _s: [_run(status="in_progress", conclusion=None)],
                    "registration_grace": 0.0,
                    "timeout": 3.0,
                },
                wait_ci.EXIT_TIMEOUT,
                ["--timeout"],
            ),
            ({"run_list_fn": lambda _s: [], "registration_grace": 5.0}, wait_ci.EXIT_NO_RUNS, ["--registration-grace"]),
            (
                {"run_list_fn": mock.Mock(side_effect=wait_ci.RunListError("boom"))},
                wait_ci.EXIT_GH_ERROR,
                ["gh auth status", "glab auth status"],
            ),
            ({"run_list_fn": lambda _s: [_run(conclusion="cancelled")]}, wait_ci.EXIT_CI_FAILED, ["--follow-cancelled"]),
            (
                {
                    "run_list_fn": lambda _s: [_run(conclusion="cancelled")],
                    "follow_cancelled": True,
                    "follow_target_fn": lambda _a: wait_ci.FollowTarget("diverged"),
                },
                wait_ci.EXIT_GH_ERROR,
                ["push先のブランチが対象SHAを含まなくなった", "置き換えた主体と理由"],
            ),
        ],
    )
    def test_wait_paths_write_next_action(
        self,
        capsys: pytest.CaptureFixture[str],
        kwargs: dict,
        expected_code: int,
        expected_names: list[str],
    ) -> None:
        assert _run_wait(**kwargs) == expected_code
        next_action = _next_action(capsys.readouterr().err)
        assert all(name in next_action for name in expected_names)

    @pytest.mark.parametrize("follow", [False, True])
    @pytest.mark.parametrize(("grace", "fail_at"), [(100.0, 1), (0.0, 2)])
    @pytest.mark.parametrize("record_type", ["job", "run"])
    def test_github_failure_guidance_matches_detected_target(
        self, capsys: pytest.CaptureFixture[str], follow: bool, grace: float, fail_at: int, record_type: str
    ) -> None:
        """各待機段階で検出したjobとrunを取り違えず、終了待機を増やさず案内する。"""
        calls = 0

        def run_list(sha: str) -> list[dict]:
            nonlocal calls
            if follow and sha == "sha1":
                return [_run(conclusion="cancelled")]
            calls += 1
            failed = calls >= fail_at and record_type == "run"
            records = [_run(db_id=303, head_sha=sha, status="in_progress", conclusion=None)]
            if failed:
                records[0].update(status="completed", conclusion="failure")
                records.append(_run(db_id=304, name="pending", head_sha=sha, status="in_progress", conclusion=None))
            return records

        def job_list(run: dict) -> list[dict]:
            if run["databaseId"] == 303 and calls >= fail_at and record_type == "job":
                return [_job(db_id=904, conclusion="failure")]
            return []

        assert (
            _run_wait(
                run_list,
                repository="https://github.example.com/team/project.git",
                registration_grace=grace,
                follow_cancelled=follow,
                job_list_fn=job_list,
            )
            == wait_ci.EXIT_NEW_FAILURE
        )
        action = _next_action(capsys.readouterr().err)
        assert calls == fail_at
        if record_type == "job":
            assert "repos/team/project/actions/jobs/904/logs" in action
            assert "--hostname github.example.com" in action
            assert "--allow-escape-sequences" in action
            assert "managed-tempの中のファイルへ保存" in action
            assert "--log-failed" not in action
        else:
            assert "gh run view 303 --repo github.example.com/team/project --json jobs" in action
            assert "repos/team/project/actions/jobs/<job ID>/logs" in action
            assert "--log-failed" not in action

    def test_terminal_non_success_guidance_uses_failed_run(self, capsys: pytest.CaptureFixture[str]) -> None:
        """早期失敗に含まれない終了状態でも成功runのIDを案内しない。"""
        assert _run_wait(lambda _sha: [_run(db_id=301), _run(db_id=302, conclusion="skipped")]) == wait_ci.EXIT_CI_FAILED
        assert "gh run view 302 --repo owner/repository --json jobs" in _next_action(capsys.readouterr().err)

    def test_terminal_github_guidance_includes_only_cancelled_jobs_of_non_successful_runs(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        results = {
            301: [_job(db_id=901, name="失敗ジョブ", conclusion="failure")],
            302: [
                {
                    **_job(db_id=902, name="打ち切りジョブA", conclusion="cancelled"),
                    "checkRunUrl": "https://github.example.com/api/v3/repos/team/project/check-runs/42",
                },
                _job(db_id=903, name="打ち切りジョブB", conclusion="cancelled"),
            ],
            303: [_job(db_id=904, name="成功runの打ち切り", conclusion="cancelled")],
        }
        assert (
            _run_wait(
                lambda _sha: [
                    _run(db_id=301, conclusion="failure"),
                    _run(db_id=302, name="別workflow", conclusion="cancelled"),
                    _run(db_id=303),
                ],
                job_list_fn=lambda run: results[run["databaseId"]],
                repository="https://github.example.com/team/project.git",
            )
            == wait_ci.EXIT_CI_FAILED
        )
        _, err = capsys.readouterr()
        assert "打ち切りジョブA (cancelled)" in err
        assert "/check-runs/42/annotations" in err
        assert "actions/jobs/902/logs" in err
        assert "--hostname github.example.com" in err
        assert "打ち切りジョブB (cancelled)" in err
        assert "actions/jobs/903/logs" in err
        assert "成功runの打ち切り" not in err

    @pytest.mark.parametrize("follow", [False, True])
    def test_all_cancelled_gitlab_guidance_only_at_terminal_failure(
        self, capsys: pytest.CaptureFixture[str], follow: bool
    ) -> None:
        assert _run_wait(
            lambda sha: (
                [_run(db_id=301, head_sha=sha, conclusion="cancelled")] if sha == "sha1" else [_run(db_id=302, head_sha=sha)]
            ),
            forge="gitlab",
            follow_cancelled=follow,
            job_list_fn=lambda run: (
                [
                    {
                        **_job(db_id=904, name="元の打ち切り", conclusion="cancelled"),
                        "url": "https://gitlab.example/team/project/-/jobs/904",
                    }
                ]
                if run["databaseId"] == 301
                else []
            ),
        ) == (wait_ci.EXIT_SUCCESS if follow else wait_ci.EXIT_CI_FAILED)
        _, err = capsys.readouterr()
        assert ("元の打ち切り" in err) is not follow
        assert ("https://gitlab.example/team/project/-/jobs/904" in err) is not follow
        assert ("glab ci trace 904" in err) is not follow
        assert "/annotations" not in err

    def test_gitlab_failure_guidance_uses_job_trace(self, capsys: pytest.CaptureFixture[str]) -> None:
        """GitLabの失敗jobには検出したjob IDでtrace取得を案内する。"""
        assert (
            _run_wait(
                lambda _sha: [_run(db_id=303, status="in_progress", conclusion=None)],
                forge="gitlab",
                job_list_fn=lambda _run: [_job(db_id=904, status="failed", conclusion="failure")],
            )
            == wait_ci.EXIT_NEW_FAILURE
        )
        assert "glab ci trace 904 --repo owner/repository" in _next_action(capsys.readouterr().err)

    def test_sha_resolution_failure_names_git_fetch(self, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
        baseline = tmp_path / "baseline.json"
        _write_test_baseline(baseline)
        with mock.patch("subprocess.run", return_value=mock.Mock(stdout="", returncode=1, stderr="")):
            assert wait_ci.main(_main_args(baseline) + ["--timeout", "1"]) == wait_ci.EXIT_GH_ERROR
        assert "`git fetch`" in _next_action(capsys.readouterr().err)

    def test_baseline_mismatch_names_write_baseline_and_wait_sha(
        self, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        baseline = tmp_path / "baseline.json"
        _write_test_baseline(baseline)
        arguments = _main_args(baseline, sha=None)
        arguments[arguments.index("refs/heads/main")] = "refs/heads/other"
        assert wait_ci.main(arguments) == wait_ci.EXIT_GH_ERROR
        next_action = _next_action(capsys.readouterr().err)
        assert "`--write-baseline`" in next_action
        assert "`--wait-sha`" in next_action


@pytest.mark.parametrize("partial", [False, True])
def test_wait_does_not_report_success_or_unregistered_for_incomplete_discovery(
    partial: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    from agent_toolkit._atk.wait_ci_records import RunDiscovery

    monitored = []

    def jobs(run):
        monitored.append(run["databaseId"])
        return [_job()]

    result = _run_wait(
        lambda _sha: RunDiscovery([_run()] if partial else [], ("check suite 30: 未照合の候補あり",)),
        registration_grace=0,
        job_list_fn=jobs,
    )
    assert result == wait_ci.EXIT_GH_ERROR
    assert monitored == ([1] if partial else [])
    output = capsys.readouterr()
    assert "未照合の候補あり" in output.out + output.err
    assert "run未登録" not in output.out + output.err


def test_wait_monitors_supplemental_runs_again_during_completion() -> None:
    from agent_toolkit._atk.wait_ci_records import RunDiscovery

    calls = 0
    monitored = []

    def discover(_sha):
        nonlocal calls
        calls += 1
        if calls == 1:
            return RunDiscovery([_run(db_id=2)])
        return RunDiscovery([_run(db_id=2), _run(db_id=3)])

    def jobs(run):
        monitored.append(run["databaseId"])
        return [_job()]

    assert _run_wait(discover, registration_grace=0, job_list_fn=jobs, baseline_ids=frozenset({1})) == wait_ci.EXIT_SUCCESS
    assert monitored == [2, 2, 3]


@pytest.mark.parametrize("follow", [False, True], ids=["initial", "follow-cancelled"])
@pytest.mark.parametrize(
    ("case", "expected", "attempt_count"),
    [
        ("registered", wait_ci.EXIT_SUCCESS, 8),
        ("registration-grace", wait_ci.EXIT_GH_ERROR, 7),
        ("timeout-first", wait_ci.EXIT_TIMEOUT, 4),
        ("real-error-with-pending", wait_ci.EXIT_GH_ERROR, 3),
    ],
)
def test_wait_ci_distinguishes_registration_delay_and_real_fetch_failure(
    monkeypatch: pytest.MonkeyPatch, follow: bool, case: str, expected: int, attempt_count: int
) -> None:
    sha1, sha2 = "a" * 40, "b" * 40
    want = sha2 if follow else sha1
    suite = {"id": 30, "app": {"slug": "github-actions"}, "head_sha": want, "head_branch": "main"}
    lookups = 0

    def response(command, _timeout, _description):
        nonlocal lookups
        if command[:3] == ["gh", "run", "list"]:
            lookups += 1
            assert command[command.index("--commit") + 1] == want
            return []
        endpoint = command[4]
        if "/check-suites?" in endpoint:
            rows = [suite, {**suite, "id": 31}] if case == "real-error-with-pending" else [suite]
            return [{"total_count": len(rows), "check_suites": rows}]
        if "check_suite_id=" in endpoint:
            return [{"total_count": 0, "workflow_runs": []}]
        if "check-suites/31/check-runs" in endpoint:
            raise wait_ci.RunListError("合成の取得エラー")
        if "/check-runs?" in endpoint:
            rows = (
                [
                    {
                        "id": 19,
                        "head_sha": want,
                        "check_suite": {"id": 30},
                        "details_url": "https://github.com/owner/repository/actions/runs/10/job/19",
                    }
                ]
                if case == "registered" and lookups >= 5
                else []
            )
            return [{"total_count": len(rows), "check_runs": rows}]
        assert endpoint.endswith("/actions/runs/10")
        return {
            "id": 10,
            "head_sha": want,
            "head_branch": "main",
            "repository": {"full_name": "owner/repository"},
            "check_suite_id": 30,
            "event": "push",
            "status": "completed",
            "conclusion": "success",
        }

    monkeypatch.setattr(wait_ci_forge, "_run_forge_json_command", response)
    discover = wait_ci_forge._waiting_run_list_fn("github", "owner/repository", "main", 10.0)

    def runs(sha):
        if follow and sha == sha1:
            return [_run(conclusion="cancelled", db_id=1, head_sha=sha1)]
        return discover(sha)

    clock = 0.0

    def sleep(seconds):
        nonlocal clock
        clock += seconds

    cap = (9.0 if follow else 3.0) if case == "timeout-first" else 90.0
    code = wait_ci.wait_for_ci(
        sha1,
        cap,
        1.0,
        6.0,
        follow,
        10.0,
        repository="owner/repository",
        ref="refs/heads/main",
        baseline_ids=frozenset(),
        forge="github",
        sleep_fn=sleep,
        now_fn=lambda: clock,
        run_list_fn=runs,
        job_list_fn=lambda _run: [],
        follow_target_fn=lambda _sha: wait_ci.FollowTarget("descendant", (sha2,)),
    )
    assert code == expected
    assert lookups == attempt_count


@pytest.mark.parametrize("follow", [False, True], ids=["initial", "follow-cancelled"])
@pytest.mark.parametrize("lookup_elapsed", [0.0, 9.0], ids=["poll-overshoot", "lookup-overshoot"])
@pytest.mark.parametrize(
    ("remaining", "expected"),
    [
        (3.0, wait_ci.EXIT_TIMEOUT),
        (6.0, wait_ci.EXIT_GH_ERROR),
        (7.0, wait_ci.EXIT_GH_ERROR),
    ],
    ids=["timeout-first", "tie", "registration-first"],
)
def test_registration_pending_stops_at_first_deadline(
    follow: bool, lookup_elapsed: float, remaining: float, expected: int
) -> None:
    from agent_toolkit._atk.wait_ci_records import RunDiscovery

    sha1, sha2 = "a" * 40, "b" * 40
    clock = 0.0
    ticks = []
    lookups = 0
    grace = 6.0
    follow_start = grace if follow else 0.0

    def runs(sha):
        nonlocal clock, lookups
        if follow and sha == sha1:
            return [_run(conclusion="cancelled", db_id=1, head_sha=sha1)]
        assert sha == (sha2 if follow else sha1)
        lookups += 1
        if lookups == 2:
            clock += lookup_elapsed
        return RunDiscovery([], pending_registration=("合成の登録反映待ち",))

    def sleep(seconds):
        nonlocal clock
        ticks.append(seconds)
        clock += seconds

    code = wait_ci.wait_for_ci(
        sha1,
        follow_start + remaining,
        8.0,
        grace,
        follow,
        10.0,
        repository="owner/repository",
        ref="refs/heads/main",
        baseline_ids=frozenset(),
        sleep_fn=sleep,
        now_fn=lambda: clock,
        run_list_fn=runs,
        job_list_fn=lambda _run: [],
        follow_target_fn=lambda _sha: wait_ci.FollowTarget("descendant", (sha2,)),
    )
    assert code == expected
    assert ticks == ([grace] if follow else []) + [min(grace, remaining)]
    assert clock == follow_start + min(grace, remaining) + lookup_elapsed
    assert lookups == 2


def test_completion_does_not_accept_completed_runs_when_other_registration_is_pending(capsys):
    from agent_toolkit._atk.wait_ci_records import RunDiscovery

    calls = 0

    def discover(_sha):
        nonlocal calls
        calls += 1
        return RunDiscovery(
            [_run()],
            pending_registration=("別suiteの登録反映待ち",) if calls > 1 else (),
        )

    code = _run_wait(discover, registration_grace=0)
    assert code == wait_ci.EXIT_GH_ERROR and calls == 4
    output = capsys.readouterr()
    assert "別suiteの登録反映待ち" in output.out + output.err
    assert "run未登録" not in output.out + output.err


@pytest.mark.parametrize("partial", [False, True])
def test_baseline_does_not_save_while_a_suite_has_pending_registration(tmp_path, monkeypatch, partial):
    from agent_toolkit._atk.wait_ci_records import RunDiscovery

    baseline = tmp_path / "baseline.json"
    discover = RunDiscovery([_run()] if partial else [], pending_registration=("suiteの登録反映待ち",))
    monkeypatch.setattr(wait_ci, "_waiting_run_list_fn", lambda *_args, **_kwargs: lambda _sha: discover)
    assert (
        wait_ci.main(
            [
                "--forge=github",
                "--repo=owner/repository",
                "--ref=refs/heads/main",
                "--source-ref=HEAD",
                "--sha=" + "a" * 40,
                "--write-baseline",
                str(baseline),
            ]
        )
        == wait_ci.EXIT_GH_ERROR
    )
    assert not baseline.exists()
