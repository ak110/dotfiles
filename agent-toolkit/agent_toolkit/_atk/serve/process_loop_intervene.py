"""process-loop画面から、スーパーバイザーの動くホストで`agent-toolkit:intervene`を`atk run-skill`で起動する。

`intervene`はスーパーバイザーの記録を読むため、記録のあるホスト（スーパーバイザーの動くホスト）で起動する。
serveのホストで動いていればserveが直接起動し、SSH先で動いていれば`process_loop_remote`と同じ常駐接続で
そのホストのセッション画面のヘルパーに起動させる。ヘルパーは標準ライブラリと接続元が用意する依存だけで動くため、
本モジュールも重い依存をimportしない。

起動した`atk run-skill`は画面の要求から切り離したプロセスとして動き、serveの要求やヘルパーの接続が終わっても続く。
完了の報告は`atk run-skill`の既存の仕組み（報告用UWI）で届き、多重起動の扱いも`atk run-skill`に従う。
依頼文はシェルを通さず、起動の引数の1要素として渡す。  pyfltr: allow-comment
"""

from __future__ import annotations

import asyncio
import json
import pathlib
import subprocess
import sys
import tempfile
import typing
from collections.abc import Callable, Mapping

from agent_toolkit._atk.loop import orchestrator_identity, state_file
from agent_toolkit._atk.serve import read_thread
lazy from agent_toolkit._common import native_launch, windows_job
lazy from agent_toolkit._common.diagnostic_redaction import redact_secrets
lazy from agent_toolkit._common.process_tree import run_with_timeout

if typing.TYPE_CHECKING:
    import quart

    from agent_toolkit._atk.serve.sessions_models import SessionsContext

SKILL = "agent-toolkit:intervene"
TARGETS = "process-loop-intervene-targets"
LAUNCH = "process-loop-intervene"
OPS = frozenset({TARGETS, LAUNCH})
MAX_TEXT_CHARS = 8000
ACCEPT_SECONDS = 3.0
"""起動の直後に失敗したかを確かめる時間。多重起動などの拒否は起動直後に終了コードで分かる。  pyfltr: allow-comment"""
TARGETS_SECONDS = 25.0
"""起動するホストの`atk config repos list --json`を待つ上限。

常駐接続の操作の上限（30秒）より短くする。  pyfltr: allow-comment
"""
_PLUGIN_ROOT = pathlib.Path(__file__).resolve().parents[3]


class LaunchError(Exception):
    """起動を受け付けなかった理由。画面へそのまま示す。  pyfltr: allow-comment"""


class OutdatedHelperError(LaunchError):
    """相手のヘルパーが、この操作を知らない古い版である。  pyfltr: allow-comment"""


def atk_command(*arguments: str) -> list[str]:
    """このモジュールと同じ配布物の`atk`を起動する引数。

    Windowsの`atk.cmd`はcmd.exeが引数を解釈し直すため、ランチャーの実行ファイルを直接起動し、
    依頼文を1引数のまま渡す。  pyfltr: allow-comment
    """
    script = _PLUGIN_ROOT / "agent_toolkit" / "atk.py"
    return native_launch.launch_tool_command(_PLUGIN_ROOT, "--prepare-if-missing", str(script), *arguments)


def targets() -> list[dict[str, str]]:
    """このホストで`process_loop`が有効で作業ツリーのパスを持つ登録を、リポジトリの昇順に返す。  pyfltr: allow-comment"""
    result = run_with_timeout(
        atk_command("config", "repos", "list", "--json"),
        capture_output=True,
        timeout=TARGETS_SECONDS,
        text=True,
        encoding="utf-8",
        stdin=subprocess.DEVNULL,
    )
    if result.returncode != 0:
        raise OSError(f"atk config repos list --jsonが終了コード{result.returncode}で失敗: {result.stderr.strip()[-500:]}")
    data = json.loads(result.stdout)
    if not isinstance(data, dict):
        raise ValueError("atk config repos list --jsonの出力がオブジェクトではない")
    rows = []
    for repo, entry in sorted(data.items()):
        if not isinstance(entry, dict) or entry.get("process_loop") is not True:
            continue
        path = entry.get("path")
        if not isinstance(path, str) or not path:
            continue
        short = entry.get("short_name")
        rows.append({"repo": repo, "short_name": short.strip() if isinstance(short, str) else "", "path": path})
    return rows


def launch(path: str, text: str) -> dict[str, typing.Any]:
    """`atk run-skill --target-repo <path> --args <text> agent-toolkit:intervene`を切り離して起動する。

    `path`は`targets`が返す登録のパスに限り、画面の値で任意のディレクトリを対象にさせない。  pyfltr: allow-comment
    """
    if not text.strip():
        raise LaunchError("依頼文が空です")
    if len(text) > MAX_TEXT_CHARS:
        raise LaunchError(f"依頼文が長すぎます（{MAX_TEXT_CHARS}文字まで）")
    if path not in {row["path"] for row in targets()}:
        raise LaunchError("対象リポジトリが、起動するホストのprocess-loopの対象に登録されていません")
    if not pathlib.Path(path).is_dir():
        raise LaunchError(f"対象リポジトリの作業ツリーがありません: {path}")
    command = atk_command("run-skill", "--target-repo", path, "--args", text, SKILL)
    with tempfile.TemporaryFile() as output:
        try:
            process = windows_job.start_independent_process(
                command,
                windows=sys.platform == "win32",
                cwd=path,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=output,
            )
        except OSError as error:
            raise LaunchError(f"atk run-skillを起動できません: {error}") from error
        try:
            code = process.wait(timeout=ACCEPT_SECONDS)
        except subprocess.TimeoutExpired:
            return {"pid": process.pid}
        if code == 0:
            return {"pid": process.pid}
        output.seek(0)
        detail = redact_secrets(output.read().decode("utf-8", errors="replace").strip()[-800:])
        raise LaunchError(f"atk run-skillが終了コード{code}で終了しました: {detail}")


def payload(op: str, args: Mapping[str, typing.Any]) -> dict[str, typing.Any]:
    """ヘルパーのホストで`op`を実行した応答を返す。起動の拒否は`launch_error`で返す。  pyfltr: allow-comment"""
    if op == TARGETS:
        return {"targets": targets()}
    if op == LAUNCH:
        try:
            return {"accepted": launch(str(args.get("path", "")), str(args.get("text", "")))}
        except LaunchError as error:
            return {"launch_error": str(error)}
    raise ValueError(f"介入の操作ではない: {op}")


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


def register(
    app: quart.Quart,
    context: SessionsContext,
    directory: Callable[[], pathlib.Path] = orchestrator_identity.supervisor_directory,
) -> None:
    # SSH先のヘルパーは起動と対象の取得だけを使い、quartを持たない。画面の経路の部品は登録のときに読む。  pyfltr: allow-comment
    import quart

    from agent_toolkit._atk.serve import process_loop_remote
    from agent_toolkit._atk.serve.shell_routes import json_no_store

    async def _places() -> tuple[process_loop_remote.RunningPlace, ...]:
        local = await read_thread.run(state_file.is_running, directory())
        return await process_loop_remote.running_places(context, local)

    @app.get("/api/process-loop/intervene")
    async def intervene_targets() -> quart.Response:
        places = await _places()
        host = process_loop_remote.select(places, quart.request.args.get("place"))
        if not places:
            return json_no_store({"running": False, "host": None, "targets": [], "error": None})
        try:
            rows = await read_thread.run(targets) if host is None else (await request(context, host, TARGETS, {}))["targets"]
        except Exception as error:  # noqa: BLE001  # HTTP境界。取得の失敗を画面の理由へ変換する
            return json_no_store(
                {"running": True, "host": host, "targets": [], "error": f"対象リポジトリを取得できません: {error}"}
            )
        return json_no_store({"running": True, "host": host, "targets": rows, "error": None})

    @app.post("/api/process-loop/intervene")
    async def intervene_launch() -> tuple[dict[str, typing.Any], int]:
        # pyfltr: allow-comment 他の書き込みAPIと同じく、別のサイトからの要求とJSON以外の本文を受け付けない。
        if quart.request.headers.get("Sec-Fetch-Site") in ("cross-site", "same-site"):
            return {"error": "別のサイトから起動できません"}, 403
        if not quart.request.is_json:
            return {"error": "JSONの本文で送ってください"}, 400
        data = await quart.request.get_json(silent=True)
        if (
            not isinstance(data, dict)
            or set(data) - {"place"} != {"path", "text"}
            or not all(isinstance(value, str) for value in data.values())
        ):
            return {"error": "path・text・placeを文字列で指定してください"}, 400
        places = await _places()
        if not places or ("place" in data and data["place"] not in {item.host for item in places}):
            return {"error": "スーパーバイザーが動いていないため起動できません"}, 409
        host = process_loop_remote.select(places, data.get("place"))
        try:
            if host is None:
                accepted = await asyncio.to_thread(launch, data["path"], data["text"])
            else:
                response = await request(context, host, LAUNCH, {"path": data["path"], "text": data["text"]})
                if "launch_error" in response:
                    raise LaunchError(str(response["launch_error"]))
                accepted = response["accepted"]
        except LaunchError as error:
            return {"error": str(error), "host": host}, 409
        except Exception as error:  # noqa: BLE001  # HTTP境界。起動の失敗を画面の理由へ変換する
            return {"error": f"起動できません: {error}", "host": host}, 502
        return {"accepted": True, "host": host, "pid": accepted.get("pid")}, 202
