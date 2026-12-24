"""process-loop画面から、公開担当の場所でGLATasksの取り込みを始める。  pyfltr: allow-comment

その場所の`atk wi process-loop glatasks`を起動し、件数の照会・判定・記録はCLIに任せる。
別の場所は、終了待ちの操作と同じ経路で動かす。
ヘルパーは標準ライブラリと接続元が用意する依存だけで動くため、本モジュールも重い依存をimportしない。
"""

from __future__ import annotations

import asyncio
import subprocess
import typing

from agent_toolkit._atk.serve import process_loop_drain, process_loop_intervene, read_thread

if typing.TYPE_CHECKING:
    import quart

    from agent_toolkit._atk.serve.sessions_models import SessionsContext

OP = "process-loop-glatasks"


def execute() -> str:
    """この場所で始め、CLIの報告を返す。  pyfltr: allow-comment"""
    try:
        report = process_loop_drain.run_cli("wi", "process-loop", "glatasks")
    except process_loop_intervene.LaunchError as error:
        # CLIの行の標識は外し、理由と次の操作を1つの文にする。  # pyfltr: allow-comment
        lines = str(error).splitlines()
        reason = "。".join(line.removeprefix("失敗: ").removeprefix("次の操作: ").rstrip("。") for line in lines)
        raise process_loop_intervene.LaunchError(reason) from error
    except subprocess.TimeoutExpired as error:
        raise process_loop_intervene.LaunchError(
            "GLATasksの照会が終わらず打ち切りました。GLATasksへの接続を確かめてから、もう一度押してください"
        ) from error
    return report.removeprefix("成功: ")


def payload() -> dict[str, typing.Any]:
    """ヘルパーのホストで実行した応答を返す。CLIの拒否は`glatasks_error`で返す。  pyfltr: allow-comment"""
    try:
        return {"message": execute()}
    except process_loop_intervene.LaunchError as error:
        return {"glatasks_error": str(error)}


async def _run(context: SessionsContext) -> str:
    # SSH先のヘルパーにはpydanticがなく、設定の読み込みを伴う2つはserveだけが使う。  # pyfltr: allow-comment
    from agent_toolkit._atk.loop_state import publication_scope
    from agent_toolkit._atk.serve import process_loop_remote

    if await read_thread.run(publication_scope.publishing_place):
        return await asyncio.to_thread(execute)
    owner = await read_thread.run(publication_scope.publishing_owner)
    assert owner is not None, "公開担当の記録がなければ、この場所が担う"
    name = f"{owner.user}@{owner.host}"
    places = await process_loop_remote.running_places(context, False)
    host = next((item.host for item in places if item.place == name and item.system in (None, owner.system)), None)
    if host is None:
        raise process_loop_intervene.LaunchError(
            f"公開担当の場所（{owner}）のprocess-loopが止まっているか、この画面から接続できません。"
            "その場所の起動と接続を確かめてから、もう一度押してください"
        )
    response = await process_loop_intervene.request(context, host, OP, {})
    if "glatasks_error" in response:
        raise process_loop_intervene.LaunchError(str(response["glatasks_error"]))
    return str(response["message"])


def register(app: quart.Quart, context: SessionsContext) -> None:
    # SSH先のヘルパーは`payload`だけを使い、quartを持たない。  # pyfltr: allow-comment
    import quart

    @app.post("/api/process-loop/glatasks")
    async def start_glatasks() -> tuple[dict[str, typing.Any], int]:
        if quart.request.headers.get("Sec-Fetch-Site") in ("cross-site", "same-site"):
            return {"error": "別のサイトから操作できません"}, 403
        if not quart.request.is_json:
            return {"error": "JSONの本文で送ってください"}, 400
        try:
            return {"message": await _run(context)}, 200
        except process_loop_intervene.LaunchError as error:
            return {"error": str(error)}, 409
        except Exception as error:  # noqa: BLE001  # HTTP境界。操作の失敗を画面の理由へ変換する
            return {"error": f"操作できません: {error}"}, 502
