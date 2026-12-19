"""process-loop画面の介入が、スーパーバイザーの動くホストで`atk run-skill`を切り離して起動することを確かめる。

実際の`atk run-skill`は起動せず、プロセスの起動を置き換えて引数と起動先を調べる。  pyfltr: allow-comment
"""

import json
import os
import pathlib
import subprocess
import typing

import pytest
import quart

from agent_toolkit._atk.serve import process_loop_intervene, process_loop_remote, shell_routes
from agent_toolkit._common.process_identity import ProcessIdentity
from agent_toolkit._testing.serve_sessions_support import _context, _load_remote_helper

_REQUEST = 'レーン2を止めて\n理由: "危険" & $HOME `x` %PATH%'


def _supervisor(root: pathlib.Path, *, running: bool) -> pathlib.Path:
    directory = root / "supervisor"
    directory.mkdir(parents=True)
    (directory / "state.json").write_text(json.dumps({"orchestrators": []}), encoding="utf-8")
    if running:
        identity = ProcessIdentity.of(os.getpid())
        assert identity is not None
        (directory / "runner.json").write_text(
            json.dumps({"pid": os.getpid(), "process": identity.payload()}), encoding="utf-8"
        )
    return directory


class _Launches:
    """`atk`の起動を置き換え、`config repos list --json`には登録を返し、`run-skill`の起動を記録する。  pyfltr: allow-comment"""

    def __init__(self, repos: dict[str, typing.Any], *, exit_code: int | None = None, output: bytes = b"") -> None:
        self.repos = repos
        self.exit_code = exit_code
        self.output = output
        self.started: list[dict[str, typing.Any]] = []

    def run(self, command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        assert command[-4:] == ["config", "repos", "list", "--json"]
        return subprocess.CompletedProcess(command, 0, json.dumps(self.repos), "")

    def start(self, command: list[str], **kwargs: typing.Any) -> typing.Any:
        self.started.append({"command": command, **kwargs})
        if self.output:
            kwargs["stdout"].write(self.output)
        exit_code = self.exit_code

        class _Process:
            pid = 4321

            def wait(self, timeout: float) -> int:
                if exit_code is None:
                    raise subprocess.TimeoutExpired(command, timeout)
                return exit_code

        return _Process()

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(process_loop_intervene, "run_with_timeout", self.run)
        monkeypatch.setattr(process_loop_intervene.windows_job, "start_independent_process", self.start)


def _repos(tmp_path: pathlib.Path) -> tuple[dict[str, typing.Any], pathlib.Path, pathlib.Path]:
    first, second = tmp_path / "work" / "b", tmp_path / "work" / "a"
    first.mkdir(parents=True)
    second.mkdir(parents=True)
    repos = {
        "example.test/team/zeta": {"edit": "allow", "process_loop": True, "path": str(first)},
        "example.test/team/alpha": {"edit": "allow", "process_loop": True, "path": str(second), "short_name": "アルファ"},
        "example.test/team/nopath": {"edit": "allow", "process_loop": True},
        "example.test/team/off": {"edit": "allow", "process_loop": False, "path": str(first)},
    }
    return repos, first, second


def _client(context: typing.Any, directory: pathlib.Path) -> typing.Any:
    app = quart.Quart(__name__)
    shell_routes.register_error_handlers(app)
    process_loop_intervene.register(app, context, directory=lambda: directory)
    return app.test_client()


def test_targets_are_process_loop_repositories_with_a_path_in_url_order(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repos, first, second = _repos(tmp_path)
    _Launches(repos).install(monkeypatch)

    assert process_loop_intervene.targets() == [
        {"repo": "example.test/team/alpha", "short_name": "アルファ", "path": str(second)},
        {"repo": "example.test/team/zeta", "short_name": "", "path": str(first)},
    ]


@pytest.mark.asyncio
async def test_local_supervisor_launches_run_skill_detached_with_the_request_as_one_argument(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repos, first, _second = _repos(tmp_path)
    launches = _Launches(repos)
    launches.install(monkeypatch)
    client = _client(_context(tmp_path), _supervisor(tmp_path, running=True))

    listing = await (await client.get("/api/process-loop/intervene")).get_json()
    response = await client.post("/api/process-loop/intervene", json={"path": str(first), "text": _REQUEST})

    assert listing["running"] is True and listing["host"] is None and listing["error"] is None
    assert [row["path"] for row in listing["targets"]] == [str(tmp_path / "work" / "a"), str(first)]
    assert response.status_code == 202
    assert await response.get_json() == {"accepted": True, "host": None, "pid": 4321}
    [started] = launches.started
    assert started["command"][-6:] == ["run-skill", "--target-repo", str(first), "--args", _REQUEST, "agent-toolkit:intervene"]
    assert started["cwd"] == str(first) and started["stdin"] == subprocess.DEVNULL


@pytest.mark.asyncio
async def test_remote_supervisor_launches_through_the_resident_connection(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SSH先で動いていれば、常駐接続のヘルパーがそのホストで起動する。

    単発SSHの引数へ依頼文を載せない。  pyfltr: allow-comment
    """
    repos, first, _second = _repos(tmp_path)
    launches = _Launches(repos)
    launches.install(monkeypatch)
    helper = _load_remote_helper()
    ops: list[str] = []

    class _Peer:
        def is_connected(self) -> bool:
            return True

        async def request(self, op: str, args: dict[str, typing.Any] | None = None) -> dict[str, typing.Any]:
            ops.append(op)
            if op == process_loop_remote.RUNNING:
                return {"ok": True, "running": True}
            response = helper._handle_request({"id": 1, "op": op, **(args or {})})
            return {key: value for key, value in response.items() if key not in {"type", "id"}}

    async def single(*_args: object) -> str:
        raise AssertionError("単発SSHを使った")

    context = _context(tmp_path, remote_hosts=["busy"], ssh_runner=single)
    context.state.clients["busy"] = typing.cast(typing.Any, _Peer())
    client = _client(context, _supervisor(tmp_path, running=False))

    listing = await (await client.get("/api/process-loop/intervene")).get_json()
    response = await client.post("/api/process-loop/intervene", json={"path": str(first), "text": _REQUEST})
    rejected = await client.post("/api/process-loop/intervene", json={"path": str(tmp_path), "text": _REQUEST})

    assert listing["host"] == "busy" and len(listing["targets"]) == 2
    assert response.status_code == 202 and (await response.get_json())["host"] == "busy"
    assert launches.started[0]["command"][-6:] == [
        "run-skill",
        "--target-repo",
        str(first),
        "--args",
        _REQUEST,
        "agent-toolkit:intervene",
    ]
    assert rejected.status_code == 409 and "登録されていません" in (await rejected.get_json())["error"]
    assert len(launches.started) == 1
    assert process_loop_intervene.LAUNCH in ops and process_loop_intervene.TARGETS in ops


@pytest.mark.asyncio
async def test_stopped_supervisor_and_rejected_requests_do_not_launch(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repos, first, _second = _repos(tmp_path)
    launches = _Launches(repos)
    launches.install(monkeypatch)
    stopped = _client(_context(tmp_path), _supervisor(tmp_path / "stopped", running=False))
    running = _client(_context(tmp_path), _supervisor(tmp_path / "running", running=True))

    listing = await (await stopped.get("/api/process-loop/intervene")).get_json()
    not_running = await stopped.post("/api/process-loop/intervene", json={"path": str(first), "text": "止めて"})
    cross_site = await running.post(
        "/api/process-loop/intervene", json={"path": str(first), "text": "止めて"}, headers={"Sec-Fetch-Site": "cross-site"}
    )
    form = await running.post("/api/process-loop/intervene", form={"path": str(first), "text": "止めて"})
    extra = await running.post("/api/process-loop/intervene", json={"path": str(first), "text": "止めて", "skill": "x"})
    empty = await running.post("/api/process-loop/intervene", json={"path": str(first), "text": "  "})

    assert listing == {"running": False, "host": None, "targets": [], "error": None}
    moved = await running.post("/api/process-loop/intervene", json={"path": str(first), "text": "止めて", "place": "gone"})
    assert [r.status_code for r in (not_running, cross_site, form, extra, empty)] == [409, 403, 400, 400, 409]
    assert moved.status_code == 409, "表示していた場所が止まったら、別の場所で起動しない"
    assert launches.started == []


@pytest.mark.asyncio
async def test_launch_that_exits_at_once_returns_the_reason(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repos, first, _second = _repos(tmp_path)
    _Launches(repos, exit_code=2, output="同じ対象のrun-skillが実行中".encode()).install(monkeypatch)
    client = _client(_context(tmp_path), _supervisor(tmp_path, running=True))

    response = await client.post("/api/process-loop/intervene", json={"path": str(first), "text": "止めて"})

    assert response.status_code == 409
    assert (await response.get_json())["error"] == "atk run-skillが終了コード2で終了しました: 同じ対象のrun-skillが実行中"
