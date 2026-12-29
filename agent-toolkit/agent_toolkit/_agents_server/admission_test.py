from __future__ import annotations

import concurrent.futures
import contextlib
import datetime
import json
import os
import pathlib
import sqlite3
import subprocess
import sys
import time
from types import SimpleNamespace
from typing import Any

import pytest

from agent_toolkit._agents_server import admission, session_errors, tool_arguments
from agent_toolkit._atk import config_settings
from agent_toolkit._common import agents_db, delivery_class, storage_locations


def _write_status(
    state_root: pathlib.Path,
    root: str,
    writer: str,
    host: str | None,
    sessions: dict[str, str],
    actions: dict[str, str] | None = None,
    model_types: dict[str, str] | None = None,
) -> pathlib.Path:
    directory = state_root / "agents-server" / root
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{writer}.json"
    now = datetime.datetime.now(datetime.UTC).isoformat()
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "host_session_id": host,
                "heartbeat_at": now,
                "sessions": [
                    {
                        "session_id": session_id,
                        "status": status,
                        "updated_at": now,
                        "last_action": (actions or {}).get(session_id, ""),
                        "model_type": (model_types or {}).get(session_id),
                    }
                    for session_id, status in sessions.items()
                ],
            }
        ),
        encoding="utf-8",
    )
    return path


@pytest.mark.parametrize(
    ("setting", "cpus", "expected"),
    [
        ("1.5x", 6, 9),
        ("2.5x", 6, 15),
        ("2.5x", 12, 30),
        ("1x", 1, 1),
        ("0.1x", 2, 1),
        ("8", 64, 8),
        ("off", 6, None),
    ],
)
def test_limit_scales_with_cpu_count_and_settings(setting: str, cpus: int, expected: int | None) -> None:
    assert admission.resolve_limit(setting, cpu_count=cpus).value == expected


@pytest.mark.parametrize("value", ["0", "-1x", "0x", "abc", "2.5", "nanx", ""])
def test_invalid_settings_are_rejected(value: str) -> None:
    with pytest.raises(ValueError):
        config_settings.parse_agents_concurrency(value)


def test_default_setting_limits_by_cpu_count(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(admission.os, "cpu_count", lambda: 4)
    assert admission.configured_limit().value == 6


def test_reset_records_are_not_sessions_but_invalid_real_sessions_remain_diagnostic(tmp_path: pathlib.Path) -> None:
    _write_status(tmp_path, "real-root", "root", None, {"worker": "running"})
    reset = tmp_path / "agents-server" / "codex-auto-reset" / "account.json"
    reset.parent.mkdir(parents=True)
    reset.write_text('{"used": 1}', encoding="utf-8")
    observed = admission.observe(tmp_path)
    assert observed.working_sessions == ("worker",)
    assert not observed.failures
    broken = _write_status(tmp_path, "real-root", "broken", None, {})
    broken.write_text('{"sessions": "invalid"}', encoding="utf-8")
    observed = admission.observe(tmp_path)
    assert observed.working_sessions == ("worker",)
    assert len(observed.failures) == 1 and f"real-root/{broken.name}" in observed.failures[0]


_HELD_LOCKS: list[subprocess.Popen[bytes]] = []
_HOLDERS: dict[str, subprocess.Popen[bytes]] = {}


def _record_wait(state_root: pathlib.Path, root: str, writer: str, *, alive: bool = True) -> None:
    locks = state_root / "agents-server" / root / "wait-locks"
    locks.mkdir(parents=True, exist_ok=True)
    (locks / f"{writer}.json.lock").touch()
    if alive:
        holder = subprocess.Popen(
            [sys.executable, "-c", _HOLD_LOCK, str(locks / f"{writer}.json.lock")], stdout=subprocess.PIPE
        )
        assert holder.stdout is not None and holder.stdout.readline().strip() == b"held"
        _HELD_LOCKS.append(holder)
        _HOLDERS[writer] = holder


def _release_wait(writer: str) -> None:
    holder = _HOLDERS.pop(writer)
    holder.kill()
    holder.wait()


_HOLD_LOCK = (
    "import sys\n"
    "from agent_toolkit._common import file_lock\n"
    "handle = open(sys.argv[1], 'a+b')\n"
    "file_lock.acquire_lock(handle)\n"
    "print('held', flush=True)\n"
    "import time\n"
    "time.sleep(60)\n"
)


@pytest.fixture(autouse=True)
def _release_held_locks():
    yield
    while _HELD_LOCKS:
        holder = _HELD_LOCKS.pop()
        holder.kill()
        holder.wait()
        if holder.stdout is not None:
            holder.stdout.close()


def test_abandoned_running_wait_run_is_not_waiting(tmp_path: pathlib.Path) -> None:
    _write_status(tmp_path, "root", "w0", None, {"parent": "running"})
    _write_status(tmp_path, "root", "w1", "parent", {"child": "running"})
    _record_wait(tmp_path, "root", "w1", alive=False)
    assert admission.observe(tmp_path).working_sessions == ("child", "parent")


def test_parent_waiting_on_children_is_not_counted_but_working_parent_is(tmp_path: pathlib.Path) -> None:
    _write_status(tmp_path, "root", "w0", None, {"waiter": "running", "worker": "running"})
    _write_status(tmp_path, "root", "w1", "waiter", {"child": "running"})
    _write_status(tmp_path, "root", "w2", "worker", {"other-child": "running"})
    _record_wait(tmp_path, "root", "w1")
    assert admission.observe(tmp_path).working_sessions == ("child", "other-child", "worker")


@pytest.mark.parametrize(
    ("action", "held", "waiting"),
    [
        ('Bash: command=rg -n "agents wait" agent-toolkit', True, True),
        ("Bash: command=cd /repo && /x/scripts/atk agents wait", None, False),
        ('Bash: command=echo "command=atk agents wait"', None, False),
        ("Bash: command=atk agents wait", False, False),
    ],
)
def test_wait_detection_uses_wait_lock_not_command_text(
    tmp_path: pathlib.Path, action: str, held: bool | None, waiting: bool
) -> None:
    _write_status(tmp_path, "root", "w0", None, {"parent": "running"}, {"parent": action})
    _write_status(tmp_path, "root", "w1", "parent", {"child": "completed"})
    if held is not None:
        _record_wait(tmp_path, "root", "w1", alive=held)
    assert ("parent" not in admission.observe(tmp_path).working_sessions) is waiting


def _agent(
    root: pathlib.Path,
    agent_id: str,
    *,
    state: agents_db.State = "active",
    new_work: bool = False,
    parent: str | None = None,
) -> None:
    with agents_db.connect(root) as connection:
        agents_db.create(
            connection,
            agent_id=agent_id,
            owner_root="root",
            owner_writer="w.json",
            launcher=None,
            parent_id=parent,
            cwd="/work",
            caller={},
            plugin_root="",
            launch={"new_work": new_work},
            row={"turn_seq": 1, "status": "starting"},
        )
        if state != "starting":
            agents_db.update(connection, agent_id, state=state, conv_id=f"{agent_id}-conversation")


def _limit(monkeypatch: pytest.MonkeyPatch, value: int | None) -> None:
    monkeypatch.setattr(admission, "configured_limit", lambda: admission.Limit(value, "agents_concurrency=試験"))


def _ask(root: pathlib.Path, name: str, asker: admission.Asker | None = None, *, new_work: bool = False) -> None:
    with admission.seat(asker or admission.Asker(None), model_type="execute", new_work=new_work, state_root=root):
        _agent(root, name, state="starting", new_work=new_work)


def _told(root: pathlib.Path, key: str) -> bool:
    with admission.vacancy(key, root) as vacant:
        return vacant


def test_agents_that_will_run_are_counted_from_the_moment_their_row_is_written(tmp_path: pathlib.Path) -> None:
    _write_status(tmp_path, "root", "w1", None, {"current": "running", "done": "completed"})
    for agent_id, state in (("a2-starting", "starting"), ("a2-active", "active"), ("a2-done", "done"), ("a2-sent", "done")):
        _agent(tmp_path, agent_id, state=state)
    with agents_db.connect(tmp_path) as connection:
        agents_db.post(connection, "a2-sent", "send", {"prompt": "続けて"})
        agents_db.post(connection, "a2-done", "interrupt", {})
    counted = ("a2-active", "a2-sent", "a2-starting", "current")
    assert admission.observe(tmp_path).working_sessions == counted
    for asker in ("a2-active", "a2-active-conversation"):
        assert "a2-active" not in admission.observe(tmp_path, excluding=asker).working_sessions


def test_finished_conversations_do_not_add_database_reads(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    opened: list[str] = []
    connect = sqlite3.connect

    def counted(database: str, *args: Any, **kwargs: Any) -> sqlite3.Connection:
        opened.append(database)
        return connect(database, *args, **kwargs)

    _write_status(tmp_path, "root", "w1", None, {"worker": "running"})
    _agent(tmp_path, "a2-active")
    monkeypatch.setattr(sqlite3, "connect", counted)
    before = admission.observe(tmp_path)
    reads = len(opened)
    for index in range(5):
        _write_status(tmp_path, f"finished-{index}", "w1", None, {f"ended-{index}": "completed"})
    assert reads and admission.observe(tmp_path) == before
    assert len(opened) == reads * 2


def test_concurrent_starts_never_exceed_the_limit(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _limit(monkeypatch, 3)
    with agents_db.connect(tmp_path):
        pass

    def launch(index: int) -> bool:
        try:
            _ask(tmp_path, f"a2-{index}")
        except admission.Full:
            return False
        return True

    with concurrent.futures.ThreadPoolExecutor(12) as pool:
        started = list(pool.map(launch, range(12)))
    assert sum(started) == 3 == admission.observe(tmp_path).working


def test_refusal_says_that_no_agent_exists_and_how_to_wait(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _limit(monkeypatch, 1)
    _agent(tmp_path, "a2-busy")
    with pytest.raises(admission.Full, match="1件、agents_concurrency=試験") as refused:
        _ask(tmp_path, "a2-new")
    assert "担当は作られていない" in refused.value.next_action and "`atk agents wait`" in refused.value.next_action
    assert "claude_quota_override" not in refused.value.next_action
    assert delivery_class.classify(refused.value) == delivery_class.RESENDABLE
    assert session_errors.start_not_created_evidence(refused.value) == (session_errors.FULL_STAGE, "Full")
    assert agents_db.read("a2-new", tmp_path) is None


@pytest.mark.parametrize(("limit", "model_type"), [(None, "execute"), (1, "orchestrate")])
def test_disabled_limit_and_the_orchestrator_are_never_refused(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, limit: int | None, model_type: str
) -> None:
    _limit(monkeypatch, limit)
    monkeypatch.setattr(admission, "host_load", lambda: (100.0, 1))
    _write_status(
        tmp_path,
        "root",
        "w",
        None,
        {"worker": "running", "orchestrator": "running"},
        model_types={"orchestrator": "orchestrate"},
    )
    assert admission.observe(tmp_path).working_sessions == ("worker",)
    with admission.seat(admission.Asker("caller"), model_type=model_type, new_work=True, state_root=tmp_path):
        pass
    assert not admission.refused("caller", tmp_path)


def test_one_parent_leaves_room_for_others_and_is_told_when_its_own_child_ends(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _limit(monkeypatch, 6)
    parent, other = (admission.Asker(key, "root", f"{key}.json") for key in ("a2-parent", "a2-other"))
    _agent(tmp_path, "a2-parent")
    for index in range(3):
        with admission.seat(parent, model_type="review", new_work=False, state_root=tmp_path):
            _agent(tmp_path, f"a2-child{index}", parent="a2-parent")
    with pytest.raises(admission.Full, match="1人の親の上限") as refused:
        _ask(tmp_path, "a2-more", parent)
    assert "atk agents wait" in str(refused.value.next_action)
    _ask(tmp_path, "a2-others-child", other)
    assert admission.observe(tmp_path).working == 5
    assert not _told(tmp_path, "a2-parent"), "全体の空きだけで知らせ、頼み直すたびに断る"
    with agents_db.connect(tmp_path) as connection:
        agents_db.update(connection, "a2-others-child", state="done")
    assert not _told(tmp_path, "a2-parent")
    with agents_db.connect(tmp_path) as connection:
        agents_db.update(connection, "a2-child0", state="done")
    assert _told(tmp_path, "a2-parent")
    _ask(tmp_path, "a2-more", parent)


def test_the_orchestrator_is_not_held_to_the_share_of_one_parent(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _limit(monkeypatch, 4)
    supervisor = admission.Asker("supervisor", "supervisor", "root.json")
    for index in range(4):
        _ask(tmp_path, f"a2-lane{index}", supervisor)
    with pytest.raises(admission.Full, match="作業中の担当が上限"):
        _ask(tmp_path, "a2-lane4", supervisor)


@pytest.mark.parametrize("limit", [1, 2, 3])
def test_a_small_limit_still_lets_a_parent_start_one_child(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, limit: int
) -> None:
    _limit(monkeypatch, limit)
    _agent(tmp_path, "a2-parent")
    _ask(tmp_path, "a2-child", admission.Asker("a2-parent", "root", "a2-parent.json"))


def test_full_limit_of_parents_that_all_need_a_first_child_still_moves(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _limit(monkeypatch, 2)
    parents = ["a2-p1", "a2-p2"]
    # 空きを待っていた親が起きた直後など、動く親が上限を1人超えていてもよい。 pyfltr: allow-comment(判断の理由)
    for parent in [*parents, "a2-p3"]:
        _agent(tmp_path, parent)
    askers = {parent: admission.Asker(parent, "root", f"{parent}.json") for parent in [*parents, "a2-p3"]}
    for parent, asker in askers.items():
        with pytest.raises(admission.Full):
            _ask(tmp_path, f"{parent}-child", asker)
        assert admission.refused(parent, tmp_path)
    clock = _Clock(monkeypatch)
    for parent in askers:
        _record_wait(tmp_path, "root", parent)
    assert admission.observe(tmp_path).working == 0, "空きを待つだけの親を作業中に数えた"
    finished: list[str] = []
    for _ in range(20):
        told = [parent for parent in askers if parent not in finished and _told(tmp_path, parent)]
        for parent in told:
            _release_wait(parent)
            _ask(tmp_path, f"{parent}-child", askers[parent])
        for parent in told:
            with agents_db.connect(tmp_path) as connection:
                agents_db.update(connection, f"{parent}-child", state="done")
                agents_db.update(connection, parent, state="done")
            finished.append(parent)
        clock.now += admission.CLAIM_SECONDS
        if len(finished) == len(askers):
            break
    assert sorted(finished) == sorted(askers)


class _Clock:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.now = time.time()
        monkeypatch.setattr(admission, "time", SimpleNamespace(time=lambda: self.now))


def test_one_vacancy_is_told_to_one_conversation_at_a_time_and_its_request_passes(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _limit(monkeypatch, 1)
    clock = _Clock(monkeypatch)
    _agent(tmp_path, "a2-busy")
    for key in ("first", "second"):
        with pytest.raises(admission.Full):
            _ask(tmp_path, "a2-new", admission.Asker(key, "root", f"{key}.json"))
    assert not _told(tmp_path, "first") and not _told(tmp_path, "unknown")
    with agents_db.connect(tmp_path) as connection:
        agents_db.update(connection, "a2-busy", state="done")
    assert _told(tmp_path, "first") and not _told(tmp_path, "second")
    assert not admission.refused("first", tmp_path) and admission.refused("second", tmp_path)
    clock.now += admission.CLAIM_SECONDS
    assert _told(tmp_path, "second")
    _ask(tmp_path, "a2-new", admission.Asker("second", "root", "second.json"))
    assert not admission.refused("second", tmp_path)
    with pytest.raises(admission.Full):
        _ask(tmp_path, "a2-late", admission.Asker("first", "root", "first.json"))
    assert admission.refused("first", tmp_path), "知らせた後に断られ直した会話へ、次の空きを知らせない"


def test_an_accepted_start_does_not_cancel_the_vacancy_another_refused_start_waits_for(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = _busy_host(tmp_path, monkeypatch, 40.0)
    asker = admission.Asker("supervisor", "root", "root.json")
    _ask(tmp_path, "a2-first", asker, new_work=True)
    with pytest.raises(admission.Full):
        _ask(tmp_path, "a2-refused", asker, new_work=True)
    _ask(tmp_path, "a2-review", asker)
    assert not _told(tmp_path, "supervisor")
    clock.now += admission.LOAD_INTERVAL_SECONDS + 1
    assert _told(tmp_path, "supervisor")


def test_asking_until_refused_keeps_the_rest_of_the_refused_work_informed(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _limit(monkeypatch, 1)
    clock = _Clock(monkeypatch)
    asker = admission.Asker("lane", "root", "lane.json")
    _agent(tmp_path, "a2-0")
    with pytest.raises(admission.Full):
        _ask(tmp_path, "a2-1", asker)
    for index in range(1, 4):
        with agents_db.connect(tmp_path) as connection:
            agents_db.update(connection, f"a2-{index - 1}", state="done")
        assert _told(tmp_path, "lane")
        _ask(tmp_path, f"a2-{index}", asker)
        with pytest.raises(admission.Full):
            _ask(tmp_path, "a2-rest", asker)
        clock.now += 1


def test_vacancy_is_told_again_when_telling_it_failed(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _limit(monkeypatch, 0)
    with pytest.raises(admission.Full):
        _ask(tmp_path, "a2-new", admission.Asker("caller", "root", "w.json"))
    _limit(monkeypatch, 1)
    with pytest.raises(OSError, match="書けない"), admission.vacancy("caller", tmp_path) as vacant:
        assert vacant
        raise OSError("書けない")
    assert _told(tmp_path, "caller") and not _told(tmp_path, "caller")


def _busy_host(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, load: float) -> _Clock:
    _limit(monkeypatch, 32)
    monkeypatch.setattr(admission, "host_load", lambda: (load, 8))
    _write_status(tmp_path, "root", "w", None, {"busy": "running"})
    return _Clock(monkeypatch)


def test_high_load_refuses_only_the_new_work_of_the_process_loop(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = _busy_host(tmp_path, monkeypatch, 100.0)
    loop = admission.Asker("supervisor", "supervisor", "root.json")
    _ask(tmp_path, "a2-first", loop, new_work=True)
    with pytest.raises(admission.Full, match="ホストの負荷が高い") as refused:
        _ask(tmp_path, "a2-second", loop, new_work=True)
    assert "仕上げか`high`の仕事なら、`claude_quota_override`" in refused.value.next_action
    named = [item for item in tool_arguments.START if item.flags and f"`{item.name}" in refused.value.next_action]
    assert named and all(item.flags[0] in refused.value.next_action for item in named)
    assert not _told(tmp_path, "supervisor")
    _ask(tmp_path, "a2-review", admission.Asker("lane", "root", "lane.json"))
    _ask(tmp_path, "a2-publish", loop)
    # 起動の時刻はDBが実際の時刻で記録するため、止めた時計からでなく今から数える。 pyfltr: allow-comment(判断の理由)
    clock.now = time.time() + admission.LOAD_INTERVAL_SECONDS + 1
    with pytest.raises(admission.Full, match="作業中4人"):
        _ask(tmp_path, "a2-second", loop, new_work=True)
    with agents_db.connect(tmp_path) as connection:
        agents_db.update(connection, "a2-publish", state="done")
    _ask(tmp_path, "a2-second", loop, new_work=True)


@pytest.mark.parametrize(("load", "refused"), [(11.9, True), (10.9, False)])
def test_recent_starts_are_added_to_the_load_average_that_lags_behind(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, load: float, refused: bool
) -> None:
    _busy_host(tmp_path, monkeypatch, load)
    _ask(tmp_path, "a2-first", new_work=True)
    with pytest.raises(admission.Full) if refused else contextlib.nullcontext():
        _ask(tmp_path, "a2-second", new_work=True)


def test_load_does_not_refuse_when_nothing_is_running(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _busy_host(tmp_path, monkeypatch, 100.0)
    _write_status(tmp_path, "root", "w", None, {"busy": "completed"})
    _ask(tmp_path, "a2-ended", new_work=True)
    with agents_db.connect(tmp_path) as connection:
        agents_db.update(connection, "a2-ended", state="done")
    _ask(tmp_path, "a2-new", new_work=True)


@pytest.mark.parametrize(("platform", "expected"), [("linux", (99.0, 8)), ("darwin", None), ("win32", None)])
def test_load_refuses_starts_on_linux_only(
    monkeypatch: pytest.MonkeyPatch, platform: str, expected: tuple[float, int] | None
) -> None:
    for name in storage_locations.TEST_ENVS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(admission.status_resources, "load_pressure", lambda: (99.0, 8))
    monkeypatch.setattr(sys, "platform", platform)
    assert admission.host_load() == expected


def test_host_load_is_read_outside_tests_only() -> None:
    assert admission.host_load() is None
    environment = {name: value for name, value in os.environ.items() if name not in storage_locations.TEST_ENVS}
    script = "import json\nfrom agent_toolkit._agents_server import admission\nprint(json.dumps(admission.host_load()))"
    printed = subprocess.run([sys.executable, "-c", script], env=environment, capture_output=True, text=True, check=True).stdout
    observed = json.loads(printed)
    if sys.platform.startswith("linux"):
        assert observed[0] >= 0 and observed[1] >= 1
    else:
        assert observed is None


def _refuse(root: pathlib.Path, *keys: str) -> dict[str, admission.Asker]:
    askers = {key: admission.Asker(key, "root", f"{key}.json") for key in keys}
    for key, asker in askers.items():
        with pytest.raises(admission.Full):
            _ask(root, f"a2-{key}-refused", asker, new_work=True)
    return askers


def _load(monkeypatch: pytest.MonkeyPatch, value: float) -> None:
    monkeypatch.setattr(admission, "host_load", lambda: (value, 8))


@pytest.mark.parametrize(
    ("load", "waited", "started"),
    [(12.8, 1.0, True), (13.3, 1.0, False), (28.0, 1.0, False), (12.8, admission.CLAIM_SECONDS, False)],
    ids=["slightly-over", "over-the-margin", "spike", "claim-expired"],
)
def test_first_start_after_a_told_vacancy_survives_a_small_rise_of_the_load(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, load: float, waited: float, started: bool
) -> None:
    clock = _busy_host(tmp_path, monkeypatch, 30.0)
    _write_status(tmp_path, "root", "more", None, {f"working-{index}": "running" for index in range(3)})
    asker = _refuse(tmp_path, "loop")["loop"]
    _load(monkeypatch, 11.9)
    assert _told(tmp_path, "loop")
    clock.now += waited
    _load(monkeypatch, load)
    with contextlib.nullcontext() if started else pytest.raises(admission.Full):
        _ask(tmp_path, "a2-first", asker, new_work=True)
    clock.now = time.time()
    _load(monkeypatch, 12.0)
    with pytest.raises(admission.Full):
        _ask(tmp_path, "a2-second", asker, new_work=True)


@pytest.mark.parametrize("told_load", [9.5, 10.5, 11.5])
def test_told_conversations_together_start_no_more_than_fitted_when_they_were_told(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, told_load: float
) -> None:
    clock = _busy_host(tmp_path, monkeypatch, 30.0)
    _write_status(tmp_path, "root", "more", None, {f"working-{index}": "running" for index in range(3)})
    askers = _refuse(tmp_path, "one", "two", "three", "four")
    _load(monkeypatch, told_load)
    told = [key for key in askers if _told(tmp_path, key)]
    assert len(told) == int(12.0 - told_load) + 1
    clock.now += 1
    _load(monkeypatch, 12.1)
    started = 0
    for index, key in enumerate(askers):
        with contextlib.suppress(admission.Full):
            _ask(tmp_path, f"a2-new-{index}", askers[key], new_work=True)
            started += 1
    assert 1 <= started <= len(told)


def test_a_vacancy_told_for_finishing_work_does_not_loosen_the_load_check(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _busy_host(tmp_path, monkeypatch, 12.5)
    _write_status(tmp_path, "root", "more", None, {f"working-{index}": "running" for index in range(3)})
    asker = admission.Asker("loop", "root", "loop.json")
    _limit(monkeypatch, 1)
    with pytest.raises(admission.Full):
        _ask(tmp_path, "a2-review", asker)
    _limit(monkeypatch, 32)
    assert _told(tmp_path, "loop")
    with pytest.raises(admission.Full, match="ホストの負荷が高い"):
        _ask(tmp_path, "a2-new", asker, new_work=True)
