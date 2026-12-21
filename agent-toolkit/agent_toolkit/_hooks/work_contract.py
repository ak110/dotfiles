from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import pathlib
import re

from agent_toolkit._common import delegated_session
from agent_toolkit._common.delegated_session import RECORD_NAME
from agent_toolkit._common.session_state import read_state, update_state
from agent_toolkit._hooks import notice as notice_module
from agent_toolkit._hooks.notice import NoticeText, resolve_notice
lazy from agent_toolkit._agents_server import delegation_ownership
lazy from agent_toolkit._atk import managed_temp
lazy from agent_toolkit._common import markdown_headings, registry_index, session_registry, state_paths
lazy from agent_toolkit._hooks.notice_render import delegated_work_contract_notice

DELEGATED_NOTICE_KEY = "whole_contract_notified"
DELEGATED_LAUNCH_KEY = "whole_contract_launch"
"""委譲先が起動時に受け取った全体作業契約の所在と本文識別子。登録簿の起動本文から1回だけ求めて保持する。"""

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
            resolution = session_registry.resolve(session_id)
        except OSError, ValueError:
            resolution = None
        if resolution is not None and (info := resolution.resume_info or resolution.handoff_info) is not None:
            path = delegated_session.prompt_own_contract_path(info.launch_info.prompt, managed_temp.temp_root_path())
            if path is not None:
                return path
    directory = managed_temp.find_session_temp(session_id)
    return directory / RECORD_NAME if directory is not None else None


def observe_input(session_id: str) -> tuple[str, str] | None:
    path = record_path(session_id)
    try:
        updated = path.stat().st_mtime if path is not None and path.is_file() else None
    except OSError:
        updated = None
    observed: dict = {}

    def count(state: dict) -> dict:
        state = {**state, "work_contract_input_sequence": state.get("work_contract_input_sequence", 0) + 1}
        if updated is None:
            return state
        previous = state.get("work_contract_observed_mtime")
        if previous is None:
            inputs, partial = 1, True
        elif previous != updated:
            inputs, partial = 1, False
        else:
            inputs, partial = (
                state.get("work_contract_inputs_since_update", 0) + 1,
                state.get("work_contract_count_partial", True),
            )
        observed.update(inputs=inputs, partial=partial)
        return {
            **state,
            "work_contract_observed_mtime": updated,
            "work_contract_inputs_since_update": inputs,
            "work_contract_count_partial": partial,
        }

    update_state(session_id, count)
    resolve_notice(session_id, "pretooluse", "main", subject="main")
    if path is None or updated is None:
        return None
    location = short_notice(path)
    try:
        with path.open("rb") as file:
            content = hashlib.file_digest(file, "sha256").hexdigest()
    except OSError as error:
        cause = type(error).__name__
        return location + f"（原本の本文識別子を確認できなかった: {cause}）。", f"{path}\n{cause}"
    version = f"{path}\n{content}"
    if not observed:
        return location, version
    scope = "今回を含む。初回観測より前は不明" if observed["partial"] else "今回を含む"
    return (
        location + f"\n作業契約の最終更新後の実ユーザー発話: {observed['inputs']}件（{scope}）。更新漏れの件数ではない。",
        version,
    )


def reset_notice(session_id: str) -> None:
    update_state(
        session_id,
        lambda state: {key: value for key, value in state.items() if key != DELEGATED_NOTICE_KEY},
    )
    resolve_notice(session_id, "pretooluse", "main", subject="main")


@dataclasses.dataclass(frozen=True)
class DelegatedLaunch:
    """委譲先の起動本文が渡した、全体作業契約と引き継ぎ記録の所在。"""

    whole_contract: pathlib.Path | None = None
    whole_contract_sha256: str | None = None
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
        return session_registry.resolve(session_id)
    except OSError, ValueError:
        return None


def _launch_of(resolution: session_registry.SessionResolution) -> DelegatedLaunch | None:
    info = resolution.resume_info or resolution.handoff_info
    if info is None:
        return None
    prompt = info.launch_info.prompt
    path = delegated_session.prompt_whole_contract_path(prompt)
    return DelegatedLaunch(
        whole_contract=path,
        whole_contract_sha256=delegated_session.prompt_whole_contract_digest(prompt) if path is not None else None,
        handoff=delegated_session.prompt_handoff_path(prompt),
    )


def _delegated_sections_digest(body: bytes) -> str | None:
    try:
        sections = markdown_headings.h2_section_bodies(body.decode("utf-8"))
    except UnicodeError:
        return None
    relevant = []
    for title in ("目的", "守る制約"):
        matches = ["\n".join(lines).strip("\n") for heading, lines in sections if heading == title]
        if len(matches) != 1:
            return None
        relevant.extend(matches)
    return hashlib.sha256(json.dumps(relevant, ensure_ascii=False).encode("utf-8")).hexdigest()


def _launched_contract(session_id: str) -> tuple[pathlib.Path, str, str | None] | None:
    recorded = read_state(session_id).get(DELEGATED_LAUNCH_KEY)
    if not isinstance(recorded, dict):
        launch = delegated_launch(session_id)
        if launch is None:
            return None
        recorded = (
            {"path": str(launch.whole_contract), "sha256": launch.whole_contract_sha256}
            if launch.whole_contract is not None and launch.whole_contract_sha256 is not None
            else {}
        )
        if launch.whole_contract is not None and recorded:
            try:
                body = launch.whole_contract.read_bytes()
            except OSError:
                pass
            else:
                if hashlib.sha256(body).hexdigest() == launch.whole_contract_sha256 and (
                    sections := _delegated_sections_digest(body)
                ):
                    recorded["sections_sha256"] = sections
        update_state(session_id, lambda state: {DELEGATED_LAUNCH_KEY: recorded, **state})
        recorded = read_state(session_id).get(DELEGATED_LAUNCH_KEY, recorded)
    if not isinstance(recorded, dict):
        return None
    path, digest, sections = recorded.get("path"), recorded.get("sha256"), recorded.get("sections_sha256")
    if not isinstance(path, str) or not isinstance(digest, str):
        return None
    return pathlib.Path(path), digest, sections if isinstance(sections, str) else None


def delegated_notice(session_id: str, *, agent: str = "main") -> tuple[NoticeText, str | None] | None:
    if not session_id or not delegated_session.is_delegated(os.environ):
        return None
    launched = _launched_contract(session_id)
    if launched is None:
        return None
    path, delivered, delivered_sections = launched
    try:
        body = path.read_bytes()
    except OSError:
        return delegated_work_contract_notice(path=str(path), readable=False), None
    current = hashlib.sha256(body).hexdigest()
    if delivered_sections is not None and (current_sections := _delegated_sections_digest(body)) is not None:
        current, delivered = current_sections, delivered_sections
    notified = read_state(session_id).get(DELEGATED_NOTICE_KEY, {})
    seen = notified.get(agent, []) if isinstance(notified, dict) else []
    reference = seen[-1] if isinstance(seen, list) and seen else delivered
    if current == reference:
        return None
    item = delegated_work_contract_notice(path=str(path), readable=True)
    notice_module.stage_delivery(item.body, session_id, DELEGATED_NOTICE_KEY, agent, current, replace=True)
    return item, current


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
    return (physical - outgoing) | incoming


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
