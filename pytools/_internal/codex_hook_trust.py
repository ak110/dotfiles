import contextlib
import hashlib
import json
import os
import queue
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import psutil
from agent_toolkit._common import process_tree

from pytools._internal import common, post_apply_outcome

UNKNOWN_TRUST_NOTICE = post_apply_outcome.PostApplyNotice(
    message=(
        "agent-toolkitのフックの信頼状態を確認できませんでした。"
        "Codexの入力欄で`/hooks`を実行し、信頼状態を確認してください。"
        "未信頼・変更済みのフックは定義を確認してから信頼し、新しいセッションを開始してください。"
    ),
    command="/hooks",
)

# 再信頼の操作だけではSessionStartの通知が届くことを検収できないため、
# 新しいセッションでの確認まで案内する。 pyfltr: allow-comment(判断の理由)
TRUST_NOTICE = post_apply_outcome.PostApplyNotice(
    message=(
        "Codexの入力欄で`/hooks`を実行し、agent-toolkitの未信頼・変更済みフックの定義を確認して信頼してください。"
        "その後、そのセッションを終了して新しいセッションを開始してください。"
        "セッションの開始時（SessionStart）に、入口のスキル`agent-toolkit:atk-mode`を起動する案内が届きます。"
        "新しいセッションでエージェントに「起動時にatk-modeを起動する案内を受け取ったか確認して」と尋ねてください。"
    ),
    command="/hooks",
)


_HASH = r"sha256:[0-9a-f]{64}"
_HOOKS = Path("hooks", "hooks.codex.json")


def bundle_hash(source: Path) -> str | None:
    if not (source / _HOOKS).is_file():
        return None
    digest = hashlib.sha256(b"codex-plugin-bundle-v1")
    pending = [source]
    try:
        while pending:
            path = pending.pop()
            if path.name in {"__pycache__", ".venv"} or path.name.endswith((".pyc", ".egg-info")):
                continue
            relative = os.fsencode(str(path.relative_to(source))) if path != source else b""
            digest.update(len(relative).to_bytes(8, "little"))
            digest.update(relative)
            if path.is_symlink() or path.is_junction():
                return None
            if path.is_dir():
                digest.update(b"directory")
                pending.extend(sorted(path.iterdir(), key=lambda child: os.fsencode(child.name), reverse=True))
            elif path.is_file():
                length = path.stat().st_size
                digest.update(b"file")
                digest.update(length.to_bytes(8, "little"))
                with path.open("rb") as stream:
                    remaining = length
                    while remaining:
                        chunk = stream.read(min(remaining, 65536))
                        if not chunk:
                            return None
                        digest.update(chunk)
                        remaining -= len(chunk)
                    if stream.read(1):
                        return None
            else:
                return None
    except OSError:
        return None
    return "sha256:" + digest.hexdigest()


def approval_updates(
    result: dict[str, Any] | None, plugin_id: str, cache: Path, expected_bundle: str
) -> dict[str, dict[str, str]] | None:
    data = result.get("data") if result is not None else None
    if not isinstance(data, list):
        return None
    expected_path = (cache / _HOOKS).resolve()
    updates: dict[str, dict[str, str]] = {}
    for group in data:
        if not isinstance(group, dict) or not isinstance(hooks := group.get("hooks"), list):
            continue
        for hook in hooks:
            if (
                not isinstance(hook, dict)
                or hook.get("pluginId") != plugin_id
                or hook.get("source") != "plugin"
                or hook.get("enabled") is not True
                or hook.get("isManaged") is not False
                or hook.get("trustStatus") not in ("untrusted", "modified")
            ):
                continue
            key, source, combined = (hook.get(name) for name in ("key", "sourcePath", "currentHash"))
            if not isinstance(key, str) or not isinstance(source, str) or not isinstance(combined, str):
                return None
            if not key.startswith(f"{plugin_id}:hooks/hooks.codex.json:") or Path(source).resolve() != expected_path:
                return None
            declaration, _, content = combined.partition("/")
            if not re.fullmatch(_HASH, declaration) or content != expected_bundle:
                return None
            approval = {"trusted_hash": declaration, "trusted_content_hash": content}
            if key in updates and updates[key] != approval:
                return None
            updates[key] = approval
    return updates


class HookQueryError(Exception):
    pass


def query_hooks(
    process: subprocess.Popen[str],
    *,
    timeout: float,
    known: list[psutil.Process],
    pins: process_tree.ProcessIdentityPins,
    registration: tuple[str, Path, str] | None = None,
) -> dict[str, Any]:
    reader: threading.Thread | None = None
    try:
        assert process.stdin is not None
        assert process.stdout is not None
        process_stdin = process.stdin
        process_stdout = process.stdout
        messages: queue.Queue[str | OSError | None] = queue.Queue()

        def read_messages() -> None:
            try:
                with process_stdout:
                    for line in process_stdout:
                        messages.put(line)
            except OSError as error:
                messages.put(error)
            messages.put(None)

        reader = threading.Thread(target=read_messages, daemon=True)
        reader.start()

        def send(message: dict[str, Any]) -> None:
            process_stdin.write(json.dumps(message) + "\n")
            process_stdin.flush()

        def request(request_id: int, method: str, params: dict[str, Any]) -> dict[str, Any]:
            send({"id": request_id, "method": method, "params": params})
            deadline = time.monotonic() + timeout
            while (remaining := deadline - time.monotonic()) > 0:
                try:
                    line = messages.get(timeout=remaining)
                except queue.Empty:
                    break
                if isinstance(line, OSError):
                    raise line
                if line is None:
                    raise HookQueryError(f"{method}: 応答前に通信が終了しました（EOF）")
                try:
                    message = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(message, dict) and message.get("id") == request_id:
                    if "error" in message:
                        error = message["error"]
                        code = error.get("code") if isinstance(error, dict) else None
                        detail = error.get("message") if isinstance(error, dict) else error
                        raise HookQueryError(f"{method}: JSON-RPCエラー {code}: {detail}")
                    result = message.get("result")
                    if not isinstance(result, dict):
                        raise HookQueryError(f"{method}: 応答のresultが不正です")
                    return result
            raise HookQueryError(f"{method}: {timeout}秒でタイムアウトしました")

        def list_hooks(request_id: int) -> dict[str, Any]:
            result = request(request_id, "hooks/list", {})
            if not isinstance(result.get("data"), list):
                raise HookQueryError("hooks/list: 応答のdataが不正です")
            return result

        request(1, "initialize", {"clientInfo": {"name": "dotfiles-post-apply", "version": "1"}, "capabilities": {}})
        send({"method": "initialized", "params": {}})
        listing = list_hooks(2)
        if registration is None:
            return listing
        updates = approval_updates(listing, *registration)
        if not updates:
            return listing
        written = request(
            3,
            "config/batchWrite",
            {"edits": [{"keyPath": "hooks.state", "value": updates, "mergeStrategy": "upsert"}]},
        )
        if written.get("status") != "ok":
            return listing
        return list_hooks(4)

    finally:
        with contextlib.ExitStack() as cleanup:
            if reader is not None and reader.ident is not None:
                cleanup.callback(reader.join, timeout=2)
            elif process.stdout is not None:
                cleanup.callback(process.stdout.close)
            if process.stdin is not None:
                cleanup.callback(process.stdin.close)
            # 停止は呼び出し側の`process_scope`が行う。起点が先に終わっても残る子孫をたどれるよう、終わらせる前に加える。
            # pyfltr: allow-comment(判断の理由)
            known.extend(process_tree.collect_descendants(process.pid, pins=pins))
            if process.stdin is not None:
                with contextlib.suppress(OSError):
                    process.stdin.close()
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(timeout=2)


def notice_required(result: dict[str, Any], plugin_id: str) -> bool:
    data = result.get("data")
    if not isinstance(data, list):
        return False
    for item in data:
        if not isinstance(item, dict) or not isinstance(hooks := item.get("hooks"), list):
            continue

        if any(
            isinstance(hook, dict)
            and hook.get("pluginId") == plugin_id
            and hook.get("source") == "plugin"
            and hook.get("enabled") is True
            and hook.get("isManaged") is False
            and hook.get("trustStatus") in ("untrusted", "modified")
            for hook in hooks
        ):
            return True
    return False


def installed_bundle(source: Path | None, cache: Path) -> str | None:
    if source is None or not cache.is_dir():
        return None
    common.read_ahead(cache)
    expected = bundle_hash(source)
    return expected if expected is not None and bundle_hash(cache) == expected else None
