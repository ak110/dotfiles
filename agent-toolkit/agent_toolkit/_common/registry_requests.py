from __future__ import annotations

import json
import pathlib
from collections.abc import Mapping

from agent_toolkit._common import atomic_file


# 時刻の刻みが粗いファイルシステム（ext3は1秒、Windowsは最大15.6ミリ秒）では、列挙の直後に同じ刻みの中で置かれたリクエストが
# 更新時刻を変えない。刻みより十分古い更新時刻の一覧だけを再利用し、それより新しい間は毎回列挙し直す。
# pyfltr: allow-comment 所有側は期限の直前に受理したリクエストへ期限の直後に結果を書くため、期限後もこの間は残す。
def write_request(path: pathlib.Path, packet: Mapping[str, object]) -> None:
    atomic_file.atomic_write(path, json.dumps({**packet, "request_id": path.stem}, ensure_ascii=False) + "\n")


def _result_path(request: pathlib.Path) -> pathlib.Path:
    return request.with_suffix(f"{request.suffix}-result")


def read_result(request: pathlib.Path, legacy_response: pathlib.Path) -> tuple[str | None, PermissionError | None]:
    denial = None
    for path in (request, _result_path(request)):
        text, current_denial = read_response(path)
        denial = current_denial or denial
        if text is not None:
            packet = json.loads(text)
            if isinstance(packet, dict) and packet.get("request_id") == request.stem and "result" in packet:
                return json.dumps(packet["result"], ensure_ascii=False), None
    response, legacy_denial = read_response(legacy_response)
    return response, legacy_denial or denial


def read_response(response_path: pathlib.Path) -> tuple[str | None, PermissionError | None]:
    """公開済みの応答を読み、本文と読取拒否を返す。

    応答がない間と読取拒否の間は本文が`None`になり、呼出側がリクエストの期限内で次の巡回に読み直す。
    一時的な共有拒否はこの再読で吸収される。期限まで拒否が続いた場合に原因を報告できるよう、拒否は呼出側へ返す。
    """
    try:
        return response_path.read_text(encoding="utf-8"), None
    except FileNotFoundError:
        return None, None
    except PermissionError as error:
        if error.filename is None:
            error.filename = str(response_path)
        return None, error


def denial_detail(response_path: pathlib.Path, denial: PermissionError | None) -> str:
    """期限まで応答を読めなかった理由の説明を返す。読取拒否がなければ空文字列を返す。"""
    if denial is None:
        return ""
    return f"（応答ファイル{denial.filename or response_path}を読めなかった。最後のOSエラー: {denial}）"
