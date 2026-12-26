from __future__ import annotations

import dataclasses
import json
import os
import pathlib
import re

from agent_toolkit._common import delegated_session
from agent_toolkit._common.delegated_session import RECORD_NAME, STARTUP_REQUEST_NAME
from agent_toolkit._common.session_state import read_state, update_state
lazy from agent_toolkit._agents_server import delegation_ownership
lazy from agent_toolkit._atk import managed_temp
lazy from agent_toolkit._common import agents_db, registry_index, session_registry, state_paths

_LONG_CONTRACT_CHARACTERS = 4_000
# 上限の直前まで短くしただけでは、次の書き足しでまた超える。 pyfltr: allow-comment(判断の理由)
_SHORTENED_CONTRACT_CHARACTERS = 3_000
_WRITE_CHECK_KEY = "work_contract_checked_mtime_ns"
_LENGTH_CHECK_KEY = "work_contract_checked_length"

RETURN_CRITERION = (
    "要求・制約が変わったら、成果物を編集する前に作業契約を直してください"
    "（`agent-toolkit:work-contract/SKILL.md`「追加入力の統合」）。"
)


SHORT_NOTICE = "作業契約のファイルを読み取りツールで全文読み、現行の目的と要求を確認してください: "


def short_notice(path: pathlib.Path) -> str:
    return SHORT_NOTICE + f"`{path}`"


def exists(session_id: str) -> bool:
    path = record_path(session_id)
    return path is not None and path.is_file()


def record_path(session_id: str) -> pathlib.Path | None:
    if delegated_session.is_delegated(os.environ):
        try:
            resolution = session_registry.resolve_conversation(session_id)
        except OSError, ValueError:
            resolution = None
        if resolution is not None and (info := resolution.resume_info or resolution.handoff_info) is not None:
            request = delegated_session.prompt_own_request_path(info.launch_info.prompt, managed_temp.temp_root_path())
            if request is not None:
                return request.with_name(RECORD_NAME)
    directory = managed_temp.find_session_temp(session_id)
    return directory / RECORD_NAME if directory is not None else None


def own_records(session_id: str) -> list[pathlib.Path]:
    record = record_path(session_id)
    return [] if record is None else [path for path in (record.with_name(STARTUP_REQUEST_NAME), record) if path.is_file()]


@dataclasses.dataclass(frozen=True)
class DelegatedLaunch:
    whole_contract: pathlib.Path | None = None
    handoff: str | None = None


def delegated_launch(session_id: str) -> DelegatedLaunch | None:
    resolution = _resolve(session_id)
    return None if resolution is None else _launch_of(resolution)


def _resolve(session_id: str) -> session_registry.SessionResolution | None:
    if not re.fullmatch(r"[0-9A-Za-z_-]+", session_id):
        return None
    try:
        return session_registry.resolve_conversation(session_id)
    except OSError, ValueError:
        return None


def _launch_of(resolution: session_registry.SessionResolution) -> DelegatedLaunch | None:
    info = resolution.resume_info or resolution.handoff_info
    if info is None:
        return None
    prompt = info.launch_info.prompt
    return DelegatedLaunch(
        whole_contract=delegated_session.prompt_whole_contract_path(prompt),
        handoff=delegated_session.prompt_handoff_path(prompt),
    )


def write_error(session_id: str, tool_input: dict, *, writes: bool) -> str | None:
    """初めて見た契約は、サーバーが作ったものを読んだだけの場合があるため、更新時刻だけを控える。
    pyfltr: allow-comment(判断の理由)
    """
    if RECORD_NAME not in json.dumps(tool_input, ensure_ascii=False):
        return None
    path = record_path(session_id)
    if path is None:
        return None
    try:
        updated = path.stat().st_mtime_ns
        length = len(path.read_text(encoding="utf-8").rstrip("\n"))
    except OSError, UnicodeError:
        return None
    checked = read_state(session_id)
    previous = checked.get(_WRITE_CHECK_KEY)
    if previous == updated:
        return None
    update_state(session_id, lambda state: {**state, _WRITE_CHECK_KEY: updated, _LENGTH_CHECK_KEY: length})
    if length <= _LONG_CONTRACT_CHARACTERS or (previous is None and not writes):
        return None
    if (previous_length := checked.get(_LENGTH_CHECK_KEY)) is not None and length < previous_length:
        return None
    return (
        f"作業契約が{_LONG_CONTRACT_CHARACTERS}文字を超えています（{length}文字）: `{path}`。"
        "次の作業へ進む前に、`agent-toolkit:work-contract/SKILL.md`「記録する内容」に従い、"
        "`## 完遂事項`の要求の行（済んだ要求も含む）と現行の制約は消さず、"
        "セッション記録・WI・計画・Git履歴から戻せる履歴と、終えた細かい作業の行を除いて、"
        f"{_SHORTENED_CONTRACT_CHARACTERS}文字以下まで短くしてください。"
    )


def owned_delegations(session_id: str) -> set[str]:
    state_root = state_paths.state_dir()
    physical = set(registry_index.delegation_children(state_root=state_root).get(session_id, []))
    outgoing = {grant.session_id for grant in delegation_ownership.physical_children(session_id) if grant.owner != session_id}
    incoming = {grant.session_id for grant in delegation_ownership.children(session_id)}
    own = agents_db.same_worker(session_id, state_root)
    runner = {agent.agent_id for agent in agents_db.launched(state_root) if agent.launcher in own}
    return (physical - outgoing) | incoming | runner


def notice(session_id: str) -> tuple[str, str] | None:
    path = record_path(session_id)
    if path is None or not path.is_file():
        return None
    try:
        path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        return (
            f"現行の作業契約を読めない（{type(error).__name__}）。\n"
            f"権限や文字コードの原因を解消した後、`{path}`を読み、現在の目的・要件を確かめてください。"
            "解消できなければ、セッションの原文と計画・WIから現在の目的・要件を確かめて作業を続け、"
            "所在と診断を委譲元（委譲元が無ければユーザー）へ報告してください。"
            f"{RETURN_CRITERION}"
        ), f"診断: {type(error).__name__}: {error}"
    return f"{short_notice(path)}\n{RETURN_CRITERION}", ""
