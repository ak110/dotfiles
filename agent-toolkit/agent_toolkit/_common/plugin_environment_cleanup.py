import contextlib
import json
import os
import shutil
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Literal, NotRequired, TypedDict

import psutil

from agent_toolkit._common import environment_usage, file_lock, plugin_environment, process_identity


def _process_references() -> tuple[list[str], list[str]]:
    """同じアカウントのプロセスが参照するパスと、参照を読めなかったプロセスの説明を返す。  pyfltr: allow-comment"""
    references: list[str] = []
    unreadable: list[str] = []
    username = psutil.Process().username()
    for process in psutil.process_iter():
        try:
            try:
                owner = process.username()
            except psutil.AccessDenied:
                # 所有者を読めないのは他アカウントやシステムのプロセスであり、同じアカウントの参照の根拠にならない。
                # 不確実扱いにすると、Windowsでは常に存在するこれらのプロセスのために回収が一度も成立しない。
                continue
            if owner != username or process_identity.terminated(process):
                continue
            command = process.cmdline()
            references.extend(command)
            # 名前で起動したPythonではargvと実体のどちらにも有効化した仮想環境が出ない。
            if (
                command
                and (name := Path(command[0]).name) == command[0]
                and name.lower().startswith(("python", "pypy"))
                and (active := process.environ().get("VIRTUAL_ENV"))
            ):
                references.append(active)
            # 公開launcherは環境内Pythonの絶対パスをargv[0]へ渡す。
            try:
                references.append(process.exe())
            except psutil.AccessDenied as error:
                if not command:
                    unreadable.append(_describe_unreadable(process, error))
        except psutil.NoSuchProcess:
            continue
        except (psutil.Error, OSError) as error:
            unreadable.append(_describe_unreadable(process, error))
    return [os.path.normcase(value) for value in references], unreadable


def _describe_unreadable(process: psutil.Process, error: Exception) -> str:
    try:
        name = process.name()
    except psutil.Error, OSError:
        name = "名前不明"
    return f"PID {process.pid}（{name}）: {type(error).__name__}"


def _contended(error: OSError) -> bool:
    """他のプロセスが排他を持つための失敗か。WindowsのLockFileExは`ERROR_LOCK_VIOLATION`で返す。  pyfltr: allow-comment"""
    return isinstance(error, BlockingIOError) or getattr(error, "winerror", None) == 33


def _release_reason(target: Path, sources: object, environment: Mapping[str, str], *, python_executable: Path) -> str | None:
    roots = plugin_environment.registered_roots(target)
    if roots:
        for root, digest in roots.items():
            try:
                root.stat()
            except FileNotFoundError:
                continue
            try:
                current = plugin_environment.dependency_digest(root)
            except FileNotFoundError:
                return "登録した配布元の現在の依存環境を確認できない"
            if current == digest:
                return "登録した配布元がまだ同じ依存環境を使う"
        return None
    if isinstance(sources, dict):
        for value in sources:
            root = Path(value)
            if not root.is_absolute():
                continue
            try:
                if (
                    plugin_environment.legacy_project_environment(root, environment, python_executable=python_executable)
                    == target
                ):
                    return None
            except FileNotFoundError:
                continue
    return "更新器の登録と旧キーのどちらも確認できない"


class CleanupResult(TypedDict):
    path: str
    status: Literal["retained", "deferred", "deleted", "failed"]
    """`deferred`は使用中か確かめられず次回へ回したもの、`failed`は回収の途中で失敗し対応が要るもの。  pyfltr: allow-comment"""
    sources: object
    reason: NotRequired[str]


def cleanup(required: Sequence[Path], environment: Mapping[str, str], *, python_executable: Path) -> list[CleanupResult]:
    """環境ごとの保持・回収理由を返す。個別失敗は他の対象の回収を妨げない。"""
    directory = plugin_environment.runtime_data(environment) / "environments"
    required_set = {path.absolute() for path in required}
    references, unreadable = _process_references()
    results: list[CleanupResult] = []
    if not directory.is_dir():
        return results
    for target in sorted(directory.iterdir()):
        if target.is_symlink() or not target.is_dir():
            continue
        row: CleanupResult = {"path": str(target), "status": "retained", "sources": {}}
        results.append(row)
        try:
            metadata = target / ".agent-toolkit-sources.json"
            if metadata.is_file():
                row["sources"] = json.loads(metadata.read_text(encoding="utf-8"))
            if target.absolute() in required_set:
                row["reason"] = "更新後に有効なバージョンが必要とする環境"
                continue
            prefix = os.path.normcase(str(target.absolute()))
            if any(prefix in value for value in references):
                row["reason"] = "使用中"
                continue
            if unreadable:
                row.update(status="deferred", reason=f"使用中か確認できない（{'、'.join(unreadable)}）")
                continue
            # prepareと同じinodeの即時排他を取り、構築中の環境も保護する。
            with target.with_name(target.name + ".prepare-lock").open("a+b") as preparation:
                try:
                    file_lock.acquire_lock(preparation, blocking=False)
                except OSError:
                    row.update(status="deferred", reason="別の処理が準備中")
                    continue
                try:
                    with contextlib.ExitStack() as usage:
                        try:
                            usage.enter_context(environment_usage.lock(target, exclusive=True))
                        except OSError as error:
                            if not _contended(error):
                                raise
                            row["reason"] = "使用中"
                            continue
                        reason = _release_reason(target, row["sources"], environment, python_executable=python_executable)
                        if reason is not None:
                            row["reason"] = reason
                            continue
                        final_references, final_unreadable = _process_references()
                        if final_unreadable or any(prefix in value for value in final_references):
                            detail = "、".join(final_unreadable) or "使用中"
                            row.update(status="deferred", reason=f"排他取得後に使用の解放を確認できない（{detail}）")
                            continue
                        shutil.rmtree(target)
                    row.update(status="deleted", reason="登録済みで解放された環境、または未使用と確認した旧キーの環境")
                finally:
                    file_lock.release_lock(preparation)
        except (OSError, ValueError, psutil.Error) as error:
            row.update(status="failed", reason=f"回収に失敗: {error}")
    return results
