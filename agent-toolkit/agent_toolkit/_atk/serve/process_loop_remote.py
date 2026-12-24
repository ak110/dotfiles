"""serveが別のホストで動くときにserveのホストの記録を読むと、動いているスーパーバイザーを「止まっています」と表示する。
pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import pathlib
import shutil
import subprocess
import time
import typing
from collections.abc import Awaitable, Callable, Mapping, Sequence

from agent_toolkit._atk import place
from agent_toolkit._atk.loop import judgment as loop_judgment
from agent_toolkit._atk.loop import orchestrator_identity, report_history, state_file
lazy from agent_toolkit._atk.serve import process_loop_transcript, sessions_remote
lazy from agent_toolkit._atk.serve.sessions_models import SessionsContext
lazy from agent_toolkit._common import host_homes
lazy from agent_toolkit._common.process_tree import run_with_timeout

RUNNING = "process-loop-running"
STATUS = "process-loop-status"
TRANSCRIPT = "process-loop-transcript"
REPORTS = "process-loop-reports"
DIRECTIVES = "process-loop-directives"
REPOSITORIES = "process-loop-repositories"
OPS = frozenset({RUNNING, STATUS, TRANSCRIPT, REPORTS, DIRECTIVES, REPOSITORIES})
_NONE = "-"
_USAGE_ERROR = 2
logger = logging.getLogger(__name__)
STATUS_SECONDS = 50.0


@dataclasses.dataclass(frozen=True)
class RunningPlace:
    host: str
    place: str | None
    answered: bool = True
    system: str | None = None


async def running_places(
    context: SessionsContext, local_running: bool, previous: Sequence[RunningPlace] = ()
) -> tuple[RunningPlace, ...]:
    """前回は動いていて今回応答しない場所は、止まったと確かめるまで残す（一時的な切断で画面の内容を失わないため）。
    pyfltr: allow-comment(判断の理由)
    """
    known = {item.host: item for item in previous}

    async def ask(host: str) -> RunningPlace | None:
        lost = dataclasses.replace(known[host], answered=False) if host in known else None
        client = context.state.clients.get(host)
        if client is None or not client.is_connected():
            return lost
        try:
            response = await client.request(RUNNING)
        except Exception as error:  # noqa: BLE001
            logger.debug("process-loopのスーパーバイザーの照会に失敗 host=%s: %s", host, error)
            return lost
        if not response.get("ok") or not isinstance(response.get("running"), bool):
            return lost
        if not response["running"]:
            return None
        address, system = (value if isinstance(value := response.get(key), str) else None for key in ("place", "system"))
        return RunningPlace(host, address or host, system=system)

    found = await asyncio.gather(*(ask(host) for host in context.remote_hosts))
    local = (RunningPlace("", str(place.current())),) if local_running else ()
    return (*local, *(item for item in found if item is not None))


def select(places: Sequence[RunningPlace], requested: str | None) -> str | None:
    hosts = [item.host for item in places]
    if requested is not None and requested in hosts:
        return requested or None
    return next((item.host for item in places if item.answered), hosts[0] if hosts else "") or None


class Answer(typing.NamedTuple):
    running: bool | None = None
    name: str | None = None
    system: str | None = None
    audit: dict[str, typing.Any] | None = None


def query_running(
    hosts: Sequence[str], runner: Callable[[str, str, list[str]], Awaitable[str]] | None = None
) -> dict[str, Answer]:
    call = sessions_remote.default_ssh_runner if runner is None else runner

    async def one(host: str) -> Answer:
        try:
            data = json.loads(await call(host, RUNNING, cli_argv(RUNNING, {})))
        except Exception as error:  # noqa: BLE001
            logger.debug("process-loopのスーパーバイザーの単発照会に失敗 host=%s: %s", host, error)
            return Answer()
        if not isinstance(data, dict) or not isinstance(running := data.get("running"), bool) or "read_failure" in data:
            return Answer()
        return Answer(
            running,
            *(value if isinstance(value := data.get(key), str) else None for key in ("place", "system")),
            audit=data["audit"] if isinstance(data.get("audit"), dict) else None,
        )

    async def gather() -> list[Answer]:
        return list(await asyncio.gather(*(one(host) for host in hosts)))

    return dict(zip(hosts, asyncio.run(gather()), strict=True))


async def read(context: SessionsContext, host: str, op: str, args: Mapping[str, typing.Any]) -> dict[str, typing.Any]:
    return await sessions_remote.read_remote(context, host, op, dict(args))


def cli_argv(op: str, args: Mapping[str, typing.Any]) -> list[str]:
    if op == STATUS:
        previous = args.get("previous")
        return [str(int(args["at"])), _NONE if previous is None else str(int(previous))]
    if op == TRANSCRIPT:
        return [str(args.get("before") or _NONE), str(int(args["limit"]))]
    return []


def cli_args(op: str, argv: Sequence[str]) -> dict[str, typing.Any]:
    if op == STATUS and len(argv) == 2:
        return {"at": int(argv[0]), "previous": None if argv[1] == _NONE else int(argv[1])}
    if op == TRANSCRIPT and len(argv) == 2:
        return {"before": None if argv[0] == _NONE else argv[0], "limit": int(argv[1])}
    if op in (RUNNING, REPORTS, DIRECTIVES, REPOSITORIES) and not argv:
        return {}
    raise ValueError(f"{op}の引数が不正: {list(argv)}")


def payload(op: str, args: Mapping[str, typing.Any], directory: pathlib.Path | None = None) -> dict[str, typing.Any]:
    root = orchestrator_identity.supervisor_directory() if directory is None else directory
    if op == REPORTS:
        result = {"reports": report_history.read(root)}
        if releases := report_history.scheduled(root):
            return {**result, "scheduled": releases}
        return result
    if op == DIRECTIVES:
        state = state_file.read(root)
        kept = list(state.get("kept", [])) if isinstance(state, dict) and isinstance(state.get("kept"), list) else []
        try:
            reason = loop_judgment.lane_reason(root)
        except OSError, ValueError:
            return {"kept": kept, "lane_reason_state": "unavailable"}
        if reason is None:
            return {"kept": kept, "lane_reason_state": "none"}
        return {"kept": kept, "lane_reason_state": "ok", "lane_reason": {"text": reason["text"], "at": reason["at"]}}
    if op == RUNNING:
        result: dict[str, typing.Any] = {
            "running": state_file.is_running(root),
            "place": str(here := place.current()),
            "system": here.system,
        }
        state = state_file.read(root) or {}
        if isinstance(started := state.get("audit_started_at"), (float, int)):
            status = "failed"
            if (state.get("audit_succeeded_at") or 0) >= started:
                status = "success"
            elif (state.get("audit_last_failure_at") or 0) < started and (
                state.get("audit_launching") or state.get("audit_session")
            ):
                status = "running"
            result["audit"] = {"age": time.time() - started, "status": status, "places": list(state.get("audit_places") or {})}
        return result
    if op == STATUS:
        return {"status": _collect(float(args["at"]), args.get("previous"))}
    if op == REPOSITORIES:
        return {"repositories": _collect(None, None)["repositories"]}
    if op == TRANSCRIPT:
        before = args.get("before")
        limit = int(args["limit"])
        if not 1 <= limit <= process_loop_transcript.MAX_PAGE_LIMIT:
            raise ValueError(f"limitは1から{process_loop_transcript.MAX_PAGE_LIMIT}まで: {limit}")
        page = process_loop_transcript.read_page(
            root,
            before=None if before is None else process_loop_transcript.Cursor.parse(str(before)),
            limit=limit,
            claude_home=host_homes.claude_config_dir(),
            codex_home=host_homes.codex_home(),
            after=_position(args.get("after")),
        )
        return {
            "events": page.events,
            "before": None if page.before is None else str(page.before),
            "running": state_file.is_running(root),
        }
    raise ValueError(f"process-loopの操作ではない: {op}")


def _position(value: object) -> tuple[int, int, int] | None:
    match value:
        case [int(generation), int(offset), int(ordinal)]:
            return generation, offset, ordinal
    return None


def _collect(at: float | None, previous: object) -> dict[str, typing.Any]:
    atk = shutil.which("atk")
    if atk is None:
        raise OSError("ヘルパーのホストのPATHにatkが無いため、process-loopの集計を読めない")
    command = [atk, "wi", "process-loop", "status", "--json"]
    if at is not None:
        command += ["--at", str(at)]
    if previous is not None:
        command += ["--previous", str(int(typing.cast(int, previous)))]

    def run(*extra: str) -> subprocess.CompletedProcess[str]:
        return run_with_timeout([*command, *extra], capture_output=True, timeout=STATUS_SECONDS, text=True, encoding="utf-8")

    result = run("--local")
    if result.returncode == _USAGE_ERROR:
        result = run()
    if result.returncode != 0:
        raise OSError(f"atk wi process-loop status --jsonが終了コード{result.returncode}で失敗: {result.stderr.strip()[-500:]}")
    data = json.loads(result.stdout)
    if not isinstance(data, dict):
        raise ValueError("atk wi process-loop status --jsonの出力がオブジェクトではない")
    return data
