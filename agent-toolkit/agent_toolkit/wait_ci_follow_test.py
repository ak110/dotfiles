"""CI待機の主題別テスト。"""

from __future__ import annotations

import json
import pathlib
from typing import Any

import pytest

from agent_toolkit import wait_ci
from agent_toolkit._atk import wait_ci_forge, wait_ci_polling
from agent_toolkit._testing.wait_ci_support import (
    _follow_target,
    _git_repository,
    _job,
    _next_action,
    _run,
    _run_wait,
)

__all__ = ["_git_repository"]


class TestUnifiedCompletionLoop:
    """主SHA・後続SHAが共有する完了待機ループを同一条件で検証する。"""

    def _run_completion(self, fetch, follow_mode: bool, now_fn):
        """共通の待機条件でsnapshotの取得と時刻だけを差し替える。"""
        return wait_ci._wait_for_completion(  # noqa: SLF001
            start=0.0,
            timeout=10.0,
            poll_interval=1.0,
            expected_ids={1},
            fetch_fn=fetch,
            select_fn=lambda candidates: candidates,
            forge="github",
            repository="owner/repository",
            sleep_fn=lambda _seconds: None,
            now_fn=now_fn,
            consecutive_failures=0,
            follow_mode=follow_mode,
            follow_cancelled=False,
            reported=set(),
            save=None,
        )

    @pytest.mark.parametrize("follow_mode", [False, True])
    def test_snapshot_failure_recovers(self, follow_mode: bool) -> None:
        """一時的な取得失敗後の成功を両方の待機処理で受理する。"""
        calls = 0

        def fetch() -> wait_ci_polling._WaitSnapshot:  # noqa: SLF001
            nonlocal calls
            calls += 1
            if calls == 1:
                raise wait_ci.RunListError("transient completion failure")
            return [_run()], [], set(), (), ()

        result, runs, _ = self._run_completion(fetch, follow_mode, lambda: float(calls))

        assert result == wait_ci.EXIT_SUCCESS
        assert runs == [_run()]

    @pytest.mark.parametrize("follow_mode", [False, True])
    def test_three_snapshot_failures_return_gh_error(self, follow_mode: bool) -> None:
        """3回連続取得失敗を両方の待機処理で同じ終了コードへ変換する。"""

        def fetch() -> wait_ci_polling._WaitSnapshot:  # noqa: SLF001
            raise wait_ci.RunListError("completion failure")

        result, runs, _ = self._run_completion(fetch, follow_mode, lambda: 0.0)

        assert result == wait_ci.EXIT_GH_ERROR
        assert not runs


class TestFollowCancelled:
    def _run_list_dispatch(self, cancelled_runs, follow_map):

        def _fn(sha):
            if sha == "sha1":
                return cancelled_runs
            return follow_map.get(sha, [])

        return _fn

    @pytest.mark.parametrize(("registration_grace", "failing_from_call"), [(100.0, 1), (0.0, 2)])
    def test_failed_job_of_running_follow_run_ends_wait(self, registration_grace: float, failing_from_call: int):
        """後続runが実行中のまま、登録時か登録後の完了待ちで現れた失敗ジョブで待機を終える。  pyfltr: allow-comment"""
        cancelled = [_run(conclusion="cancelled", db_id=1, head_sha="sha1")]
        follow = [_run(status="in_progress", conclusion=None, db_id=2, head_sha="sha2")]
        calls = {"n": 0}

        def job_list_fn(run):
            if run["databaseId"] != 2:
                return []
            calls["n"] += 1
            return [_job(conclusion="failure")] if calls["n"] >= failing_from_call else []

        assert (
            _run_wait(
                self._run_list_dispatch(cancelled, {"sha2": follow}),
                follow_cancelled=True,
                registration_grace=registration_grace,
                follow_shas_fn=lambda _b: ["sha2"],
                job_list_fn=job_list_fn,
            )
            == wait_ci.EXIT_NEW_FAILURE
        )
        assert calls["n"] == failing_from_call

    def test_follow_job_failures_retry_three_times(self):
        cancelled = [_run(conclusion="cancelled", db_id=1, head_sha="sha1")]
        follow = [_run(db_id=2, head_sha="sha2")]

        def job_list_fn(run):
            if run["databaseId"] == 2:
                raise wait_ci.RunListError("follow jobs failure")
            return []

        assert (
            _run_wait(
                self._run_list_dispatch(cancelled, {"sha2": follow}),
                follow_cancelled=True,
                registration_grace=100.0,
                follow_shas_fn=lambda _b: ["sha2"],
                job_list_fn=job_list_fn,
            )
            == wait_ci.EXIT_GH_ERROR
        )

    def test_follow_registration_grace_ending_on_job_failure_returns_gh_error(self):
        """後続SHA登録猶予末の直近ジョブ取得失敗は、1回の呼び出しの失敗だけで即時GH_ERRORとする。"""
        cancelled = [_run(conclusion="cancelled", db_id=1, head_sha="sha1")]
        follow = [_run(db_id=2, head_sha="sha2")]
        calls = {"n": 0}

        def job_list_fn(run):
            if run["databaseId"] != 2:
                return []
            calls["n"] += 1
            raise wait_ci.RunListError("follow jobs failure")

        assert (
            _run_wait(
                self._run_list_dispatch(cancelled, {"sha2": follow}),
                follow_cancelled=True,
                registration_grace=0.0,
                follow_shas_fn=lambda _b: ["sha2"],
                job_list_fn=job_list_fn,
            )
            == wait_ci.EXIT_GH_ERROR
        )
        assert calls["n"] == 1

    def test_follow_cancelled_returns_success_when_follow_succeeds(self):
        cancelled = [_run(conclusion="cancelled", db_id=1, head_sha="sha1")]
        follow = [_run(conclusion="success", db_id=2, head_sha="sha2")]
        assert (
            _run_wait(
                self._run_list_dispatch(cancelled, {"sha2": follow}),
                follow_cancelled=True,
                follow_shas_fn=lambda _b: ["sha2"],
            )
            == wait_ci.EXIT_SUCCESS
        )

    def test_all_cancelled_without_flag_returns_ci_failed(self):
        cancelled = [_run(conclusion="cancelled")]
        assert _run_wait(lambda _s: cancelled) == wait_ci.EXIT_CI_FAILED

    def test_follow_cancelled_returns_ci_failed_when_follow_fails(self):
        cancelled = [_run(conclusion="cancelled", db_id=1, head_sha="sha1")]
        follow = [_run(conclusion="failure", db_id=2, head_sha="sha2")]
        assert (
            _run_wait(
                self._run_list_dispatch(cancelled, {"sha2": follow}),
                follow_cancelled=True,
                follow_shas_fn=lambda _b: ["sha2"],
            )
            == wait_ci.EXIT_CI_FAILED
        )

    def test_diverged_destination_ends_without_waiting(self, capsys: pytest.CaptureFixture[str]):
        cancelled = [_run(conclusion="cancelled")]
        calls = {"n": 0}

        def follow_target(_base):
            calls["n"] += 1
            return wait_ci.FollowTarget("diverged")

        assert (
            _run_wait(lambda _s: cancelled, follow_cancelled=True, timeout=1000.0, follow_target_fn=follow_target)
            == wait_ci.EXIT_GH_ERROR
        )
        assert calls["n"] == 1
        next_action = _next_action(capsys.readouterr().err)
        assert "置き換えた主体と理由" in next_action
        assert "--source-ref" not in next_action

    def test_follow_target_query_failures_retry_three_times(self):
        cancelled = [_run(conclusion="cancelled")]
        calls = {"n": 0}

        def follow_target(_base):
            calls["n"] += 1
            raise wait_ci.RunListError("compare failure")

        assert (
            _run_wait(lambda _s: cancelled, follow_cancelled=True, timeout=1000.0, follow_target_fn=follow_target)
            == wait_ci.EXIT_GH_ERROR
        )
        assert calls["n"] == 3

    def test_no_follow_commit_generated_times_out(self):
        cancelled = [_run(conclusion="cancelled")]
        assert (
            _run_wait(
                lambda _s: cancelled,
                follow_cancelled=True,
                timeout=3.0,
                registration_grace=0.0,
                follow_shas_fn=lambda _b: [],
            )
            == wait_ci.EXIT_TIMEOUT
        )

    def test_follow_commit_exists_but_no_run_registered_times_out(self):
        cancelled = [_run(conclusion="cancelled")]
        assert (
            _run_wait(
                self._run_list_dispatch(cancelled, {}),
                follow_cancelled=True,
                timeout=3.0,
                registration_grace=0.0,
                follow_shas_fn=lambda _b: ["sha2"],
            )
            == wait_ci.EXIT_TIMEOUT
        )

    def test_delayed_follow_commit_registration_still_succeeds(self):
        cancelled = [_run(conclusion="cancelled", db_id=1, head_sha="sha1")]
        follow = [_run(conclusion="success", db_id=2, head_sha="sha2")]
        calls = {"n": 0}

        def delayed_follow_shas(_b):
            calls["n"] += 1
            return ["sha2"] if calls["n"] >= 3 else []

        assert (
            _run_wait(
                self._run_list_dispatch(cancelled, {"sha2": follow}),
                follow_cancelled=True,
                registration_grace=0.0,
                follow_shas_fn=delayed_follow_shas,
            )
            == wait_ci.EXIT_SUCCESS
        )

    def test_staged_follow_sha_registration_waits_for_grace(self):
        cancelled = [_run(conclusion="cancelled", db_id=1, head_sha="sha1")]
        follow_sha2 = [_run(name="wf2", conclusion="success", db_id=2, head_sha="sha2")]
        follow_sha3 = [_run(name="wf3", conclusion="success", db_id=3, head_sha="sha3")]
        calls = {"n": 0}

        def staged_follow_shas(_b):
            calls["n"] += 1
            return ["sha2", "sha3"] if calls["n"] >= 2 else ["sha2"]

        assert (
            _run_wait(
                self._run_list_dispatch(cancelled, {"sha2": follow_sha2, "sha3": follow_sha3}),
                follow_cancelled=True,
                registration_grace=5.0,
                follow_shas_fn=staged_follow_shas,
            )
            == wait_ci.EXIT_SUCCESS
        )

    def test_multiple_workflows_register_progressively_on_same_follow_sha(self):
        cancelled = [_run(conclusion="cancelled", db_id=1, head_sha="sha1")]
        calls = {"n": 0}

        def staged_run_list(sha):
            if sha == "sha1":
                return cancelled
            calls["n"] += 1
            wf1 = _run(name="wf1", conclusion="success", db_id=2, head_sha="sha2")
            wf2_pending = _run(name="wf2", conclusion=None, status="in_progress", db_id=3, head_sha="sha2")
            wf2_done = _run(name="wf2", conclusion="success", db_id=3, head_sha="sha2")
            if calls["n"] == 1:
                return [wf1]
            if calls["n"] == 2:
                return [wf1, wf2_pending]
            return [wf1, wf2_done]

        assert (
            _run_wait(
                staged_run_list,
                follow_cancelled=True,
                registration_grace=2.0,
                follow_shas_fn=lambda _b: ["sha2"],
            )
            == wait_ci.EXIT_SUCCESS
        )
        assert calls["n"] >= 3

    def test_follow_phase_incomplete_run_times_out(self):
        cancelled = [_run(conclusion="cancelled", db_id=1, head_sha="sha1")]
        follow = [_run(conclusion=None, status="in_progress", db_id=2, head_sha="sha2")]
        assert (
            _run_wait(
                self._run_list_dispatch(cancelled, {"sha2": follow}),
                follow_cancelled=True,
                timeout=3.0,
                registration_grace=0.0,
                follow_shas_fn=lambda _b: ["sha2"],
            )
            == wait_ci.EXIT_TIMEOUT
        )

    def test_follow_run_fetch_error_returns_gh_error(self):
        """後続SHAのrun取得で`gh`呼び出しが失敗した場合。"""
        cancelled = [_run(conclusion="cancelled", db_id=1, head_sha="sha1")]

        def failing_run_list(sha):
            if sha == "sha1":
                return cancelled
            raise wait_ci.RunListError("mock follow failure")

        assert (
            _run_wait(
                failing_run_list,
                follow_cancelled=True,
                registration_grace=0.0,
                follow_shas_fn=lambda _b: ["sha2"],
            )
            == wait_ci.EXIT_GH_ERROR
        )

    def test_multiple_follow_shas_all_must_succeed(self):
        """複数の後続SHAに跨るrunが全て成功して初めてEXIT_SUCCESSとなる。"""
        cancelled = [_run(conclusion="cancelled", db_id=1, head_sha="sha1")]
        follow_sha2 = [_run(name="wf2", conclusion="success", db_id=2, head_sha="sha2")]
        follow_sha3 = [_run(name="wf3", conclusion="success", db_id=3, head_sha="sha3")]
        assert (
            _run_wait(
                self._run_list_dispatch(cancelled, {"sha2": follow_sha2, "sha3": follow_sha3}),
                follow_cancelled=True,
                registration_grace=0.0,
                follow_shas_fn=lambda _b: ["sha2", "sha3"],
            )
            == wait_ci.EXIT_SUCCESS
        )


class TestRepeatedCancellation:
    """取り消された実行の後続が、さらに新しいpushで取り消される並びを、実際の間隔の時計で確かめる。  pyfltr: allow-comment"""

    _A, _B, _C = "a" * 40, "b" * 40, "c" * 40

    def _wait(self, runs_at, shas_at, *, forge: str = "github") -> tuple[int, float]:
        clock = 0.0

        def sleep(seconds: float) -> None:
            nonlocal clock
            clock += seconds

        code = wait_ci.wait_for_ci(
            self._A,
            3000.0,
            20.0,
            60.0,
            True,
            10.0,
            repository="owner/repository",
            ref="refs/heads/main",
            baseline_ids=frozenset(),
            forge=forge,
            sleep_fn=sleep,
            now_fn=lambda: clock,
            run_list_fn=lambda sha: runs_at(clock, sha),
            job_list_fn=lambda _run: [],
            follow_target_fn=lambda _base: wait_ci.FollowTarget("descendant", shas_at(clock)),
        )
        return code, clock

    @pytest.mark.parametrize("pushed_at", [80, 300], ids=["within-grace", "after-grace"])
    @pytest.mark.parametrize(("conclusion", "expected"), [("success", 0), ("failure", 1)])
    @pytest.mark.parametrize("registered_after", [0, 30])
    def test_latest_run_decides(self, pushed_at: int, conclusion: str, expected: int, registered_after: int) -> None:
        def runs_at(now: float, sha: str) -> list[dict[str, Any]]:
            if sha == self._A:
                return [_run(conclusion="cancelled", db_id=1, head_sha=sha)]
            if sha == self._B:
                done = now >= pushed_at
                state = {"conclusion": "cancelled"} if done else {"status": "in_progress", "conclusion": None}
                return [_run(db_id=2, head_sha=sha, **state)]
            if now < pushed_at + registered_after:
                return []
            done = now >= pushed_at + 200
            return [
                _run(
                    db_id=3,
                    head_sha=sha,
                    status="completed" if done else "in_progress",
                    conclusion=conclusion if done else None,
                )
            ]

        code, ended = self._wait(runs_at, lambda now: (self._B, self._C) if now >= pushed_at else (self._B,))

        assert code == expected
        assert ended >= pushed_at + 200

    def test_cancelled_run_without_a_successor_is_a_failure(self, capsys: pytest.CaptureFixture[str]) -> None:
        """人が止めた実行は、後続が現れないことを登録の猶予の分だけ確かめて失敗にする。  pyfltr: allow-comment"""

        def runs_at(now: float, sha: str) -> list[dict[str, Any]]:
            if sha == self._A:
                return [_run(conclusion="cancelled", db_id=1, head_sha=sha)]
            state = {"conclusion": "cancelled"} if now >= 300 else {"status": "in_progress", "conclusion": None}
            return [_run(db_id=2, head_sha=sha, **state)]

        code, ended = self._wait(runs_at, lambda _now: (self._B,))

        assert code == wait_ci.EXIT_CI_FAILED
        assert 360 <= ended <= 400
        assert _next_action(capsys.readouterr().err)

    def test_other_workflow_does_not_replace_a_cancelled_run(self) -> None:
        """最新のcommitで動いた別のworkflowの成功は、取り消されたworkflowの成功にならない。  pyfltr: allow-comment"""

        def runs_at(_now: float, sha: str) -> list[dict[str, Any]]:
            if sha == self._C:
                return [_run(name="Docs", db_id=3, head_sha=sha)]
            return [_run(name="CI", conclusion="cancelled", db_id=1 if sha == self._A else 2, head_sha=sha)]

        code, _ = self._wait(runs_at, lambda _now: (self._B, self._C))

        assert code == wait_ci.EXIT_CI_FAILED

    def test_earlier_failure_is_kept(self) -> None:
        """途中のcommitで確定した失敗は、最新のcommitの成功で消さない。  pyfltr: allow-comment"""
        conclusions = {self._A: "cancelled", self._B: "failure", self._C: "success"}

        def runs_at(_now: float, sha: str) -> list[dict[str, Any]]:
            return [_run(conclusion=conclusions[sha], db_id=list(conclusions).index(sha) + 1, head_sha=sha)]

        code, _ = self._wait(runs_at, lambda _now: (self._B, self._C))

        assert code == wait_ci.EXIT_CI_FAILED

    @pytest.mark.parametrize(
        ("child_conclusion", "latest_source", "expected"),
        [("cancelled", "push", 0), ("failure", "push", 1), ("cancelled", "web", 1)],
    )
    def test_gitlab_pipeline_replaces_its_cancelled_children(
        self, child_conclusion: str, latest_source: str, expected: int
    ) -> None:
        def pipeline(number: int, sha: str, conclusion: str, source: str, children: list[int] | None = None):
            run = _run(name=f"pipeline #{number}", db_id=number, head_sha=sha, conclusion=conclusion, event=source)
            del run["workflowName"]
            return run if children is None else {**run, "downstreamPipelineIds": children}

        runs = {
            self._A: [pipeline(1, self._A, "cancelled", "push", [])],
            self._B: [
                pipeline(2, self._B, "cancelled", "push", [3]),
                pipeline(3, self._B, child_conclusion, "parent_pipeline"),
            ],
            self._C: [pipeline(4, self._C, "success", latest_source, [])],
        }

        code, _ = self._wait(lambda _now, sha: runs[sha], lambda _now: (self._B, self._C), forge="gitlab")

        assert code == expected


def _fake_forge(responses: dict[str, Any], calls: list[str]):
    def fake(command: list[str], *_args: object, **_kwargs: object) -> Any:
        endpoint = next(part for part in command if "/" in part)
        calls.append(endpoint)
        for key, response in responses.items():
            if key in endpoint:
                if isinstance(response, Exception):
                    raise response
                return response
        raise AssertionError(command)

    return fake


_BASE = "1" * 40
_TIP = "2" * 40


class TestFollowTargetQuery:
    @pytest.mark.parametrize(
        ("compare_status", "expected"),
        [
            ("ahead", wait_ci.FollowTarget("descendant", ("3" * 40, _TIP))),
            ("behind", wait_ci.FollowTarget("diverged")),
            ("diverged", wait_ci.FollowTarget("diverged")),
        ],
    )
    def test_github_compares_destination_tip(
        self, monkeypatch: pytest.MonkeyPatch, compare_status: str, expected: wait_ci.FollowTarget
    ) -> None:
        calls: list[str] = []
        responses = {
            "git/matching-refs/heads/main": [
                {"ref": "refs/heads/main-other", "object": {"sha": "9" * 40}},
                {"ref": "refs/heads/main", "object": {"sha": _TIP}},
            ],
            f"compare/{_BASE}...{_TIP}": [{"status": compare_status, "commits": [{"sha": "3" * 40}, {"sha": _TIP}]}],
        }
        monkeypatch.setattr(wait_ci_forge, "_run_forge_json_command", _fake_forge(responses, calls))

        assert _follow_target("github", "owner/repository", "refs/heads/main", _BASE, 10.0) == expected
        assert calls == [
            "repos/owner/repository/git/matching-refs/heads/main",
            f"repos/owner/repository/compare/{_BASE}...{_TIP}",
        ]

    @pytest.mark.parametrize(
        ("matching", "expected"),
        [
            ([{"ref": "refs/heads/main", "object": {"sha": _BASE}}], wait_ci.FollowTarget("same")),
            ([{"ref": "refs/heads/main-other", "object": {"sha": _TIP}}], wait_ci.FollowTarget("diverged")),
            ([], wait_ci.FollowTarget("diverged")),
        ],
    )
    def test_github_tip_without_compare(
        self, monkeypatch: pytest.MonkeyPatch, matching: list[dict[str, Any]], expected: wait_ci.FollowTarget
    ) -> None:
        calls: list[str] = []
        monkeypatch.setattr(wait_ci_forge, "_run_forge_json_command", _fake_forge({"matching-refs": matching}, calls))

        assert _follow_target("github", "owner/repository", "main", _BASE, 10.0) == expected
        assert len(calls) == 1

    @pytest.mark.parametrize(
        ("merge_base", "expected"),
        [
            (_BASE, wait_ci.FollowTarget("descendant", ("3" * 40, _TIP))),
            ("4" * 40, wait_ci.FollowTarget("diverged")),
        ],
    )
    def test_gitlab_uses_merge_base_and_compare(
        self, monkeypatch: pytest.MonkeyPatch, merge_base: str, expected: wait_ci.FollowTarget
    ) -> None:
        calls: list[str] = []
        responses = {
            "repository/branches?search=%5Emain%24": [
                {"name": "main", "commit": {"id": _TIP}},
                {"name": "release/main", "commit": {"id": "9" * 40}},
            ],
            "repository/merge_base": {"id": merge_base},
            "repository/compare": {"commits": [{"id": "3" * 40}, {"id": _TIP}]},
        }
        monkeypatch.setattr(wait_ci_forge, "_run_forge_json_command", _fake_forge(responses, calls))

        assert _follow_target("gitlab", "group/project", "refs/heads/main", _BASE, 10.0) == expected

    def test_query_failure_is_reported_as_run_list_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls: list[str] = []
        failure = wait_ci.RunListError("gh api failed")
        monkeypatch.setattr(wait_ci_forge, "_run_forge_json_command", _fake_forge({"matching-refs": failure}, calls))

        with pytest.raises(wait_ci.RunListError):
            _follow_target("github", "owner/repository", "refs/heads/main", _BASE, 10.0)


class TestFollowFromPushDestination:
    @pytest.mark.parametrize(("follow_conclusion", "expected"), [("success", 0), ("failure", 1)])
    @pytest.mark.parametrize(
        ("source_ref", "ref"),
        [
            pytest.param(None, "refs/heads/main", id="full-sha"),
            pytest.param("source-branch", "refs/heads/main", id="branch"),
            pytest.param("source-branch", "refs/heads/renamed", id="renamed-push"),
        ],
    )
    def test_follows_destination_commit_absent_locally(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: pathlib.Path,
        git_repository: tuple[pathlib.Path, str],
        source_ref: str | None,
        ref: str,
        follow_conclusion: str,
        expected: int,
    ) -> None:
        """push先がPRのマージなどで手元に無いmerge commitへ進んだ時、後続runの結果で終わる。

        修正前は`git log <SHA>..<source_ref>`で後続を探したため、`--source-ref`が完全SHAなら範囲が空になり、
        ブランチ名でも手元に無いcommitを見つけられず、時間切れ（終了2）で終わっていた。  pyfltr: allow-comment
        """
        repository, base_sha = git_repository
        source_ref = source_ref or base_sha
        merge_sha = "f" * 40
        baseline = tmp_path / "baseline.json"
        baseline.write_text(
            json.dumps(
                {
                    "version": 2,
                    "forge": "github",
                    "repository": "owner/repository",
                    "ref": ref,
                    "source_ref": source_ref,
                    "sha": base_sha,
                    "run_ids": [],
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.chdir(repository)
        runs = {
            base_sha: [_run(conclusion="cancelled", db_id=1, head_sha=base_sha)],
            merge_sha: [_run(conclusion=follow_conclusion, db_id=2, head_sha=merge_sha)],
        }
        monkeypatch.setattr(wait_ci_polling, "_waiting_run_list_fn", lambda *_a, **_k: lambda sha: runs.get(sha, []))
        monkeypatch.setattr(wait_ci_polling, "_github_ci_configured", lambda *_a: True)
        monkeypatch.setattr(wait_ci_polling, "_gh_job_list", lambda *_a, **_k: [])
        calls: list[str] = []
        responses = {
            "git/matching-refs/": [{"ref": ref, "object": {"sha": merge_sha}}],
            f"compare/{base_sha}...{merge_sha}": [{"status": "ahead", "commits": [{"sha": merge_sha}]}],
        }
        monkeypatch.setattr(wait_ci_forge, "_run_forge_json_command", _fake_forge(responses, calls))

        result = wait_ci.main(
            [
                "--baseline",
                str(baseline),
                "--forge=github",
                "--repo=owner/repository",
                f"--ref={ref}",
                f"--source-ref={source_ref}",
                "--follow-cancelled",
                "--timeout=3",
                "--poll-interval=1",
                "--registration-grace=0",
            ]
        )

        assert result == expected
        assert any("matching-refs" in call for call in calls)
