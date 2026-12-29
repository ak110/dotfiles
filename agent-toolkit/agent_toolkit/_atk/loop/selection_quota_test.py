import json
import pathlib
import time
from typing import Any

import pytest

from agent_toolkit import atk
from agent_toolkit._atk import claude_connection, config_resolution, launch_admission_port, usage_refresh
from agent_toolkit._atk import config as atk_config
from agent_toolkit._atk.loop.selection_test import Run, _assignment_repo, _change, _name, _next, _wis
from agent_toolkit._atk.loop.selection_test import _notes as _notes
from agent_toolkit._atk.loop.selection_test import _run as _run
from agent_toolkit._common import connection_limit, stop_reasons, usage_observation, usage_settings
from agent_toolkit._testing import git_repository, isolation, limit_policies
from agent_toolkit.atk_test import _write_awi_file

pytestmark = pytest.mark.usefixtures("subscription_only_backend", "agents_server_isolation")

_START = 2_000_000_000
_WEEK = 7 * 24 * 3600
_CLAUDE = ("claude", "opus[1m]", "medium")
_CODEX = ("codex", "gpt-5", "high")


def _observe(monkeypatch: pytest.MonkeyPatch, elapsed: float, percent: float) -> None:
    now = _START + int(_WEEK * elapsed)
    monkeypatch.setattr(time, "time", lambda: now)
    usage_settings.record_metadata("claude", {"account": "example", "contract": "max"})
    usage_observation.observe(
        [usage_observation.QuotaWindow("claude", "example", "weekly_all", percent, _START + _WEEK, now, contract="max")]
    )


@pytest.fixture(name="running")
def _running(
    tmp_path: pathlib.Path,
    notes: pathlib.Path,
    run: Run,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> str:
    _assignment_repo(tmp_path, notes, monkeypatch)
    monkeypatch.setattr(atk_config, "parse_unresolved_model_candidates", lambda *_args, **_kwargs: [_CLAUDE])
    git_repository.init_repository(notes, initial_branch="main")
    _write_awi_file(notes, running := _name(1))
    git_repository.commit_all(notes, "running")
    with pytest.raises(SystemExit) as result:
        atk.main(_next(run("candidates")), home=tmp_path)
    assert result.value.code == 0, capsys.readouterr().err
    capsys.readouterr()
    return running


def _attention(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> list[list[str]]:
    with pytest.raises(SystemExit):
        atk.main(["status", "--json"], home=tmp_path)
    rows = json.loads(capsys.readouterr().out)["attention"]
    return [row["wis"] for row in rows if row["kind"] == "next_assignment"]


@pytest.mark.parametrize(
    ("elapsed", "percent", "other", "held"),
    [
        (0.3, 40, None, True),
        (0.005, 4, None, True),
        (0.3, 100, None, True),
        (0.3, 20, None, False),
        (0.3, 40, "codex", False),
        (0.3, 40, "agy", False),
        (0.3, 40, "codex-exhausted", True),
        (0.3, 40, "released", False),
        (0.3, 40, "payg", False),
        (0.3, 40, "expired-credits", True),
        (0.3, 40, "unobserved-credits", True),
        (0.3, 40, "exhausted-credits", True),
        (0.3, 40, "recovered-credits", False),
    ],
)
def test_ordinary_wis_wait_for_the_quota_even_when_a_lane_is_running(
    elapsed: float,
    percent: float,
    other: str | None,
    held: bool,
    running: str,
    tmp_path: pathlib.Path,
    notes: pathlib.Path,
    run: Run,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _observe(monkeypatch, elapsed, percent)
    launch_admission: Any = launch_admission_port.admissions()
    if other in {"codex", "codex-exhausted"}:
        monkeypatch.setattr(atk_config, "parse_unresolved_model_candidates", lambda *_args, **_kwargs: [_CLAUDE, _CODEX])
        block = launch_admission.backends.StartCandidateUnavailable("Codexの上限") if other == "codex-exhausted" else None
        monkeypatch.setattr(launch_admission.codex_weekly_reserve, "start_block", lambda *_args, **_kwargs: block)
    elif other == "agy":
        monkeypatch.setattr(
            atk_config, "parse_unresolved_model_candidates", lambda *_a, **_kw: [_CLAUDE, ("agy", "gemini-4-neon", "medium")]
        )
    elif other == "released":
        monkeypatch.setattr(config_resolution, "temporary_settings", lambda *_a, **_kw: {"claude_weekly_reserve": "off"})
    elif other in {"expired-credits", "unobserved-credits", "exhausted-credits", "recovered-credits"}:
        atk_config.save_mutable_settings({"claude_credits_env": "ANTHROPIC_API_KEY=credits-test"})
        monkeypatch.setattr(claude_connection, "subscription_available", lambda *_a, **_kw: True)
        credits = claude_connection.candidates("delegate").require_first()
        assert credits.kind == "credits" and credits.api_env_file
        api_credits = launch_admission.api_credits
        source = api_credits.credit_source(credits.api_env_file)
        assert source
        if other != "unobserved-credits":
            age = 60 if other == "exhausted-credits" else 3601
            api_credits.record_shortage("claude", now=time.time() - age, source=source)
        if other == "recovered-credits":
            api_credits.record_claude_success(source, time.time())
    elif other == "payg":
        atk_config.save_mutable_settings(
            {"claude_payg_env": "ANTHROPIC_API_KEY=payg-test", "claude_payg_weekly_budget_usd": "50"}
        )
    _write_awi_file(notes, ordinary := _name(2))
    git_repository.commit_all(notes, "ordinary")

    table = run("candidates")
    if not held:
        assert _wis(_next(table)) == [running, ordinary] and "利用枠を待つ" not in table
        assert _attention(tmp_path, capsys) == [[ordinary]]
        return
    assert "atk lane create " not in table and "## 次の割り当て: なし（着手できる`priority: high`のWIがなく" in table
    section = table[table.index("## 利用枠を待つもの") :]
    assert ordinary in section and f"使用率={percent}%" in section and "解除見込み" in section
    assert not _attention(tmp_path, capsys)

    urgent, prerequisite = _name(4), _name(3)
    _write_awi_file(notes, prerequisite)
    _write_awi_file(notes, urgent)
    _change(notes, urgent, "type: awi\n", f"type: awi\npriority: high\ndepends_on: [{prerequisite}]\n")
    _write_awi_file(notes, ready := _name(5))
    _change(notes, ready, "type: awi\n", "type: awi\npriority: high\n")
    git_repository.commit_all(notes, "urgent")
    assert _wis(_next(run("candidates"))) == [running, ready], "通常の先行WIが必要なhighは先行を待つ"
    assert _attention(tmp_path, capsys) == [[ready]]


def test_ordinary_wis_wait_without_a_running_lane_and_resume_when_the_week_catches_up(
    notes: pathlib.Path, run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(atk_config, "parse_unresolved_model_candidates", lambda *_args, **_kwargs: [_CLAUDE])
    _write_awi_file(notes, ordinary := _name(1))
    _observe(monkeypatch, 0.3, 40)
    assert "atk lane create " not in run("candidates")
    monkeypatch.setattr(time, "time", lambda: _START + int(_WEEK * 0.4))
    assert _wis(_next(run("candidates"))) == [ordinary]


def _observe_codex(percent: float, *, age: float = 0.0) -> None:
    observed_at = time.time() - age
    weekly = {"usedPercent": percent, "windowDurationMins": 10080, "resetsAt": _START + _WEEK}
    limits = {"limitId": "codex", "planType": "promax", "secondary": weekly}
    usage_refresh.record_codex({"rateLimits": limits}, account="example", contract="promax", observed_at=observed_at)


@pytest.mark.parametrize(
    ("claude", "before", "age", "after", "fetches", "held"),
    [
        (40, 99, 3600, 5, 1, False),
        (40, 99, 3600, 99, 1, True),
        (40, 99, 3600, None, 1, True),
        (40, 5, 3600, 99, 1, True),
        (40, 99, 0, 5, 0, True),
        (20, 99, 3600, 5, 0, False),
    ],
    ids=["recovered", "still_reserved", "fetch_failed", "newly_reserved", "fresh", "claude_available"],
)
def test_assignment_judges_codex_after_refreshing_a_stale_observation(
    claude: float,
    before: float,
    age: float,
    after: float | None,
    fetches: int,
    held: bool,
    notes: pathlib.Path,
    run: Run,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    launch_admission: Any = launch_admission_port.admissions()
    monkeypatch.setattr(atk_config, "parse_unresolved_model_candidates", lambda *_args, **_kwargs: [_CLAUDE, _CODEX])
    atk_config.save_mutable_settings({"claude_payg_weekly_budget_usd": "0", "codex_payg_weekly_budget_usd": "0"})
    limit_policies.use(monkeypatch, "codex", reserve_percent=5)
    _observe(monkeypatch, 0.3, claude)
    _observe_codex(before, age=age)
    isolation.allow_usage_refresh(monkeypatch)
    fetched: list[float | None] = []

    async def fetch() -> None:
        fetched.append(after)
        if after is None:
            raise RuntimeError("app-serverが応答しない")
        _observe_codex(after)

    monkeypatch.setattr(launch_admission.codex_weekly_reserve, "_fetch", fetch)
    _write_awi_file(notes, ordinary := _name(1))

    for _ in range(2):
        table = run("candidates")
        if held:
            assert "atk lane create " not in table and "## 利用枠を待つもの" in table
        else:
            assert _wis(_next(table)) == [ordinary]
    assert len(fetched) == fetches


@pytest.mark.parametrize(
    ("candidates", "claude", "stopped", "limit", "reason"),
    [
        ([_CODEX], 20, False, None, "Codexの上限"),
        ([_CODEX], 40, False, None, "Codexの上限"),
        ([_CLAUDE, _CODEX], 20, True, None, "起動に失敗した"),
        ([_CLAUDE], 20, True, None, "起動に失敗した"),
        ([_CODEX], 20, False, "claude:subscription", "接続の制限に合う候補が`execute`にない"),
    ],
    ids=["claude_not_configured", "unconfigured_claude_paced", "claude_stopped", "only_claude_stopped", "limited"],
)
def test_ordinary_wis_wait_when_no_execute_candidate_can_start(
    candidates: list[tuple[str, str, str]],
    claude: float,
    stopped: bool,
    limit: str | None,
    reason: str,
    notes: pathlib.Path,
    run: Run,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    launch_admission: Any = launch_admission_port.admissions()
    monkeypatch.setattr(atk_config, "parse_unresolved_model_candidates", lambda *_args, **_kwargs: candidates)
    block = launch_admission.backends.StartCandidateUnavailable("Codexの上限")
    monkeypatch.setattr(launch_admission.codex_weekly_reserve, "start_block", lambda *_args, **_kwargs: block)
    _observe(monkeypatch, 0.3, claude)
    if stopped:
        now = time.time()
        connection = stop_reasons.ConnectionStop(
            "claude", stop_reasons.SUBSCRIPTION, "起動に失敗した", until=now + 3600, recorded_at=now
        )
        stop_reasons.record_connection("execute", connection)
    if limit is not None:
        monkeypatch.setenv(connection_limit.ENV, limit)
    _write_awi_file(notes, _name(1))

    table = run("candidates")
    assert "atk lane create " not in table
    section = table[table.index("## 利用枠を待つもの") :]
    assert reason in section and "使用率=" not in section
