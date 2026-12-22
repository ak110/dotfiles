from __future__ import annotations

import json
import pathlib
from collections.abc import Mapping
from typing import Any

from agent_toolkit._agents_server import codex_resume_state
from agent_toolkit._agents_server.state import SessionResumeState
from agent_toolkit._agents_server.tool_descriptions import HANDOFF_MODEL_INPUTS
from agent_toolkit._common import agents_db, session_launchers, session_registry, task_documents
lazy from agent_toolkit._agents_server import session_handoff

FINISH_DRAFT = "指定された執筆候補が使えません。依頼元が自分で下書きを仕上げ、内容を確認してください。"
RESTART_AGENT = (
    "枠の解除を待てるなら同じ担当へ`send_message`で続ける。待てなければ`model_type`に別の候補を指定し、"
    "同じ依頼で新しく起動する（調査とコマンドの担当は`handoff_from`で交代できない）。"
)
_REVIEW_ROLE = "exec-review"
_REVIEW_HANDOFF_INPUTS = (
    "前任は実行レビューの担当のため、同じ起動の`prompt`へ今の`round`・`対象HEAD`（完全OID）・`前回確認版`を書く"
    "（後任は前任の最初の依頼の値で判定しうる）。"
)


def _registered(session_id: object, state_root: pathlib.Path | None) -> session_registry.ResumeInfo | None:
    if not isinstance(session_id, str):
        return None
    try:
        resolution = session_registry.resolve(session_id, state_root=state_root)
    except OSError, ValueError:
        return None
    return resolution.resume_info or resolution.handoff_info


def _availability_failure(result: Mapping[str, Any], state_root: pathlib.Path | None) -> bool:
    """後任の候補を外す判定と同じ条件で、前任の失敗が可用性によるかを返す。  pyfltr: allow-comment

    結果に無いturnの番号と出力の観測は、登録簿の記録で補う。
    """
    if result.get("status") != "failed":
        return False
    turn_seq, observed = result.get("turn_seq"), result.get("model_output_observed")
    if (turn_seq is None or observed is None) and (info := _registered(result.get("session_id"), state_root)) is not None:
        turn_seq = info.turn_seq if turn_seq is None else turn_seq
        observed = info.launch_info.model_output_observed if observed is None else observed
    predecessor = SessionResumeState(
        str(result.get("session_id") or ""),
        "",
        None,
        None,
        str(result.get("engine", "")),
        status="failed",
        error=result.get("error"),
        turn_seq=turn_seq or 0,
        model_output_observed=observed is True,
    )
    return session_handoff.availability_reason(predecessor) is not None


def _predecessor_role(session_id: str, state_root: pathlib.Path | None) -> str | None:
    info = _registered(session_id, state_root)
    if info is None:
        return None
    if info.launch_info.task_role:
        return pathlib.Path(info.launch_info.task_role).name.removesuffix(task_documents.TASK_DOCUMENT_SUFFIX)
    path = task_documents.launched_task_document(info.launch_info.prompt)
    return path.name.removesuffix(task_documents.TASK_DOCUMENT_SUFFIX) if path else None


def successor_next_action(session_id: object, state_root: pathlib.Path | None = None) -> str | None:
    """前任の登録に後任が確定していれば、同じ前任から起動し直さず既存の後任を確かめる案内を返す。  pyfltr: allow-comment

    2026-11-29、後任の起動後に回収した前任の終了結果が引き継ぎを案内し、同じ前任から後任が2件起動した。
    """
    if not isinstance(session_id, str) or not session_launchers.valid_launcher(session_id):
        return None
    try:
        successor = session_registry.handoff_successor(session_id, state_root=state_root)
    except OSError:
        return None
    if successor is None:
        return None
    return (
        f"前任 {session_id} は後任 {successor} へ引き継ぎ済み。"
        f"同じ前任から後任を起動し直さず、`show`に後任 {successor} を指定して作業を確認する"
    )


def _writing_exhausted(result: Mapping[str, Any]) -> bool:
    if result.get("model_type") != "write":
        return False
    from agent_toolkit._atk import config, config_resolution

    try:
        value, origin = config_resolution.stage_model_candidates("write", launch_kind="write")
        if origin not in {"user", "temporary"}:
            return False
        usable = config_resolution.usable_user_candidates("write", value, "write")
        if not usable:
            return True
        failed = {(result.get("engine"), result.get("model"), result.get("effort") or "medium")}
        for item in result.get("excluded_candidates") or ():
            if isinstance(item, dict):
                failed.add((item.get("engine"), item.get("model"), item.get("effort") or "medium"))
        return not set(config.parse_stage_model_candidates(usable)).difference(failed)
    except OSError, ValueError:
        return False


def result_next_action(result: Mapping[str, Any], *, state_root: pathlib.Path | None = None) -> str | None:
    engine = str(result.get("engine", ""))
    status = str(result.get("status", ""))
    error = result.get("error")
    if (
        engine == "codex"
        and status == "failed"
        and isinstance(error, dict)
        and error.get("codexErrorInfo") == codex_resume_state.WRITER_CONFLICT
    ):
        return codex_resume_state.WRITER_CONFLICT_NEXT_ACTION
    unavailable = _availability_failure(result, state_root)
    if not unavailable and not (engine == "codex" and codex_resume_state.handoff_failure(status, error)):
        return None
    session_id = result.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        return None
    if (existing := successor_next_action(session_id, state_root)) is not None:
        return existing
    if agents_db.is_agent_id(session_id):
        return RESTART_AGENT
    if unavailable and _writing_exhausted(result):
        return FINISH_DRAFT
    identifier = json.dumps(session_id, ensure_ascii=False)
    action = f'`start`へ`{{"handoff_from": {identifier}}}`を渡して引き継ぐ。{HANDOFF_MODEL_INPUTS}'
    if _predecessor_role(session_id, state_root) == _REVIEW_ROLE:
        # 2026-12-08、round5の後任がround1の対象HEADで判定した。追送は自由文で今の入力を取り出せない。  # pyfltr: allow-comment
        action += _REVIEW_HANDOFF_INPUTS
    return action
