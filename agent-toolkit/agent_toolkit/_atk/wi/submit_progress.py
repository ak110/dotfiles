"""独立WI投入の実行の開始段階（待機、セッションの起動）を`run.json`へ写し、投入元へ示す。  pyfltr: allow-comment

利用上限の解除待ちは排他待ちと同じ`waiting`とし、`wait.reason`の`usage_limit`で排他待ち（`concurrent`）と区別する。
時刻の欄は投入元がユーザーへそのまま伝えるため、表示用の整形を通す。
"""

from __future__ import annotations

import pathlib
import time
from typing import Any

from agent_toolkit._common import display_time
lazy from agent_toolkit._atk.wi import submit

WATCH_SECONDS = 900.0
"""可用性判定の時間上限（候補ごとに180秒）を数候補分含む値として決めた。  pyfltr: allow-comment"""


def observe_start(path: pathlib.Path, event: str, detail: dict[str, Any]) -> None:
    with submit._guard():  # pylint: disable=protected-access
        run = submit._read(path)  # pylint: disable=protected-access
        if run.get("status") not in {"running", "waiting"}:
            return
        run["run_skill_logs"] = sorted(set(run.get("run_skill_logs", [])) | {detail["log_path"]})
        now = time.time()
        if event == "usage_limit_wait":
            run["status"] = "waiting"
            run["wait"] = {
                "reason": "usage_limit",
                "since": display_time.format_display_time(now),
                "resume_at": display_time.format_display_time(now + detail["wait_seconds"]),
                **detail,
            }
        else:
            run["status"] = "running"
            run.pop("wait", None)
            if event == "launched":
                run.update(launched_at=now, launched_candidate=detail["candidate"])
        run["updated_at"] = now
        submit._write(path, run)  # pylint: disable=protected-access


def concurrent_wait(log_path: str | None) -> dict[str, Any]:
    return {
        "reason": "concurrent",
        "since": display_time.format_display_time(time.time()),
        "detail": "同じ対象リポジトリの独立WI投入が進行中のため、解放を待って同じ監督が実行する",
        "log_path": log_path,
    }


def clear_start(run: dict[str, Any]) -> None:
    for name in ("wait", "launched_at", "launched_candidate"):
        run.pop(name, None)


def _settled(run: dict[str, Any] | None) -> bool:
    return run is not None and (run.get("status") in {"waiting", "completed", "failed"} or run.get("launched_at") is not None)


def watch(identifier: str, *, timeout: float | None = None) -> dict[str, Any]:
    deadline = time.monotonic() + (WATCH_SECONDS if timeout is None else timeout)
    while True:
        receipt = submit._read(submit._receipt_path(identifier))  # pylint: disable=protected-access
        run = submit._read(submit._run_path(receipt["run_id"])) if receipt.get("run_id") else None  # pylint: disable=protected-access
        if _settled(run) or time.monotonic() >= deadline:
            value = submit.show(identifier)
            value["start_settled"] = _settled(value["run"])
            return value
        time.sleep(submit.POLL_SECONDS)
