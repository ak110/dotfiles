"""process-loop画面の「介入・停止」の操作が共通に使う、`atk`の起動と常駐接続への送信。

別の場所の操作は、`process_loop_remote`と同じ常駐接続で、そのホストのセッション画面のヘルパーに実行させる。
ヘルパーは標準ライブラリと接続元が用意する依存だけで動くため、本モジュールも重い依存をimportしない。  pyfltr: allow-comment
"""

from __future__ import annotations

import pathlib
import typing

lazy from agent_toolkit._common import native_launch

if typing.TYPE_CHECKING:
    from agent_toolkit._atk.serve.sessions_models import SessionsContext

MAX_TEXT_CHARS = 8000
_PLUGIN_ROOT = pathlib.Path(__file__).resolve().parents[3]


class LaunchError(Exception):
    """操作を受け付けなかった理由。画面へそのまま示す。  pyfltr: allow-comment"""


class OutdatedHelperError(LaunchError):
    """相手のヘルパーが、この操作を知らない古い版である。  pyfltr: allow-comment"""


def atk_command(*arguments: str) -> list[str]:
    """このモジュールと同じ配布物の`atk`を起動する引数。

    Windowsの`atk.cmd`はcmd.exeが引数を解釈し直すため、ランチャーの実行ファイルを直接起動し、
    引数を1つずつのまま渡す。  pyfltr: allow-comment
    """
    script = _PLUGIN_ROOT / "agent_toolkit" / "atk.py"
    return native_launch.launch_tool_command(_PLUGIN_ROOT, "--prepare-if-missing", str(script), *arguments)


async def request(context: SessionsContext, host: str, op: str, args: dict[str, typing.Any]) -> dict[str, typing.Any]:
    """常駐接続だけで送る。依頼文をSSH先のシェルが解釈する単発SSHの引数へ載せない。  pyfltr: allow-comment"""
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
