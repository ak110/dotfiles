from __future__ import annotations

import pathlib
import subprocess
from collections.abc import Callable, Sequence
from typing import Any

import pytest

_MAX_FILE_PREVIEW_CHARS = 1500
_MAX_FILES_LISTED = 60


def _decode_output(data: str | bytes | None) -> str:
    if data is None:
        return ""
    if isinstance(data, bytes):
        return data.decode("utf-8", errors="replace")
    return data


def _format_timeout_failure(
    command: object,
    timeout: float | None,
    stdout: str | bytes | None,
    stderr: str | bytes | None,
    diagnose: Callable[[], str] | None,
) -> str:
    out_text = _decode_output(stdout) or "(空)"
    err_text = _decode_output(stderr) or "(空)"
    lines = [
        f"子プロセスが時間切れ（{timeout}秒）: {command!r}",
        f"stdout:\n{out_text}",
        f"stderr:\n{err_text}",
    ]
    if diagnose is not None:
        try:
            detail = diagnose()
        except Exception as error:  # noqa: BLE001
            detail = f"診断の取得に失敗: {type(error).__name__}: {error}"
        lines.append(f"待機対象の状態:\n{detail}")
    return "\n".join(lines)


def run_with_timeout_diagnostics(
    args: Any,
    *,
    timeout: float,
    diagnose: Callable[[], str] | None = None,
    **kwargs: Any,
) -> subprocess.CompletedProcess[Any]:
    try:
        return subprocess.run(args, timeout=timeout, **kwargs)  # noqa: S603
    except subprocess.TimeoutExpired as exc:
        pytest.fail(_format_timeout_failure(exc.cmd, exc.timeout, exc.stdout, exc.stderr, diagnose))


def communicate_with_timeout_diagnostics(
    process: subprocess.Popen[Any],
    input_data: Any = None,
    *,
    timeout: float,
    diagnose: Callable[[], str] | None = None,
) -> tuple[Any, Any]:
    try:
        return process.communicate(input_data, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        stdout = _decode_output(exc.stdout)
        stderr = _decode_output(exc.stderr)
        process.kill()
        try:
            tail_out, tail_err = process.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            tail_out, tail_err = "", ""
        stdout += _decode_output(tail_out)
        stderr += _decode_output(tail_err)
        pytest.fail(_format_timeout_failure(exc.cmd, exc.timeout, stdout, stderr, diagnose))


def agents_state_snapshot(
    state_root: pathlib.Path,
    *,
    parent: str | None = None,
    session_id: str | None = None,
    processes: Sequence[subprocess.Popen[Any]] = (),
) -> str:
    lines: list[str] = []
    if parent is not None or session_id is not None:
        lines.append(f"対象: parent={parent!r} session_id={session_id!r}")
    if processes:
        proc_states = [f"pid={proc.pid} poll={proc.poll()!r}" for proc in processes]
        lines.append("プロセス: " + ", ".join(proc_states))
    if not state_root.exists():
        lines.append(f"状態ディレクトリなし: {state_root}")
        return "\n".join(lines)
    files = sorted(path for path in state_root.rglob("*") if path.is_file())
    listed = []
    for path in files[:_MAX_FILES_LISTED]:
        rel = path.relative_to(state_root).as_posix()
        try:
            size = path.stat().st_size
            listed.append(f"{rel} ({size}B)")
        except OSError as error:
            listed.append(f"{rel} ({type(error).__name__})")
    if len(files) > _MAX_FILES_LISTED:
        listed.append(f"... 他{len(files) - _MAX_FILES_LISTED}件")
    lines.append("ファイル一覧:\n  " + ("\n  ".join(listed) if listed else "(なし)"))
    for path in files:
        if path.suffix not in {".json", ".jsonl"}:
            continue
        rel = path.relative_to(state_root).as_posix()
        if parent and parent not in rel and session_id and session_id not in rel and "index.json" not in rel:
            continue
        try:
            content = path.read_text(encoding="utf-8", errors="replace").strip()
        except OSError as error:
            content = f"(読取失敗: {type(error).__name__})"
        if len(content) > _MAX_FILE_PREVIEW_CHARS:
            content = content[:_MAX_FILE_PREVIEW_CHARS] + "...(省略)"
        lines.append(f"--- {rel} ---\n{content}")
    return "\n".join(lines)
