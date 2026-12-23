"""モデルを呼ばず、決めた時間だけ待って決めた結果を返す偽の`codex`。  pyfltr: allow-comment

`chaos_world.py`が隔離した環境のPATHの先頭に`codex`の名前で置き、管理サービスが実プロセスとして起動する。
標準ライブラリだけを使い、agent_toolkitを読み込まない。
本物と同じく、会話の記録（ロールアウト）を`CODEX_HOME`へ書く。落ちた担当を続けてよいかは、この記録で決まる。

依頼文に`CHAOS{...}`のJSONがあれば従う。最後の1つを使い、欄を省けば既定の値になる。

- `sleep`: turnを終えるまでの秒数（既定0.2）
- `result`: 結果の本文（既定`状態: completed`と`結果: ok`）
- `delta`: 1秒あたりに送る途中経過の数（既定0）

`CHAOS_LOG`のファイルへ、受けた操作、担当のID、PIDをJSON Linesで追記する。
`CHAOS{...}`がない依頼（オーケストレーターの起動など）は、`CHAOS_FAULTS`の`plan`のJSONに従う。
`CHAOS_FAULTS`のディレクトリに操作名（`/`は`-`）のファイルがある間、その操作を次のとおり乱す。

`CHAOS_FAULTS`に`end-<担当のID>`のファイルを置くと、その担当のturnはすぐ終わる。

- 本文が`fail`: エラーを返す
- 本文が`hang`: 応答しない
- 本文が`exit`: 応答せずに終わる
"""

import json
import os
import pathlib
import re
import signal
import sys
import threading
import time
import uuid

_WRITE = threading.Lock()
_WORKER = os.environ.get("AGENT_TOOLKIT_RUNNER_AGENT")
_CHAOS = re.compile(r"CHAOS(\{.*?\})")


def _record(event: str, **values: object) -> None:
    row = {"at": time.time(), "event": event, "worker": _WORKER, "pid": os.getpid(), **values}
    with open(os.environ["CHAOS_LOG"], "a", encoding="utf-8") as stream:
        stream.write(json.dumps(row, ensure_ascii=False) + "\n")


def _send(message: dict[str, object]) -> None:
    with _WRITE:
        sys.stdout.write(json.dumps(message, ensure_ascii=False) + "\n")
        sys.stdout.flush()


def _fault(method: str) -> str:
    try:
        return (pathlib.Path(os.environ["CHAOS_FAULTS"]) / method.replace("/", "-")).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _plan(text: str) -> dict[str, object]:
    found = _CHAOS.findall(text)
    if found:
        return json.loads(found[-1])
    return json.loads(_fault("plan") or "{}")


def _text(params: dict[str, object]) -> str:
    items = params.get("input")
    return "\n".join(str(item.get("text", "")) for item in items if isinstance(item, dict)) if isinstance(items, list) else ""


def _write_rollout(thread: str, kind: str, payload: dict[str, object]) -> None:
    sessions = pathlib.Path(os.environ["CODEX_HOME"]) / "sessions"
    path = next(sessions.glob(f"*/*/*/rollout-*-{thread}.jsonl"), None)
    if path is None:
        path = sessions / time.strftime("%Y/%m/%d") / f"rollout-{time.strftime('%Y-%m-%dT%H-%M-%S')}-{thread}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        _write_line(path, "session_meta", {"id": thread, "cwd": os.getcwd(), "model_provider": "openai"})
    _write_line(path, kind, payload)


def _write_line(path: pathlib.Path, kind: str, payload: dict[str, object]) -> None:
    row = {"timestamp": time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime()), "type": kind, "payload": payload}
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(row, ensure_ascii=False) + "\n")


def _inner_mcp(params: dict[str, object]) -> object:
    """管理サービスが会話の中のMCPへ指定した環境変数。本物の`codex`はこれを足して起動する。  pyfltr: allow-comment"""
    config = params.get("config")
    servers = config.get("mcp_servers") if isinstance(config, dict) else None
    server = servers.get("agents_server") if isinstance(servers, dict) else None
    return server.get("env") if isinstance(server, dict) else None


class _Server:
    def __init__(self) -> None:
        self.active: dict[str, threading.Event] = {}
        self.turns: dict[str, list[dict[str, object]]] = {}

    def handle(self, ident: object, method: str, params: dict[str, object]) -> None:
        thread = str(params.get("threadId", ""))
        _record(method, thread=thread)
        match _fault(method):
            case "fail":
                _send({"id": ident, "error": {"code": -32603, "message": f"chaos: {method}"}})
                return
            case "hang":
                return
            case "exit":
                os._exit(1)
            case _:
                pass
        match method:
            case "initialize":
                result: dict[str, object] = {"userAgent": "codex-chaos"}
            case "account/read":
                result = {
                    "account": {"type": "chatgpt", "email": "chaos@example.invalid", "planType": "pro"},
                    "workspaceRouting": {"chatgptAccountId": "chaos"},
                }
            case "account/rateLimits/read":
                window = {"usedPercent": 1, "windowDurationMins": 10080, "resetsAt": int(time.time()) + 6 * 86400}
                cap = {"limit": "0", "unit": "credit", "used": "0", "remainingPercent": 0, "resetsAt": window["resetsAt"]}
                bucket = {"limitId": "codex", "planType": "pro", "primary": window, "individualLimit": cap}
                result = {"accountId": "chaos", "ordinaryUsageAllowed": True, "rateLimits": bucket}
            case "model/list":
                efforts = [{"reasoningEffort": "low", "description": "low"}]
                model = {"id": "chaos", "model": "chaos", "displayName": "chaos", "description": "chaos", "hidden": False}
                more = {"supportedReasoningEfforts": efforts, "defaultReasoningEffort": "low", "isDefault": True}
                result = {"data": [{**model, **more}], "nextCursor": None}
            case "config/read":
                result = {"config": {"mcp_servers": {}}}
            case "thread/start":
                thread = str(uuid.uuid4())
                _record("thread", thread=thread, cwd=params.get("cwd"))
                _record("mcp", thread=thread, env=_inner_mcp(params))
                result = {"thread": {"id": thread}, "modelProvider": "openai"}
            case "thread/resume":
                _record("mcp", thread=thread, env=_inner_mcp(params))
                result = {"thread": {"id": thread}, "modelProvider": params.get("modelProvider", "openai")}
            case "thread/read":
                result = {"thread": {"id": thread, "turns": self.turns.get(thread, [])}}
            case "thread/unsubscribe":
                result = {"status": "unsubscribed"}
            case "turn/start":
                self._turn(ident, thread, params)
                return
            case "turn/steer":
                _record("steer", thread=thread, text=_text(params))
                result = {"turnId": params.get("expectedTurnId")}
            case "turn/interrupt":
                _send({"id": ident, "result": {}})
                if stop := self.active.get(str(params.get("turnId"))):
                    stop.set()
                return
            case _:
                result = {}
        _send({"id": ident, "result": result})
        if method == "thread/unsubscribe":
            _send({"method": "thread/closed", "params": {"threadId": thread}})

    def _turn(self, ident: object, thread: str, params: dict[str, object]) -> None:
        text = _text(params)
        plan = _plan(text)
        turn = f"turn-{uuid.uuid4()}"
        stop = self.active[turn] = threading.Event()
        user = {
            "type": "userMessage",
            "id": f"user-{turn}",
            "clientId": params.get("clientUserMessageId"),
            "content": [{"type": "text", "text": text}],
        }
        record: dict[str, object] = {"id": turn, "status": "inProgress", "error": None, "items": [user]}
        self.turns.setdefault(thread, []).append(record)
        content = [{"type": "input_text", "text": text}]
        _write_rollout(thread, "response_item", {"type": "message", "role": "user", "content": content})
        _record("turn", thread=thread, turn=turn, text=text)
        _send({"id": ident, "result": {"turn": {"id": turn}}})
        _send({"method": "turn/started", "params": {"threadId": thread, "turn": {"id": turn}}})
        threading.Thread(target=self._finish, args=(thread, turn, record, user, plan, stop), daemon=True).start()

    def _finish(
        self,
        thread: str,
        turn: str,
        record: dict[str, object],
        user: dict[str, object],
        plan: dict[str, object],
        stop: threading.Event,
    ) -> None:
        deadline = time.monotonic() + float(str(plan.get("sleep", 0.2)))
        rate = float(str(plan.get("delta", 0)))
        released = pathlib.Path(os.environ["CHAOS_FAULTS"]) / f"end-{_WORKER}"
        while (remaining := deadline - time.monotonic()) > 0 and not stop.wait(min(remaining, 1 / rate if rate else 0.2)):
            if released.exists():
                released.unlink()
                break
            if rate:
                delta = {"threadId": thread, "turnId": turn, "itemId": f"message-{turn}", "delta": "あ"}
                _send({"method": "item/agentMessage/delta", "params": delta})
        text = str(plan.get("result", "状態: completed\n結果: ok"))
        answer = {"type": "agentMessage", "id": f"message-{turn}", "text": text}
        record["status"] = "interrupted" if stop.is_set() else "completed"
        record["items"] = [user] if stop.is_set() else [user, answer]
        _record("turn-end", thread=thread, turn=turn, status=record["status"])
        _send({"method": "turn/completed", "params": {"threadId": thread, "turn": record}})


def main() -> None:
    arguments = sys.argv[1:]
    if arguments[:2] == ["login", "status"]:
        print("Logged in using ChatGPT")
    elif arguments[:1] == ["--version"]:
        print("codex-cli 0.165.0")
    elif arguments[:1] == ["app-server"]:
        signal.signal(signal.SIGTERM, lambda *_arguments: os._exit(0))
        _record("server")
        server = _Server()
        for line in sys.stdin:
            if line.strip() and "id" in (message := json.loads(line)) and isinstance(method := message.get("method"), str):
                server.handle(message["id"], method, message.get("params") or {})
        _record("server-end")
    else:
        # プラグインの一覧などの照会には、何もない結果を返す。  pyfltr: allow-comment
        print(json.dumps({"marketplaces": [], "installed": []}))


if __name__ == "__main__":
    main()
