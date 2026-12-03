"""稼働中のprocess-loopの配下で、作業を残して終わったレーン担当を既存の`handoff_from`で引き継ぐ判定。  pyfltr: allow-comment

対象は、統括が起動したレーン担当のうち、終了済みで、割当・工程・実行の記録から未完の工程と前任の書き込み停止を確認できたものに限る。
正常完了、統括の判断を待つ区切り、待機表明、続行できない区分、意図した中止、停止の理由を確定できない失敗には作用しない。
起動の受付・後任の一意性・起動前失敗の扱いは、手動の`start(handoff_from=...)`と同じ経路に任せる。
"""

from __future__ import annotations

import contextvars
import dataclasses
import json
import pathlib
import re
import subprocess
from collections.abc import Mapping

lazy import yaml

from agent_toolkit._agents_server import codex_resume_state, engine_availability, result_contract
from agent_toolkit._agents_server.state import SessionState
from agent_toolkit._atk import lane_activity, lane_records
from agent_toolkit._atk.wi import process_loop_log
from agent_toolkit._common import process_loop_session, session_launchers, session_registry, task_documents
from agent_toolkit._git import command as git_command

STOP_REASON_KEY = "stopReason"
STOP_EVIDENCE_KEY = "stopEvidence"
STOP_PRECOMPACT_HOOK = "precompactHook"
STOP_COMPACTION = "compaction"
STOP_UNKNOWN = "unknown"

# 同じレーンで自動の後任が続けて失敗する場合に、起動を繰り返し続けない上限。  pyfltr: allow-comment
# 起動のたびに新しい担当が作業ツリーへ入るため、同じ原因の失敗では手動の判断へ戻す。  pyfltr: allow-comment
MAX_CONSECUTIVE_HANDOFFS = 3


@dataclasses.dataclass(frozen=True)
class Recovery:
    root: str
    predecessor: str
    turn_seq: int
    reason: str
    progress: dict[str, object] | None = None


AUTOMATIC_HANDOFF: contextvars.ContextVar[Recovery | None] = contextvars.ContextVar("automatic_lane_handoff", default=None)

# 統括の判断・入力を待つ区切り。返却の先頭行がこれらなら、作業の残りがあっても後任を起動しない。  pyfltr: allow-comment
_OWNER_WAIT_HEADS = frozenset({"計画作成完了", "計画検査完了", "計画なし準備完了", "統合準備完了"})


def failure_reason(error: object) -> str | None:
    """後任で続けられる失敗の理由を返す。理由不明と可用性の失敗は`None`。  pyfltr: allow-comment"""
    if not isinstance(error, dict):
        return None
    stop = error.get(STOP_REASON_KEY)
    if stop == STOP_PRECOMPACT_HOOK:
        return "圧縮前フックによる停止"
    if stop == STOP_COMPACTION:
        return "圧縮中の停止"
    if stop == STOP_UNKNOWN:
        return None
    info = error.get("codexErrorInfo")
    status = error.get("apiErrorStatus")
    # 利用上限・過負荷・認証の失敗は後任でも同じ失敗になるため、既存の待機と候補切替に任せる。  pyfltr: allow-comment
    if info in {"usageLimitExceeded", codex_resume_state.WRITER_CONFLICT} or (
        isinstance(status, int) and status in engine_availability.ENGINE_UNAVAILABLE_API_ERROR_STATUS
    ):
        return None
    if codex_resume_state.handoff_failure("failed", error):
        return "実行エラー"
    if info not in (None, "", "unknown") or (isinstance(status, int) and status >= 500):
        return "実行エラー"
    return None


def candidate(session: SessionState) -> str | None:
    if (
        session.task_role != "exec.subagent.md"
        or not session.result_available
        or session.interrupt_requested
        or session.status not in {"completed", "failed"}
        # モデルの出力を一度も観測していない担当は、後任でも同じ起動の失敗を繰り返しうる。  pyfltr: allow-comment
        or not session.model_output_observed
    ):
        return None
    message = session.agent_message.strip()
    head = message.partition("\n")[0].strip()
    if (
        head in _OWNER_WAIT_HEADS
        or result_contract.is_session_wait_statement(session, message)
        or any(line.strip().startswith("続行できない区分:") for line in message.splitlines())
    ):
        return None
    if session.status == "completed":
        return "空の結果" if not message else "未完の工程を残した完了"
    return failure_reason(session.error)


def handoff_depth(session: SessionState, sessions: Mapping[str, SessionState]) -> int:
    depth = 0
    seen = {session.session_id}
    current = session.handoff_predecessor
    while current is not None and current not in seen:
        depth += 1
        seen.add(current)
        previous = sessions.get(current)
        current = previous.handoff_predecessor if previous is not None else None
    return depth


def active_root(owner: str, environment: Mapping[str, str], state_root: pathlib.Path) -> str | None:
    root = process_loop_session.identified_process_loop_session_id(environment)
    if root is None or not lane_records.ID.fullmatch(root) or process_loop_log.abort_path().exists():
        return None
    lineage: set[str] = set()
    registry = session_registry.registry_directory(state_root)
    identifier: str | None = owner
    while identifier and lane_records.ID.fullmatch(identifier) and identifier not in lineage:
        lineage.add(identifier)
        if identifier == root:
            resolution = session_registry.resolve(root, state_root=state_root)
            info = resolution.resume_info
            # process-loopは統括を`model_type=cli`で登録する（`_atk/wi/process_loop_session.py`）。  pyfltr: allow-comment
            if resolution.state is session_registry.Resolution.RUNNING and info is not None and info.model_type == "cli":
                return root
            return None
        identifier = session_launchers.read_launcher(registry / f"{identifier}.json")
    return None


def recoverable_assignment(
    session: SessionState,
    request: Recovery,
    owner: str,
    environment: Mapping[str, str],
    state_root: pathlib.Path,
    *,
    after_release: bool = False,
) -> bool:
    """割当・工程・実行の記録から、前任が未完の工程を残して書き込みを止めたことを確かめる。  pyfltr: allow-comment

    `after_release`は前任の実行プロセスを解放した後の確認で、作業ツリーを使うプロセスが残っていないことも求める。
    """
    if (
        request.predecessor != session.session_id
        or request.turn_seq != session.turn_seq
        or request.reason != candidate(session)
        or active_root(owner, environment, state_root) != request.root
    ):
        return False
    record = _lane_record(session, state_root)
    if record is None:
        return False
    integration = record.get("integration")
    if isinstance(integration, dict) and integration.get("phase") == "finalized":
        return False
    try:
        selection = lane_records.read_selection(record)
    except OSError, ValueError, yaml.YAMLError:
        return False
    if selection is None or not set(selection["lane_wis"]) - set(selection["processed_wis"]):
        return False
    worktree = pathlib.Path(session.cwd)
    return not lane_activity.unowned_writers((worktree,), frozenset()) and (
        not after_release or lane_activity.process_activity(worktree) is None
    )


def _lane_record(session: SessionState, state_root: pathlib.Path) -> dict | None:
    try:
        params = task_documents.task_prompt_inputs(session.prompt)
    except ValueError:
        return None
    if params.get("担当種別") != "レーン担当":
        return None
    worktree = pathlib.Path(session.cwd)
    lane = params.get("レーン識別子", "")
    path = pathlib.Path(params.get("所有登録", ""))
    if (
        not path.is_absolute()
        or path.resolve().parent.parent != (state_root / "lanes").resolve()
        or path.name != f"{lane}.json"
        or not lane_records.LANE.fullmatch(lane)
        or not worktree.is_absolute()
        or not worktree.is_dir()
    ):
        return None
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except OSError, UnicodeError, ValueError:
        return None
    if (
        not isinstance(record, dict)
        or record.get("worktree") != session.cwd
        or record.get("lane") != lane
        or record.get("selection_file") != params.get("選定結果の出力先ファイル")
        or record.get("teardown_done")
        or record.get("ready") is not True
    ):
        return None
    return record


def capture_progress(session: SessionState, state_root: pathlib.Path) -> dict[str, object] | None:
    record = _lane_record(session, state_root)
    if record is None:
        return None
    try:
        selection = lane_records.read_selection(record)
        processed = selection.get("processed_wis") if selection is not None else None
        if not isinstance(processed, list) or any(not isinstance(name, str) for name in processed):
            return None
        worktree = pathlib.Path(session.cwd)
        if not (worktree / ".git").exists():
            return None
        head = git_command.run(
            ["rev-parse", "--verify", "HEAD"], cwd=worktree, capture_output=True, text=True, check=True, timeout=2
        ).stdout.strip()
    except OSError, ValueError, subprocess.SubprocessError, yaml.YAMLError:
        return None
    if not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", head):
        return None
    return {"head": head, "processed_wis": sorted(set(processed))}


def did_not_progress(session_id: str, previous: dict | None, current: dict[str, object] | None) -> bool:
    if current is None or previous is None or previous.get("state") != "started":
        return False
    result = previous.get("result")
    return isinstance(result, dict) and result.get("session_id") == session_id and previous.get("automatic_progress") == current
