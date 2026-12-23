import concurrent.futures
import contextlib
import dataclasses
import datetime
import inspect
import json
import os
import pathlib
import subprocess
import sys
import threading
from collections.abc import Generator, Iterator
from typing import Any
from unittest.mock import Mock

import psutil
import pytest

from agent_toolkit._common import agents_db, process_tree, session_activity, session_registry
from agent_toolkit._testing import isolation, late_descendant
from agent_toolkit._testing.hook_input_contract import build_hook_input


def _host(engine: str) -> session_activity.HostProcess:
    identity = session_registry.ProcessIdentity.of(os.getpid())
    assert identity is not None
    return session_activity.HostProcess(engine, identity)


def test_native_claude_uses_its_launch_name_in_nested_host(monkeypatch) -> None:
    native = Mock(spec=psutil.Process)
    native.name.return_value = "2.1.332"
    native.exe.return_value = "/usr/local/lib/claude/2.1.332"
    native.cmdline.return_value = ["claude", "-p", "fixture"]
    parent = Mock(spec=psutil.Process)
    parent.name.return_value = "codex"
    parent.exe.return_value = "/usr/bin/codex"
    parent.cmdline.return_value = ["codex"]
    identity = _host("claude").identity
    monkeypatch.setattr(session_activity.process_identity, "nearest_linux_ancestor", lambda _engine: None)
    monkeypatch.setattr(session_activity.process_identity, "parents", lambda _current: iter((native, parent)))

    def capture(process):
        assert process is native
        return identity

    monkeypatch.setattr(session_activity.process_identity.ProcessIdentity, "capture", capture)
    assert session_activity.host_process() == session_activity.HostProcess("claude", identity)


def _transcript(tmp_path: pathlib.Path, engine: str, session_id: str) -> pathlib.Path:
    """2.1.291と0.147.0の記録形は_testing/delegated_threads.pyの採取済み入力にそろえる。"""
    path = tmp_path / f"{session_id}.jsonl"
    records: list[dict[str, Any]] = (
        [{"type": "assistant", "message": {"role": "assistant", "stop_reason": "end_turn", "content": []}}]
        if engine == "claude"
        else [
            {"type": "session_meta", "payload": {"id": session_id}},
            {"type": "event_msg", "payload": {"type": "task_complete"}},
        ]
    )
    path.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")
    return path


@pytest.mark.parametrize("engine", ["claude", "codex"])
def test_host_activity(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, engine: str) -> None:
    monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)
    host = _host(engine)
    transcript = _transcript(tmp_path, engine, "host-session")
    payload: dict[str, Any] = {"session_id": "host-session", "transcript_path": str(transcript)}

    def emit(event: str, *, agent: str | None = None, output: str = "{}") -> None:
        host_name = "codex" if engine == "codex" else "claude-code"
        extras: dict[str, Any] = {**payload}
        if agent is not None:
            extras["agent_id"] = agent
        event_payload = build_hook_input(event, host=host_name, **extras)
        session_activity.record_activity(event_payload, output=output, process=host, state_root=tmp_path)

    def scan() -> session_activity.ActivitySnapshot:
        return session_activity.scan_activity(state_root=tmp_path, processes=())

    emit("UserPromptSubmit")
    assert scan().active_session_ids == {"host-session"}
    emit("Stop", output='{"decision":"block","reason":"再検証"}')
    assert scan().has_activity
    emit("Stop")
    assert not scan().has_activity
    emit("SubagentStart", agent="review")
    assert scan().has_activity
    emit("SubagentStop", agent="review", output='{"decision":"block","reason":"継続"}')
    assert scan().has_activity
    emit("SubagentStop", agent="review")
    assert not scan().has_activity
    emit("UserPromptSubmit")
    assert scan().has_activity
    emit("SessionEnd")
    assert not scan().has_activity
    assert not (session_activity.activity_directory(tmp_path) / "host-session.json").exists()


def test_stop_does_not_replace_host_turn_completion(tmp_path: pathlib.Path) -> None:
    path = _transcript(tmp_path, "codex", "continued")
    payload = {"session_id": "continued", "transcript_path": str(path), "hook_event_name": "Stop"}
    session_activity.record_activity(payload, process=_host("codex"), state_root=tmp_path)
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({"type": "event_msg", "payload": {"type": "task_started"}}) + "\n")
    assert session_activity.scan_activity(state_root=tmp_path, processes=()).has_activity


@pytest.mark.parametrize("engine", ["claude", "codex", "agy"])
def test_living_roots_include_waiting_but_preserve_activity(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, engine: str
) -> None:
    monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)
    transcript = _transcript(tmp_path, engine, "root")
    for event in ("SessionStart", "Stop"):
        session_activity.record_activity(
            {"session_id": "root", "hook_event_name": event, "transcript_path": str(transcript)},
            process=_host(engine),
            state_root=tmp_path,
        )
    monkeypatch.setenv("AGENT_TOOLKIT_OWNER_SESSION", "root")
    session_activity.record_activity(
        {"session_id": "child", "hook_event_name": "SessionStart"},
        process=_host(engine),
        state_root=tmp_path,
    )
    before = {path: path.read_bytes() for path in session_activity.activity_directory(tmp_path).iterdir()}
    activity = session_activity.scan_activity(state_root=tmp_path, processes=())
    assert session_activity.living_root_session_ids(state_root=tmp_path) == {"root"}
    live = session_activity.root_activity("root", state_root=tmp_path)
    assert live["status"] == "稼働中"
    assert datetime.datetime.fromisoformat(live["started_at"]) <= datetime.datetime.now(datetime.UTC)
    assert session_activity.root_activity("missing", state_root=tmp_path)["status"] == "不明"
    assert session_activity.scan_activity(state_root=tmp_path, processes=()) == activity
    assert "root" not in activity.active_session_ids
    assert {path: path.read_bytes() for path in before} == before


@pytest.mark.parametrize("variant", ["live", "broken", "mismatched", "missing-process", "reused", "dead"])
def test_living_roots_and_sweep_require_valid_process_evidence(tmp_path: pathlib.Path, variant: str) -> None:
    session_activity.record_activity(
        {"session_id": "root", "hook_event_name": "SessionStart"},
        process=_host("codex"),
        state_root=tmp_path,
    )
    path = session_activity.activity_directory(tmp_path) / "root.json"
    record = json.loads(path.read_text(encoding="utf-8"))
    if variant == "mismatched":
        record["session_id"] = "other"
    elif variant == "missing-process":
        record.pop("process")
    elif variant == "reused":
        record["process"]["start_id"] = "other-generation"
    elif variant == "dead":
        record["process"] = {"pid": 2147483647, "create_time": 1}
    path.write_text("{" if variant == "broken" else json.dumps(record), encoding="utf-8")
    before = path.read_bytes()
    live = variant == "live"
    assert session_activity.living_root_session_ids(state_root=tmp_path) == ({"root"} if live else set())
    status = session_activity.root_activity("root", state_root=tmp_path)["status"]
    assert status == ("稼働中" if live else "終了" if variant == "dead" else "不明"), status
    assert path.read_bytes() == before
    exited = variant in {"dead", "reused"}
    assert session_activity.sweep_exited_records(state_root=tmp_path) == int(exited)
    assert path.exists() is not exited


def test_dead_and_reused_pid_records_expire(tmp_path: pathlib.Path) -> None:
    host = _host("codex")
    reused = dataclasses.replace(host.identity, create_time=host.identity.create_time - 1, start_id="other-generation")
    dead = session_registry.ProcessIdentity(2147483647, 1)
    for session_id, identity in (("reused", reused), ("dead", dead)):
        session_activity.record_activity(
            {"session_id": session_id, "hook_event_name": "UserPromptSubmit"},
            process=session_activity.HostProcess("codex", identity),
            state_root=tmp_path,
        )
    assert not session_activity.scan_activity(state_root=tmp_path, processes=()).has_activity


def test_unreadable_record_is_activity_candidate(tmp_path: pathlib.Path) -> None:
    directory = session_activity.activity_directory(tmp_path)
    directory.mkdir()
    (directory / "broken.json").write_text("{", encoding="utf-8")
    unreadable = session_activity.scan_activity(state_root=tmp_path, processes=())
    assert unreadable.uncertain and unreadable.active_session_ids == {"broken"}
    assert not session_activity.scan_activity(
        state_root=tmp_path,
        processes=(),
        excluded_session_ids={"broken"},
    ).has_activity


def test_loop_descendants_and_other_loop(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for session_id, parent in (("loop", None), ("child", "loop"), ("grandchild", "child"), ("other", None)):
        if parent:
            monkeypatch.setenv("AGENT_TOOLKIT_OWNER_SESSION", parent)
        else:
            monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)
        session_activity.record_activity(
            {"session_id": session_id, "hook_event_name": "UserPromptSubmit"},
            process=_host("codex"),
            state_root=tmp_path,
        )
    snapshot = session_activity.scan_activity(state_root=tmp_path, processes=(), excluded_session_ids={"loop"})
    assert snapshot.active_session_ids == {"other"}
    assert not session_activity.scan_activity(
        state_root=tmp_path,
        processes=(),
        excluded_pids={os.getpid()},
    ).has_activity


def test_registry_active_child_and_terminal(tmp_path: pathlib.Path) -> None:
    session_registry.publish(
        "child", state=session_registry.PublicationState.PENDING_RUNNING, launcher_session_id="loop", state_root=tmp_path
    )
    assert session_activity.scan_activity(state_root=tmp_path, processes=()).active_session_ids == {"child"}
    assert not session_activity.scan_activity(
        state_root=tmp_path,
        processes=(),
        excluded_session_ids={"loop"},
    ).has_activity
    session_registry.publish("child", state=session_registry.PublicationState.RESULT_COMPLETED, state_root=tmp_path)
    assert not session_activity.scan_activity(state_root=tmp_path, processes=()).has_activity


def test_parallel_child_hooks_keep_each_actor(tmp_path: pathlib.Path) -> None:
    host = _host("codex")

    def emit(index: int) -> None:
        session_activity.record_activity(
            {"session_id": "parallel", "agent_id": f"agent-{index}", "hook_event_name": "SubagentStart"},
            process=host,
            state_root=tmp_path,
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(emit, range(12)))
    record = json.loads((session_activity.activity_directory(tmp_path) / "parallel.json").read_text(encoding="utf-8"))
    assert len(record["actors"]) == 12
    assert len(list(session_activity.activity_directory(tmp_path).glob("*.json"))) == 1


@pytest.mark.parametrize("event", ["PreToolUse", "Stop"])
def test_other_session_records_while_host_probe_blocks(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, event: str
) -> None:
    """会話Aのホスト祖先探索が止まっている間も、同じ状態領域の会話Bの記録は共有ロックを待たずに完了する。"""
    probing = threading.Event()
    release = threading.Event()
    host = _host("claude")

    def blocking_probe() -> session_activity.HostProcess:
        probing.set()
        assert release.wait()
        return host

    monkeypatch.setattr(session_activity, "host_process", blocking_probe)
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(
            session_activity.record_activity,
            {"session_id": "probing", "hook_event_name": "PreToolUse"},
            state_root=tmp_path,
        )
        try:
            assert probing.wait()
            other = pool.submit(
                session_activity.record_activity,
                {"session_id": "other", "hook_event_name": event},
                process=host,
                state_root=tmp_path,
            )
            other.result(timeout=5)
            assert not first.done()
        finally:
            release.set()
        first.result(timeout=10)
    directory = session_activity.activity_directory(tmp_path)
    assert json.loads((directory / "other.json").read_text(encoding="utf-8"))["actors"]["main"] in {"active", "waiting"}
    assert json.loads((directory / "probing.json").read_text(encoding="utf-8"))["actors"]["main"] == "active"


def test_session_end_skips_host_probe(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    session_activity.record_activity(
        {"session_id": "ending", "hook_event_name": "PreToolUse"}, process=_host("claude"), state_root=tmp_path
    )

    def unexpected_probe() -> session_activity.HostProcess:
        raise AssertionError("SessionEndで祖先を探索した")

    monkeypatch.setattr(session_activity, "host_process", unexpected_probe)
    session_activity.record_activity({"session_id": "ending", "hook_event_name": "SessionEnd"}, state_root=tmp_path)
    assert not (session_activity.activity_directory(tmp_path) / "ending.json").exists()


@pytest.mark.parametrize("replacement", [{"actors": {"main": []}}, {"engine": []}, {"version": True}])
def test_invalid_schema_is_not_waiting(tmp_path: pathlib.Path, replacement: dict[str, Any]) -> None:
    transcript = _transcript(tmp_path, "codex", "invalid")
    session_activity.record_activity(
        {"session_id": "invalid", "hook_event_name": "Stop", "transcript_path": str(transcript)},
        process=_host("codex"),
        state_root=tmp_path,
    )
    path = session_activity.activity_directory(tmp_path) / "invalid.json"
    record = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps({**record, **replacement}), encoding="utf-8")
    snapshot = session_activity.scan_activity(state_root=tmp_path, processes=())
    assert snapshot.uncertain and snapshot.active_session_ids == {"invalid"}


def test_codex_parent_precedes_inherited_owner(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    transcript = tmp_path / "native-child.jsonl"
    transcript.write_text(
        json.dumps(
            {
                "type": "session_meta",
                "payload": {
                    "id": "child",
                    "source": {"subagent": {"thread_spawn": {"parent_thread_id": "loop", "depth": 1}}},
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENT_TOOLKIT_OWNER_SESSION", "old")
    session_activity.record_activity(
        {"session_id": "child", "hook_event_name": "UserPromptSubmit", "transcript_path": str(transcript)},
        process=_host("codex"),
        state_root=tmp_path,
    )
    assert not session_activity.scan_activity(
        state_root=tmp_path,
        processes=(),
        excluded_session_ids={"loop"},
    ).has_activity


def test_registered_host_of_excluded_session_is_not_unknown(tmp_path: pathlib.Path) -> None:
    host = _host("codex")
    session_registry.publish(
        "own",
        state=session_registry.PublicationState.PENDING_RUNNING,
        processes=[host.identity],
        launcher_session_id="loop",
        state_root=tmp_path,
    )
    assert not session_activity.scan_activity(
        state_root=tmp_path,
        processes=[host],
        excluded_session_ids={"loop"},
    ).has_activity


@pytest.mark.parametrize("engine", ["claude", "codex"])
def test_host_completion_without_stop_hook(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, engine: str) -> None:
    monkeypatch.setattr(session_activity.time, "time", lambda: 100.0)
    transcript = _transcript(tmp_path, engine, "no-stop")
    payload = {"session_id": "no-stop", "hook_event_name": "UserPromptSubmit", "transcript_path": str(transcript)}
    host = _host(engine)
    session_activity.record_activity(payload, process=host, state_root=tmp_path)
    completed = (
        {"type": "assistant", "message": {"role": "assistant", "stop_reason": "end_turn", "content": []}}
        if engine == "claude"
        else {"type": "event_msg", "payload": {"type": "task_complete"}}
    )
    with transcript.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({**completed, "timestamp": "1970-01-01T00:03:20+00:00"}) + "\n")
    assert not session_activity.scan_activity(state_root=tmp_path, processes=()).has_activity
    monkeypatch.setattr(session_activity.time, "time", lambda: 300.0)
    session_activity.record_activity(payload, process=host, state_root=tmp_path)
    assert session_activity.scan_activity(state_root=tmp_path, processes=()).has_activity


def test_open_codex_record_without_hook(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "rollout-native.jsonl"
    path.write_text(
        json.dumps({"type": "session_meta", "payload": {"id": "native"}})
        + "\n"
        + json.dumps({"type": "event_msg", "payload": {"type": "task_complete"}})
        + "\n",
        encoding="utf-8",
    )
    host = _host("codex")
    with path.open("a+", encoding="utf-8") as transcript:
        assert not session_activity.scan_activity(state_root=tmp_path, processes=[host]).has_activity
        transcript.write(json.dumps({"type": "event_msg", "payload": {"type": "task_started"}}) + "\n")
        transcript.flush()
        assert session_activity.scan_activity(state_root=tmp_path, processes=[host]).active_session_ids == {"native"}


@pytest.fixture(name="daemons")
def _daemons(tmp_path: pathlib.Path) -> Iterator[list[session_activity.HostProcess]]:
    with contextlib.ExitStack() as stack:
        processes = [stack.enter_context(late_descendant.held_process(tmp_path)) for _ in range(2)]
        hosts = []
        for process in processes:
            identity = session_registry.ProcessIdentity.of(process.pid)
            assert identity is not None
            hosts.append(session_activity.HostProcess("codex", identity))
        yield hosts


@pytest.mark.parametrize("stage", ["acquire-second", "body", "release-one"])
def test_daemons_reclaims_every_acquired_process_on_failure(
    monkeypatch: pytest.MonkeyPatch, stage: str, tmp_path: pathlib.Path
) -> None:
    """2件目の獲得・利用・前段の解放で失敗しても、獲得済み全件の終了を確認する。"""
    acquired: list[subprocess.Popen[Any]] = []
    real_scope = process_tree.process_scope
    real_stop = process_tree.stop_owned_process

    @contextlib.contextmanager
    def scope(*args: Any, **kwargs: Any) -> Generator[subprocess.Popen[Any]]:
        if stage == "acquire-second" and acquired:
            raise RuntimeError("2件目の生成失敗")
        with real_scope(*args, **kwargs) as process:
            acquired.append(process)
            yield process

    def stop(process: subprocess.Popen[Any], **kwargs: Any) -> process_tree.ReclaimError | None:
        result = real_stop(process, **kwargs)
        if stage == "release-one" and process is acquired[-1]:
            raise RuntimeError("前段の解放失敗")
        return result

    monkeypatch.setattr(process_tree, "process_scope", scope)
    monkeypatch.setattr(process_tree, "stop_owned_process", stop)
    lifetime = inspect.unwrap(_daemons)(tmp_path)
    if stage == "acquire-second":
        with pytest.raises(RuntimeError, match="2件目の生成失敗"):
            next(lifetime)
    else:
        next(lifetime)
        if stage == "body":
            with pytest.raises(AssertionError, match="利用中の失敗"):
                lifetime.throw(AssertionError("利用中の失敗"))
        else:
            with pytest.raises(RuntimeError, match="前段の解放失敗"):
                lifetime.close()
    assert len(acquired) == (1 if stage == "acquire-second" else 2)
    assert all(process.poll() is not None for process in acquired)


def test_review_activity_limits_to_target_and_descendants(tmp_path, monkeypatch) -> None:

    monkeypatch.setattr(session_activity, "host_processes", lambda: ())
    parent = _transcript(tmp_path, "claude", "root")
    session_activity.record_activity(
        {"hook_event_name": "Stop", "session_id": "root", "transcript_path": str(parent)},
        process=_host("claude"),
        state_root=tmp_path,
    )
    assert not session_activity.review_activity({"root"}, state_root=tmp_path).has_activity
    monkeypatch.setenv("AGENT_TOOLKIT_OWNER_SESSION", "root")
    session_activity.record_activity(
        {"hook_event_name": "SessionStart", "session_id": "child"}, process=_host("claude"), state_root=tmp_path
    )
    assert session_activity.review_activity({"root"}, state_root=tmp_path).has_activity
    assert not session_activity.review_activity({"other"}, state_root=tmp_path).has_activity


def test_host_processes_reads_current_generation_despite_cached_previous_generation(monkeypatch: pytest.MonkeyPatch) -> None:
    pid = os.getpid()
    current = session_registry.ProcessIdentity.of(pid)
    assert current is not None

    stale = psutil.Process(pid)
    monkeypatch.setattr(stale, "_create_time", current.create_time - 10000)
    monkeypatch.setattr(stale, "_ident", (pid, current.create_time - 10000))
    monkeypatch.setattr(stale, "_exe", "/previous-generation/codex")
    monkeypatch.setitem(vars(psutil)["_pmap"], pid, stale)
    real_process_iter = isolation.unrestricted_process_iter

    def own_process(*args: Any, **kwargs: Any) -> list[psutil.Process]:
        return [item for item in real_process_iter(*args, **kwargs) if item.pid == pid]

    monkeypatch.setattr(psutil, "process_iter", own_process)

    assert not session_activity.host_processes()

    monkeypatch.setattr(psutil.Process, "name", lambda self: "claude")
    hosts = session_activity.host_processes()
    assert hosts == (session_activity.HostProcess("claude", current),)
    assert hosts[0].identity.exists()


def _chain(*items: str) -> list[session_activity.Ancestor]:
    """`名前:PID`の並びを自プロセスから祖先の順に組む。名前の`*`はCodexの共有の`app-server`を表す。  pyfltr: allow-comment"""
    chain = []
    for item in items:
        name, pid = item.rsplit(":", 1)
        engine = name.removesuffix("*")
        chain.append(session_activity.Ancestor(int(pid), engine if engine in {"claude", "codex"} else None, name.endswith("*")))
    return chain


@pytest.mark.parametrize(
    ("chain", "launcher", "expected"),
    [
        pytest.param(
            ["python:1", "sh:2", "claude:3", "bash:4", "claude:5", "python:6"], None, True, id="claude-from-claude-bash"
        ),
        pytest.param(["python:1", "codex:3", "bash:4", "claude:5"], None, True, id="codex-exec-from-claude-bash"),
        pytest.param(["python:1", "claude:3", "bash:4", "codex*:5", "codex:6"], None, True, id="claude-from-codex-shell"),
        pytest.param(["python:1", "codex:3", "claude:5"], None, True, id="codex-exec-replacing-claude-shell"),
        pytest.param(["python:1", "sh:2", "claude:3", "bash:4", "login:5"], None, False, id="terminal"),
        pytest.param(["python:1", "claude:3", "bash:4", "tmux: server:5"], None, False, id="tmux-server"),
        pytest.param(
            ["python:1", "uv:2", "codex*:3", "codex:4", "bash:5", "claude:6"], None, False, id="codex-shared-app-server"
        ),
        pytest.param(["python:1", "claude:3", "python:7", "bash:4", "claude:5"], "7", False, id="run-skill-from-agent-tool"),
        pytest.param(
            ["python:1", "claude:2", "bash:3", "claude:4", "python:7", "bash:8", "claude:9"],
            "7",
            True,
            id="launched-by-run-skill-session",
        ),
        pytest.param(["python:1", "claude:3", "bash:4", "claude:5"], "7", True, id="leaked-launcher-mark"),
        pytest.param(["python:1", "claude:3", "bash:4", "tmux: server:5"], "7", False, id="leaked-launcher-mark-under-tmux"),
        pytest.param(["python:1", "python:2"], None, False, id="no-engine-above"),
    ],
)
def test_launched_by_agent_tool(chain: list[str], launcher: str | None, expected: bool) -> None:
    assert session_activity.launched_by_agent_tool(_chain(*chain), launcher) is expected


@pytest.mark.skipif(not os.path.exists("/proc/self/stat"), reason="実プロセスの名前をシンボリックリンクで与えるのはLinuxだけ")
@pytest.mark.parametrize(("outer", "expected"), [("claude", True), ("bash", False)])
def test_ancestors_detect_real_parent_engine(outer: str, expected: bool, tmp_path: pathlib.Path) -> None:
    """実プロセスの祖先で判定する。  pyfltr: allow-comment

    外側の名前だけを変え、内側の`codex`より上に別のエンジンがいる場合だけ外す。

    試験の自プロセスは隔離で起動元の印を持つため、外側が`bash`の時は試験の起動元に左右されない。
    """
    interpreter = pathlib.Path(sys.executable).resolve()
    for name in ("claude", "codex"):
        (tmp_path / name).symlink_to(interpreter)
    probe = tmp_path / "probe.py"
    probe.write_text(
        "import os, sys\n"
        f"sys.path[:0] = {sys.path!r}\n"
        "from agent_toolkit._common import session_activity, session_review\n"
        "chain = session_activity.ancestors()\n"
        "print([(item.pid, item.engine) for item in chain], file=sys.stderr)\n"
        "print(session_activity.launched_by_agent_tool(chain, os.environ.get(session_activity.LAUNCHER_PID_ENV)))\n",
        encoding="utf-8",
    )
    run = "import subprocess, sys; sys.exit(subprocess.run(sys.argv[1:]).returncode)"
    inner = [str(tmp_path / "codex"), "-c", run, sys.executable, str(probe)]
    shell = ["bash", "-c", '"$@"; exit $?', "bash", *inner]
    command = [str(tmp_path / outer), "-c", run, *shell] if outer == "claude" else shell
    result = subprocess.run(command, capture_output=True, text=True, check=True, env={**os.environ, "PYTHONSAFEPATH": "1"})
    assert result.stdout.strip() == str(expected), result.stderr


def test_conversation_taken_over_by_a_runner_stays_active_while_the_agent_works(tmp_path: pathlib.Path) -> None:
    session_registry.publish("child", state=session_registry.PublicationState.RESULT_COMPLETED, state_root=tmp_path)
    assert session_registry.release("child", reason="stopped", state_root=tmp_path)
    with agents_db.connect(tmp_path) as connection:
        agent_id = agents_db.adopt(
            connection,
            "child",
            caller={},
            resume={},
            row={"turn_seq": 1, "status": "completed"},
            owner_root="root",
            owner_writer="root.json",
            cwd="/",
            plugin_root="/",
        )
        assert not session_activity.scan_activity(state_root=tmp_path, processes=()).has_activity
        agents_db.post(connection, agent_id, "send", {"prompt": "続けて"})
        assert session_activity.scan_activity(state_root=tmp_path, processes=()).active_session_ids == {"child"}
