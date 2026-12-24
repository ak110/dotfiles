from __future__ import annotations

import json
import pathlib
from collections.abc import Mapping

from agent_toolkit._common import atomic_file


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
    try:
        return response_path.read_text(encoding="utf-8"), None
    except FileNotFoundError:
        return None, None
    except PermissionError as error:
        if error.filename is None:
            error.filename = str(response_path)
        return None, error


def denial_detail(response_path: pathlib.Path, denial: PermissionError | None) -> str:
    if denial is None:
        return ""
    return f"（応答ファイル{denial.filename or response_path}を読めなかった。最後のOSエラー: {denial}）"
