import asyncio
import io
import json
import os
import pathlib
import subprocess
import sys
import types
import typing

import pytest
import quart

from agent_toolkit import atk
from agent_toolkit._atk import config, place
from agent_toolkit._atk.loop import host_status, repository_counts, throughput
from agent_toolkit._atk.loop_state import orchestrator_identity, place_status
from agent_toolkit._atk.serve import (
    loop_observations,
    process_loop_intervene,
    process_loop_remote,
    process_loop_status,
    process_loop_transcript,
    resident_client,
    retained,
    sessions,
    sessions_events,
    sessions_models,
    shell_routes,
)
from agent_toolkit._common import host_homes
from agent_toolkit._common.process_identity import ProcessIdentity
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.serve_sessions_support import _context, _load_remote_helper
from agent_toolkit._testing.serve_support import serving

_SESSION = "11111111-0000-4000-8000-000000000009"
_WI = "20261227-000000-001.md"
_POLICY_WI = """---
target_repo: github.com/example/foo
type: awi
state: inbox
---

### 先行適用

- 対象: process-loop
- 根拠: ユーザーの発話「優先して」
- 指示: 優先して進める
- 解除: 取り消した時
"""


@pytest.fixture(name="no_repository_counts")
def _no_repository_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    collect = process_loop_remote._collect

    def without_counts(at: float | None, previous: typing.Any) -> dict[str, typing.Any]:
        return {"repositories": []} if at is None else collect(at, previous)

    monkeypatch.setattr(process_loop_remote, "_collect", without_counts)


def _supervisor(root: pathlib.Path, *, running: bool, utterances: int = 0) -> pathlib.Path:
    directory = root / "supervisor"
    directory.mkdir(parents=True)
    orchestrators = [{"generation": 1, "session_id": _SESSION, "started_at": 0, "reason": "起動", "predecessor": None}]
    (directory / "state.json").write_text(json.dumps({"orchestrators": orchestrators}), encoding="utf-8")
    if running:
        identity = ProcessIdentity.of(os.getpid())
        assert identity is not None
        (directory / "runner.json").write_text(
            json.dumps({"pid": os.getpid(), "process": identity.payload()}), encoding="utf-8"
        )
    record = root / "claude" / "projects" / "-orch" / f"{_SESSION}.jsonl"
    record.parent.mkdir(parents=True)
    lines = [
        {
            "type": "assistant",
            "timestamp": "2026-12-08T00:00:00Z",
            "message": {"content": [{"type": "text", "text": f"応答{i}"}]},
        }
        for i in range(utterances)
    ]
    record.write_text("".join(json.dumps(line, ensure_ascii=False) + "\n" for line in lines), encoding="utf-8")
    return directory


class _Peer:
    def __init__(
        self, *, connected: bool = True, running: bool = False, answer: typing.Callable[..., typing.Any] | None = None
    ):
        self.connected = connected
        self.running = running
        self.answer = answer
        self.ops: list[str] = []

    def is_connected(self) -> bool:
        return self.connected

    async def request(self, op: str, args: dict[str, typing.Any] | None = None) -> dict[str, typing.Any]:
        self.ops.append(op)
        if op == process_loop_remote.RUNNING:
            return {"ok": True, "running": self.running}
        if self.answer is None:
            raise ConnectionError("常駐接続を失った")
        return {"ok": True, **self.answer(op, args or {})}


def _transcript_app(context: typing.Any, local: pathlib.Path) -> typing.Any:
    app = quart.Quart(__name__)
    shell_routes.register_error_handlers(app)
    process_loop_transcript.register(app, context, local.parent / "private-notes", directory=lambda: local)
    return app.test_client()


async def _until(ready: typing.Callable[[], object]) -> None:
    while not ready():
        await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_transcript_comes_from_the_host_where_the_supervisor_runs(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    local = _supervisor(tmp_path / "local", running=False, utterances=1)
    remote = _supervisor(tmp_path / "remote", running=True, utterances=3)
    monkeypatch.setattr(host_homes, "claude_config_dir", lambda *_a, **_k: tmp_path / "remote" / "claude")
    monkeypatch.setattr(host_homes, "codex_home", lambda *_a, **_k: tmp_path / "remote" / "codex")
    single: list[list[str]] = []

    async def ssh(host: str, op: str, argv: list[str]) -> str:
        assert host == "busy"
        single.append(argv)
        return json.dumps(process_loop_remote.payload(op, process_loop_remote.cli_args(op, argv), directory=remote))

    context = _context(tmp_path, remote_hosts=["idle", "down", "busy"], ssh_runner=ssh)
    peers = {"idle": _Peer(), "down": _Peer(connected=False, running=True), "busy": _Peer(running=True)}
    context.state.clients.update(typing.cast(typing.Any, peers))
    client = _transcript_app(context, local)

    async with serving(client.app):
        store = retained.for_app(client.app)
        await _until(lambda: store.get("loop-log", "busy").value)
        calls = list(peers["busy"].ops), list(single)
        first = await (await client.get("/api/process-loop/transcript?limit=2")).get_json()
        second = await (await client.get(f"/api/process-loop/transcript?limit=2&before={first['before']}")).get_json()
        oldest, _, latest = [":".join(map(str, event["position"])) for event in [*second["events"], *first["events"]]]
        unchanged = await (await client.get(f"/api/process-loop/transcript?limit=2&after={latest}")).get_json()
        gap = await (await client.get(f"/api/process-loop/transcript?limit=1&after={oldest}")).get_json()

        assert calls == (peers["busy"].ops, single)
    assert first["host"] == "busy" and first["running"] is True
    assert [event["text"] for event in first["events"]] == ["応答1", "応答2"]
    assert unchanged["events"] == [] and unchanged["joined"] is True
    assert [event["text"] for event in gap["events"]] == ["応答2"] and gap["joined"] is False
    assert first["events"][0]["html"] == "<p>応答1</p>\n"
    assert [event["text"] for event in second["events"]] == ["応答0"] and second["before"] is None
    assert peers["down"].ops == []
    assert sorted(single) == [[], [], ["-", str(process_loop_transcript.MAX_PAGE_LIMIT)]]


@pytest.mark.asyncio
async def test_transcript_pages_are_read_through_the_resident_helper(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote = tmp_path / "remote-state" / "agent-toolkit" / "process-loop"
    _supervisor(remote, running=True, utterances=3)
    helper = pathlib.Path(process_loop_remote.__file__).parents[3] / "scripts" / "atk_serve_sessions_remote_helper.py"
    environment = os.environ | {
        "HOME": str(tmp_path / "home"),
        "USERPROFILE": str(tmp_path / "home"),
        "XDG_STATE_HOME": str(tmp_path / "remote-state"),
        "LOCALAPPDATA": str(tmp_path / "remote-state"),
        "CLAUDE_CONFIG_DIR": str(remote / "claude"),
        "CODEX_HOME": str(remote / "codex"),
    }

    async def start(_bootstrap: str, _host: str, *, stream_limit: int, **_options: object) -> typing.Any:
        pipe = asyncio.subprocess.PIPE
        process = await asyncio.create_subprocess_exec(
            *(sys.executable, str(helper), "serve"),
            stdin=pipe,
            stdout=pipe,
            stderr=pipe,
            limit=stream_limit,
            env=environment,
        )
        assert process.stderr is not None
        return process, asyncio.create_task(process.stderr.read())

    monkeypatch.setattr(resident_client.remote, "start_resident_helper", start)
    context = _context(tmp_path, remote_hosts=["busy"])
    client = _transcript_app(context, _supervisor(tmp_path / "local", running=False))
    store = retained.for_app(client.app)
    locate, _, _ = store.sources["loop-host"]
    store.register("loop-host", locate, None)
    monkeypatch.setitem(sessions_models.OPERATION_TIMEOUT_SEC, process_loop_remote.RUNNING, 60.0)
    sessions.start_remote_clients(context)
    try:
        async with serving(client.app):
            await _until(lambda: store.get("loop-log", "busy").value)
            latest = await (await client.get("/api/process-loop/transcript?limit=2")).get_json()
            older = await (await client.get(f"/api/process-loop/transcript?limit=2&before={latest['before']}")).get_json()
    finally:
        await sessions.stop_remote_clients(context)
    assert latest["host"] == "busy" and latest["running"] is True
    assert [event["text"] for event in latest["events"]] == ["応答1", "応答2"]
    assert [event["text"] for event in older["events"]] == ["応答0"]


@pytest.mark.asyncio
async def test_unrelated_record_change_does_not_reread_the_transcript(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    local = _supervisor(tmp_path / "local", running=False)
    remote = _supervisor(tmp_path / "remote", running=True, utterances=40)
    record = tmp_path / "remote" / "claude" / "projects" / "-orch" / f"{_SESSION}.jsonl"
    monkeypatch.setattr(host_homes, "claude_config_dir", lambda *_a, **_k: tmp_path / "remote" / "claude")
    monkeypatch.setattr(host_homes, "codex_home", lambda *_a, **_k: tmp_path / "remote" / "codex")
    returned: list[int] = []

    def answer(op: str, args: dict[str, typing.Any]) -> dict[str, typing.Any]:
        result = process_loop_remote.payload(op, args, directory=remote)
        if op == process_loop_remote.TRANSCRIPT:
            returned.append(len(result["events"]))
        return result

    context = _context(tmp_path, remote_hosts=["busy"])
    peer = _Peer(running=True, answer=answer)
    context.state.clients["busy"] = typing.cast(typing.Any, peer)
    client = _transcript_app(context, local)
    store = retained.for_app(client.app)
    locate, _, _ = store.sources["loop-host"]
    store.register("loop-host", locate, None)

    async with serving(client.app):
        await _until(lambda: store.get("loop-log", "busy").value)
        assert context.state.record_changed is not None
        context.state.record_changed("busy")
        await _until(lambda: len(returned) == 2)
        with record.open("a", encoding="utf-8") as stream:
            line = {"type": "assistant", "message": {"content": [{"type": "text", "text": "追記"}]}}
            stream.write(json.dumps(line, ensure_ascii=False) + "\n")
        context.state.record_changed("busy")
        await _until(lambda: len((store.get("loop-log", "busy").value or {})["events"]) == 41)
        assert returned == [40, 1, 2]
        texts = [f"作り直した{i}" for i in range(200)]
        lines = [{"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}} for text in texts]
        record.write_text("".join(json.dumps(line, ensure_ascii=False) + "\n" for line in lines), encoding="utf-8")
        context.state.record_changed("busy")
        await _until(lambda: len(returned) == 4)
        await _until(lambda: [event["text"] for event in (store.get("loop-log", "busy").value or {})["events"]] == texts)
        assert peer.ops.count(process_loop_remote.RUNNING) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("notified", [True, False])
async def test_new_utterances_are_read_without_a_record_notice(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, notified: bool
) -> None:
    texts = ["応答0"]
    reading = asyncio.Event()

    async def read(_context: object, _host: str, op: str, _args: object) -> dict[str, typing.Any]:
        if op != process_loop_remote.TRANSCRIPT:
            return {"reports": [], "lane_reason_state": "none"}
        await reading.wait()
        events = [{"kind": "assistant", "text": text, "position": [1, index, 0]} for index, text in enumerate(texts)]
        return {"events": events, "before": None}

    monkeypatch.setattr(process_loop_remote, "read", read)
    if not notified:
        monkeypatch.setattr(loop_observations, "TRANSCRIPT_INTERVAL", 0.01)
    context = _context(tmp_path, remote_hosts=["busy"])
    context.state.clients["busy"] = typing.cast(typing.Any, _Peer(running=True))
    client = _transcript_app(context, _supervisor(tmp_path / "local", running=False))
    store = retained.for_app(client.app)

    async def shown() -> dict[str, typing.Any]:
        return await (await client.get("/api/process-loop/transcript")).get_json()

    async with serving(client.app):
        await _until(lambda: ("loop-log", "busy") in store.samples)
        first = await shown()
        assert (first["host"], first["state"]) == ("busy", "reading")
        reading.set()
        await _until(lambda: store.get("loop-log", "busy").value)
        assert "state" not in await shown()
        texts.append("応答1")
        if notified:
            await sessions_events._relay_remote_notification(context.state, "busy", {"type": "refresh"})
        await _until(lambda: len((store.get("loop-log", "busy").value or {})["events"]) == 2)
        assert [event["text"] for event in (await shown())["events"]] == texts


@pytest.mark.usefixtures("no_repository_counts")
@pytest.mark.asyncio
async def test_returning_host_is_read_at_once_after_failures(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    local = _supervisor(tmp_path / "local", running=False)
    remote = _supervisor(tmp_path / "remote", running=True)
    monkeypatch.setattr(process_loop_status.runner, "root", lambda: local)
    monkeypatch.setattr(retained, "BACKOFF_INITIAL_SEC", 3600.0)
    lost = True

    def answer(op: str, args: dict[str, typing.Any]) -> dict[str, typing.Any]:
        if lost:
            raise ConnectionError("常駐接続を失った")
        if op == process_loop_remote.STATUS:
            return {"status": {"at": args["at"]}}
        if op == process_loop_remote.REPOSITORIES:
            return {"repositories": []}
        return process_loop_remote.payload(op, args, directory=remote)

    async def ssh(host: str, _op: str, _argv: list[str]) -> str:
        raise OSError(f"ssh: connect to host {host} port 22: Connection timed out")

    context = _context(tmp_path / "local", remote_hosts=["busy"], ssh_runner=ssh)
    context.state.clients["busy"] = typing.cast(typing.Any, _Peer(running=True, answer=answer))
    client = _transcript_app(context, local)
    process_loop_status.register(client.app, typing.cast(typing.Any, types.SimpleNamespace()), context)
    kinds = ("loop-status", "loop-reports", "loop-directives", "loop-repositories", "loop-log")
    async with serving(client.app):
        store = retained.for_app(client.app)
        await _until(lambda: all(store.get(kind, "busy").error for kind in kinds))
        lost = False
        assert context.state.host_connected is not None
        context.state.host_connected("busy")
        await _until(lambda: all(store.get(kind, "busy").value is not None for kind in kinds))


@pytest.mark.asyncio
async def test_local_supervisor_is_shown_without_asking_remote_hosts(tmp_path: pathlib.Path) -> None:
    local = _supervisor(tmp_path / "local", running=True, utterances=1)
    peer = _Peer(running=True)
    context = _context(tmp_path / "local", remote_hosts=["busy"])
    context.state.clients["busy"] = typing.cast(typing.Any, peer)

    page = await (await _transcript_app(context, local).get("/api/process-loop/transcript")).get_json()

    assert page["host"] is None and page["running"] is True
    assert [event["text"] for event in page["events"]] == ["応答0"]
    assert peer.ops == []


@pytest.mark.asyncio
async def test_hosts_that_cannot_answer_leave_the_local_supervisor_shown_as_stopped(tmp_path: pathlib.Path) -> None:
    local = _supervisor(tmp_path / "local", running=False)

    async def unknown(_op: str, _args: object = None) -> dict[str, typing.Any]:
        return {"ok": False, "error": f"unknown op: {process_loop_remote.RUNNING}"}

    async def broken(_op: str, _args: object = None) -> dict[str, typing.Any]:
        raise TimeoutError("応答なし")

    context = _context(tmp_path / "local", remote_hosts=["old", "broken"])
    context.state.clients.update(
        typing.cast(
            typing.Any,
            {
                "old": types.SimpleNamespace(is_connected=lambda: True, request=unknown),
                "broken": types.SimpleNamespace(is_connected=lambda: True, request=broken),
            },
        )
    )

    page = await (await _transcript_app(context, local).get("/api/process-loop/transcript")).get_json()

    assert page["host"] is None and page["running"] is False and page["events"] == []


@pytest.mark.asyncio
async def test_status_is_collected_on_the_host_where_the_supervisor_runs(tmp_path: pathlib.Path) -> None:
    requests: list[dict[str, typing.Any]] = []

    def answer(op: str, args: dict[str, typing.Any]) -> dict[str, typing.Any]:
        if op == process_loop_remote.REPOSITORIES:
            return {"repositories": []}
        assert op == process_loop_remote.STATUS
        requests.append(args)
        return {
            "status": {
                "at": args["at"],
                "ready": 2,
                "usage": {"Claude": "合成の解除見込み", "Codex": False},
            }
        }

    context = _context(tmp_path, remote_hosts=["busy"])
    context.state.clients["busy"] = typing.cast(typing.Any, _Peer(running=True, answer=answer))
    app = quart.Quart(__name__)
    process_loop_status.register(app, typing.cast(typing.Any, types.SimpleNamespace()), context)

    await app.startup()
    try:
        await _until(lambda: retained.for_app(app).get("loop-status", "busy").value)
        status = await (await app.test_client().get("/api/process-loop/status")).get_json()
    finally:
        await app.shutdown()

    assert status["host"] == "busy"
    assert "usage" not in status and "合成の解除見込み" not in json.dumps(status, ensure_ascii=False)
    assert [args["at"] % throughput.INTERVAL for args in requests] == [0]


def test_remote_helper_answers_the_process_loop_operations(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    helper = _load_remote_helper()
    directory = _supervisor(tmp_path, running=True)
    monkeypatch.setattr(process_loop_remote.orchestrator_identity, "supervisor_directory", lambda: directory)

    response = helper._handle_request({"id": 7, "op": process_loop_remote.RUNNING})
    monkeypatch.setattr(sys, "argv", ["helper", process_loop_remote.RUNNING])
    monkeypatch.setattr(sys, "stdout", io.StringIO())
    assert helper.main() == 0
    single = json.loads(typing.cast(io.StringIO, sys.stdout).getvalue())

    here = place.current()
    answer = {"running": True, "place": str(here), "system": here.system}
    assert response == {"type": "response", "id": 7, "ok": True, **answer}
    assert single == answer
    assert not capsys.readouterr().err


@pytest.mark.parametrize("old", [False, True])
@pytest.mark.parametrize("previous", [None, 12])
def test_helper_status_is_collected_by_the_hosts_atk_for_the_requested_bucket(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], previous: int | None, old: bool
) -> None:
    collected: list[tuple[pathlib.Path, float]] = []

    def collect(_notes: pathlib.Path, directory: pathlib.Path, now: float) -> dict[str, typing.Any]:
        collected.append((directory, now))
        return {"at": now, "ready": 3}

    launcher = process_loop_intervene.atk_command()

    def run(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        assert command[: len(launcher)] == launcher
        if old and "--local" in command:
            return subprocess.CompletedProcess(command, 2, "", "unrecognized arguments: --local")
        with pytest.raises(SystemExit) as exit_info:
            atk.main(command[len(launcher) :])
        return subprocess.CompletedProcess(command, typing.cast(int, exit_info.value.code), capsys.readouterr().out, "")

    monkeypatch.setattr(host_status, "collect", collect)
    monkeypatch.setattr(config, "resolve_mutable_setting", lambda _key: "[]")
    monkeypatch.setenv("PATH", "")
    monkeypatch.setattr(process_loop_remote, "run_with_timeout", run)

    status = process_loop_remote.payload(process_loop_remote.STATUS, {"at": 1800.0, "previous": previous})

    places = [{"place": str(place.current()), "local": True, "state": "stopped"}]
    notices = {"publisher_notices": []} if old else {}
    assert status == {"status": {"at": 1800.0, "ready": 3, "places": places, **notices}}
    assert collected == [(orchestrator_identity.supervisor_directory(), 1800.0)]


@pytest.mark.asyncio
async def test_older_page_of_a_host_no_longer_shown_is_not_read_from_the_new_host(tmp_path: pathlib.Path) -> None:
    local = _supervisor(tmp_path / "local", running=True, utterances=3)
    context = _context(tmp_path / "local")
    client = _transcript_app(context, local)
    first = await (await client.get("/api/process-loop/transcript?limit=2")).get_json()

    moved = await (await client.get(f"/api/process-loop/transcript?limit=2&before={first['before']}&host=busy")).get_json()
    same = await (await client.get(f"/api/process-loop/transcript?limit=2&before={first['before']}&host=")).get_json()

    assert moved == {"events": [], "before": None, "running": True, "host": None}
    assert [event["text"] for event in same["events"]] == ["応答0"]


def test_cli_query_reads_each_host_with_the_helpers_running_answer(tmp_path: pathlib.Path) -> None:
    directories = {
        "busy": _supervisor(tmp_path / "busy", running=True),
        "idle": _supervisor(tmp_path / "idle", running=False),
    }
    asked: list[tuple[str, str, list[str]]] = []

    async def runner(host: str, op: str, argv: list[str]) -> str:
        asked.append((host, op, argv))
        if host == "down":
            raise OSError("ssh: connect to host down port 22: Connection timed out")
        if host == "failed":
            return json.dumps({"read_failure": 503, "read_failure_kind": "timeout"})
        return json.dumps(process_loop_remote.payload(op, process_loop_remote.cli_args(op, argv), directories[host]))

    result = place_status.query_running(["busy", "idle", "down", "failed"], runner)

    here = (str(place.current()), place.current().system)
    nothing = place_status.Answer()
    assert all(result[host].problem for host in ("down", "failed"))
    assert {host: answer._replace(problem=None) for host, answer in result.items()} == {
        "busy": place_status.Answer(True, *here),
        "idle": place_status.Answer(False, *here),
        "down": nothing,
        "failed": nothing,
    }
    assert {(op, tuple(argv)) for _, op, argv in asked} == {(process_loop_remote.RUNNING, ())}


@pytest.mark.asyncio
@pytest.mark.parametrize("resident", [True, False])
async def test_remote_reports_are_separate_from_the_log(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, resident: bool
) -> None:
    monkeypatch.setattr(host_homes, "claude_config_dir", lambda *_a, **_k: tmp_path / "remote" / "claude")
    monkeypatch.setattr(host_homes, "codex_home", lambda *_a, **_k: tmp_path / "remote" / "codex")
    local = _supervisor(tmp_path / "local", running=False)
    remote = _supervisor(tmp_path / "remote", running=True, utterances=2)
    unsupported = False

    def answer(op: str, args: dict[str, typing.Any]) -> dict[str, typing.Any]:
        if unsupported and op == process_loop_remote.REPORTS:
            raise ValueError("unknown op")
        return process_loop_remote.payload(op, args, directory=remote)

    async def ssh(_host: str, op: str, argv: list[str]) -> str:
        return json.dumps(answer(op, process_loop_remote.cli_args(op, argv)))

    context = _context(tmp_path, remote_hosts=["busy"], ssh_runner=ssh)
    peer = _Peer(running=True, answer=answer if resident else None)
    context.state.clients["busy"] = typing.cast(typing.Any, peer)
    client = _transcript_app(context, local)
    url = "/api/process-loop/reports"
    async with serving(client.app):
        store = retained.for_app(client.app)
        await _until(lambda: store.get("loop-reports", "busy").value and store.get("loop-log", "busy").value)
        assert (await (await client.get(url)).get_json())["state"] == "none"
        row = {"session": _SESSION, "at": 123, "text": "## 公開\n\n<script>bad()</script>"}
        (remote / "report-history.json").write_text(json.dumps([row]), encoding="utf-8")
        store.request("loop-reports")
        await _until(lambda: (store.get("loop-reports", "busy").value or {}).get("reports"))
        data = await (await client.get(url)).get_json()
        assert data["host"] == "busy" and data["state"] == "ok"
        html = data["reports"][0]["html"]
        assert "<h2>公開</h2>" in html and "<script>" not in html
        unsupported = True
        store.request("loop-reports")
        await _until(lambda: store.get("loop-reports", "busy").error)
        assert (await (await client.get(url)).get_json()) == {**data, "stale": True}
        assert len((await (await client.get("/api/process-loop/transcript")).get_json())["events"]) == 2


@pytest.mark.asyncio
async def test_running_timeout_preserves_history_until_confirmed_stop(tmp_path: pathlib.Path) -> None:
    local = _supervisor(tmp_path / "local", running=False)
    context = _context(tmp_path, remote_hosts=["busy"])
    running: bool | None = True

    async def request(op: str, _args: object = None) -> dict[str, typing.Any]:
        if op == process_loop_remote.RUNNING:
            if running is None:
                raise TimeoutError("稼働照会だけが失敗")
            return {"ok": True, "running": running}
        if op == process_loop_remote.REPORTS:
            return {"ok": True, "reports": ["前回の報告"]}
        return {"ok": True, "events": [{"position": [1, 1, 0], "text": "発話"}]}

    context.state.clients["busy"] = typing.cast(typing.Any, types.SimpleNamespace(is_connected=lambda: True, request=request))
    client = _transcript_app(context, local)
    async with serving(client.app):
        store = retained.for_app(client.app)
        await _until(lambda: store.get("loop-log", "busy").value and store.get("loop-reports", "busy").value)
        status = store.get("loop-host")

        def places() -> list[tuple[str, bool]]:
            return [(item.host, item.answered) for item in (status.value or {})["places"]]

        running = None
        store.request("loop-host")
        await _until(lambda: places() == [("busy", False)])
        assert (store.get("loop-log", "busy").value or {})["events"][0]["text"] == "発話"
        assert (store.get("loop-reports", "busy").value or {})["reports"] == ["前回の報告"]
        running = True
        store.request("loop-host")
        await _until(lambda: places() == [("busy", True)])
        running = False
        store.request("loop-host")
        await _until(lambda: not places())
        assert not store.get("loop-log", "busy").value and not store.get("loop-reports", "busy").value


@pytest.mark.asyncio
async def test_directives_endpoint_returns_policies_and_lane_reason(tmp_path: pathlib.Path) -> None:
    local = _supervisor(tmp_path / "local", running=True)
    git_repository.init_repository(local.parent / "private-notes", files={f"2026/12/{_WI}": _POLICY_WI}, commit_message="投入")
    judgment_path = local / "judgment.json"
    judgment_path.write_text(
        json.dumps(
            {
                "lane_reason": {"text": "Codexの枠待ち", "at": 1700000200.0, "lanes": []},
                "directives": [{"id": "dir-1", "text": "判断メモ", "at": 1700000100.0}],
            }
        ),
        encoding="utf-8",
    )
    client = _transcript_app(_context(tmp_path, remote_hosts=[]), local)
    async with serving(client.app):
        body = await (await client.get("/api/process-loop/directives")).get_json()
        assert body == {
            "stale": False,
            "host": None,
            "state": "ok",
            "policies": [{"wi": _WI, "target": "process-loop", "text": "優先して進める", "release": "取り消した時"}],
            "lane_reason_state": "ok",
            "lane_reason": {"text": "Codexの枠待ち", "at": 1700000200.0},
        }
        judgment_path.write_text("{}", encoding="utf-8")
        body = await (await client.get("/api/process-loop/directives")).get_json()
        assert body["lane_reason_state"] == "none" and "lane_reason" not in body
        judgment_path.write_text("{broken", encoding="utf-8")
        body = await (await client.get("/api/process-loop/directives")).get_json()
        assert body["state"] == "ok" and body["policies"] and body["lane_reason_state"] == "unavailable"


@pytest.mark.asyncio
@pytest.mark.parametrize("host", ["", "busy"])
async def test_unreadable_lane_reason_is_logged_once(
    tmp_path: pathlib.Path, caplog: pytest.LogCaptureFixture, host: str
) -> None:
    local = _supervisor(tmp_path / "local", running=True)
    (local / "judgment.json").write_text("{broken", encoding="utf-8")

    def answer(op: str, args: dict[str, typing.Any]) -> dict[str, typing.Any]:
        return process_loop_remote.payload(op, args, directory=local)

    context = _context(tmp_path, remote_hosts=["busy"])
    context.state.clients.update(typing.cast(typing.Any, {"busy": _Peer(running=True, answer=answer)}))
    store = retained.for_app(_transcript_app(context, local).app)
    sample = retained.Sample()
    caplog.set_level("INFO")
    for _ in range(3):
        await store.refresh("loop-directives", host, sample)
    [message] = [record.getMessage() for record in caplog.records]
    assert f"kind=loop-directives host={host or 'このホスト'}: 段取りを読めない: ValueError: 段取りの記録が" in message
    assert sample.value is not None and sample.value["lane_reason_state"] == "unavailable"


@pytest.mark.usefixtures("no_repository_counts")
@pytest.mark.asyncio
async def test_an_old_remote_without_lane_reason_shows_it_as_unreadable(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    local = _supervisor(tmp_path / "local", running=False)
    remote = _supervisor(tmp_path / "remote", running=True)
    monkeypatch.setattr(process_loop_status.runner, "root", lambda: local)

    def answer(op: str, args: dict[str, typing.Any]) -> dict[str, typing.Any]:
        if op == process_loop_remote.DIRECTIVES:
            return {"kept": [{"id": "msg-1", "text": "遠隔の指示", "at": 1}], "directives": []}
        if op == process_loop_remote.STATUS:
            return {"status": {"at": args["at"]}}
        return process_loop_remote.payload(op, args, directory=remote)

    context = _context(tmp_path / "local", remote_hosts=["busy"])
    context.state.clients.update(typing.cast(typing.Any, {"busy": _Peer(running=True, answer=answer)}))
    client = _transcript_app(context, local)
    process_loop_status.register(client.app, typing.cast(typing.Any, types.SimpleNamespace()), context)
    async with serving(client.app):
        store = retained.for_app(client.app)
        await _until(lambda: store.get("loop-directives", "busy").value is not None)
        body = await (await client.get("/api/process-loop/directives?place=busy")).get_json()
        assert body["host"] == "busy" and body["state"] == "ok"
        assert body["policies"] == [], "指示はこのホストのprivate-notesから読む"
        assert body["lane_reason_state"] == "unavailable"


@pytest.mark.asyncio
async def test_repositories_are_read_from_the_chosen_place(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    local = _supervisor(tmp_path / "local", running=False)
    monkeypatch.setattr(process_loop_status.runner, "root", lambda: local)
    row = {"name": "repo", "summary": "", "counts": {"unstarted": 1, "waiting": 2, "processing": 3}}
    monkeypatch.setattr(repository_counts, "read", lambda *_args: [])
    answered = [row]

    def answer(op: str, args: dict[str, typing.Any]) -> dict[str, typing.Any]:
        if op == process_loop_remote.REPOSITORIES:
            return {"repositories": answered}
        return {"status": {"at": args.get("at")}}

    context = _context(tmp_path / "local", remote_hosts=["busy"])
    peer = _Peer(running=True, answer=answer)
    context.state.clients.update(typing.cast(typing.Any, {"busy": peer}))
    client = _transcript_app(context, local)
    operations = types.SimpleNamespace(private_notes=tmp_path, scan_entries=lambda: ([], []))
    process_loop_status.register(client.app, typing.cast(typing.Any, operations), context)

    async def read() -> object:
        return await (await client.get("/api/process-loop/repositories")).get_json()

    async with serving(client.app):
        store = retained.for_app(client.app)
        await _until(lambda: store.loop_hosts == ("busy",))
        await _until(lambda: store.get("loop-repositories", "busy").value)
        assert await read() == {"host": "busy", "state": "ok", "repositories": [row]}
        answered[:] = [{"name": "repo", "summary": ""}]
        store.request("loop-repositories")
        await _until(lambda: store.get("loop-repositories", "busy").error)
        assert await read() == {"host": "busy", "state": "unavailable"}
        peer.running = False
        store.request("loop-host")
        await _until(lambda: not (store.get("loop-host").value or {})["places"])
        await _until(lambda: store.get("loop-repositories").value)
        assert await read() == {"host": None, "state": "ok", "repositories": []}


def test_remote_repositories_are_the_current_ones(monkeypatch: pytest.MonkeyPatch) -> None:
    commands: list[list[str]] = []

    def run(command: list[str], **_kwargs: object) -> object:
        commands.append(command)
        return types.SimpleNamespace(returncode=0, stdout=json.dumps({"repositories": [{"name": "repo"}]}), stderr="")

    monkeypatch.setenv("PATH", "")
    monkeypatch.setattr(process_loop_remote, "run_with_timeout", run)
    argv = process_loop_remote.cli_argv(process_loop_remote.REPOSITORIES, {})
    args = process_loop_remote.cli_args(process_loop_remote.REPOSITORIES, argv)
    assert process_loop_remote.payload(process_loop_remote.REPOSITORIES, args) == {"repositories": [{"name": "repo"}]}
    assert commands == [process_loop_intervene.atk_command("wi", "process-loop", "status", "--json", "--local")]

    def unreadable(_command: list[str], **_kwargs: object) -> object:
        return types.SimpleNamespace(
            returncode=0, stdout='{"repositories": null}', stderr="ValueError: 件数を読めない: broken.md"
        )

    monkeypatch.setattr(process_loop_remote, "run_with_timeout", unreadable)
    with pytest.raises(OSError, match="broken.md"):
        process_loop_remote.payload(process_loop_remote.REPOSITORIES, args)


@pytest.mark.usefixtures("no_repository_counts")
@pytest.mark.asyncio
async def test_every_running_place_is_listed_and_read_by_choice(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    local = _supervisor(tmp_path / "local", running=True, utterances=1)
    remote = _supervisor(tmp_path / "remote", running=True, utterances=2)
    monkeypatch.setattr(host_homes, "claude_config_dir", lambda *_a, **_k: tmp_path / "remote" / "claude")
    monkeypatch.setattr(host_homes, "codex_home", lambda *_a, **_k: tmp_path / "remote" / "codex")
    monkeypatch.setattr(process_loop_status.runner, "root", lambda: local)
    monkeypatch.setattr(throughput, "throughput", lambda *_args: {"windows": [{"adopted_regular": 0}]})
    for directory, name in ((local, "手元"), (remote, "遠隔")):
        report = {"session": _SESSION, "at": 123, "text": f"{name}の報告"}
        (directory / "report-history.json").write_text(json.dumps([report]), encoding="utf-8")

    def answer(op: str, args: dict[str, typing.Any]) -> dict[str, typing.Any]:
        if op == process_loop_remote.STATUS:
            return {"status": {"at": args["at"], "orchestrator_status": "遠隔の状態"}}
        return process_loop_remote.payload(op, args, directory=remote)

    context = _context(tmp_path / "local", remote_hosts=["idle", "busy"])
    peer = _Peer(running=True, answer=answer)
    context.state.clients.update(typing.cast(typing.Any, {"idle": _Peer(), "busy": peer}))
    client = _transcript_app(context, local)
    operations = types.SimpleNamespace(private_notes=tmp_path / "local")
    process_loop_status.register(client.app, typing.cast(typing.Any, operations), context)

    async def shown(query: str) -> tuple[typing.Any, ...]:
        status, reports, directives, log = [
            await (await client.get(f"/api/process-loop/{name}{query}")).get_json()
            for name in ("status", "reports", "directives", "transcript")
        ]
        assert status["host"] == reports["host"] == directives["host"] == log["host"]
        return (
            status["host"],
            status["orchestrator_status"] == "遠隔の状態",
            reports["reports"][0]["html"],
            len(log["events"]),
        )

    async with serving(client.app):
        store = retained.for_app(client.app)
        kinds = ("loop-status", "loop-reports", "loop-directives", "loop-log")
        await _until(lambda: all(store.get(kind, host).value is not None for kind in kinds for host in ("", "busy")))
        status = await (await client.get("/api/process-loop/status")).get_json()
        assert [(row["host"], row["answered"]) for row in status["places"]] == [("", True), ("busy", True)]
        assert status["places"][0]["place"] == str(place.current())
        here = (None, False, "<p>手元の報告</p>\n", 1)
        there = ("busy", True, "<p>遠隔の報告</p>\n", 2)
        assert await shown("") == await shown("?place=") == here
        assert await shown("?place=busy") == there

        peer.running = False
        store.request("loop-host")
        await _until(lambda: store.loop_hosts == ("",))
        assert await shown("?place=busy") == here


@pytest.mark.parametrize(
    ("extra", "status"),
    [
        ({"audit_launching": True}, "running"),
        ({"audit_succeeded_at": 123}, "success"),
        ({"audit_last_failure_at": 123}, "failed"),
    ],
)
def test_remote_audit_reports_elapsed_on_its_own_clock(tmp_path, monkeypatch, extra, status):
    directory = _supervisor(tmp_path, running=True)
    (directory / "state.json").write_text(
        json.dumps({"audit_started_at": 100, "audit_places": {"a@host[Linux]": ""}, **extra}), encoding="utf-8"
    )
    monkeypatch.setattr(process_loop_remote.time, "time", lambda: 130)
    payload = process_loop_remote.payload(process_loop_remote.RUNNING, {}, directory)
    assert payload["audit"] == {"age": 30, "status": status, "places": ["a@host[Linux]"]}
