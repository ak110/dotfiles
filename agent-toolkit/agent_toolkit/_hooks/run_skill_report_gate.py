"""`atk run-skill`が起動したセッションの報告保存Stopフック。  pyfltr: allow-comment

環境変数`AGENT_TOOLKIT_RUN_SKILL_ID`と起動入力（`AGENT_TOOLKIT_SESSION_START_INPUT`のskill）を持つ最上位のセッションを対象とする。
対象セッションで、起動入力のskillとargumentsから求めた起動単位の報告用UWIが、
起動元の検収と同じ基準（`has_synced_run_report`）で保存されていなければ、
未保存の確認と今回の成果がそろえば続行を求め、それ以外は警告する。起動元が未保存を失敗として扱う。

判定順序は以下のとおり。

1. run-skillが起動したセッションでない、または起動入力からskillを得られない: approve
2. hookの呼出主体が最上位でない（`Agent`ツールの委譲先、agents_serverの委譲先）: approve
3. `is_pending_async_work`が真: 非同期処理または未回収の結果が残るためapprove
   （再開後のStopで改めて判定する。Codexでは判定せず偽とする）
4. 報告用UWIの保存を確認できる: 今回の成果の通知が残れば通知だけを求め、他はapprove
5. 週次の画面巡回が証拠の引き渡し失敗を明示した: approve（完了にはせず、起動元の失敗判定へ戻す）
6. 保存が済んでいないと確認でき、成果があるときは続行を求める。他は警告する。

委譲先での実行可否: 委譲先は最上位セッションの報告を保存しないため、hook入力と環境印で除外する。
"""

import datetime
import json
import os
import pathlib
import subprocess

from agent_toolkit._hooks.notice import formatter
lazy from agent_toolkit._atk import run_skill_isolation, run_skill_state
lazy from agent_toolkit._atk.wi import add as _wi_add
lazy from agent_toolkit._atk.wi.add_reports import RunReportGap
lazy from agent_toolkit._common import completion_exit, review_batch_observation
lazy from agent_toolkit._common import delegated_session as _delegated_session
lazy from agent_toolkit._common import mcp_environment as _mcp_environment
lazy from agent_toolkit._common import private_notes as _private_notes
lazy from agent_toolkit._common import skill_modes as _skill_modes
lazy from agent_toolkit._common import weekly_work as _weekly_work
lazy from agent_toolkit._common.runtime_inserted import report_lines
lazy from agent_toolkit._common.session_state import read_state
lazy from agent_toolkit._hooks import plugin_resources
lazy from agent_toolkit._hooks.agent_id import is_main_agent_context
lazy from agent_toolkit._hooks.background_tasks import is_pending_async_work_from_payload
lazy from agent_toolkit._hooks.host import is_codex_payload
lazy from agent_toolkit._hooks.notice_render import skill_report_unsaved
lazy from agent_toolkit._hooks.notice_text import SKILL_TRIAL_SAVE_TARGET_MISSING
lazy from agent_toolkit._hooks.stop_session import append_stop_log
lazy from agent_toolkit._hooks.stop_session import parse_stop_session as _parse_stop_session
lazy from agent_toolkit._hooks.transcript_scan import read_stop_entries


def completion_playbook_path() -> pathlib.Path:
    return plugin_resources.skill_document_path(review_batch_observation.REPORT_PLAYBOOK)


def _reserves_compaction(payload: dict) -> bool:
    if is_codex_payload(payload):
        return False
    source = payload.get("transcript_path")
    if not isinstance(source, str) or not source:
        return False
    return completion_exit.turn_reserves_compaction(read_stop_entries(source))


_HOOK_ID = "run_skill_report_gate"

# run-skillの起動元が渡す実行識別子の環境変数。
RUN_ID_ENV = "AGENT_TOOLKIT_RUN_SKILL_ID"

_notice = formatter(_HOOK_ID)
_EVIDENCE_DELIVERY_FAILED = "画面の証拠を引き渡せなかった:"


def _run_target(environ: dict[str, str] | os._Environ[str]) -> tuple[str, str] | None:
    run_id = environ.get(RUN_ID_ENV)
    try:
        startup = json.loads(environ.get(_mcp_environment.SESSION_START_INPUT_ENV) or "")
    except ValueError:
        startup = None
    if not isinstance(startup, dict):
        return (run_id, "") if run_id and run_skill_state.is_isolated_id(run_id) else None
    if not run_id:
        identifier = startup.get("run_id")
        if not isinstance(identifier, str) or not run_skill_state.is_isolated_id(identifier):
            return None
        run_id = identifier
    skill = startup.get("skill")
    if not isinstance(skill, str) or not skill:
        return (run_id, "") if run_skill_state.is_isolated_id(run_id) else None
    arguments = startup.get("arguments")
    return run_id, _skill_modes.invocation_scope(skill, arguments if isinstance(arguments, str) else None)


def report_sync(
    target: tuple[str, str], *, local_only: bool = False, notes: pathlib.Path | None = None
) -> tuple[RunReportGap | None, str]:
    if notes is None:
        notes = run_skill_isolation.report_destination(_private_notes.default_private_notes())
    names: list[str] = []
    gap = _wi_add.check_run_report_sync(notes, run_id=target[0], scope=target[1], synced_names=names, local_only=local_only)
    return gap, names[0] if names else ""


def evaluate(payload_text: str) -> tuple[str, str]:
    resolved = _parse_stop_session(payload_text, lambda: None)
    if resolved is None:
        return "approve", ""
    session_id, payload = resolved

    target = _run_target(os.environ)
    if target is None:
        return "approve", ""
    run_id, scope = target
    if not is_main_agent_context(payload) or _delegated_session.is_delegated(os.environ):
        append_stop_log(session_id, "approve_run_skill_delegated_session", {})
        return "approve", ""

    if is_pending_async_work_from_payload(payload, session_id, session_state=read_state(session_id)):
        append_stop_log(session_id, "approve_run_skill_pending_async", {})
        return "approve", ""
    if _reserves_compaction(payload):
        append_stop_log(session_id, "approve_run_skill_compaction_reserved", {})
        return "approve", ""

    checked = {"run_id": run_id, "checked_at": datetime.datetime.now().astimezone().isoformat()}
    try:
        notes = run_skill_isolation.report_destination(_private_notes.default_private_notes())
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        append_stop_log(session_id, "run_skill_report_check_error", {**checked, "error": str(error)})
        return "notify_user", _notice(SKILL_TRIAL_SAVE_TARGET_MISSING, tag="warn", removable_cause=True)
    confirmed_unsynced = False
    name = ""
    try:
        gap, name = report_sync(target, notes=notes)
        saved = gap is None
        confirmed_unsynced = gap is not None and gap.confirmed_unsynced
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        append_stop_log(session_id, "run_skill_report_check_error", {**checked, "error": f"{type(error).__name__}: {error}"})
        saved = False
    if saved:
        append_stop_log(session_id, "approve_run_skill_report_saved", checked)
        return "approve", ""

    if scope == _weekly_work.DEFINITIONS["ui-sweep"].scope:
        last_message = payload.get("last_assistant_message")
        if isinstance(last_message, str) and any(
            line.startswith(_EVIDENCE_DELIVERY_FAILED) and line.removeprefix(_EVIDENCE_DELIVERY_FAILED).strip()
            for line in report_lines(last_message)
        ):
            append_stop_log(session_id, "approve_run_skill_evidence_delivery_failed", {"run_id": run_id, "scope": scope})
            return "approve", ""

    append_stop_log(
        session_id,
        "warn_run_skill_report_unsaved",
        {**checked, "scope": scope, "report_check": "unsaved" if confirmed_unsynced else "unknown"},
    )
    reason = _notice(
        skill_report_unsaved(playbook=str(completion_playbook_path())),
        tag="warn",
        removable_cause=True,
    )
    return "notify_user", reason
