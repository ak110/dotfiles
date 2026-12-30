from __future__ import annotations

import contextlib
import dataclasses
import os
import pathlib
import sys
import time
from typing import Any
lazy import uuid

lazy from agent_toolkit._atk import (
    config,
    orchestrator,
    run_skill_batch_failures,
    run_skill_batch_records,
    run_skill_weekly,
    weekly_schedule,
)
lazy from agent_toolkit._atk.wi import repo
lazy from agent_toolkit._atk.wi.web_input import WebInputError
lazy from agent_toolkit._common import (
    delegated_session,
    diagnostic_process,
    loop_cgroup,
    module_launch,
    plugin_environment,
    session_activity,
    session_registry,
    session_review,
    session_review_storage,
    skill_modes,
    windows_job,
)
lazy from agent_toolkit._common.diagnostic_redaction import redact_secrets


def hook_request(payload: dict[str, Any], *, host: str) -> str | None:
    # 評価の被験は実在しない場所をprivate-notesとして受け取るため、実際の振り返りを始めると必ず失敗する。
    # pyfltr: allow-comment(判断の理由)
    if (
        delegated_session.is_delegated(os.environ)
        or delegated_session.is_evaluation_subject(os.environ)
        or payload.get("agent_id")
    ):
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
    weekly = (
        next((work for work in weekly_schedule.WORKS if run_skill_weekly.weekly_auto_start_due(work, now=now)), None)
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
    batch_due = batch_enabled and _batch_due(pending, now=now)
    # 片方を始められない状態が続いても、もう片方が進むように交互に選ぶ。 pyfltr: allow-comment(判断の理由)
    if weekly is not None and not (batch_due and session_review.last_launched_mode() in weekly_schedule.WORKS):
        mode = weekly
    elif batch_due:
        mode = "batch"
    else:
        return notice
    _launch(mode, host=host, event=event, now=now)
    return notice


def _batch_due(pending: list[session_review_storage.PendingTarget], *, now: float) -> bool:
    return session_review.auto_start_due(now=now) and (
        any(not target.get("review_batch") and not run_skill_batch_records.waiting_for_rollout(target) for target in pending)
        or run_skill_batch_failures.lines_due(now=now)
    )


def start_periodic_batch() -> str | None:
    """人が会話を始めないホストでは、フックだけを契機にすると振り返りが始まらない。
    週次の作業には、専用の定時起動がある。 pyfltr: allow-comment(判断の理由)
    """
    if config.resolve_mutable_setting("session_review_auto_start") == "false":
        return None
    if (notice := session_review.launch_notice("claude")) is not None:
        return notice
    now = time.time()
    if _batch_due(session_review.pending(), now=now):
        _launch("batch", host="process-loop", event="periodic", now=now)
    return None


def _launch(mode: str, *, host: str, event: str, now: float) -> None:
    root = run_skill_batch_failures.PLUGIN_ROOT
    env = plugin_environment.launch_environment(root, orchestrator.child_env(drop=(session_review.BATCH_ENV,)))

    launch_id = uuid.uuid4().hex
    env[session_review.LAUNCH_ENV] = launch_id
    program = "agent_toolkit._atk.session_review_launch" if sys.platform == "win32" else root / "agent_toolkit" / "atk.py"
    command = diagnostic_process.command(
        module_launch.command(root, program, "run-skill", "--args", mode, "agent-toolkit:review-session")
    )
    if loop_cgroup.in_service(os.getpid()):
        # 常駐のサービスを止めても、始めた振り返りを最後まで動かす。 pyfltr: allow-comment(判断の理由)
        command = [*loop_cgroup.SCOPE, *command]
    launch_path = session_review.directory() / "launches" / f"{launch_id}.json"
    log_path = launch_path.with_suffix(".log")
    with session_review.locked():
        if session_review.launching(mode):
            return
        owner = session_registry.ProcessIdentity.of(os.getpid())
        value = {
            "host": host,
            "event": event,
            "mode": mode,
            "status": "starting",
            "launched_at": now,
            "log_path": str(log_path),
            "owner": dataclasses.asdict(owner) if owner else None,
        }
        session_review.write(launch_path, value)
        with log_path.open("ab") as log:
            try:
                process = windows_job.start_independent_process(
                    command,
                    cwd=root,
                    env=env,
                    stdout=log,
                    stderr=log,
                    windows=sys.platform == "win32",
                )
            except OSError as error:
                log.write(redact_secrets(f"独立起動に失敗: {error}\n").encode("utf-8"))
                identity = None
            else:
                identity = session_registry.ProcessIdentity.of(process.pid)
        session_review.write(
            launch_path, {**value, "process": dataclasses.asdict(identity) if identity else None, "exited": identity is None}
        )
