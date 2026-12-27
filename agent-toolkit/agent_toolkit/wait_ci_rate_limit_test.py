from __future__ import annotations

import json
import pathlib
from collections.abc import Callable
from typing import Any

import pytest

from agent_toolkit import wait_ci
from agent_toolkit._atk import wait_ci_forge, wait_ci_polling, wait_ci_records
from agent_toolkit._testing.wait_ci_support import _next_action, _run

# 2026年12月27日の公開の待機で、`gh run list`が返した文。 pyfltr: allow-comment(外部制約)
_LIMITED = "gh run list failed (exit=1): failed to get runs: HTTP 403: API rate limit exceeded for user ID 1. (https://api.github.com/...)"
_SECONDARY = "gh api jobs failed (exit=1): gh: You have exceeded a secondary rate limit. (HTTP 403)"


class _Forge:
    """`since`から`until`までの照会を`error`で断る。 pyfltr: allow-comment(判断の理由)"""

    def __init__(self, error: str, *, since: float, until: float, partial: bool, done: float) -> None:
        self.error, self.since, self.until, self.partial, self.done = error, since, until, partial, done
        self.now = 0.0
        self.refused: list[float] = []
        self.grace = 60.0

    def runs(self, sha: str) -> list[dict[str, Any]] | wait_ci_records.RunDiscovery:
        if self.since <= self.now < self.until:
            self.refused.append(self.now)
            if self.partial:
                return wait_ci_records.RunDiscovery([], (self.error,))
            raise wait_ci.RunListError(self.error)
        if self.now < self.done:
            return [_run(status="in_progress", conclusion=None, head_sha=sha)]
        return [_run(head_sha=sha)]

    def sleep(self, seconds: float) -> None:
        assert seconds > 0
        self.now += seconds

    def monotonic(self) -> float:
        return self.now

    def wait(self, runs: Callable[[str], Any] | None = None, *, follow: bool = False, timeout: float = 1800.0) -> int:
        return wait_ci.wait_for_ci(
            "sha1",
            timeout,
            20.0,
            self.grace,
            follow,
            10.0,
            repository="owner/repository",
            ref="refs/heads/main",
            baseline_ids=frozenset(),
            sleep_fn=self.sleep,
            now_fn=self.monotonic,
            run_list_fn=runs or self.runs,
            job_list_fn=lambda _run_record: [],
            follow_target_fn=lambda _sha: wait_ci.FollowTarget("descendant", ("sha2",)),
        )


@pytest.mark.parametrize("case", ["recovered", "late", "auth", "storage"])
def test_baseline_requires_a_complete_timely_response(
    case: str, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "baseline.json"
    sha = "a" * 40
    forge = _Forge(
        "HTTP 401: Bad credentials" if case == "auth" else _LIMITED,
        since=0,
        until=0 if case == "storage" else 400,
        partial=False,
        done=0,
    )
    if case == "storage":
        path.mkdir()

    def query(command: list[str], _timeout: float, _description: str) -> Any:
        assert not path.is_file()
        if command[:3] != ["gh", "run", "list"]:
            assert forge.now >= forge.until
            return [{"total_count": 0, "check_suites": []}]
        assert command[command.index("--commit") + 1] == sha
        result = forge.runs(sha)
        if case == "late":
            forge.now += 500
        return result

    monkeypatch.setattr(wait_ci, "time", forge)
    monkeypatch.setattr(wait_ci_forge, "run_forge_json_command", query)
    code = wait_ci.main(
        [
            "--write-baseline",
            str(path),
            "--sha",
            sha,
            "--repo=owner/repository",
            "--forge=github",
            "--ref=refs/heads/main",
            "--source-ref=HEAD",
            "--timeout=900",
        ]
    )
    if case == "recovered":
        assert code == 0 and json.loads(path.read_text(encoding="utf-8"))["run_ids"] == [1]
        assert forge.refused == [0, 60, 180]
    else:
        assert code == wait_ci.EXIT_GH_ERROR and not path.is_file()
        if case != "late":
            assert forge.now == 0


@pytest.mark.parametrize("error", [_LIMITED, _SECONDARY])
@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize("since", [0.0, 200.0])
def test_wait_survives_a_rate_limit_and_returns_the_ci_result(error: str, partial: bool, since: float) -> None:
    forge = _Forge(error, since=since, until=since + 600.0, partial=partial, done=since + 700.0)
    assert forge.wait() == wait_ci.EXIT_SUCCESS
    assert len(forge.refused) >= 4
    gaps = [later - earlier for earlier, later in zip(forge.refused, forge.refused[1:], strict=False)]
    assert gaps == sorted(gaps) and gaps[0] >= 60.0, "制限の間は、照会の間隔を空ける"


def test_wait_for_later_commits_survives_a_rate_limit() -> None:
    forge = _Forge(_LIMITED, since=0.0, until=600.0, partial=False, done=700.0)

    def runs(sha: str) -> Any:
        return [_run(conclusion="cancelled")] if sha == "sha1" else forge.runs(sha)

    assert forge.wait(runs, follow=True) == wait_ci.EXIT_SUCCESS
    assert len(forge.refused) >= 4


@pytest.mark.parametrize("since", [0.0, 200.0])
@pytest.mark.parametrize("partial", [False, True])
def test_rate_limit_until_the_deadline_is_reported_as_such(
    capsys: pytest.CaptureFixture[str], since: float, partial: bool
) -> None:
    forge = _Forge(_LIMITED, since=since, until=float("inf"), partial=partial, done=0.0 if since == 0.0 else float("inf"))
    assert forge.wait(timeout=900.0) == wait_ci.EXIT_GH_ERROR
    assert forge.now == 900.0
    action = _next_action(capsys.readouterr().err)
    assert "利用制限" in action and "X-Ratelimit-Reset" in action and "gh auth status" not in action


@pytest.mark.parametrize("partial", [False, True])
def test_other_failures_still_end_after_three_queries(capsys: pytest.CaptureFixture[str], partial: bool) -> None:
    error = "gh run list failed (exit=1): HTTP 401: Bad credentials"
    forge = _Forge(error, since=0.0, until=float("inf"), partial=partial, done=0.0)
    assert forge.wait() == wait_ci.EXIT_GH_ERROR
    assert forge.refused == [0.0, 20.0, 40.0]
    assert "gh auth status" in _next_action(capsys.readouterr().err)


@pytest.mark.parametrize(("grace", "failed_at"), [(60.0, 60.0), (0.0, 0.0)])
@pytest.mark.parametrize("follow", [False, True])
@pytest.mark.parametrize("partial", [False, True])
def test_one_failure_when_the_registration_grace_ends_does_not_end_the_wait(
    grace: float, failed_at: float, follow: bool, partial: bool
) -> None:
    forge = _Forge("HTTP 502", since=failed_at, until=failed_at + 1.0, partial=partial, done=300.0)
    forge.grace = grace

    def runs(sha: str) -> Any:
        return [_run(conclusion="cancelled")] if follow and sha == "sha1" else forge.runs(sha)

    if follow:
        # 後続の待機は、取り消された実行の猶予が終わった時に始まる。 pyfltr: allow-comment(判断の理由)
        forge.since, forge.until = failed_at + grace, failed_at + grace + 1.0
    assert forge.wait(runs, follow=follow) == wait_ci.EXIT_SUCCESS
    assert forge.refused == [forge.since]


def test_one_failure_of_a_fixed_pipeline_does_not_end_the_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    forge = _Forge("HTTP 502", since=0.0, until=1.0, partial=False, done=300.0)
    monkeypatch.setattr(wait_ci_polling, "glab_named_pipeline", lambda sha, **_kwargs: forge.runs(sha))

    def sleep(seconds: float) -> None:
        forge.now += seconds

    result = wait_ci.wait_for_ci(
        "sha1",
        1800.0,
        20.0,
        60.0,
        False,
        10.0,
        repository="group/repository",
        ref="refs/heads/main",
        baseline_ids=frozenset(),
        forge="gitlab",
        pipeline_id=1,
        sleep_fn=sleep,
        now_fn=lambda: forge.now,
        job_list_fn=lambda _run_record: [],
    )
    assert result == wait_ci.EXIT_SUCCESS
    assert forge.refused == [0.0]
