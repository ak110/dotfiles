"""独立WI投入の実行の開始段階（待機、セッションの起動）を`run.json`へ写し、投入元へ示す。  pyfltr: allow-comment

利用上限の解除待ちは排他待ちと同じ`waiting`とし、`wait.reason`の`usage_limit`で排他待ち（`concurrent`）と区別する。
時刻の欄は投入元がユーザーへそのまま伝えるため、表示用の整形を通す。
"""

from __future__ import annotations

import pathlib
import time
import uuid
from typing import Any

import filelock

from agent_toolkit._atk.wi import submit_wait
from agent_toolkit._common import display_time
lazy from agent_toolkit._atk.wi import submit

WATCH_SECONDS = 1500.0
"""バックグラウンド実行の既定の時間上限（30分）より短く、再実行の頻度を抑える値として決めた。  pyfltr: allow-comment"""


def observe_start(path: pathlib.Path, event: str, detail: dict[str, Any]) -> None:
    with submit._guard():  # pylint: disable=protected-access
        run = submit._read(path)  # pylint: disable=protected-access
        if run.get("status") not in {"running", "waiting"}:
            return
        was_usage_wait = (run.get("wait") or {}).get("reason") == "usage_limit"
        run["run_skill_logs"] = sorted(set(run.get("run_skill_logs", [])) | {detail["log_path"]})
        now = time.time()
        if event == "usage_limit_wait":
            run["status"] = "waiting"
            run["wait"] = {
                "reason": "usage_limit",
                "id": uuid.uuid4().hex,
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
        if event == "usage_limit_wait":
            submitters = sorted({session for request in run["request_ids"] if (session := _submitter(request))})
            if submitters:
                submit_wait.publish(path.parent.name, run["wait"]["id"], submitters, now + detail["wait_seconds"])
        elif was_usage_wait:
            submit_wait.clear(path.parent.name)


def _submitter(request_id: str) -> str | None:
    try:
        receipt = submit._read(submit._receipt_path(request_id))  # pylint: disable=protected-access
    except OSError, ValueError:
        return None
    value = receipt.get("submitter_session")
    return value if isinstance(value, str) else None


def concurrent_wait(log_path: str | None) -> dict[str, Any]:
    return {
        "reason": "concurrent",
        "since": display_time.format_display_time(time.time()),
        "detail": "同じ対象リポジトリの独立WI投入が進行中のため、解放を待って同じスーパーバイザーが実行する",
        "log_path": log_path,
    }


def clear_start(run: dict[str, Any]) -> None:
    for name in ("wait", "launched_at", "launched_candidate"):
        run.pop(name, None)


def _owner_live(run: dict[str, Any]) -> bool:
    return submit._identity_live(run.get("owner"))  # pylint: disable=protected-access


def _watch_result(run: dict[str, Any] | None, seen: str | None) -> str | None:
    if run is None:
        return None
    if run.get("status") in {"completed", "failed"}:
        return "finished"
    wait = run.get("wait") or {}
    if run.get("status") == "waiting" and wait.get("reason") == "usage_limit" and wait.get("id") != seen and _owner_live(run):
        return "usage_limit"
    return None


def _reobserve(errors: list[str]) -> None:
    try:
        submit.reobserve()
    except (OSError, RuntimeError, ValueError, filelock.Timeout) as error:
        errors.append(str(error))


def watch(identifier: str, *, seen: str | None = None, timeout: float | None = None) -> dict[str, Any]:
    """利用上限の解除待ち（`seen`で報告済みの待機を除く）に入るか、終わるまで待って`show`の結果を返す。  pyfltr: allow-comment

    排他待ちと起動では終えない。起動後の会話で初めて利用上限に当たる場合も同じ条件で返す。
    公開の`--show`と同じ再観測を呼び出しの始めとスーパーバイザーの消失を見た時に通し、消えたスーパーバイザーの待機は返さずに失敗の確定を待つ。
    """
    deadline = time.monotonic() + (WATCH_SECONDS if timeout is None else timeout)
    errors: list[str] = []
    _reobserve(errors)
    lost_observed = False
    while True:
        receipt = submit._read(submit._receipt_path(identifier))  # pylint: disable=protected-access
        run = submit._read(submit._run_path(receipt["run_id"])) if receipt.get("run_id") else None  # pylint: disable=protected-access
        if (
            not lost_observed
            and run is not None
            and run.get("status") in {"queued", "running", "waiting"}
            and not _owner_live(run)
        ):
            _reobserve(errors)
            lost_observed = True
            continue
        result = _watch_result(run, seen)
        if result is not None or time.monotonic() >= deadline:
            value = submit.show(identifier)
            value["watch_result"] = _watch_result(value["run"], seen) or "timeout"
            if errors:
                value["reobserve_error"] = "; ".join(errors)
            return value
        time.sleep(submit.POLL_SECONDS)
