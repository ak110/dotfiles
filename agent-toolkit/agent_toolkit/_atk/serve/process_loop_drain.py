from __future__ import annotations

import asyncio
import os
import pathlib
import subprocess
import typing
from collections.abc import Callable, Mapping

from agent_toolkit._atk.loop_state import orchestrator_identity, state_file
from agent_toolkit._atk.serve import process_loop_intervene, read_thread
from agent_toolkit._common import delegated_session
lazy from agent_toolkit._common.diagnostic_redaction import redact_secrets
lazy from agent_toolkit._common.process_tree import run_with_timeout

if typing.TYPE_CHECKING:
    import quart

    from agent_toolkit._atk.serve.sessions_models import SessionsContext

OP = "process-loop-drain"
_OPTIONS = {"drain": "--drain", "resume": "--resume"}
_SECONDS = 50.0
_CALLER_ENVS = frozenset(
    {
        *delegated_session.CURRENT_CONVERSATION_ENVS,
        delegated_session.DELEGATED_SESSION_ENV,
        delegated_session.OWNER_SESSION_ENV,
        delegated_session.RERUN_CALLER,
    }
)


def run_cli(*arguments: str) -> str:
    result = run_with_timeout(
        process_loop_intervene.atk_command(*arguments),
        capture_output=True,
        timeout=_SECONDS,
        text=True,
        encoding="utf-8",
        stdin=subprocess.DEVNULL,
        env={key: value for key, value in os.environ.items() if key not in _CALLER_ENVS},
    )
    if result.returncode != 0:
        detail = redact_secrets(result.stderr.strip()[-800:]).removeprefix("失敗: ") or f"終了コード{result.returncode}"
        raise process_loop_intervene.LaunchError(detail)
    return result.stdout.strip()


def execute(action: str) -> str:
    return run_cli("wi", "process-loop", "stop", _OPTIONS[action])


def payload(args: Mapping[str, typing.Any]) -> dict[str, typing.Any]:
    action = args.get("action")
    if action not in _OPTIONS:
        raise ValueError(f"終了待ちの操作ではない: {action}")
    try:
        return {"message": execute(action)}
    except process_loop_intervene.LaunchError as error:
        return {"drain_error": str(error)}


def register(
    app: quart.Quart,
    context: SessionsContext,
    directory: Callable[[], pathlib.Path] = orchestrator_identity.supervisor_directory,
) -> None:
    import quart

    from agent_toolkit._atk.serve import process_loop_remote, retained

    @app.post("/api/process-loop/drain")
    async def change_drain() -> tuple[dict[str, typing.Any], int]:
        if not quart.request.is_json:
            return {"error": "JSONの本文で送ってください"}, 400
        data = await quart.request.get_json(silent=True)
        if (
            not isinstance(data, dict)
            or set(data) != {"place", "action"}
            or not all(isinstance(value, str) for value in data.values())
            or data["action"] not in _OPTIONS
        ):
            return {"error": "placeと、drainかresumeのactionを文字列で指定してください"}, 400
        host, action = data["place"], data["action"]
        local = await read_thread.run(state_file.is_running, directory())
        places = await process_loop_remote.running_places(context, local)
        if host not in {item.host for item in places}:
            return {"error": "この場所のスーパーバイザーが動いていないか、応答しないため操作できません"}, 409
        try:
            if not host:
                message = await asyncio.to_thread(execute, action)
            else:
                response = await process_loop_intervene.request(context, host, OP, {"action": action})
                if "drain_error" in response:
                    raise process_loop_intervene.LaunchError(str(response["drain_error"]))
                message = str(response["message"])
        except process_loop_intervene.LaunchError as error:
            return {"error": str(error)}, 409
        except Exception as error:  # noqa: BLE001  # HTTP境界。操作の失敗を画面の理由へ変換する
            return {"error": f"操作できません: {error}"}, 502
        retained.for_app(app).request("loop-status", host)
        return {"message": message}, 200
