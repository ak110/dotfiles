from __future__ import annotations

import itertools
import json
import uuid

import pytest

from agent_toolkit._agents_server import allocation_review, caller_credentials, session_errors
from agent_toolkit._agents_server.operation_results import OperationResult
from agent_toolkit._atk import usage_control
from agent_toolkit._common import agents_db, delegated_session, runtime_environment, usage_allocation
from agent_toolkit._testing.config_support import _isolate_platformdirs
from agent_toolkit._testing.limit_policies import submit

__all__ = ["_isolate_platformdirs"]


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
async def test_rejected_start_keeps_the_rejection_reason(tmp_path):
    caller = runtime_environment.CallerContext({"CODEX_THREAD_ID": str(uuid.uuid4()), "HOME": str(tmp_path)}, tmp_path)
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
    monkeypatch.setattr(allocation_review, "_reset_choice", lambda: ("a", _W, False))
    monkeypatch.setattr(allocation_review, "_checked", lambda: None)
    caller = runtime_environment.CallerContext({"HOME": str(tmp_path)}, tmp_path)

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
    caller = runtime_environment.CallerContext({"HOME": str(tmp_path), **inherited}, tmp_path)
    seen = []

    async def dispatch(_request):
        seen.append(inherited.keys() & runtime_environment.environment().keys())
        return OperationResult(None, "断った")

    with runtime_environment.bind(caller):
        await allocation_review._run(dispatch, role)  # noqa: SLF001
    assert seen == [set()]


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
    allocation_review._record_checked(checked)  # noqa: SLF001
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
    monkeypatch.setattr(allocation_review, "_reset_choice", lambda: after)
    await allocation_review._review("process", dispatch)  # noqa: SLF001
    assert roles == (["allocation-review", "allocation-reset-check"] if launched else ["allocation-review"])
    assert allocation_review._checked() == (after if launched else checked)  # noqa: SLF001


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
    monkeypatch.setattr(allocation_review, "_reset_choice", lambda: ("a", _W, False))
    for _ in range(2):
        await allocation_review._review("process", dispatch)  # noqa: SLF001
    assert roles == ["allocation-review", "allocation-reset-check"] * 2
    assert allocation_review._checked() is None  # noqa: SLF001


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
    monkeypatch.setattr(allocation_review, "_reset_choice", lambda: choice["value"])
    await allocation_review._review("process", dispatch)  # noqa: SLF001
    assert allocation_review._checked() is None  # noqa: SLF001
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
    monkeypatch.setattr(allocation_review, "_reset_choice", lambda: ("a", _W, False))
    await allocation_review._review("process", dispatch)  # noqa: SLF001
    assert roles == ["allocation-review"]
    assert allocation_review._checked() is None  # noqa: SLF001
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
    revisions = iter([0, int(saved)])
    finished = []
    owners = {}
    stops = []
    checked = []
    monkeypatch.setattr(allocation_review, "_begin", lambda _process: usage_allocation.ReviewState())
    monkeypatch.setattr(allocation_review, "_revision", lambda: next(revisions))
    monkeypatch.setattr(usage_control, "local_store", lambda: usage_allocation.Store(tmp_path, "test"))
    monkeypatch.setattr(allocation_review, "_reset_choice", lambda: choice)
    monkeypatch.setattr(allocation_review, "_checked", lambda: None)
    monkeypatch.setattr(allocation_review, "_confirmed", lambda *_: choice if confirmed else None)
    monkeypatch.setattr(allocation_review, "_record_checked", checked.append)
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

    with runtime_environment.bind(runtime_environment.CallerContext({"CODEX_THREAD_ID": "original"}, tmp_path)):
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

    caller = runtime_environment.CallerContext(
        {
            "CODEX_THREAD_ID": "caller",
            "HOME": str(tmp_path),
            "USERPROFILE": str(tmp_path),
            "LOCALAPPDATA": str(tmp_path),
            "APPDATA": str(tmp_path),
        },
        tmp_path,
    )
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
    assert "途中で" in allocation_review.display_issues()[0]
    assert store.begin_review(_materials(work="a"), "retry", lambda _: False) is None
    store.commit(usage_allocation.Decision(reason="修正"), materials=_materials(work="a"))
    assert not allocation_review.display_issues()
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
    monkeypatch.setattr(allocation_review, "_reset_choice", lambda: ("a", _W, False))
    monkeypatch.setattr(allocation_review, "_checked", lambda: None)
    store = usage_control.local_store()
    assert store.begin_review(_materials(), "process", lambda _: False)
    saved = store.commit(usage_allocation.Decision(reason="判断"), materials=_materials(), reset_window=("a", _W))
    store.check_failed("process", "担当の起動が拒否された", "child")
    store.finish_review("process", "停止")
    issues = allocation_review.display_issues()
    assert len(issues) == 1 and "リセット権" in issues[0] and "拒否" in issues[0]
    monkeypatch.setattr(allocation_review, "_reset_choice", lambda: ("b", _W, False))
    assert not allocation_review.display_issues()
    monkeypatch.setattr(allocation_review, "_reset_choice", lambda: ("a", _W, False))
    store.commit(usage_allocation.Decision(reason="確認"), base=saved.revision, reset_window=("a", _W))
    assert not allocation_review.display_issues()
