import contextlib
import json
import os
import signal
import subprocess
import sys
import threading
import time
from queue import Empty, Queue
from typing import Any

NAME = "ak110-dotfiles"
OFFICIAL_URL = "https://github.com/ak110/dotfiles.git"
SPARSE_PATHS = [".claude-plugin", "agent-toolkit", "agent-basics"]


def _close_app_server(process: subprocess.Popen[str], reader: threading.Thread | None) -> None:
    if process.stdin is not None:
        with contextlib.suppress(BrokenPipeError):
            process.stdin.close()
    if reader is not None:
        reader.join(timeout=5)
        if not reader.is_alive():
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
            else:
                return
    # 導入スクリプトがこのファイルだけを取得して素のPythonで動かすため、agent_toolkitの停止処理を読み込めない。
    # pyfltr: allow-comment(判断の理由)
    with contextlib.suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGKILL)
    process.wait(timeout=5)
    if reader is not None:
        reader.join(timeout=1)


def _migrate_registration() -> None:
    process = subprocess.Popen(
        ["codex", "app-server", "--listen", "stdio://"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        encoding="utf-8",
        start_new_session=True,
    )
    reader: threading.Thread | None = None
    try:
        assert process.stdin is not None and process.stdout is not None
        responses: Queue[str | None] = Queue()

        def read_responses() -> None:
            assert process.stdout is not None
            for line in process.stdout:
                responses.put(line)
            responses.put(None)

        thread = threading.Thread(target=read_responses, daemon=True)
        thread.start()
        reader = thread

        def exchange(method: str, params: dict[str, Any], request_id: int | None = None) -> dict[str, Any]:
            request: dict[str, Any] = {"method": method, "params": params}
            if request_id is not None:
                request["id"] = request_id
            assert process.stdin is not None
            process.stdin.write(json.dumps(request) + "\n")
            process.stdin.flush()
            deadline = time.monotonic() + 20
            while request_id is not None:
                try:
                    line = responses.get(timeout=max(0, deadline - time.monotonic()))
                except Empty:
                    raise RuntimeError(f"Codex {method} の応答が20秒以内にない") from None
                if time.monotonic() > deadline:
                    raise RuntimeError(f"Codex {method} の応答が20秒以内にない")
                if line is None:
                    break
                response = json.loads(line)
                if response.get("id") == request_id:
                    if error := response.get("error"):
                        raise RuntimeError(f"Codex {method} が設定の照合に失敗: {error.get('code')}")
                    return response["result"]
            if request_id is not None:
                raise RuntimeError(f"Codex {method} の応答前に終了した")
            return {}

        exchange("initialize", {"clientInfo": {"name": "dotfiles-install", "version": "1"}}, 0)
        exchange("initialized", {})
        result = exchange("config/read", {"includeLayers": True}, 1)
        users = [layer for layer in result["layers"] if layer["name"]["type"] == "user"]
        if len(users) != 1 or users[0]["name"].get("profile") is not None:
            raise RuntimeError("marketplaceの設定元が一意な既定ユーザー設定ではない")
        user = users[0]
        source = user["config"].get("marketplaces", {}).get(NAME)
        if not isinstance(source, dict) or source.get("source_type") != "git" or source.get("source") != OFFICIAL_URL:
            raise RuntimeError("正規のGitHub登録と設定が一致しないため、既存の登録を保持した")
        if source.get("sparse_paths") == SPARSE_PATHS:
            return
        if set(source) != {"source_type", "source"}:
            raise RuntimeError("独自の参照や取得範囲を指定したmarketplaceは変更しない")
        changed = exchange(
            "config/value/write",
            {
                "keyPath": f"marketplaces.{NAME}.sparse_paths",
                "value": SPARSE_PATHS,
                "mergeStrategy": "upsert",
                "expectedVersion": user["version"],
            },
            2,
        )
        if changed["status"] != "ok":
            raise RuntimeError("marketplaceの更新が他の設定に上書きされた")
    finally:
        try:
            _close_app_server(process, reader)
        finally:
            if process.stdout is not None and (reader is None or not reader.is_alive()):
                process.stdout.close()


def main() -> int:
    try:
        _migrate_registration()
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.TimeoutExpired) as exc:
        print(
            f"Codex marketplaceの準備に失敗しました: {exc}。原因を解消してインストーラーを再実行してください。",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
