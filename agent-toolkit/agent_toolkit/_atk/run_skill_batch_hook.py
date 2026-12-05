"""非同期振り返りの起動要求をhookから受ける。準備と実行は`run_skill_batch`が担う。  pyfltr: allow-comment"""

from __future__ import annotations

import contextlib
import os
import pathlib
import sys
import time
from typing import Any
lazy import subprocess
lazy import threading
lazy import uuid

lazy from agent_toolkit._atk import config, orchestrator, run_skill_batch, run_skill_batch_records, weekly_schedule
lazy from agent_toolkit._atk.wi import repo
lazy from agent_toolkit._atk.wi.web_input import WebInputError
lazy from agent_toolkit._common import (
    delegated_session,
    diagnostic_process,
    plugin_environment,
    session_activity,
    session_registry,
    session_review,
    skill_modes,
    windows_job,
)
lazy from agent_toolkit._common.diagnostic_redaction import redact_secrets


def hook_request(payload: dict[str, Any], *, host: str) -> str | None:
    if delegated_session.is_delegated(os.environ) or payload.get("agent_id"):
        return None
    if os.environ.get(skill_modes.PROCESS_LOOP_JUDGMENT_ENV):
        # 常駐スケジューラーの判断は結果ファイルが報告の代わりで、振り返りの費用に見合わない。  # pyfltr: allow-comment
        return None
    event = payload.get("hook_event_name")
    target_repo = None
    cwd = payload.get("cwd")
    if event in {"SessionStart", "UserPromptSubmit"} and isinstance(cwd, str):
        with contextlib.suppress(WebInputError):
            target_repo = repo.resolve_repo_id_or_raise(None, cwd=pathlib.Path(cwd))
    session_review.record(payload, host=host, target_repo=target_repo)
    if session_review.is_review_run():
        return None
    if event not in {"SessionStart", "SessionEnd"}:
        return None
    notice = session_review.launch_notice(host) if event == "SessionStart" else None
    pending = session_review.pending()
    count = len(pending)
    if notice is not None:
        return f"{notice}\n振り返り待ち{count}件（活動中・失敗抑止中を含む）。" if count else notice
    batch_enabled = config.resolve_mutable_setting("session_review_auto_start") != "false"
    hosted = session_activity.host_process() is not None
    now = time.time()
    # 週次の作業は作業ごとの設定を共通の判定で読み、batchの自動起動の設定では止めない。  # pyfltr: allow-comment
    weekly = (
        next((work for work in weekly_schedule.WORKS if run_skill_batch.weekly_auto_start_due(work, now=now)), None)
        if hosted
        else None
    )
    if weekly is None and not batch_enabled:
        if event == "SessionStart" and count:
            waiting = (
                f"振り返り待ち{count}件（活動中・失敗抑止中を含む）。"
                "まとめて振り返る場合は、起動の失敗があれば先に原因を是正してください。"
                "未処理の対象を確認できた場合だけ、"
                f"`{skill_modes.entry_command(host, 'review-session batch')}`を実行してください。"
            )
            return waiting
        return notice
    if not hosted:
        return notice
    if weekly is not None:
        mode = weekly
    elif (
        count
        and session_review.auto_start_due(now=now)
        and any(
            not target.get("review_batch") and not run_skill_batch_records.waiting_for_rollout(target) for target in pending
        )
    ):
        mode = "batch"
    else:
        return notice
    root = run_skill_batch.PLUGIN_ROOT
    env = plugin_environment.direct_environment(root, orchestrator.child_env(drop=(session_review.BATCH_ENV,)))

    launch_id = uuid.uuid4().hex
    env[session_review.LAUNCH_ENV] = launch_id
    program = (
        ["-m", "agent_toolkit._atk.session_review_launch"]
        if sys.platform == "win32"
        else [str(root / "agent_toolkit" / "atk.py")]
    )
    launch_path = session_review.directory() / "launches" / f"{launch_id}.json"
    log_path = launch_path.with_suffix(".log")
    with session_review.locked():
        owner = session_registry.ProcessIdentity.of(os.getpid())
        value = session_review.LaunchAttempt.model_validate(
            {
                "host": host,
                "event": event,
                "mode": mode,
                "status": "starting",
                "log_path": str(log_path),
                "owner": owner.payload() if owner else None,
            }
        )
        value.save(launch_path)
        with log_path.open("ab") as log:
            try:
                process = windows_job.start_independent_process(
                    diagnostic_process.command(
                        [
                            sys.executable,
                            *program,
                            "run-skill",
                            "--args",
                            mode,
                            "agent-toolkit:review-session",
                        ]
                    ),
                    cwd=root,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=log,
                    windows=sys.platform == "win32",
                )
            except OSError as error:
                log.write(redact_secrets(f"独立起動に失敗: {error}\n").encode("utf-8"))
                value.attach(None).save(launch_path)
                return notice
        identity = session_registry.ProcessIdentity.of(process.pid)
        value.attach(identity).save(launch_path)
    threading.Thread(target=process.wait, daemon=True).start()
    return notice
