"""受付先でない管理サービスの世代に終了を求め、終了済みの世代の発見・負荷情報を整理する。  pyfltr: allow-comment

update-dotfilesの後処理から呼ぶ。会話・担当・資源を保持する世代は終了せず、その理由を返す。
"""

from __future__ import annotations

import dataclasses
import pathlib
import time
from typing import NotRequired, ReadOnly, cast

lazy import psutil

from agent_toolkit._agents_server import service_rpc, service_transport, service_types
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
            parts.append(f"終了済みの世代の発見・負荷情報{self.forgotten}件を削除")
        return "受付先でない管理サービスの世代: " + "、".join(parts)


class _PruneTarget(service_types.GenerationTarget):
    version: NotRequired[ReadOnly[str | None]]


def _label(target: _PruneTarget) -> str:
    return f"{target.get('version') or target['generation'][:8]}（pid {str(target['process']).split(':', 1)[0]}）"


def _service_processes() -> list[tuple[int, list[str]]]:
    """起動形が管理サービス本体（とそのランチャー）のプロセスを、すべての管理領域の分まとめて返す。  pyfltr: allow-comment"""
    found = []
    for process in psutil.process_iter(["pid", "cmdline"]):
        argv = process.info.get("cmdline") or []
        if len(argv) >= 3 and pathlib.PurePath(argv[-3]).parts[-2:] == _SERVICE_SCRIPT:
            found.append((process.info["pid"], argv))
    return found


def _unrecorded_processes(directory: pathlib.Path, candidates: list[tuple[int, list[str]]] | None = None) -> list[_PruneTarget]:
    """世代の記録や受付記録から外れても、同じ管理領域で動くサービス本体を起動形から見つける。  pyfltr: allow-comment"""
    found = []
    resolved = directory.resolve()
    for pid, argv in _service_processes() if candidates is None else candidates:
        generation = argv[-1]
        try:
            if pathlib.Path(argv[-2]).resolve() != resolved:
                continue
            target: _PruneTarget = {
                "generation": generation,
                "endpoint": service_transport.endpoint(directory, generation),
                "process": service_transport.process_identity(pid),
            }
            # pyfltr: allow-comment 起動層（ランチャー）も同じ引数を持つため、接続口の認証に応じた本体だけを残す。
            service_rpc.request_sync(target, "ping", {}, timeout=_REQUEST_TIMEOUT)
        except OSError, EOFError, ValueError, RuntimeError:
            continue
        found.append(target)
    return found


def _targets(
    directory: pathlib.Path, registry: GenerationRegistry, candidates: list[tuple[int, list[str]]] | None = None
) -> list[_PruneTarget]:
    current = registry.current()
    entries = registry.generations()
    current_epoch = current["epoch"] if current is not None else None
    targets: dict[str, _PruneTarget] = {}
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
        targets[process] = cast("_PruneTarget", entry)
    for found in _unrecorded_processes(directory, candidates):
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


def _request_shutdown(target: _PruneTarget) -> list[str] | str:
    try:
        result = service_rpc.request_sync(target, "request_retire", {}, timeout=_REQUEST_TIMEOUT)
    except RuntimeError as error:
        if "未対応" not in str(error):
            return f"終了要求が失敗した: {error}"
        # pyfltr: allow-comment 旧版のシグナル処理は受付先かどうかを確かめないため、障害復旧で受付先へ戻った世代も止め得る。
        return "旧版のため終了を求められない（会話を閉じるとアイドル終了する）"
    except (OSError, EOFError, TimeoutError) as error:
        return f"接続できない: {type(error).__name__}: {error}"
    if not result.get("accepted"):
        return "、".join(result.get("held") or ["終了要求を拒否した"])
    return list(result.get("held") or [])


def prune(
    directory: pathlib.Path,
    *,
    wait_seconds: float = _EXIT_WAIT_SECONDS,
    candidates: list[tuple[int, list[str]]] | None = None,
) -> PruneReport:
    report = PruneReport()
    if not (directory / "generations.json").is_file():
        return report
    registry = GenerationRegistry(directory)
    waiting = []
    for target in _targets(directory, registry, candidates):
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


def namespaces(base: pathlib.Path) -> list[pathlib.Path]:
    """通常の管理領域と、同じ親にある隔離領域（`service_distribution.scoped_namespace`の名前）を返す。  pyfltr: allow-comment

    process-loopの管理サービスは、公開前の配布物から起動すると隔離領域で動く。
    """
    isolated = sorted(path for path in base.parent.glob(f"{base.name}-isolated-*") if (path / "generations.json").is_file())
    return [base, *isolated]


def prune_all(
    base: pathlib.Path, *, wait_seconds: float = _EXIT_WAIT_SECONDS
) -> list[tuple[pathlib.Path, PruneReport | OSError | ValueError]]:
    """すべての管理領域を片付け、領域ごとの報告か失敗を返す。1つの領域の失敗で他の領域を止めない。  pyfltr: allow-comment"""
    candidates = _service_processes()
    results: list[tuple[pathlib.Path, PruneReport | OSError | ValueError]] = []
    for directory in namespaces(base):
        try:
            results.append((directory, prune(directory, wait_seconds=wait_seconds, candidates=candidates)))
        except (OSError, ValueError) as error:
            results.append((directory, error))
    return results
