from __future__ import annotations

import itertools
import json
import pathlib
import uuid
from unittest.mock import AsyncMock

import pytest

from agent_toolkit._agents_server import allocation_review, caller_credentials, runner_client, session_errors
from agent_toolkit._agents_server.operation_results import OperationResult
from agent_toolkit._atk import usage_control, usage_review
from agent_toolkit._common import agents_db, delegated_session, runtime_environment, usage_allocation
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing.config_support import _isolate_platformdirs
from agent_toolkit._testing.limit_policies import submit

__all__ = ["_isolate_platformdirs"]


def _environment(home: pathlib.Path, **extra: str) -> dict[str, str]:
    return {**dict.fromkeys(("HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA"), str(home)), **extra}


def _save(tmp_path):
    return submit(tmp_path, usage_control.claim())


def _save_again(tmp_path):
    return submit(tmp_path, usage_control.claim(reset_check=True))


def _materials(at: float = 0.0, **facts: str) -> usage_allocation.Materials:
    return usage_allocation.Materials(at=at, facts=dict(facts))


def test_every_order_of_starts_ends_and_changes_keeps_one_review(tmp_path):
    events = ("起動", "失敗", "保存", "停止", "変化")
    for index, sequence in enumerate(itertools.product(events, repeat=4)):
        store = usage_allocation.Store(tmp_path, str(index), clock=lambda: 0.0)
        running: str | None = None
        reviewed: str | None = None
        current = 0
        for step, event in enumerate(sequence):
            value = str(current)
            if event == "起動":
                expected = running is None and reviewed != value
                started = (
                    store.begin_review(_materials(work=value), str(step), lambda process, live=running: process == live)
                    is not None
                )
                assert started is expected, sequence[: step + 1]
                if started:
                    running, reviewed = str(step), value
            elif event == "変化":
                current += 1
            elif running is not None:
                if event == "保存":
                    assert reviewed is not None
                    store.commit(usage_allocation.Decision(reason="判断"), materials=_materials(work=reviewed))
                if event != "停止":
                    store.finish_review(running, "保存なし" if event == "失敗" else None)
                    assert (store.review_state().failure is not None) is (event == "失敗")
                running = None


def test_an_ended_review_does_not_finish_its_successor(tmp_path):
    store = usage_allocation.Store(tmp_path, "env", clock=lambda: 0.0)
    assert store.begin_review(_materials(work="1"), "first", lambda _: False)
    assert store.begin_review(_materials(work="2"), "second", lambda _: False)
    store.finish_review("first", "旧世代")
    state = store.review_state()
    assert state.process == "second" and state.failure is not None and "途中で" in state.failure.reason


@pytest.mark.asyncio
async def test_stalled_review_is_interrupted_and_releases_the_next_review(tmp_path, monkeypatch):
    store = usage_allocation.Store(tmp_path, "env")
    monkeypatch.setattr(usage_control, "local_store", lambda: store)
    monkeypatch.setattr(
        allocation_review, "_begin", lambda process: store.begin_review(_materials(work="1"), process, lambda _: True)
    )
    monkeypatch.setattr(allocation_review, "_WAIT_SECONDS", 0)
    requests = []

    async def dispatch(request):
        if request.name == "start":
            return OperationResult({"status": "running", "session_id": "child"})
        requests.append((request.name, request.arguments, store.review_state().process))
        return OperationResult({"status": "interrupted"})

    with runtime_environment.bind(runtime_environment.CallerContext(_environment(tmp_path), tmp_path)):
        await allocation_review._review("first", dispatch)  # noqa: SLF001
    assert requests == [("kill", {"session_id": "child", "stop": True}, "first")]
    failure = store.review_state().failure
    assert failure is not None and failure.session_id == "child" and "時間切れ" in failure.reason
    assert store.begin_review(_materials(work="2"), "second", lambda _: True)


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["allocation-review", "allocation-reset-check"])
async def test_unconfirmed_start_is_interrupted(tmp_path, monkeypatch, role):
    monkeypatch.setattr(runner_client, "_response", AsyncMock(side_effect=TimeoutError))
    requests = []

    async def dispatch(request):
        if request.name == "start":
            with pytest.raises(ActionableError) as raised:
                await runner_client._opening_response(1, "pending", 0)  # noqa: SLF001
            return OperationResult.refused(str(raised.value), raised.value)
        requests.append((request.name, request.arguments))
        return OperationResult({"status": "interrupted"})

    with runtime_environment.bind(runtime_environment.CallerContext(_environment(tmp_path), tmp_path)):
        result = await allocation_review._run(dispatch, role)  # noqa: SLF001
    assert requests == [("kill", {"session_id": "pending", "stop": True})]
    assert result.session_id == "pending" and "時間切れ" in result.reason


@pytest.mark.asyncio
async def test_rejected_start_keeps_the_rejection_reason(tmp_path):
    caller = runtime_environment.CallerContext(_environment(tmp_path, CODEX_THREAD_ID=str(uuid.uuid4())), tmp_path)
    requests = []

    async def dispatch(request):
        requests.append(request)
        return OperationResult(None, "起動できる候補がない:\n  claude: Claude週次枠の保護（閾値=50%）")

    with runtime_environment.bind(caller):
        result = await allocation_review._run(dispatch)  # noqa: SLF001
    assert [request.name for request in requests] == ["start"]
    assert result.reason == "見直しの起動が拒否された: 起動できる候補がない: claude: Claude週次枠の保護（閾値=50%）"


@pytest.mark.parametrize("refused_role", ["allocation-review", "allocation-reset-check"])
@pytest.mark.asyncio
async def test_review_refused_while_full_is_due_again_without_new_materials(tmp_path, monkeypatch, refused_role):
    store = usage_allocation.Store(tmp_path, "env", clock=lambda: 0.0)
    materials = _materials(work="1")
    monkeypatch.setattr(allocation_review.usage_control, "local_store", lambda: store)
    monkeypatch.setattr(allocation_review, "_begin", lambda process: store.begin_review(materials, process, lambda _: True))
    monkeypatch.setattr(usage_review, "reset_choice", lambda: ("a", _W, False))
    monkeypatch.setattr(usage_review, "checked", lambda: None)
    caller = runtime_environment.CallerContext(_environment(tmp_path), tmp_path)

    async def dispatch(request):
        if request.arguments.get("role") == refused_role:
            return OperationResult({session_errors.START_NOT_CREATED_KEY: session_errors.FULL_STAGE}, "断った")
        store.commit(usage_allocation.Decision(reason="判断"), materials=materials)
        return OperationResult({"session_id": "child", "status": "completed"})

    with runtime_environment.bind(caller):
        await allocation_review._review("first", dispatch)  # noqa: SLF001
    state = store.review_state()
    assert state.process is None and state.failure is None
    assert store.begin_review(materials, "second", lambda _: True) is not None


@pytest.mark.parametrize("role", ["allocation-review", "allocation-reset-check"])
@pytest.mark.asyncio
@pytest.mark.usefixtures("agents_server_isolation")
async def test_review_does_not_belong_to_the_agent_whose_start_triggered_it(tmp_path, monkeypatch, role):
    monkeypatch.setattr(caller_credentials.claude_settings, "managed", lambda: True)
    inherited = {
        agents_db.AGENT_ENV: "a2-parent",
        agents_db.RUN_ENV: "run",
        delegated_session.RERUN_CALLER: "orchestrator",
        "ANTHROPIC_API_KEY": "dummy-connection-key",
    }
    repository = tmp_path / "repository"
    repository.mkdir()
    caller = runtime_environment.CallerContext(_environment(tmp_path, **inherited), repository)
    directories: list[pathlib.Path] = []
    seen = []

    async def dispatch(request):
        seen.append(inherited.keys() & runtime_environment.environment().keys())
        directories.append(pathlib.Path(request.arguments["cwd"]))
        return OperationResult(None, "断った")

    with runtime_environment.bind(caller):
        await allocation_review._run(dispatch, role)  # noqa: SLF001
    assert seen == [set()]
    (directory,) = directories
    assert directory.is_dir() and not directory.is_relative_to(repository)


_W = 2_000_000_000.0


@pytest.mark.parametrize(
    ("checked", "after", "launched"),
    [
        (None, ("a", _W, False), True),
        (None, ("a", _W, True), True),
        (("a", _W, False), ("a", _W, True), True),
        (("a", _W, True), ("a", _W, False), True),
        (("a", _W, False), ("a", _W + 86400, False), True),
        (("a", _W, False), ("b", _W, False), True),
        (("a", _W, True), ("a", _W, True), False),
        (("a", _W, False), ("a", _W, False), False),
        (("a", _W, True), ("a", _W + 1, True), False),
        (("a", _W, False), ("a", _W - 1, False), False),
        (None, None, False),
    ],
    ids=[
        "週窓の最初の判断が使う",
        "週窓の最初の判断が温存",
        "温存を選んだ",
        "温存をやめた",
        "全体リセットで週窓が変わった",
        "アカウントが替わった",
        "温存を保った",
        "使うを保った",
        "温存を保ち解除予定が1秒揺れた",
        "使うを保ち解除予定が1秒揺れた",
        "確かめる判断が無い",
    ],
)
@pytest.mark.asyncio
@pytest.mark.usefixtures("_isolate_platformdirs")
async def test_reset_check_runs_for_the_first_and_changed_choice_of_a_window(tmp_path, monkeypatch, checked, after, launched):
    usage_review.record_checked(checked)  # noqa: SLF001
    roles = []

    async def run(_dispatch, role="allocation-review"):
        roles.append(role)
        _save(tmp_path)
        return allocation_review._Result("判断を保存せずに終了（completed）")  # noqa: SLF001

    async def dispatch(_request):
        raise AssertionError("_runを置き換えたので起動要求は送らない")

    monkeypatch.setattr(allocation_review, "_begin", lambda _process: usage_allocation.ReviewState())
    monkeypatch.setattr(allocation_review, "_finish", lambda _process, _failure, _session: None)
    monkeypatch.setattr(allocation_review, "_run", run)
    monkeypatch.setattr(usage_review, "reset_choice", lambda: after)
    await allocation_review._review("process", dispatch)  # noqa: SLF001
    assert roles == (["allocation-review", "allocation-reset-check"] if launched else ["allocation-review"])
    assert usage_review.checked() == (after if launched else checked)  # noqa: SLF001


@pytest.mark.parametrize("status", ["failed", "killed"])
@pytest.mark.asyncio
@pytest.mark.usefixtures("_isolate_platformdirs")
async def test_failed_reset_check_is_retried_by_the_next_review(tmp_path, monkeypatch, status):
    roles = []

    async def run(_dispatch, role="allocation-review"):
        roles.append(role)
        _save(tmp_path)
        return allocation_review._Result(f"判断を保存せずに終了（{status if role != 'allocation-review' else 'completed'}）")  # noqa: SLF001

    async def dispatch(_request):
        raise AssertionError("_runを置き換えたので起動要求は送らない")

    monkeypatch.setattr(allocation_review, "_begin", lambda _process: usage_allocation.ReviewState())
    monkeypatch.setattr(allocation_review, "_finish", lambda _process, _failure, _session: None)
    monkeypatch.setattr(allocation_review, "_run", run)
    monkeypatch.setattr(usage_review, "reset_choice", lambda: ("a", _W, False))
    for _ in range(2):
        await allocation_review._review("process", dispatch)  # noqa: SLF001
    assert roles == ["allocation-review", "allocation-reset-check"] * 2
    assert usage_review.checked() is None  # noqa: SLF001


@pytest.mark.parametrize(
    ("saves", "window_after"),
    [(False, _W), (True, _W + 86400)],
    ids=["確認担当が保存せずに終了", "確認中に週窓が変わった"],
)
@pytest.mark.asyncio
@pytest.mark.usefixtures("_isolate_platformdirs")
async def test_reset_check_is_recorded_only_when_the_checker_confirmed_the_window(tmp_path, monkeypatch, saves, window_after):
    roles = []
    choice = {"value": ("a", _W, False)}

    async def run(_dispatch, role="allocation-review"):
        roles.append(role)
        if role == "allocation-review":
            _save(tmp_path)
        else:
            if saves:
                _save_again(tmp_path)
            choice["value"] = ("a", window_after, False)
        return allocation_review._Result("判断を保存せずに終了（completed）")  # noqa: SLF001

    async def dispatch(_request):
        raise AssertionError("_runを置き換えたので起動要求は送らない")

    monkeypatch.setattr(allocation_review, "_begin", lambda _process: usage_allocation.ReviewState())
    monkeypatch.setattr(allocation_review, "_finish", lambda _process, _failure, _session: None)
    monkeypatch.setattr(allocation_review, "_run", run)
    monkeypatch.setattr(usage_review, "reset_choice", lambda: choice["value"])
    await allocation_review._review("process", dispatch)  # noqa: SLF001
    assert usage_review.checked() is None  # noqa: SLF001
    choice["value"] = ("a", _W, False)
    await allocation_review._review("process", dispatch)  # noqa: SLF001
    assert roles == ["allocation-review", "allocation-reset-check"] * 2


@pytest.mark.parametrize("outcome", ["拒否", "保存せずに終了"])
@pytest.mark.asyncio
@pytest.mark.usefixtures("_isolate_platformdirs")
async def test_review_that_saved_nothing_keeps_its_failure_and_starts_no_check(tmp_path, monkeypatch, outcome):
    _save(tmp_path)
    roles = []
    store = usage_control.local_store()
    store.record_work("変わった仕事")

    async def run(_dispatch, role="allocation-review"):
        roles.append(role)
        return allocation_review._Result(
            "見直しの起動が拒否された" if outcome == "拒否" else "判断を保存せずに終了（completed）"
        )  # noqa: SLF001

    async def dispatch(_request):
        raise AssertionError("_runを置き換えたので起動要求は送らない")

    monkeypatch.setattr(allocation_review, "_run", run)
    monkeypatch.setattr(usage_review, "reset_choice", lambda: ("a", _W, False))
    await allocation_review._review("process", dispatch)  # noqa: SLF001
    assert roles == ["allocation-review"]
    assert usage_review.checked() is None  # noqa: SLF001
    failure = store.review_state().failure
    assert failure is not None and ("拒否" if outcome == "拒否" else "completed") in failure.reason
    assert not usage_control.review_due(), "同じ材料では始め直さない"


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", ["success", "refused", "exception"])
@pytest.mark.parametrize(
    ("status", "saved", "confirmed"),
    [
        ("completed", True, True),
        ("completed", True, False),
        ("completed", False, False),
        ("failed", True, True),
        ("interrupted", True, True),
    ],
)
@pytest.mark.usefixtures("_isolate_platformdirs")
async def test_finished_review_is_discarded_by_its_owner(tmp_path, monkeypatch, caplog, status, saved, confirmed, stop):
    from mcp.types import CallToolResult

    choice = ("a", _W, False)
    finished = []
    owners = {}
    stops = []
    checked = []
    monkeypatch.setattr(allocation_review, "_begin", lambda _process: usage_allocation.ReviewState())
    monkeypatch.setattr(usage_control, "local_store", lambda: usage_allocation.Store(tmp_path, "test"))
    if saved:
        usage_control.local_store().commit(usage_allocation.Decision(reason="判断"), materials=_materials())
    monkeypatch.setattr(usage_review, "reset_choice", lambda: choice)
    monkeypatch.setattr(usage_review, "checked", lambda: None)
    monkeypatch.setattr(allocation_review, "_confirmed", lambda *_: choice if confirmed else None)
    monkeypatch.setattr(usage_review, "record_checked", checked.append)
    monkeypatch.setattr(allocation_review, "_finish", lambda *args: finished.append(args))

    async def dispatch(request):
        caller = runtime_environment.current()
        assert caller is not None
        owner = caller.environment["CODEX_THREAD_ID"]
        if request.name == "start":
            role = request.arguments["role"]
            owners[role] = owner
            error = {} if status == "completed" else {"error": "engine boom api_key=hidden-value"}
            return OperationResult({"status": status, "session_id": role, **error})
        stops.append((request.name, request.arguments["session_id"], owner))
        if stop == "exception":
            raise ConnectionRefusedError
        return CallToolResult(content=[], is_error=stop == "refused")

    with runtime_environment.bind(
        runtime_environment.CallerContext(_environment(tmp_path, CODEX_THREAD_ID="original"), tmp_path)
    ):
        await allocation_review._review("process", dispatch)  # noqa: SLF001
    assert list(owners) == (["allocation-review", "allocation-reset-check"] if saved else ["allocation-review"])
    assert "original" not in owners.values()
    assert len(set(owners.values())) == len(owners)
    assert stops == [("stop", role, owners[role]) for role in owners]
    assert checked == ([choice] if confirmed and status == "completed" else [])
    failure = None if saved else f"判断を保存せずに終了（{status}）"
    assert finished == [("process", failure, "allocation-review")]
    unconfirmed = [message for message in caplog.messages if message.startswith("リセット権の判断")]
    assert len(unconfirmed) == int(saved and not checked)
    for message in unconfirmed:
        assert "allocation-reset-check" in message
        assert ("engine boom" in message) == (status != "completed")
        assert "hidden-value" not in message


@pytest.mark.usefixtures("_isolate_platformdirs")
def test_the_saved_reason_is_redacted():
    store = usage_control.local_store()
    assert store.begin_review(_materials(), "process", lambda _: False)
    store.finish_review("process", "拒否: api_key=hidden-value " + "x" * 3000, "session")
    shown = usage_control.projection()["automatic_review"]
    assert shown["failure"] is not None and shown["failure"]["session_id"] == "session" and not shown["running"]
    reason = shown["failure"]["reason"]
    assert "拒否" in reason and "hidden-value" not in reason and len(reason) <= 200


@pytest.mark.usefixtures("_isolate_platformdirs")
def test_claim_includes_active_wis_at_top_level(tmp_path, monkeypatch):
    notes = tmp_path / "notes"
    wi_dir = notes / "2026" / "12"
    wi_dir.mkdir(parents=True)
    (wi_dir / "20261221-100000-001.md").write_text(
        "---\ntarget_repo: github.com/ak110/dotfiles\ntype: awi\nstate: processing\n---\n\n# 進行中の重要修正\n",
        encoding="utf-8",
    )
    (wi_dir / "20261221-100000-002.md").write_text(
        "---\ntarget_repo: github.com/ak110/dotfiles\ntype: awi\nstate: inbox\n---\n\n# 未着手の項目\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    monkeypatch.setenv("CODEX_THREAD_ID", str(uuid.uuid4()))
    claimed = usage_control.save_claim(work_revision=None, reset_check=False)
    with open(claimed["materials"], encoding="utf-8") as stream:
        materials = json.load(stream)
    assert {"snapshot", "demand", "catalogs", "model_observations", "codex_global_resets", "active_wis"} <= set(materials)
    assert materials["active_wis"] == [
        {
            "filename": "20261221-100000-001.md",
            "target_repo": "github.com/ak110/dotfiles",
            "type": "awi",
            "summary": "# 進行中の重要修正",
        }
    ]


@pytest.mark.asyncio
@pytest.mark.usefixtures("_isolate_platformdirs")
async def test_failed_review_records_the_missing_input_and_is_not_repeated(tmp_path):
    starts = []

    async def dispatch(request):
        starts.append(request.name)
        return OperationResult(
            {
                "status": "completed",
                "session_id": "review-1",
                "result": "状態: completed\n続行できない区分: inaccessible_input\n続行できない理由: catalogs.codexが未取得",
            }
        )

    caller = runtime_environment.CallerContext(_environment(tmp_path, CODEX_THREAD_ID="caller"), tmp_path)
    with runtime_environment.bind(caller):
        await allocation_review._review("proc-1", dispatch)  # noqa: SLF001
        failure = usage_control.local_store().review_state().failure
        assert failure is not None
        assert "inaccessible_input" in failure.reason and "catalogs.codex" in failure.reason
        await allocation_review._review("proc-2", dispatch)  # noqa: SLF001
    assert starts.count("start") == 1


@pytest.mark.usefixtures("_isolate_platformdirs")
def test_unresolved_review_survives_restarts_and_reaches_each_inspection(tmp_path, monkeypatch):
    from agent_toolkit._atk import operations

    monkeypatch.setattr(operations, "_journal_available", lambda _: False)
    monkeypatch.setattr(operations.state_paths, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(operations.config_settings, "load_config_strict", dict)
    store = usage_control.local_store()
    store.start_failed("起動を拒否", 20)
    for _ in range(2):
        rows = operations._inspect()  # noqa: SLF001
        assert rows[0]["name"] == "利用枠の配分"
        assert len(rows[0]["candidates"]) == 1
        assert "起動を拒否" in rows[0]["candidates"][0]["cause"]
    assert store.begin_review(_materials(work="a"), "dead", lambda _: False)
    assert "途中で" in usage_review.display_issues()[0][1]
    assert store.begin_review(_materials(work="a"), "retry", lambda _: False) is None
    store.commit(usage_allocation.Decision(reason="修正"), materials=_materials(work="a"))
    assert not usage_review.display_issues()
    assert not any(row["name"] == "利用枠の配分" for row in operations._inspect())  # noqa: SLF001


@pytest.mark.parametrize("sequence", list(itertools.permutations(["save", "stop", "read"])))
def test_saving_and_stopping_do_not_leave_an_old_failure(tmp_path, sequence):
    store = usage_allocation.Store(tmp_path, "env")
    assert store.begin_review(_materials(work="old"), "first", lambda _: False)
    store.finish_review("first", "保存できない")
    previous = store.begin_review(_materials(work="a"), "second", lambda _: False)
    assert previous is not None
    saved = False
    for event in sequence:
        if event == "save":
            store.commit(usage_allocation.Decision(reason="対処済み"), materials=_materials(work="a"))
            saved = True
        elif event == "stop":
            store.withdraw_review("second", previous)
        for alive in (True, False):
            observed = store.review_state().observed(lambda _, alive=alive: alive)
            assert (observed.failure is None) == saved


@pytest.mark.usefixtures("_isolate_platformdirs")
def test_unconfirmed_reset_is_separate_from_a_failed_save(monkeypatch):
    monkeypatch.setattr(usage_review, "reset_choice", lambda: ("a", _W, False))
    monkeypatch.setattr(usage_review, "checked", lambda: None)
    store = usage_control.local_store()
    assert store.begin_review(_materials(), "process", lambda _: False)
    saved = store.commit(usage_allocation.Decision(reason="判断"), materials=_materials(), reset_window=("a", _W))
    store.check_failed("process", "担当の起動が拒否された", "child")
    store.finish_review("process", "停止")
    issues = usage_review.display_issues()
    assert len(issues) == 1 and "リセット権" in issues[0][1] and "拒否" in issues[0][1]
    monkeypatch.setattr(usage_review, "reset_choice", lambda: ("b", _W, False))
    assert not usage_review.display_issues()
    monkeypatch.setattr(usage_review, "reset_choice", lambda: ("a", _W, False))
    store.commit(usage_allocation.Decision(reason="確認"), base=saved.revision, reset_window=("a", _W))
    assert not usage_review.display_issues()


@pytest.mark.parametrize("offset", [0, 1, 86400])
@pytest.mark.parametrize("account", ["a", "b"])
@pytest.mark.parametrize("running", [True, False])
def test_confirmation_resolves_only_the_observed_week(tmp_path, offset, account, running):
    store = usage_allocation.Store(tmp_path, "env")
    assert store.begin_review(_materials(), "process", lambda _: False)
    decision = usage_allocation.Decision(reason="判断")
    saved = store.commit(decision, materials=_materials())
    store.checking("process", ("a", _W))
    store.check_failed("process", "確認失敗", "child")
    if not running:
        store.finish_review("process", None)
    store.commit(decision, base=saved.revision, reset_window=(account, _W + offset))
    state = store.review_state()
    assert (state.reset_window is None) == (account == "a" and offset <= 1)
    assert (state.reset_failure is None) == (state.reset_window is None)


def test_failure_after_a_saved_review_stops(tmp_path):
    store = usage_allocation.Store(tmp_path, "env")
    assert store.begin_review(_materials(), "dead", lambda _: False)
    store.commit(usage_allocation.Decision(reason="判断"), materials=_materials())
    saved = store.snapshot().last_decision
    assert saved
    store.start_failed("起動できません", saved.updated_at + 1)
    failure = store.review_state().failure
    assert failure and failure.reason == "起動できません"


def test_start_before_import_and_full_check(tmp_path):
    import os

    store = usage_allocation.Store(tmp_path, "env")
    store.start_failed("起動できません", 1, pid=os.getpid())
    assert store.review_state().observed(lambda _: False).failure is None
    previous = store.begin_review(_materials(), "process", lambda _: False)
    assert previous is not None
    store.commit(usage_allocation.Decision(reason="判断"), materials=_materials(), reset_window=("a", _W))
    store.withdraw_review("process", previous)
    assert store.review_state().reset_window is None
    assert store.begin_review(_materials(), "next", lambda _: False)


@pytest.mark.usefixtures("_isolate_platformdirs")
def test_recovered_probe_clears_only_a_probe_failure(tmp_path):
    _save(tmp_path)
    store = usage_control.local_store()
    saved = store.snapshot().last_decision
    assert saved
    at = saved.updated_at + 1
    store.start_failed("要否不明", at, probe=True)
    assert usage_review.outstanding()
    assert not usage_control.review_due()
    assert not usage_review.outstanding()
    store.start_failed("起動に失敗", at)
    assert not usage_control.review_due()
    assert usage_review.outstanding()


@pytest.mark.usefixtures("_isolate_platformdirs")
@pytest.mark.asyncio
async def test_check_only_commit_does_not_complete_a_review(monkeypatch):
    store = usage_control.local_store()
    decision = usage_allocation.Decision(reason="判断")
    saved = store.commit(decision, materials=_materials(work="old"))
    monkeypatch.setattr(
        allocation_review, "_begin", lambda process: store.begin_review(_materials(work="new"), process, lambda _: False)
    )

    async def dispatch(_request):
        raise AssertionError("起動要求は送らない")

    async def run(_dispatch):
        store.commit(decision, base=saved.revision)
        return allocation_review._Result("未保存")  # noqa: SLF001

    monkeypatch.setattr(allocation_review, "_run", run)
    await allocation_review._review("process", dispatch)  # noqa: SLF001
    failure = store.review_state().failure
    assert failure and failure.reason == "未保存"
