"""受付先でない管理サービスの世代に終了を求め、終了済みの世代の記録を整理する。  pyfltr: allow-comment

update-dotfilesの後処理から呼ぶ。会話・担当・資源を保持する世代は終了せず、その理由を返す。
"""

from __future__ import annotations

import dataclasses
import os
import pathlib
import signal
import time
from typing import Any

lazy import psutil

from agent_toolkit._agents_server import service_rpc, service_transport
from agent_toolkit._agents_server.service_generations import GenerationRegistry

_REQUEST_TIMEOUT = 5.0
_EXIT_WAIT_SECONDS = 20.0
_SERVICE_SCRIPT = ("_agents_server", "service.py")


@dataclasses.dataclass
class PruneReport:
    stopped: list[str] = dataclasses.field(default_factory=list)
    kept: list[tuple[str, str]] = dataclasses.field(default_factory=list)
    forgotten: int = 0

    def summary(self) -> str | None:
        if not (self.stopped or self.kept or self.forgotten):
            return None
        parts = [f"終了{len(self.stopped)}件"]
        if self.kept:
            parts.append(f"残置{len(self.kept)}件（" + "、".join(f"{label}: {reason}" for label, reason in self.kept) + "）")
        if self.forgotten:
            parts.append(f"終了済みの世代の記録{self.forgotten}件を削除")
        return "受付先でない管理サービスの世代: " + "、".join(parts)


def _label(target: dict[str, Any]) -> str:
    return f"{target.get('version') or target['generation'][:8]}（pid {str(target['process']).split(':', 1)[0]}）"


def _unrecorded_processes(directory: pathlib.Path) -> list[dict[str, Any]]:
    """世代の記録や受付記録から外れても、同じ管理領域で動くサービス本体を起動形から見つける。  pyfltr: allow-comment"""
    found = []
    resolved = directory.resolve()
    for process in psutil.process_iter(["pid", "cmdline"]):
        argv = process.info.get("cmdline") or []
        if len(argv) < 3 or pathlib.PurePath(argv[-3]).parts[-2:] != _SERVICE_SCRIPT:
            continue
        generation = argv[-1]
        try:
            if pathlib.Path(argv[-2]).resolve() != resolved:
                continue
            target = {
                "generation": generation,
                "endpoint": service_transport.endpoint(directory, generation),
                "process": service_transport.process_identity(process.info["pid"]),
            }
            # pyfltr: allow-comment 起動層（ランチャー）も同じ引数を持つため、接続口の認証に応じた本体だけを残す。
            service_rpc.request_sync(target, "ping", {}, timeout=_REQUEST_TIMEOUT)
        except OSError, EOFError, ValueError, RuntimeError:
            continue
        found.append(target)
    return found


def _targets(directory: pathlib.Path, registry: GenerationRegistry) -> list[dict[str, Any]]:
    current = registry.current()
    entries = registry.generations()
    current_epoch = current["epoch"] if current is not None else None
    targets: dict[str, dict[str, Any]] = {}
    for entry in entries.values():
        process = entry.get("process")
        if (
            not process
            or (current is not None and process == current["process"])
            or (current_epoch is not None and entry["epoch"] > current_epoch)
            or not service_transport.process_alive(process)
            or "endpoint" not in entry
        ):
            continue
        targets[process] = entry
    for found in _unrecorded_processes(directory):
        entry = entries.get(found["generation"])
        if found["process"] in targets or (current is not None and found["process"] == current["process"]):
            continue
        # pyfltr: allow-comment 記録された世代の正当なプロセスや、公開前の新しい候補は対象にしない。
        if entry is not None and (
            entry.get("process") in {None, found["process"]} or (current_epoch is not None and entry["epoch"] > current_epoch)
        ):
            continue
        targets[found["process"]] = {**found, "version": (entry or {}).get("version")}
    return list(targets.values())


def _request_shutdown(target: dict[str, Any]) -> list[str] | str:
    try:
        result = service_rpc.request_sync(target, "request_retire", {}, timeout=_REQUEST_TIMEOUT)
    except RuntimeError as error:
        if "未対応" not in str(error):
            return f"終了要求が失敗した: {error}"
        # pyfltr: allow-comment 終了要求の内部操作を持たない旧版は、同じ判定で終了するSIGTERMで求める。
        if os.name == "nt":
            return "旧版のため終了を求められない（会話を閉じるか再起動で終了する）"
        os.kill(int(str(target["process"]).split(":", 1)[0]), signal.SIGTERM)
        return []
    except (OSError, EOFError, TimeoutError) as error:
        return f"接続できない: {type(error).__name__}: {error}"
    if not result.get("accepted"):
        return "、".join(result.get("held") or ["終了要求を拒否した"])
    return list(result.get("held") or [])


def prune(directory: pathlib.Path, *, wait_seconds: float = _EXIT_WAIT_SECONDS) -> PruneReport:
    report = PruneReport()
    if not (directory / "generations.json").is_file():
        return report
    registry = GenerationRegistry(directory)
    waiting = []
    for target in _targets(directory, registry):
        held = _request_shutdown(target)
        if isinstance(held, str):
            report.kept.append((_label(target), held))
        elif held:
            report.kept.append((_label(target), "保持: " + "、".join(held) + "。保持が終わると自分で終了する"))
        else:
            waiting.append(target)
    deadline = time.monotonic() + wait_seconds
    while waiting and time.monotonic() < deadline:
        exited = [target for target in waiting if not service_transport.process_alive(target["process"])]
        report.stopped.extend(_label(target) for target in exited)
        waiting = [target for target in waiting if target not in exited]
        if waiting:
            time.sleep(0.2)
    report.kept.extend((_label(target), f"{wait_seconds:g}秒以内に終了しなかった") for target in waiting)
    report.forgotten = registry.forget_exited()
    return report
