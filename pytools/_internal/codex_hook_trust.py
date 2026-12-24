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

from agent_toolkit._common import process_tree

from pytools._internal import post_apply_outcome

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


def query_hooks(
    process: subprocess.Popen[str], *, timeout: float, registration: tuple[str, Path, str] | None = None
) -> dict[str, Any] | None:
    reader: threading.Thread | None = None
    try:
        assert process.stdin is not None
        assert process.stdout is not None
        process_stdin = process.stdin
        process_stdout = process.stdout
        messages: queue.Queue[str | None] = queue.Queue()

        def read_messages() -> None:
            with process_stdout:
                for line in process_stdout:
                    messages.put(line)
                messages.put(None)

        reader = threading.Thread(target=read_messages, daemon=True)
        reader.start()

        def send(message: dict[str, Any]) -> None:
            process_stdin.write(json.dumps(message) + "\n")
            process_stdin.flush()

        def response(request_id: int) -> dict[str, Any] | None:
            deadline = time.monotonic() + timeout
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                try:
                    line = messages.get(timeout=remaining)
                except queue.Empty:
                    return None
                if line is None:
                    return None
                try:
                    message = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(message, dict) and message.get("id") == request_id:
                    result = message.get("result")
                    return result if isinstance(result, dict) else None

        send(
            {
                "id": 1,
                "method": "initialize",
                "params": {"clientInfo": {"name": "dotfiles-post-apply", "version": "1"}, "capabilities": {}},
            }
        )
        if response(1) is None:
            return None
        send({"method": "initialized", "params": {}})
        send({"id": 2, "method": "hooks/list", "params": {}})
        listing = response(2)
        if registration is None:
            return listing
        updates = approval_updates(listing, *registration)
        if not updates:
            return listing
        send(
            {
                "id": 3,
                "method": "config/batchWrite",
                "params": {"edits": [{"keyPath": "hooks.state", "value": updates, "mergeStrategy": "upsert"}]},
            }
        )
        written = response(3)
        if written is None or written.get("status") != "ok":
            return listing
        return {"data": []}

    finally:
        with contextlib.ExitStack() as cleanup:
            if reader is not None and reader.ident is not None:
                cleanup.callback(reader.join, timeout=2)
            elif process.stdout is not None:
                cleanup.callback(process.stdout.close)
            if process.stdin is not None:
                cleanup.callback(process.stdin.close)
            pins = cleanup.enter_context(process_tree.ProcessIdentityPins())
            known = process_tree.collect_descendants(process.pid, pins=pins, include_root=True)
            if process.stdin is not None:
                with contextlib.suppress(OSError):
                    process.stdin.close()
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(timeout=2)
            failure = process_tree.stop_owned_process(process, context="codex app-server", known=known, pins=pins)
            if failure is not None:
                raise failure


def notice_required(result: dict[str, Any] | None, plugin_id: str) -> bool:
    data = result.get("data") if isinstance(result, dict) else None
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
    expected = bundle_hash(source)
    return expected if expected is not None and bundle_hash(cache) == expected else None
