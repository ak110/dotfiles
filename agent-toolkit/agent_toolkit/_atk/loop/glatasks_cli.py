"""`atk wi process-loop glatasks`。定期の回を待たずに、GLATasksの取り込みを始める。  pyfltr: allow-comment

件数はこのプロセスで調べ、未着手がある時だけスーパーバイザーへ渡す（0件でオーケストレーターを起こさないため）。
始められない時は何も記録せず、次の定期の回を遅らせない。
"""

from __future__ import annotations

import json
import pathlib
import time

from agent_toolkit._atk import glatasks, outcome, publisher
from agent_toolkit._atk.loop import glatasks_request, periodic, runner
from agent_toolkit._atk.loop_state import drain, publication_scope, state_file
from agent_toolkit._common import file_lock
from agent_toolkit._common.diagnostic_redaction import redact_secrets

REFUSED = 2


def _refusal(directory: pathlib.Path) -> tuple[str, str] | None:
    """この場所で始められない理由と、次の操作。  pyfltr: allow-comment"""
    if not all(glatasks.configured_settings()):
        return (
            "GLATasks連携が未設定のため、取り込みを始められない",
            "atk serveの設定画面でglatasks_urlとglatasks_list_nameを保存する",
        )
    if not publication_scope.publishing_place():
        owner = publication_scope.publishing_owner()
        return (
            f"GLATasksの取り込みは公開担当の場所（{owner}）だけが行う",
            "その場所で実行するか、atk serveのprocess-loop画面の「GLATasks連携」を押す",
        )
    here = publisher.here()
    if not state_file.is_running(directory):
        return (
            f"{here}のprocess-loopが止まっているため、取り込みを始められない",
            "その場所のprocess-loopを起動してから、やり直す",
        )
    if (directory / "stop.json").exists():
        return f"{here}のprocess-loopは停止を求められている", "止まった後にprocess-loopを起動してから、やり直す"
    if drain.read(directory) is not None:
        return (
            f"{here}のprocess-loopは終了待ちのため、新しい仕事を受け付けない",
            f"受け付けを再開してから、やり直す（{drain.RESUME_COMMAND}）",
        )
    return None


def _handed(directory: pathlib.Path) -> str | None:
    """前の回がまだ済んでいない時の知らせ。ファイル、状態の順に読む。  pyfltr: allow-comment"""
    requested = glatasks_request.read(directory) is not None
    state = state_file.read(directory) or {}
    if requested or any(item.get("periodic") == glatasks_request.JOB for item in state.get("pending") or ()):
        return "GLATasksの取り込みは既に求めてあり、オーケストレーターが受け取るのを待っている。重ねては渡さない"
    if glatasks_request.JOB in (state.get("periodic_runs") or {}):
        return "定期の回がタスクを照会している途中で、未完了のタスクがあればそのまま渡る。重ねては始めない"
    return None


def _start(directory: pathlib.Path) -> int:
    if (handed := _handed(directory)) is not None:
        outcome.report_success(handed)
        return 0
    url, list_name = glatasks.configured_settings()
    now = time.time()
    try:
        payload = {"status": "ok", "url": url, **glatasks.list_open_tasks(url, list_name)}
    except glatasks.GlatasksAuthError as error:
        # 連携は場所ごとなので、例外の本文にある場所を示さない案内は、場所を示す次の操作へ替える。  # pyfltr: allow-comment
        outcome.report_failure(
            redact_secrets(str(error).partition("。")[0]),
            next_action=f"{publisher.here()}のatk serveの設定画面にある「GLATasks OAuth連携」で連携してから、やり直す",
        )
        return REFUSED
    except glatasks.GlatasksError as error:
        outcome.report_failure(
            redact_secrets(str(error)),
            next_action="glatasks_url・glatasks_list_nameの設定とGLATasksへの接続を確かめてから、やり直す",
        )
        return 1
    reason, unstarted = glatasks_request.report(payload), glatasks_request.unstarted(payload)
    if reason is not None and unstarted:
        text = f"- {reason}\n\n{json.dumps(payload, ensure_ascii=False)}"
        glatasks_request.write(directory, glatasks_request.Request(now, redact_secrets(text)))
        running = len(payload["tasks"]) - unstarted
        also = f"（ほかに取り込み中が{running}件）" if running else ""
        outcome.report_success(
            f"未着手のタスク{unstarted}件{also}をオーケストレーターへ渡した。turnの区切りなどで受け取ると、取り込みが始まる"
        )
        return 0
    periodic.record_command(directory, glatasks_request.JOB, now)
    outcome.report_success(
        "GLATasksに未完了のタスクはない" if reason is None else f"未着手のタスクはない（取り込み中が{len(payload['tasks'])}件）"
    )
    return 0


def cmd_glatasks() -> int:
    directory = runner.root()
    if (refusal := _refusal(directory)) is not None:
        message, next_action = refusal
        outcome.report_failure(message, next_action=next_action)
        return REFUSED
    with (directory / "glatasks.lock").open("a+b") as handle:
        try:
            file_lock.acquire_lock(handle, blocking=False)
        except OSError:
            outcome.report_success("別の操作がタスクを照会している途中のため、重ねては始めない")
            return 0
        try:
            return _start(directory)
        finally:
            file_lock.release_lock(handle)
