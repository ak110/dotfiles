import contextlib
import dataclasses
import datetime
import functools
import json
import socket
import types

import pytest

from agent_toolkit._atk import (
    billing_connection,
    claude_connection,
    config_approvals,
    config_resolution,
    config_usage_view,
    launch_admission_port,
    payg_launch,
)
from agent_toolkit._atk.loop import cli, failure_questions, orchestrator_status, supervisor, supervisor_budget, supervisor_payg
from agent_toolkit._atk.loop.message_box_test import _hosts, _poll_every_step  # noqa: F401
from agent_toolkit._atk.loop.supervisor_test import NOW, FakeOps, _started
from agent_toolkit._atk.loop.supervisor_usage_wait_test import _LIMITED, _no_candidates, _waiting
from agent_toolkit._atk.wi import frontmatter, layout, sync, uwi, uwi_scan, uwi_thread
from agent_toolkit._atk.wi.mutations import transitions
from agent_toolkit._common import connection_limit, operation_approvals, payg_budget, payg_spending, usage_settings

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


@pytest.fixture
def budget(monkeypatch):
    monkeypatch.setattr(usage_settings, "time", types.SimpleNamespace(time=lambda: NOW))
    status = payg_budget.PaygBudgetStatus(
        engine="claude",
        raw="100",
        budget_usd=100,
        unlimited=False,
        used_usd=90,
        week_start=payg_budget.week_start_jst(datetime.datetime.fromtimestamp(NOW, datetime.UTC)),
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
    notice = "週予算で停止中、承認の質問に「許可する」と答えると再開する"
    assert "Claudeの週予算不足。承認すると上限を上げて再開する" in line and "利用上限の解除待ち" not in line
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
        change = supervisor_budget.proposal()
        assert isinstance(change, supervisor_budget.Change) and change[:2] == (amount, until)
        assert f"{amount}ドル" in unanswered[0]


@pytest.fixture(name="stopped")
def _stopped(hosts, monkeypatch, budget):
    """週予算で止まり、承認を求めたホスト。予算は、保存した一時指定から読む。 pyfltr: allow-comment(判断の理由)"""
    (host,) = hosts("local")
    for name, operation in (
        ("open_failure", failure_questions.open_question),
        ("close_failure", failure_questions.close_question),
        ("apply_budget", failure_questions.apply_budget),
    ):
        monkeypatch.setattr(host.ops, name, functools.partial(operation, host.notes))
    monkeypatch.setattr(
        payg_budget,
        "check_payg_budget",
        lambda *_args, **_options: dataclasses.replace(
            budget[0], budget_usd=float(usage_settings.temporary_settings().get(_BUDGET_KEY, 100))
        ),
    )
    state = supervisor.Supervisor(host.directory, host.ops, box=host.notes).state
    supervisor_budget.reconcile(state, host.ops, lambda: None, NOW, waiting=True)
    assert state.budget_wait is not None
    return host, state, state.budget_wait["uwi"]


_BUDGET_KEY = "claude_payg_weekly_budget_usd"


def _temporary():
    saved = usage_settings.read_settings()
    return usage_settings.temporary_settings(saved).get(_BUDGET_KEY), usage_settings.temporary_deadlines(saved)[0]


def _reply(host, name, answer):
    assert uwi.answer_uwi(host.notes, filename=name, answer=answer, storage=sync.DEFAULT_STORAGE)


def _closed(host, name):
    path = layout.entry_path(host.notes, name)
    return layout.entry_state_of(path, path.read_text(encoding="utf-8")) != "inbox"


def test_allowed_budget_is_set_once_and_ends_the_wait(stopped, budget, monkeypatch):
    host, state, name = stopped
    asked = dict(state.budget_wait)
    _reply(host, name, config_approvals.ALLOW_CHOICE)
    with monkeypatch.context() as patch:
        patch.setattr(config_usage_view, "atomic_write", _unreadable)
        supervisor_budget.reconcile(state, host.ops, lambda: None, NOW + 1, waiting=True)
    assert _temporary()[0] is None and state.budget_wait == asked and not _closed(host, name)
    supervisor_budget.reconcile(state, host.ops, lambda: None, NOW + 2, waiting=True)
    assert _temporary() == ("104", asked["until"])
    config_usage_view.update_temporary(_BUDGET_KEY, "150", asked["until"])
    supervisor_budget.reconcile(state, host.ops, lambda: None, NOW + 3, waiting=True)
    assert _temporary()[0] == "150" and state.budget_wait is None
    (proposal,) = [key for key, saved in state.recovered_failures.items() if saved == name]
    for _ in range(2):
        assert host.ops.close_failure(proposal, name) and _closed(host, name)


def test_answering_the_question_restarts_a_stopped_host(hosts, monkeypatch, budget):
    (host,) = hosts("local")
    for name in ("open_question", "close_question", "apply_budget"):
        monkeypatch.setattr(
            host.ops, name.replace("question", "failure"), functools.partial(getattr(failure_questions, name), host.notes)
        )

    def status(*_args, **_options):
        limit = float(usage_settings.temporary_settings().get(_BUDGET_KEY, 100))
        return dataclasses.replace(budget[0], budget_usd=limit, allowed=limit > 100)

    monkeypatch.setattr(payg_budget, "check_payg_budget", status)
    monkeypatch.setattr(payg_launch, "available", lambda engine, _role: engine == "claude" and status().allowed)
    budget[0] = dataclasses.replace(budget[0], used_usd=100)
    loop = supervisor.Supervisor(host.directory, host.ops, box=host.notes)
    loop.step(NOW, "gen-1")
    first = loop.state.orchestrator
    assert first is not None
    host.ops.quota[first] = dataclasses.replace(_waiting(NOW + 86400), waits=True, limit_type="seven_day")
    host.ops.status[first] = "failed"
    now = NOW + 10
    loop.step(now, "gen-1")
    assert loop.state.budget_wait is not None and loop.state.orchestrator == first
    name = loop.state.budget_wait["uwi"]
    _reply(host, name, config_approvals.ALLOW_CHOICE)
    loop = supervisor.Supervisor(host.directory, host.ops, box=host.notes)
    for _ in range(2):
        loop.step(now := now + supervisor_payg.CHECK_SECONDS, "gen-1")
    assert _temporary()[0] == "114"
    assert loop.state.budget_wait is None and loop.state.generation == 2
    assert _closed(host, name)


@pytest.mark.parametrize(
    "answer", [None, config_approvals.DENY_CHOICE, "50ドルまでなら許可する", "許可する\n次の週も足りなければ教えて"]
)
def test_budget_stays_without_an_exact_approval(stopped, answer):
    host, state, name = stopped
    if answer is not None:
        _reply(host, name, answer)
    for elapsed in (1, 2):
        supervisor_budget.reconcile(state, host.ops, lambda: None, NOW + elapsed, waiting=True)
    assert _temporary()[0] is None
    assert state.budget_wait is not None and state.budget_wait["uwi"] == name
    assert _closed(host, name) == (answer == config_approvals.DENY_CHOICE), "書かれた文は、読む担当に残す"
    (wait,) = orchestrator_status.launch_waits({"budget_wait": state.budget_wait})
    assert ("承認すると上限を上げて再開する" in wait) == (answer is None)
    if answer not in (None, config_approvals.DENY_CHOICE):
        path = layout.entry_path(host.notes, name)
        text = path.read_text(encoding="utf-8")
        thread, last = uwi_thread.parse(uwi_thread.body_of(text)), uwi_thread.last_user_post(text)
        assert last is not None
        again = dataclasses.replace(thread.posts[0], id="again", body="「許可する」とだけ答えると再開します。")
        path.write_text(uwi_thread.add_agent_post(text, again, read_post=last.id)[0], encoding="utf-8")
        thread = uwi_thread.parse(uwi_thread.body_of(path.read_text(encoding="utf-8")))
        assert thread.notifiable_agent_posts()
        _reply(host, name, config_approvals.ALLOW_CHOICE)
        supervisor_budget.reconcile(state, host.ops, lambda: None, NOW + 3, waiting=True)
        assert _temporary()[0] == "104"


def test_an_approval_withdrawn_on_another_host_is_not_used(stopped, monkeypatch):
    host, state, name = stopped
    _reply(host, name, config_approvals.ALLOW_CHOICE)
    pull = sync.pull

    def withdraw_then_pull(notes):
        monkeypatch.setattr(sync, "pull", pull)
        path = layout.entry_path(notes, name)
        path.write_text(path.read_text(encoding="utf-8").replace("\n\n許可する\n", "\n\n許可しない\n"), encoding="utf-8")

    monkeypatch.setattr(sync, "pull", _unreadable)
    supervisor_budget.reconcile(state, host.ops, lambda: None, NOW + 1, waiting=True)
    assert _temporary()[0] is None and "applied" not in state.budget_wait
    monkeypatch.setattr(sync, "pull", withdraw_then_pull)
    supervisor_budget.reconcile(state, host.ops, lambda: None, NOW + 2, waiting=True)
    assert _temporary()[0] is None and state.budget_wait["declined"]


def test_an_answer_given_while_closing_is_finished(stopped, monkeypatch):
    host, state, name = stopped
    transition = transitions.transition_entries

    def answered_first(*args, **kwargs):
        monkeypatch.setattr(transitions, "transition_entries", transition)
        _reply(host, name, config_approvals.ALLOW_CHOICE)
        return transition(*args, **kwargs)

    monkeypatch.setattr(transitions, "transition_entries", answered_first)
    assert host.ops.close_failure(state.budget_wait["proposal"], name)
    assert _closed(host, name)


def test_other_temporary_settings_do_not_last_longer(stopped):
    host, state, name = stopped
    earlier = datetime.datetime.fromtimestamp(NOW + 1800, datetime.UTC).isoformat()
    config_usage_view.update_temporary("claude_code_mode", "true", earlier)
    _reply(host, name, config_approvals.ALLOW_CHOICE)
    supervisor_budget.reconcile(state, host.ops, lambda: None, NOW + 1, waiting=True)
    assert _temporary() == ("104", earlier)


def test_a_crash_after_setting_does_not_use_the_approval_twice(stopped, monkeypatch):
    host, state, name = stopped
    _reply(host, name, config_approvals.ALLOW_CHOICE)
    saved = {}
    update = config_usage_view.update_temporary

    def crash(*args, **kwargs):
        update(*args, **kwargs)
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(config_usage_view, "update_temporary", crash)
        with pytest.raises(KeyboardInterrupt):
            supervisor_budget.reconcile(state, host.ops, lambda: saved.update(state.budget_wait), NOW + 1, waiting=True)
    state.budget_wait = saved
    config_usage_view.update_temporary(_BUDGET_KEY, None, None)
    supervisor_budget.reconcile(state, host.ops, lambda: None, NOW + 2, waiting=True)
    assert _temporary()[0] is None and state.budget_wait["uwi"] != name


def test_a_higher_budget_set_meanwhile_is_kept(stopped, monkeypatch):
    host, state, name = stopped
    _reply(host, name, config_approvals.ALLOW_CHOICE)
    apply, until = host.ops.apply_budget, state.budget_wait["until"]

    def raised_first(budget, mark):
        config_usage_view.update_temporary(_BUDGET_KEY, "150", until)
        return apply(budget, mark)

    monkeypatch.setattr(host.ops, "apply_budget", raised_first)
    for elapsed in (1, 2):
        supervisor_budget.reconcile(state, host.ops, lambda: None, NOW + elapsed, waiting=True)
    assert _temporary()[0] == "150" and state.budget_wait is None


@pytest.mark.parametrize(("peer", "asked"), [("103", False), ("104", True), ("unlimited", True)])
def test_a_budget_limited_by_another_host_is_told_without_asking_approval(tmp_path, budget, peer, asked):
    budget[0] = dataclasses.replace(
        budget[0], shared_hosts=("peer",), budget_settings=(("", "100"), ("peer", peer)), wallet_protocol=True
    )
    state = supervisor.Supervisor(tmp_path / "supervisor", ops := FakeOps(tmp_path)).state
    supervisor_budget.reconcile(state, ops, lambda: None, NOW, waiting=True)
    (wait,) = orchestrator_status.launch_waits({"budget_wait": state.budget_wait})
    told = supervisor_budget.SHARED_NOTICE
    assert ops.notified == [supervisor_budget.NOTICE if asked else told]
    assert ("承認すると" in wait, "アカウントの週予算を上げる" in wait) == (asked, not asked)
    assert not supervisor_payg.available("claude", "orchestrate")
    budget[0] = dataclasses.replace(budget[0], budget_settings=())
    supervisor_budget.reconcile(state, ops, lambda: None, NOW + 1, waiting=True)
    assert state.budget_wait is not None and state.budget_wait["shared"]
    assert ops.notified == ([supervisor_budget.NOTICE, told] if asked else [told])
    assert not supervisor_payg.available("claude", "orchestrate")
    budget[0] = dataclasses.replace(budget[0], budget_usd=104)
    supervisor_budget.reconcile(state, ops, lambda: None, NOW + 2, waiting=True)
    assert state.budget_wait is None and supervisor_payg.available("claude", "orchestrate")


@pytest.mark.parametrize("answer", [None, "上げる", "上げない", "来週まで待って"])
def test_a_shared_shortage_is_told_once_until_the_budget_changes(hosts, monkeypatch, budget, answer):
    (host,) = hosts("local")
    for name in ("open_question", "close_question", "apply_budget"):
        monkeypatch.setattr(
            host.ops, name.replace("question", "failure"), functools.partial(getattr(failure_questions, name), host.notes)
        )
    budget[0] = dataclasses.replace(
        budget[0], shared_hosts=("peer",), budget_settings=(("", "100"), ("peer", "100")), wallet_protocol=True
    )
    state = supervisor.Supervisor(host.directory, host.ops, box=host.notes).state
    supervisor_budget.reconcile(state, host.ops, lambda: None, NOW, waiting=True)
    assert state.budget_wait is not None
    name = state.budget_wait["uwi"]
    text = layout.entry_path(host.notes, name).read_text(encoding="utf-8")
    assert "permission_request" not in text and "104ドル以上" in text
    if answer is not None:
        _reply(host, name, answer)
    budget[0] = dataclasses.replace(budget[0], used_usd=98)
    supervisor_budget.reconcile(state, host.ops, lambda: None, NOW + 1, waiting=True)
    assert state.budget_wait["uwi"] == name and _temporary()[0] is None
    budget[0] = dataclasses.replace(budget[0], budget_usd=105, budget_settings=(("", "105"), ("peer", "105")))
    supervisor_budget.reconcile(state, host.ops, lambda: None, NOW + 2, waiting=True)
    assert (state.budget_wait["uwi"] != name) == (answer in (None, "上げる")), "断られた後は聞き直さない"
    last = state.budget_wait["uwi"]
    budget[0] = dataclasses.replace(budget[0], budget_usd=200)
    supervisor_budget.reconcile(state, host.ops, lambda: None, NOW + 3, waiting=True)
    assert state.budget_wait is None
    for proposal, saved in state.recovered_failures.items():
        host.ops.close_failure(proposal, saved)
    assert _closed(host, last) == (answer != "来週まで待って"), "書かれた文は、読む担当に残す"


@pytest.mark.parametrize("changed", ["cost", "week", "setting"])
def test_an_approval_of_an_outdated_request_is_asked_again(stopped, budget, changed):
    host, state, name = stopped
    if changed == "setting":
        config_usage_view.update_temporary("codex_payg_weekly_budget_usd", "20", state.budget_wait["until"])
        config_usage_view.update_temporary("codex_payg_weekly_budget_usd", "20", None)
    _reply(host, name, config_approvals.ALLOW_CHOICE)
    if changed == "cost":
        budget[0] = dataclasses.replace(budget[0], used_usd=98)
    elif changed == "week":
        budget[0] = dataclasses.replace(budget[0], week_start=budget[0].week_start + datetime.timedelta(days=7))
    supervisor_budget.reconcile(state, host.ops, lambda: None, NOW + 1, waiting=True)
    assert _temporary()[0] is None
    assert state.budget_wait is not None and state.budget_wait["uwi"] != name
    assert _closed(host, name)
    renewed = dict(state.budget_wait)
    _reply(host, renewed["uwi"], config_approvals.ALLOW_CHOICE)
    supervisor_budget.reconcile(state, host.ops, lambda: None, NOW + 2, waiting=True)
    assert _temporary() == (str(renewed["amount"]), renewed["until"])


def test_an_approval_for_another_host_is_not_used(stopped):
    host, state, name = stopped
    other = failure_questions.open_question(
        host.notes, "other-host/weekly-budget-1", supervisor_budget.NOTICE, context={"weekly_budget": state.budget_wait}
    )
    _reply(host, other, config_approvals.ALLOW_CHOICE)
    supervisor_budget.reconcile(state, host.ops, lambda: None, NOW + 1, waiting=True)
    assert _temporary()[0] is None and not _closed(host, other)
    change = config_approvals.normalize(
        ["temporary", "set", _BUDGET_KEY, str(state.budget_wait["amount"]), "--until", state.budget_wait["until"]]
    )
    assert change is not None and config_approvals.approved_by(change) is None
    _reply(host, name, config_approvals.ALLOW_CHOICE)
    supervisor_budget.reconcile(state, host.ops, lambda: None, NOW + 2, waiting=True)
    assert _temporary()[0] == "104"


def test_a_used_approval_does_not_undo_a_later_change(stopped):
    host, state, name = stopped
    _reply(host, name, config_approvals.ALLOW_CHOICE)
    supervisor_budget.reconcile(state, host.ops, lambda: None, NOW + 1, waiting=True)
    assert _temporary()[0] == "104"
    config_usage_view.update_temporary(_BUDGET_KEY, None, None)
    supervisor_budget.reconcile(state, host.ops, lambda: None, NOW + 2, waiting=True)
    assert _temporary()[0] is None
    assert state.budget_wait is not None and state.budget_wait["uwi"] != name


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
    change = supervisor_budget.proposal()
    assert isinstance(change, supervisor_budget.Change) and change[:2] == (104, until)
    context = {"weekly_budget": change._asdict()}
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
    assert all(text in body for text in (socket.gethostname(), "100ドル → 104ドル", "93.00ドル"))
    assert "atk config" not in body and "request_id" not in body
