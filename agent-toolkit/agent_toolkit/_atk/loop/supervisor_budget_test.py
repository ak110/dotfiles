import contextlib
import dataclasses
import datetime
import json
import types

import pytest

from agent_toolkit._atk import (
    billing_connection,
    claude_connection,
    config_approvals,
    config_resolution,
    launch_admission_port,
    payg_launch,
)
from agent_toolkit._atk.loop import cli, failure_questions, supervisor, supervisor_budget, supervisor_payg
from agent_toolkit._atk.loop.message_box_test import _hosts, _poll_every_step  # noqa: F401
from agent_toolkit._atk.loop.supervisor_test import NOW, FakeOps, _started
from agent_toolkit._atk.loop.supervisor_usage_wait_test import _LIMITED, _no_candidates, _waiting
from agent_toolkit._atk.wi import frontmatter, layout, sync, uwi, uwi_scan, uwi_thread
from agent_toolkit._atk.wi.mutations import transitions
from agent_toolkit._common import connection_limit, operation_approvals, payg_budget, payg_spending

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


@pytest.fixture
def budget(monkeypatch):
    status = payg_budget.PaygBudgetStatus(
        engine="claude",
        raw="100",
        budget_usd=100,
        unlimited=False,
        used_usd=90,
        week_start=payg_budget.week_start_jst(),
        allowed=True,
        peer_reserved_usd=3,
        margin_usd=1,
    )
    current = [status]
    monkeypatch.delenv(connection_limit.ENV, raising=False)
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_PAYG_ENV", "ANTHROPIC_API_KEY=test-key")
    monkeypatch.setattr(config_resolution, "stage_model_candidates", lambda *a, **kw: ("claude:opus", "user"))
    monkeypatch.setattr(payg_budget, "check_payg_budget", lambda *_args, **_options: current[0])
    monkeypatch.setattr(payg_spending.Spending, "estimate_usd", lambda *a: 10)
    monkeypatch.setattr(payg_launch, "available", lambda engine, role: engine == "claude" and current[0].allowed)
    return current


def _show_admissions(monkeypatch, ops, now):
    shown = types.SimpleNamespace(
        evaluate=lambda _stage, **_options: ops.admissions(now),
        connection_stops=lambda _stage, _now: ops.connection_stops(now),
    )
    monkeypatch.setattr(launch_admission_port, "admissions", lambda: shown)


@pytest.mark.parametrize("running", [True, False])
def test_budget_wait_survives_restart_until_a_turn_fits(tmp_path, monkeypatch, budget, running, capsys):
    ops = FakeOps(tmp_path)
    loop, first = _started(tmp_path, ops)
    ops.quota[first] = dataclasses.replace(_waiting(NOW + 86400), waits=True, limit_type="seven_day")
    if running:
        ops.server_start = lambda *_: _no_candidates(("codex", "model", _LIMITED))
    else:
        ops.status[first] = "failed"
        budget[0] = dataclasses.replace(budget[0], used_usd=100, allowed=False)
    now = NOW + 10
    loop.step(now, "gen-1")
    _show_admissions(monkeypatch, ops, now)
    line = cli.orchestrator_line(dataclasses.asdict(loop.state), ops.status[first])
    notice = "週予算で停止中、設定で解除できる"
    assert "Claudeの週予算不足。設定変更で解除可能" in line and "利用上限の解除待ち" not in line
    assert notice in capsys.readouterr().out
    assert ops.notified == [supervisor_budget.NOTICE]
    loop = supervisor.Supervisor(loop.directory, ops)
    now += supervisor_payg.CHECK_SECONDS
    loop.step(now, "gen-1")
    assert len(ops.notified) == 1 and loop.state.orchestrator == first
    assert notice not in capsys.readouterr().out
    budget[0] = dataclasses.replace(budget[0], budget_usd=120, allowed=True)
    ops.server_start = None
    loop.step(now + supervisor_payg.CHECK_SECONDS, "gen-1")
    assert loop.state.generation == 2
    assert loop.state.budget_wait is None
    assert ops.arguments[-1]["payg_only_engines"] == ["claude"]
    assert len(ops.notified) == 1


@pytest.mark.parametrize("change", ["cost", "week"])
@pytest.mark.parametrize("interrupted", [None, "close", "closed", "open"])
def test_outdated_budget_question_is_replaced_by_one_that_resumes(tmp_path, monkeypatch, budget, change, interrupted):
    ops = FakeOps(tmp_path)
    questions: dict[str, dict] = {}

    def open_failure(proposal, _title, *, context=None):
        assert context is not None and not questions
        questions[proposal] = dict(context["weekly_budget"])
        return f"{len(ops.notified)}.md"

    def close_failure(proposal, _name):
        questions.pop(proposal, None)
        return True

    monkeypatch.setattr(ops, "open_failure", open_failure)
    monkeypatch.setattr(ops, "close_failure", close_failure)
    loop, first = _started(tmp_path, ops)
    ops.quota[first] = dataclasses.replace(_waiting(NOW + 86400), waits=True, limit_type="seven_day")
    ops.server_start = lambda *_: _no_candidates(("codex", "model", _LIMITED))
    now = NOW + 10
    loop.step(now, "gen-1")
    ((original, question),) = questions.items()
    assert question["amount"] == 104
    budget[0] = dataclasses.replace(budget[0], used_usd=89)
    loop.step(now := now + supervisor_payg.CHECK_SECONDS, "gen-1")
    budget[0] = dataclasses.replace(budget[0], used_usd=90)
    loop.step(now := now + supervisor_payg.CHECK_SECONDS, "gen-1")
    assert list(questions) == [original]

    if change == "cost":
        budget[0] = dataclasses.replace(budget[0], used_usd=98, budget_usd=104)
    else:
        week = budget[0].week_start + datetime.timedelta(days=7)
        budget[0] = dataclasses.replace(budget[0], used_usd=0, budget_usd=5, week_start=week)
    if interrupted is not None:
        with monkeypatch.context() as patch:

            def fail(*_args, **_kwargs):
                if interrupted == "closed":
                    questions.clear()
                raise OSError("保存できない")

            patch.setattr(ops, "open_failure" if interrupted == "open" else "close_failure", fail)
            loop.step(now := now + supervisor_payg.CHECK_SECONDS, "gen-1")
        assert len(questions) == (1 if interrupted == "close" else 0)
        loop = supervisor.Supervisor(loop.directory, ops)
    if interrupted == "closed" and change == "cost":
        budget[0] = dataclasses.replace(budget[0], used_usd=90, budget_usd=100)
    loop.step(now := now + supervisor_payg.CHECK_SECONDS, "gen-1")
    ((replaced, question),) = questions.items()
    assert replaced != original
    until = (budget[0].week_start + datetime.timedelta(days=7)).isoformat()
    assert (question["amount"], question["until"]) == (
        14 if change == "week" else 104 if interrupted == "closed" else 112,
        until,
    )

    budget[0] = dataclasses.replace(budget[0], budget_usd=question["amount"])
    ops.server_start = None
    loop.step(now + supervisor_payg.CHECK_SECONDS, "gen-1")
    assert loop.state.generation == 2
    assert loop.state.budget_wait is None and not questions


def test_amount_includes_reservations_even_after_the_budget_is_spent(budget):
    budget[0] = dataclasses.replace(budget[0], used_usd=105, allowed=False)
    change = supervisor_budget.proposal()
    assert change is not None and change[0] == 119
    budget[0] = dataclasses.replace(budget[0], budget_usd=119, allowed=True)
    assert supervisor_budget.proposal() is None


_CONNECTION_READS = ((billing_connection, "profile_for_launch"), (claude_connection.settings, "read_api_env_file"))


def _unreadable(_source):
    raise OSError("読取失敗")


@pytest.mark.parametrize("answer", [config_approvals.ALLOW_CHOICE, config_approvals.DENY_CHOICE])
@pytest.mark.parametrize("change", ["cost", "week"])
@pytest.mark.parametrize("handled", [False, True])
def test_only_a_denied_budget_question_is_not_asked_again(hosts, monkeypatch, budget, answer, change, handled):
    (host,) = hosts("local")
    monkeypatch.setattr(
        host.ops,
        "open_failure",
        lambda proposal, title, *, context=None: failure_questions.open_question(host.notes, proposal, title, context=context),
    )
    monkeypatch.setattr(
        host.ops, "close_failure", lambda proposal, name: failure_questions.close_question(host.notes, proposal, name)
    )
    state = supervisor.Supervisor(host.directory, host.ops, box=host.notes).state
    supervisor_budget.reconcile(state, host.ops, lambda: None, NOW, waiting=True)
    (path,) = layout.iter_entry_paths(host.notes)
    assert uwi.answer_uwi(host.notes, filename=path.name, answer=answer, storage=sync.DEFAULT_STORAGE)
    if handled:
        post = uwi_thread.last_user_post(path.read_text(encoding="utf-8"))
        assert post is not None
        transitions.transition_entries(
            host.notes,
            action="adopt",
            filenames=[path.name],
            now=datetime.datetime.now(datetime.UTC),
            answer_dispositions=json.dumps({path.name: {"reason": "確認した", "post": post.id}}),
        )
    original = budget[0]
    budget[0] = dataclasses.replace(original, missing_hosts=("peer",))
    supervisor_budget.reconcile(state, host.ops, lambda: None, NOW + 0.5, waiting=True)
    budget[0] = original
    for elapsed, (module, name) in enumerate(_CONNECTION_READS, start=1):
        with monkeypatch.context() as patch:
            patch.setattr(module, name, _unreadable)
            supervisor_budget.reconcile(state, host.ops, lambda: None, NOW + elapsed, waiting=True)
    days, used = (0, 98) if change == "cost" else (7, 90)
    for elapsed in (1, 2):
        week = budget[0].week_start + datetime.timedelta(days=days if elapsed == 1 else 0)
        budget[0] = dataclasses.replace(budget[0], used_usd=used + elapsed, week_start=week)
        supervisor_budget.reconcile(state, host.ops, lambda: None, NOW + 2 + elapsed, waiting=True)
    unanswered = [
        text
        for entry in layout.iter_entry_paths(host.notes)
        if entry.name != path.name
        and not uwi_scan.is_uwi_answered(text := entry.read_text(encoding="utf-8"))
        and layout.entry_state_of(entry, text) == "inbox"
    ]
    allowed = answer == config_approvals.ALLOW_CHOICE
    assert len(unanswered) == allowed
    if allowed:
        assert state.budget_wait is not None
        amount, until = state.budget_wait["amount"], state.budget_wait["until"]
        assert supervisor_budget.proposal() == (amount, until)
        assert f"claude_payg_weekly_budget_usd {amount} --until" in unanswered[0]


@pytest.mark.parametrize("preview", [False, True])
def test_showing_candidates_does_not_settle_reservations(monkeypatch, budget, preview):
    budget[0] = dataclasses.replace(budget[0], used_usd=105, allowed=False)
    settled = []
    monkeypatch.setattr(payg_spending.Spending, "refresh", lambda *_args, **_options: settled.append(True))
    with config_resolution.budget_preview() if preview else contextlib.nullcontext():
        change = supervisor_budget.proposal()
    assert change is not None and change[0] == 119
    assert bool(settled) is not preview


def test_regular_quota_or_missing_credentials_do_not_request_a_budget(tmp_path, monkeypatch, budget):
    ops = FakeOps(tmp_path)
    loop, first = _started(tmp_path, ops)
    monkeypatch.setattr(claude_connection, "payg_configured", lambda: False)
    ops.quota[first] = dataclasses.replace(_waiting(NOW + 86400), waits=True, limit_type="seven_day")
    ops.status[first] = "failed"
    loop.step(NOW + 10, "gen-1")
    assert not ops.notified
    _show_admissions(monkeypatch, ops, NOW + 10)
    assert "利用上限の解除待ち（seven_day、" in cli.orchestrator_line(dataclasses.asdict(loop.state), "failed")
    monkeypatch.setattr(claude_connection, "payg_configured", lambda: True)
    original = budget[0]
    for update in ({"budget_usd": 0}, {"budget_usd": 104}, {"unlimited": True, "budget_usd": None}):
        budget[0] = dataclasses.replace(original, **update)
        assert supervisor_budget.proposal() is None


@pytest.mark.parametrize(
    "update",
    [
        {"missing_hosts": ("other",)},
        {"stale_hosts": (("other", 60.0),)},
        {"shared_unresolved": True},
        {"shared_hosts": ("other",)},
        {"reason": "不明"},
    ],
)
def test_uncertain_budget_neither_opens_nor_recovers_a_question(tmp_path, budget, update):
    ops = FakeOps(tmp_path)
    loop, _ = _started(tmp_path, ops)
    original = budget[0]
    uncertain = dataclasses.replace(original, **update)
    for elapsed, status in enumerate((uncertain, original, uncertain, original)):
        budget[0] = status
        supervisor_budget.reconcile(loop.state, ops, lambda: None, NOW + elapsed, waiting=True)
        assert not loop.state.recovered_failures
        assert len(ops.notified) == (0 if elapsed == 0 else 1)
    assert loop.state.budget_wait is not None


@pytest.mark.parametrize(("module", "name"), _CONNECTION_READS)
def test_budget_wait_survives_connection_read_failure(tmp_path, monkeypatch, budget, module, name):
    ops = FakeOps(tmp_path)
    loop, _ = _started(tmp_path, ops)

    for elapsed in range(4):
        with monkeypatch.context() as patch:
            if elapsed in (0, 2):
                patch.setattr(module, name, _unreadable)
            supervisor_budget.reconcile(loop.state, ops, lambda: None, NOW + elapsed, waiting=True)
        assert not loop.state.recovered_failures
        assert len(ops.notified) == (0 if elapsed == 0 else 1)
    assert loop.state.budget_wait is not None
    if module is billing_connection:
        monkeypatch.setenv(connection_limit.ENV, "claude:subscription")
    else:
        monkeypatch.delenv("AGENT_TOOLKIT_CONFIG_CLAUDE_PAYG_ENV")
    supervisor_budget.reconcile(loop.state, ops, lambda: None, NOW + 4, waiting=True)
    assert loop.state.budget_wait is None and loop.state.recovered_failures


def test_budget_question_is_a_single_config_approval_even_after_lost_reply(hosts, budget):
    (host,) = hosts("local")
    until = (budget[0].week_start + datetime.timedelta(days=7)).isoformat()
    assert supervisor_budget.proposal() == (104, until)
    context = {"weekly_budget": {"amount": 104, "until": until}}
    for _ in range(2):
        failure_questions.open_question(host.notes, "same-stop", supervisor_budget.NOTICE, context=context)
    (path,) = layout.iter_entry_paths(host.notes)
    parsed = frontmatter.parse_frontmatter(path.read_text(encoding="utf-8"))
    assert parsed is not None
    metadata, body = parsed
    request = operation_approvals.parse_request(metadata["permission_request"])
    assert request is not None
    assert request["tool_name"] == "atk config" and request["scope"] == "once"
    assert request["tool_input"]["until"] == until
    assert "回答だけでは設定は変わりません" in body
    assert "「許可する」と答えると、" not in body
    assert "利用枠の回復を待ちます" in body
    assert "atk config temporary set claude_payg_weekly_budget_usd 104 --until" in body
