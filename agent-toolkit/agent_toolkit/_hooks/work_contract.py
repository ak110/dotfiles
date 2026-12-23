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
_WRITE_CHECK_KEY = "work_contract_checked_mtime_ns"

RETURN_CRITERION = (
    "要求・制約・訂正を含む発話を受けたら、成果物を編集する前に、作業が長引いても目的を見失わないよう、作業契約の「目的」「完遂事項」「守る制約」の該当箇所へ反映してください。"
    "質問、状況照会、継続だけなら更新しない。"
    "要求の統合と回答後の再開は、`agent-toolkit/skills/work-contract/SKILL.md`「追加入力の統合」に従ってください。\n"
    "更新と完了判断は、`agent-toolkit/skills/work-contract/SKILL.md`「更新する時点」「工程境界での要求と成果の確認」に従ってください。"
)


SHORT_NOTICE = "作業契約の原本を読み取りツールで全文読み、現行の目的と要求を確認してください: "


def short_notice(path: pathlib.Path) -> str:
    """本文の代わりに、既知の契約原本を読む操作を示す。"""
    return SHORT_NOTICE + f"`{path}`"


def exists(session_id: str) -> bool:
    """メインの作業契約が実在するかを返す。"""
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
    """委譲先が圧縮後に読み直す、自分の起動依頼と、自分で作った作業契約のうち実在するものを返す。  pyfltr: allow-comment"""
    record = record_path(session_id)
    return [] if record is None else [path for path in (record.with_name(STARTUP_REQUEST_NAME), record) if path.is_file()]


@dataclasses.dataclass(frozen=True)
class DelegatedLaunch:
    """委譲先の起動本文が渡した、全体作業契約と引き継ぎ記録の所在。"""

    whole_contract: pathlib.Path | None = None
    handoff: str | None = None


def delegated_launch(session_id: str) -> DelegatedLaunch | None:
    """`agents_server`の登録簿にある起動本文から、委譲先が受け取った全体作業契約と引き継ぎ記録の所在を返す。

    登録簿にないsession（組み込みの委譲機能の子や、登録前の起動）は`None`とする。
    """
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
    """会話のメインが自分の作業契約を書いた直後に、上限を超えていれば直し方を返す。

    書くか読むか分からない操作（`writes`が偽）では、前に見た時から更新された契約だけを対象にする。
    初めて見た契約は、サーバーが作ったものを読んだだけの場合があるため、更新時刻だけを控える。
    pyfltr: allow-comment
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
    previous = read_state(session_id).get(_WRITE_CHECK_KEY)
    if previous == updated:
        return None
    update_state(session_id, lambda state: {**state, _WRITE_CHECK_KEY: updated})
    if length <= _LONG_CONTRACT_CHARACTERS or (previous is None and not writes):
        return None
    return (
        f"作業契約が{_LONG_CONTRACT_CHARACTERS}文字を超えています（{length}文字）: `{path}`。"
        "次の作業へ進む前に、`agent-toolkit:work-contract/SKILL.md`「記録する内容」に従い、"
        "現行の要求・制約を保ち、原本から戻せる履歴を除いてください。"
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
    """圧縮後の作業契約の案内と、長さが変わる詳細（読めなかったときの診断）を返す。 pyfltr: allow-comment"""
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
