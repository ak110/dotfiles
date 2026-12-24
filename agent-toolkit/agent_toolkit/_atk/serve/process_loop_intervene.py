from __future__ import annotations

import pathlib
import typing

lazy from agent_toolkit._common import native_launch

if typing.TYPE_CHECKING:
    from agent_toolkit._atk.serve.sessions_models import SessionsContext

MAX_TEXT_CHARS = 8000
_PLUGIN_ROOT = pathlib.Path(__file__).resolve().parents[3]


class LaunchError(Exception):
    pass


class OutdatedHelperError(LaunchError):
    pass


def atk_command(*arguments: str) -> list[str]:
    """Windowsの`atk.cmd`はcmd.exeが引数を解釈し直すため、ランチャーの実行ファイルを直接起動し、引数を1つずつの
    まま渡す。 pyfltr: allow-comment(外部制約)
    """
    script = _PLUGIN_ROOT / "agent_toolkit" / "atk.py"
    return native_launch.launch_tool_command(_PLUGIN_ROOT, "--prepare-if-missing", str(script), *arguments)


async def request(context: SessionsContext, host: str, op: str, args: dict[str, typing.Any]) -> dict[str, typing.Any]:
    client = context.state.clients.get(host)
    if client is None or not client.is_connected():
        raise LaunchError(f"{host}への常駐接続がありません")
    response = await client.request(op, args)
    if not response.get("ok"):
        if str(response.get("error") or "").startswith("unknown op"):
            raise OutdatedHelperError(f"{host}のatkが古く、この操作を受け付けません。この場所の更新が要ります")
        raise LaunchError(
            f"{host}で失敗しました: {str(response.get('error') or response.get('read_failure_kind') or '')[:500]}"
        )
    return response
