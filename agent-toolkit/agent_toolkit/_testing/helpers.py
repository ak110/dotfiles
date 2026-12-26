"""フィクスチャは`conftest.py`に置き、テストからインポートして使うヘルパーは本ファイルへ置く（リポジトリ内に`conftest.py`が複数あ
るとモジュール名が衝突し、型チェッカーがインポート元を一意に解決できないため）。 pyfltr: allow-comment(外部制約)
"""

import json
import pathlib
import re
import subprocess
import time
from typing import Any

import pytest

from agent_toolkit._common import message_format as _message_format
from agent_toolkit._common.session_state import state_path

SESSION_STATE_FILENAME_TEMPLATE = "claude-agent-toolkit-{session_id}.json"

_AUTO = _message_format.AUTO_INSERTED_ELEMENT
_DELIVERY_TAG_PATTERN = re.compile(
    rf"\A<{_AUTO}"
    r'(?=[^>]*\ssource="agents-server")'
    r'(?=[^>]*\skind="delivery")[^>]*>\n'
    rf"(?P<body>.*)\n</{_AUTO}>\Z",
    re.DOTALL,
)
_AUTO_OPENING_PATTERN = re.compile(rf'<{_AUTO}(?P<attributes>(?:\s+[a-z][a-z-]*="[^"]*")*)>')
_AUTO_ATTRIBUTE_PATTERN = re.compile(r'\s+([a-z][a-z-]*)="([^"]*)"')
_RESOURCE_PREFIX_PATTERN = re.compile(
    rf'\A<{_AUTO}(?=[^>]*\ssource="agent-toolkit")(?=[^>]*\skind="(?:plugin-resources|resumed-turn)")[^>]*>\n'
    rf".*?\n</{_AUTO}>\n\n(?P<delivery>.*)\Z",
    re.DOTALL,
)


def start_timeout_when_ready(monkeypatch: pytest.MonkeyPatch, ready: pathlib.Path) -> None:
    communicate = subprocess.Popen.communicate

    def wait_ready(process: subprocess.Popen[Any], input: Any = None, timeout: float | None = None) -> tuple[Any, Any]:  # noqa: A002  # 標準の引数名とそろえる
        while not ready.exists() and process.poll() is None:
            time.sleep(0.01)
        return communicate(process, input, timeout=timeout)

    monkeypatch.setattr(subprocess.Popen, "communicate", wait_ready)


def read_published(path: pathlib.Path) -> str | None:
    """Windowsでは置換した直後の名前を、置換したプロセスが閉じるまで開けない（PermissionError）。
    pyfltr: allow-comment(外部制約)
    """
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError, PermissionError:
        return None


def auto_message_opening_attributes(text: str) -> dict[str, str]:
    opening = _AUTO_OPENING_PATTERN.search(text)
    assert opening is not None, text
    pairs = _AUTO_ATTRIBUTE_PATTERN.findall(opening["attributes"])
    attributes = dict(pairs)
    assert len(attributes) == len(pairs), text
    return attributes


def delivery_payload(delivered: str) -> str:
    while resources := _RESOURCE_PREFIX_PATTERN.fullmatch(delivered):
        delivered = resources["delivery"]
    matched = _DELIVERY_TAG_PATTERN.fullmatch(delivered)
    assert matched is not None, delivered
    return matched["body"]


def _read_state(state_dir: pathlib.Path, session_id: str) -> dict:
    del state_dir
    path = state_path(session_id)
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def _write_transcript(directory: pathlib.Path, entries: list[dict]) -> pathlib.Path:
    transcript = directory / "transcript.jsonl"
    transcript.write_text(
        "\n".join(json.dumps(entry, ensure_ascii=False) for entry in entries) + "\n",
        encoding="utf-8",
    )
    return transcript


def repl_send_to_user_entries(call: str, args: dict, *, ok: bool) -> list[dict]:
    """Claude CodeのREPLからMCPのsend_to_userを呼んだ実記録の構造を再現する。

    応答は別IDのPollの結果と、同じIDの仮想tool_resultのエントリーのtoolUseResultにだけ現れる。
    pyfltr: allow-comment(外部制約)
    """
    response = json.dumps({"id": "x", "ok": ok, "reason": "理由"})
    return [
        {
            "type": "assistant",
            "message": {
                "content": [{"type": "tool_use", "id": "repl-call", "name": "REPL", "input": {"code": "await send({})"}}]
            },
        },
        {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "poll-call", "name": "Poll", "input": {}}]}},
        {
            "type": "user",
            "message": {
                "content": [
                    {"type": "tool_result", "tool_use_id": "repl-call", "content": "(dispatched #3)", "is_error": False}
                ]
            },
        },
        {
            "type": "user",
            "message": {
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "poll-call",
                        "content": f"<event><result>{response}</result></event>",
                    }
                ]
            },
        },
        {
            "type": "assistant",
            "isVirtual": True,
            "message": {
                "content": [
                    {
                        "type": "tool_use",
                        "id": call,
                        "name": "mcp__plugin_agent-toolkit_agents_server__send_to_user",
                        "input": args,
                    }
                ]
            },
        },
        {
            "type": "user",
            "isVirtual": True,
            "turnCompanion": True,
            "message": {"content": [{"type": "tool_result", "tool_use_id": call, "content": "", "is_error": False}]},
            "toolUseResult": response,
        },
    ]
