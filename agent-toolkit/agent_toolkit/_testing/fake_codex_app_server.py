"""Codex App Serverの資源の持ち方を模すstdioのJSON-RPCサーバー。

試験から`python <本ファイル> <イベント記録のパス>`で起動する。agent_toolkitを読み込まず、標準ライブラリと`psutil`だけを使う。

実Codex（CLI 0.163.0）で観測した次の挙動を再現する。

- `thread/start`と未ロードのthreadの`thread/resume`は、thread用のstdio MCPサーバー役の子プロセスを`cwd`で起動する
- `thread/unsubscribe`は購読解除の応答と`thread/closed`の通知を返すが、MCPサーバー役の子プロセスを終了させない
- MCPサーバー役の子プロセスは標準入力を読まず、親のApp Serverが終了しても自ら終了しない

`turn/start`は応答と`turn/started`を送信し、試験側の解放通知の後に`turn/completed`を送る。
`model`が`fake-unavailable`のturnは、間隔を置かずに接続先の可用性を理由とする失敗として終わる。
起動したプロセスのPIDと起動時刻、受けた要求をイベント記録へJSON Linesで追記する。
試験はこの記録のPIDと起動時刻の組から、自身が起動させたプロセスだけを特定して生存を確かめる。
"""

import json
import os
import pathlib
import subprocess
import sys
import threading
import time
import uuid

import psutil

from agent_toolkit._agents_server import result_contract
from agent_toolkit._common import process_identity

UNAVAILABLE_MODEL = "fake-unavailable"
"""このモデルを指定したturnを、接続先の可用性を理由とする失敗として終える。"""

_MCP_SCRIPT = """
import pathlib, sys, time
release = pathlib.Path(sys.argv[1])
release.with_suffix('.ready').touch()
deadline = time.monotonic() + 120
while not release.exists():
    assert time.monotonic() < deadline, 'MCP子の解放上限'
    time.sleep(0.01)
"""

_WRITE_LOCK = threading.Lock()


class _Server:
    def __init__(self, log_path: pathlib.Path) -> None:
        self.log_path = log_path
        self.loaded: dict[str, int] = {}
        self.models: dict[str, str | None] = {}
        self.thread_count = 0
        self.turn_count = 0
        self.reply_turns: dict[str, list[dict[str, object]]] = {}
        self._pending: list[threading.Thread] = []
        self._workers: list[threading.Thread] = []
        self._stopped = threading.Event()

    def record(self, event: dict[str, object]) -> None:
        with self.log_path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({**event, "server": os.getpid()}, ensure_ascii=False) + "\n")

    @staticmethod
    def send(message: dict[str, object]) -> None:
        with _WRITE_LOCK:
            sys.stdout.write(json.dumps(message, ensure_ascii=False) + "\n")
            sys.stdout.flush()

    def load(self, thread_id: str, cwd: str) -> None:
        if thread_id in self.loaded:
            return

        release = self.log_path.with_name(f"{thread_id}.release")
        child = subprocess.Popen(  # noqa: S603  # 試験用の固定した引数だけで起動する
            [sys.executable, "-c", _MCP_SCRIPT, str(release)],
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        deadline = time.monotonic() + 30
        while not release.with_suffix(".ready").exists():
            assert child.poll() is None and time.monotonic() < deadline, "MCP子が準備へ到達しない"
            time.sleep(0.01)
        self.loaded[thread_id] = child.pid
        self.record(
            {
                "event": "mcp",
                "thread": thread_id,
                "pid": child.pid,
                "created": _created(child.pid),
                "start_id": process_identity.start_id(psutil.Process(child.pid)),
                "cwd": cwd,
            }
        )

    def handle(self, request_id: object, method: str, params: dict[str, object]) -> list[dict[str, object]]:
        if method == "initialize":
            self.send({"id": request_id, "result": {"userAgent": "fake-codex-app-server"}})
            return []
        if method == "thread/start":
            self.thread_count += 1
            # 実CodexはthreadにUUIDを割り当て、agents_serverは未保持のUUID以外の識別子を体系相違として拒否する。
            thread_id = str(uuid.uuid4())
            self.models[thread_id] = _text(params.get("model"))
            self.load(thread_id, str(params["cwd"]))
            self.record({"event": "thread/start", "thread": thread_id})
            self.send({"id": request_id, "result": {"thread": {"id": thread_id}, "modelProvider": "openai"}})
            return [{"method": "thread/started", "params": {"thread": {"id": thread_id}}}]
        if method == "thread/resume":
            thread_id = str(params["threadId"])
            self.models.setdefault(thread_id, _text(params.get("model")))
            self.load(thread_id, str(params["cwd"]))
            self.record({"event": "thread/resume", "thread": thread_id})
            self.send(
                {
                    "id": request_id,
                    "result": {"thread": {"id": thread_id}, "modelProvider": params.get("modelProvider", "openai")},
                }
            )
            return []
        if method == "thread/unsubscribe":
            thread_id = str(params["threadId"])
            self.record({"event": "thread/unsubscribe", "thread": thread_id})
            self.send({"id": request_id, "result": {"status": "unsubscribed"}})
            return [{"method": "thread/closed", "params": {"threadId": thread_id}}]
        if method == "turn/start":
            return self.start_turn(request_id, params)
        if method == "turn/interrupt":
            # 実Codexと同じく応答の後に中断したturnの終了を通知する。
            thread_id = str(params["threadId"])
            turn_id = str(params.get("turnId"))
            self.record({"event": "turn/interrupt", "thread": thread_id, "turn": turn_id})
            self.send({"id": request_id, "result": {}})
            turn: dict[str, object] = {"id": turn_id, "status": "interrupted", "error": None, "items": []}
            return [{"method": "turn/completed", "params": {"threadId": thread_id, "turn": turn}}]
        if method == "thread/read":
            thread_id = str(params["threadId"])
            if self.reply_scenario() == "lookup_failure":
                self.send({"id": request_id, "error": {"code": -32603, "message": "thread/read failed"}})
                return []
            turns = self.reply_turns.get(thread_id, [])
            scenario = self.reply_scenario()
            snapshot = self.log_path.with_suffix(".thread-read.json")
            if scenario.startswith("reader_failed_") and snapshot.exists():
                snapshots = json.loads(snapshot.read_text(encoding="utf-8"))
                if snapshots["thread_id"] == thread_id:
                    turns = snapshots["turns"]
            late = {"method": "turn/started", "params": {"threadId": thread_id, "turn": {"id": "unrelated-turn"}}}
            if scenario == "other_body_before_read":
                self.send(late)
            self.send({"id": request_id, "result": {"thread": {"id": thread_id, "turns": turns}}})
            return [late] if scenario == "other_body_after_read" else []
        if method == "config/read":
            self.send({"id": request_id, "result": {"config": {"mcp_servers": {}}}})
            return []
        self.send({"id": request_id, "error": {"code": -32601, "message": f"unsupported method: {method}"}})
        return []

    def reply_scenario(self) -> str:
        path = self.log_path.with_suffix(".reply-scenario")
        return path.read_text(encoding="utf-8").strip() if path.exists() else ""

    def start_turn(self, request_id: object, params: dict[str, object]) -> list[dict[str, object]]:
        thread_id = str(params["threadId"])
        self.turn_count += 1
        turn_id = f"turn-{os.getpid()}-{self.turn_count}"
        text = ""
        items = params.get("input")
        if isinstance(items, list) and items and isinstance(items[0], dict):
            text = str(items[0].get("text", ""))
        # 初回依頼の返却書式の雛形を結果へコピーすると、契約違反の再提出が起きるため除く。 pyfltr: allow-comment
        text = text.replace("\n\n" + result_contract.INITIAL_FREEFORM_RESULT_GUIDANCE, "")
        self.record({"event": "turn/start", "thread": thread_id, "turn": turn_id, "text": text})
        started: dict[str, object] = {"method": "turn/started", "params": {"threadId": thread_id, "turn": {"id": turn_id}}}
        scenario = self.reply_scenario()
        if scenario == "exit":
            os._exit(1)
        if scenario == "rpc_rejection":
            self.send({"id": request_id, "error": {"code": -32600, "message": "turn/start rejected"}})
            return []
        if scenario and scenario != "relay_loss":
            different_body = scenario.startswith("other_body")
            observed_id = "unrelated-turn" if different_body or scenario == "other_id" else turn_id
            user = {
                "type": "userMessage",
                "id": "user-message",
                "clientId": "unrelated" if scenario == "other_id" else params.get("clientUserMessageId"),
                "content": [{"type": "text", "text": "別の入力" if different_body else text}],
            }
            turn: dict[str, object] = {
                "id": observed_id,
                "status": "completed" if scenario in {"early_completed", "reader_failed_completed"} else "inProgress",
                "items": [user, {"type": "agentMessage", "id": "answer", "text": "状態: completed"}],
            }
            if scenario != "lookup_failure":
                turns = self.reply_turns.setdefault(thread_id, [])
                turns.append(turn)
                if scenario == "duplicate":
                    turns.append({**turn, "id": "duplicate-turn"})
                if scenario.startswith("reader_failed_"):
                    self.log_path.with_suffix(".thread-read.json").write_text(
                        json.dumps({"thread_id": thread_id, "turns": turns}), encoding="utf-8"
                    )
            if scenario == "early_completed":
                self.send({"method": "turn/completed", "params": {"threadId": thread_id, "turn": turn}})
            if scenario == "other_body":
                self.send({"method": "turn/started", "params": {"threadId": thread_id, "turn": turn}})
            if scenario != "silent":
                self.send({"id": request_id, "result": {}})
            if scenario in {"early_completed", "reader_failed_completed"} or different_body:
                return []
            if scenario == "other_id":
                return [{"method": "turn/started", "params": {"threadId": thread_id, "turn": turn}}]
        else:
            self.send({"id": request_id, "result": {"turn": {"id": turn_id}}})
        model = _text(params.get("model")) or self.models.get(thread_id)
        if model == UNAVAILABLE_MODEL:
            # 可用性の失敗はモデル出力より前に起き、起動直後の可用性確認の間に終了を観測できる。
            failed = {
                "id": turn_id,
                "status": "failed",
                "error": {"codexErrorInfo": "rateLimitExceeded", "message": "fake rate limit"},
                "items": [],
            }
            return [started, {"method": "turn/completed", "params": {"threadId": thread_id, "turn": failed}}]
        turn = {
            "id": turn_id,
            "status": "completed",
            "error": None,
            "items": [{"type": "agentMessage", "id": f"message-{turn_id}", "text": f"状態: completed\n結果: {text}"}],
        }
        late_start = started if scenario == "late_lifecycle" else None
        completion = threading.Thread(target=self._complete_turn, args=(thread_id, turn, late_start), daemon=True)
        self._pending.append(completion)
        return [] if late_start is not None else [started]

    def start_completions(self) -> None:
        for worker in self._pending:
            worker.start()
            self._workers.append(worker)
        self._pending.clear()

    def _complete_turn(self, thread_id: str, turn: dict[str, object], late_start: dict[str, object] | None) -> None:
        release = self.log_path.with_name(f"{turn['id']}.release")
        self.record({"event": "turn/ready", "thread": thread_id, "turn": turn["id"], "release": str(release)})
        deadline = time.monotonic() + 30
        while not release.exists():
            if self._stopped.wait(0.01):
                return
            assert time.monotonic() < deadline, (
                f"turnの解放通知が届かない: thread={thread_id}, turn={turn['id']}, release={release}。"
                f"試験側でFakeAppServer.complete_turn({thread_id!r}, {turn['id']!r})を呼び出し、"
                "turn/ready記録のreleaseと解放ファイルの作成先が一致するか確認する。"
            )
        if self.reply_scenario() == "reader_failed_active":
            snapshot = self.log_path.with_suffix(".thread-read.json")
            data = json.loads(snapshot.read_text(encoding="utf-8"))
            for item in data["turns"]:
                if item["id"] == turn["id"]:
                    item["status"] = turn["status"]
                    item["items"].extend(turn["items"])
            staged = snapshot.with_suffix(".pending")
            staged.write_text(json.dumps(data), encoding="utf-8")
            staged.replace(snapshot)
        if late_start is not None:
            self.send(late_start)
        self.send({"method": "turn/completed", "params": {"threadId": thread_id, "turn": turn}})

    def close(self) -> None:
        self._stopped.set()
        deadline = time.monotonic() + 5
        for worker in self._workers:
            worker.join(timeout=max(0, deadline - time.monotonic()))
        assert not any(worker.is_alive() for worker in self._workers)


def _text(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _created(pid: int) -> float:
    return psutil.Process(pid).create_time()


def main() -> None:
    server = _Server(pathlib.Path(sys.argv[1]))
    server.record(
        {
            "event": "server",
            "pid": os.getpid(),
            "created": _created(os.getpid()),
            "start_id": process_identity.start_id(psutil.Process()),
        }
    )
    try:
        for line in sys.stdin:
            if not line.strip():
                continue
            message = json.loads(line)
            method = message.get("method")
            if "id" not in message or not isinstance(method, str):
                continue
            params = message.get("params")
            for notification in server.handle(message["id"], method, params if isinstance(params, dict) else {}):
                server.send(notification)
            server.start_completions()
    finally:
        server.close()


if __name__ == "__main__":
    main()
