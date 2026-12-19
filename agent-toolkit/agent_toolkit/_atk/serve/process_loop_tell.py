"""process-loop画面から、依頼文を`atk wi process-loop tell`と同じ伝言としてオーケストレーターへ送る。

伝言はprivate-notesの共有の受付へ書いてpushし、どのホストのスーパーバイザーも取得して届けるため、
スーパーバイザーの動くホストへ中継せず、serveのホストのprivate-notesへ直接書く。
`tell`のCLIを起動せず、CLIと同じ`tell_record`と`message_box`の部品で記録を作って保存する。
CLIが委譲先の会話からの実行を拒否する判定は、エージェントがユーザーの指示を装うのを防ぐもので、
画面の依頼文はユーザー自身の入力のため、この経路には当てない。  pyfltr: allow-comment
"""

from __future__ import annotations

import asyncio
import datetime
import pathlib
import subprocess
import typing

import quart

from agent_toolkit._atk.loop import message_box, tell_cli
from agent_toolkit._atk.serve import process_loop_intervene
from agent_toolkit._atk.serve.shell_routes import json_no_store

_IDENT_PREFIX = "msg-"


class TellError(Exception):
    """伝言を受け付けなかった理由。画面へそのまま示す。  pyfltr: allow-comment"""


def tell(private_notes: pathlib.Path, text: str, *, keep: bool, to: str | None = None) -> dict[str, typing.Any]:
    """依頼文をユーザーの指示の欄に入れ、送信の時刻を発話の時刻とした伝言を保存してpushする。  pyfltr: allow-comment"""
    if not text.strip():
        raise TellError("依頼文が空です")
    if len(text) > process_loop_intervene.MAX_TEXT_CHARS:
        raise TellError(f"依頼文が長すぎます（{process_loop_intervene.MAX_TEXT_CHARS}文字まで）")
    if not message_box.available(private_notes):
        raise TellError(f"private-notesのGitリポジトリがありません: {private_notes}")
    said_at = datetime.datetime.now().astimezone().isoformat()
    record = tell_cli.tell_record(text, said_at=said_at, keep=keep, to=to)
    if isinstance(record, str):
        raise TellError(record)
    posted = message_box.post(private_notes, record)
    return {
        "id": message_box.ident_of(posted.stem, record),
        "state": "undelivered",
        "pushed": posted.pushed,
        "has_remote": posted.has_remote,
    }


def release(private_notes: pathlib.Path, ident: str) -> dict[str, typing.Any]:
    """解除まで続けて守る指示を解除する伝言を保存してpushする。  pyfltr: allow-comment"""
    if not ident.startswith(_IDENT_PREFIX):
        raise TellError("伝言のIDではありません")
    if not message_box.available(private_notes):
        raise TellError(f"private-notesのGitリポジトリがありません: {private_notes}")
    record = tell_cli.tell_record(None, release=ident)
    if isinstance(record, str):
        raise TellError(record)
    posted = message_box.post(private_notes, record)
    return {
        "id": message_box.ident_of(posted.stem, record),
        "release": ident,
        "state": "undelivered",
        "pushed": posted.pushed,
        "has_remote": posted.has_remote,
    }


def status(private_notes: pathlib.Path, ident: str) -> dict[str, typing.Any] | None:
    """`tell --status`と同じく取得し直した受付で、伝言の配達の状態を返す。受付になければNone。  pyfltr: allow-comment"""
    seen = message_box.status(private_notes, ident)
    if seen.record is None:
        return None
    return {
        "id": ident,
        "state": "delivered" if seen.delivered else "withdrawn" if seen.marks else "undelivered",
        "places": [{"place": mark.where, "host": mark.host or None, "at": mark.at} for mark in seen.marks],
        "followers": seen.followers,
    }


def register(app: quart.Quart, private_notes: pathlib.Path) -> None:
    @app.post("/api/process-loop/tell")
    async def tell_post() -> tuple[dict[str, typing.Any], int]:
        # pyfltr: allow-comment 介入の会話を起動する要求と同じく、別のサイトからの要求とJSON以外の本文を受け付けない。
        if quart.request.headers.get("Sec-Fetch-Site") in ("cross-site", "same-site"):
            return {"error": "別のサイトから送れません"}, 403
        if not quart.request.is_json:
            return {"error": "JSONの本文で送ってください"}, 400
        data = await quart.request.get_json(silent=True)
        if (
            not isinstance(data, dict)
            or set(data) - {"to"} != {"text", "keep"}
            or not isinstance(data["text"], str)
            or not isinstance(data["keep"], bool)
            or not isinstance(data.get("to"), str | None)
        ):
            return {"error": "textを文字列、keepを真偽値、toを文字列で指定してください"}, 400
        try:
            sent = await asyncio.to_thread(tell, private_notes, data["text"], keep=data["keep"], to=data.get("to"))
        except TellError as error:
            return {"error": str(error)}, 409
        except Exception as error:  # noqa: BLE001  # HTTP境界。保存の失敗を画面の理由へ変換する
            return {"error": f"伝言を保存できません: {error}"}, 502
        return sent, 202

    @app.get("/api/process-loop/tell/<ident>")
    async def tell_status(ident: str) -> quart.Response | tuple[dict[str, typing.Any], int]:
        if not ident.startswith(_IDENT_PREFIX):
            return {"error": "伝言のIDではありません"}, 400
        try:
            row = await asyncio.to_thread(status, private_notes, ident)
        except (OSError, RuntimeError, subprocess.SubprocessError) as error:
            return {"error": f"private-notesを取得できません: {error}"}, 502
        if row is None:
            return {"error": f"伝言{ident}は共有の受付にありません"}, 404
        return json_no_store(row)

    @app.post("/api/process-loop/tell/<ident>/release")
    async def tell_release(ident: str) -> tuple[dict[str, typing.Any], int]:
        if quart.request.headers.get("Sec-Fetch-Site") in ("cross-site", "same-site"):
            return {"error": "別のサイトから送れません"}, 403
        if not ident.startswith(_IDENT_PREFIX):
            return {"error": "伝言のIDではありません"}, 400
        try:
            sent = await asyncio.to_thread(release, private_notes, ident)
        except TellError as error:
            return {"error": str(error)}, 409
        except Exception as error:  # noqa: BLE001  # HTTP境界。保存の失敗を画面の理由へ変換する
            return {"error": f"解除の伝言を保存できません: {error}"}, 502
        return sent, 202
