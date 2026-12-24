"""利用上限に達したCodexの担当の終わり方を、実際の`codex app-server`とloopbackの擬似APIで確かめる。

ほかの試験はCodexの応答を偽物で作るため、Codex CLIがHTTP 429を`usageLimitExceeded`へ分類しなくなっても、
会話の接続先を替える`thread/resume`を拒否しても失敗しない（後者は2026年12月に、この試験で見つかった）。
動かす時機は`.claude/skills/develop-dotfiles/references/verification.md`「変更範囲の検証の値」の表が定める。CIでは動かない。
`codex`がない環境と、ツール呼び出しのコマンドが動かないWindowsではskipする。
モデルを呼ばず、課金も利用枠の消費も起きない。  pyfltr: allow-comment
"""

import http.server
import json
import pathlib
import shutil
import sys
import threading
from typing import Any

import pytest

from agent_toolkit._agents_server import manager as server_manager
from agent_toolkit._agents_server import mcp_tools
from agent_toolkit._atk import config as _atk_config
from agent_toolkit._testing import isolation, manager_conversation

_PRIMARY_PROVIDER = "pseudo_primary"
_FALLBACK_PROVIDER = "pseudo_fallback"
_PSEUDO_API_KEY_ENV = "AGENT_TOOLKIT_TEST_PSEUDO_API_KEY"
_TASK_MARKER = "USAGE_LIMIT_TASK"
_PARTIAL_RESPONSE = "PARTIAL_RESPONSE"
_TOOL_CALL_ID = "call_usage_limit"

_TOOL_OUTPUT = "USAGE_LIMIT_TOOL_OUTPUT"
_TOOL_COMMAND = "printf 'USAGE_LIMIT_%s' TOOL_OUTPUT"


class _PseudoResponsesApi:
    """loopbackだけで待ち受け、受けた`/responses`要求の本文を接続先ごとに記録するResponses API互換の擬似API。

    最初の要求へツール呼び出しを返し、その実行結果を含む要求へ利用上限のHTTP 429を返す。
    応答の形はCodex CLI 0.162.1が解釈するResponses APIのSSEイベント
    （`response.created`・`response.output_item.done`・`response.completed`）と、
    同版が`usageLimitExceeded`へ分類する429本文（`error.type`が`usage_limit_reached`）に合わせる。  pyfltr: allow-comment
    """

    def __init__(self) -> None:
        self.requests: list[tuple[str, dict[str, Any]]] = []
        self._lock = threading.Lock()
        api = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802 -- BaseHTTPRequestHandlerが呼ぶ名前
                parts = self.path.strip("/").split("/")
                if len(parts) != 3 or parts[1:] != ["v1", "responses"]:
                    self.send_error(404)
                    return
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
                api.record(parts[0], body)
                if _has_item(body, "function_call_output"):
                    payload = json.dumps(
                        {"error": {"type": "usage_limit_reached", "message": "The usage limit has been reached"}}
                    ).encode()
                    self.send_response(429)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                output = [_assistant_message(_PARTIAL_RESPONSE), _tool_call(body)]
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                events = [
                    {"type": "response.created", "response": {"id": "resp_usage_limit"}},
                    *({"type": "response.output_item.done", "item": item} for item in output),
                    {
                        "type": "response.completed",
                        "response": {
                            "id": "resp_usage_limit",
                            "usage": {
                                "input_tokens": 0,
                                "input_tokens_details": None,
                                "output_tokens": 0,
                                "output_tokens_details": None,
                                "total_tokens": 0,
                            },
                        },
                    },
                ]
                for event in events:
                    self.wfile.write(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode())
                self.wfile.flush()

            def log_message(self, *args: Any, **kwargs: Any) -> None:
                del args, kwargs

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def base_url(self, provider: str) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}/{provider}/v1"

    def record(self, provider: str, body: dict[str, Any]) -> None:
        with self._lock:
            self.requests.append((provider, body))

    def bodies(self, provider: str) -> list[dict[str, Any]]:
        with self._lock:
            return [body for name, body in self.requests if name == provider]

    def __enter__(self) -> _PseudoResponsesApi:
        self._thread.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._thread.join()


def _has_item(body: dict[str, Any], item_type: str) -> bool:
    return any(item.get("type") == item_type for item in body.get("input", []))


def _assistant_message(text: str) -> dict[str, Any]:
    return {
        "type": "message",
        "role": "assistant",
        "id": f"msg_{text.lower()}",
        "content": [{"type": "output_text", "text": text, "annotations": []}],
    }


def _tool_call(body: dict[str, Any]) -> dict[str, Any]:
    names = {tool.get("name") for tool in body.get("tools", [])}
    if "exec_command" in names:
        name, arguments = "exec_command", {"cmd": _TOOL_COMMAND}
    elif "shell_command" in names:
        name, arguments = "shell_command", {"command": _TOOL_COMMAND}
    else:
        name, arguments = "shell", {"command": ["bash", "-lc", _TOOL_COMMAND]}
    return {"type": "function_call", "name": name, "arguments": json.dumps(arguments), "call_id": _TOOL_CALL_ID}


@pytest.mark.skipif(sys.platform == "win32", reason="ツール呼び出しのコマンドにPOSIXのシェルが要る")
@pytest.mark.asyncio
@pytest.mark.timeout(60)
@pytest.mark.usefixtures("share_mise_storage")
async def test_usage_limit_hands_off_when_codex_refuses_another_provider(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """作業の途中で利用上限に達し、接続先を替えられない会話は、途中の応答を残し、引き継ぎを案内して終える。

    Codexが接続先の変更を受け入れる版に変われば、`fallback`へ要求が届いて失敗する。その時は切替の記述と期待値を見直す。
    pyfltr: allow-comment
    """
    monkeypatch.setenv("PATH", isolation.build_host_environ()["PATH"])
    if shutil.which("codex") is None:
        pytest.skip("codexコマンドが導入されていません")
    codex_home = tmp_path / "codex-home"
    codex_home.mkdir()
    work = tmp_path / "work"
    work.mkdir()
    with _PseudoResponsesApi() as api:
        providers = "".join(
            f"""
[model_providers.{name}]
name = "{name}"
base_url = "{api.base_url(name)}"
wire_api = "responses"
env_key = "{_PSEUDO_API_KEY_ENV}"
requires_openai_auth = false
request_max_retries = 0
stream_max_retries = 0
"""
            for name in (_PRIMARY_PROVIDER, _FALLBACK_PROVIDER)
        )
        (codex_home / "config.toml").write_text(providers, encoding="utf-8")

        monkeypatch.setenv("CODEX_HOME", str(codex_home))
        monkeypatch.setenv(_PSEUDO_API_KEY_ENV, "pseudo-api-key")
        monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CODEX_CREDITS_PROVIDER", _PRIMARY_PROVIDER)
        monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CODEX_PAYG_PROVIDER", _FALLBACK_PROVIDER)
        monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CODEX_PAYG_WEEKLY_BUDGET_USD", "unlimited")
        monkeypatch.setattr(
            _atk_config, "parse_unresolved_model_candidates", lambda _model_type, **_kwargs: [("codex", "gpt-5.4", "low")]
        )
        async with server_manager.AgentsServerManager() as manager:
            manager_conversation.use(monkeypatch, manager)
            await mcp_tools.start(
                str(work),
                mode="delegate",
                prompt=f"{_TASK_MARKER}: シェルでコマンドを1回実行して結果を報告せよ。",
                model_type="chores_fast",
            )
            result = await manager_conversation.wait(manager)
            primary = api.bodies(_PRIMARY_PROVIDER)
            fallback = api.bodies(_FALLBACK_PROVIDER)

    assert primary and _has_item(primary[-1], "function_call_output"), api.requests
    assert _TOOL_OUTPUT in json.dumps(primary[-1]["input"], ensure_ascii=False), primary[-1]
    assert not fallback, fallback
    assert result["status"] == "failed", result
    assert result["error"]["codexErrorInfo"] == "usageLimitExceeded", result
    assert result["agent_message"] == _PARTIAL_RESPONSE and "handoff_from" in result["next_action"], result
