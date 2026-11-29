"""現行の作業契約の本文と、回答後に元の工程へ戻る基準を通知する。"""

from __future__ import annotations

import dataclasses
import hashlib
import os
import pathlib
import re

from agent_toolkit._common import delegated_session
from agent_toolkit._common.session_state import read_state, update_state
from agent_toolkit._hooks import notice as notice_module
from agent_toolkit._hooks.notice import resolve_notice
lazy from agent_toolkit._atk import managed_temp
lazy from agent_toolkit._common import session_registry, startup_documents

RECORD_NAME = "work-contract.md"
DELEGATED_NOTICE_KEY = "whole_contract_notified"
"""委譲先の主体ごとに、更新を案内した全体作業契約の版（SHA-256）を持つセッション状態の項目。"""
DELEGATED_LAUNCH_KEY = "whole_contract_launch"
"""委譲先が起動時に受け取った全体作業契約の所在と版。登録簿の起動本文から1回だけ求めて保持する。"""

NOTICE_BODY_LIMIT = 4_000
"""通知へ載せる契約本文の上限（文字）。

Claude Codeは`additionalContext`を10,000文字で保存先とプレビューへ置き換えるため、
同じ入力で届く他の通知と合わせても上限へ収まる値にする。超える本文は所在だけを示す。
"""

RETURN_CRITERION = (
    "要求・制約・訂正を含む発話を受けたら、成果物を編集する前に、作業が長引いても目的を見失わないよう、作業契約の「目的」「完遂事項」「守る制約」の該当箇所へ反映してください。"
    "質問、状況照会、継続だけなら更新しない。"
    "要求の統合・回答後の再開・完了判断は、`agent-toolkit/skills/atk-mode/references/work-contract.md`"
    "「追加入力の統合」「更新する時点」「工程境界での要求と成果の確認」に従ってください。"
)


SHORT_NOTICE = "作業契約の原本を読み、現行の目的と要求を確認してください: "
"""通知の上限に本文が収まらない場合に、一時領域の通知へ加える所在の1行。"""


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
        return location + f"（原本の版を確認できなかった: {cause}）。", f"{path}\n{cause}"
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
    """起動本文へ全文を入れた時点の全体作業契約の版。本文を入れていない起動では`None`とする。"""
    handoff: str | None = None


def delegated_launch(session_id: str) -> DelegatedLaunch | None:
    """`agents_server`の登録簿にある起動本文から、委譲先が受け取った全体作業契約と引き継ぎ記録の所在を返す。

    登録簿に無いsession（組み込みの委譲機能の子や、登録前の起動）は`None`とする。
    """
    if not re.fullmatch(r"[0-9A-Za-z_-]+", session_id):
        return None
    try:
        resolution = session_registry.resolve(session_id)
    except OSError, ValueError:
        return None
    info = resolution.resume_info or resolution.handoff_info
    if info is None:
        return None
    prompt = info.launch_info.prompt
    path = delegated_session.prompt_whole_contract_path(prompt)
    return DelegatedLaunch(
        whole_contract=path,
        whole_contract_sha256=startup_documents.delivered_versions(prompt).get(path) if path is not None else None,
        handoff=delegated_session.prompt_handoff_path(prompt),
    )


def _launched_contract(session_id: str) -> tuple[pathlib.Path, str] | None:
    """起動時に全文を受け取った全体作業契約の所在と版を、セッション状態の記録から返す。

    初回だけ登録簿を読み、結果を記録する。登録簿にまだ無いsessionは記録せず、次の操作で再び読む。
    """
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
        update_state(session_id, lambda state: {**state, DELEGATED_LAUNCH_KEY: recorded})
    path, digest = recorded.get("path"), recorded.get("sha256")
    return (pathlib.Path(path), digest) if isinstance(path, str) and isinstance(digest, str) else None


def delegated_notice(session_id: str, *, agent: str = "main") -> tuple[str, str] | None:
    if not session_id or not delegated_session.is_delegated(os.environ):
        return None
    launched = _launched_contract(session_id)
    if launched is None:
        return None
    path, delivered = launched
    try:
        current = hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return (
            f"全体作業契約を読めない。原本: `{path}`。",
            "委譲元へ原本の所在と読取可能性を確認してください。",
        )
    notified = read_state(session_id).get(DELEGATED_NOTICE_KEY, {})
    seen = notified.get(agent, []) if isinstance(notified, dict) else []
    if current == delivered or current in seen:
        return None
    text = f"全体作業契約が起動後に更新された。原本: `{path}`。"
    notice_module.stage_delivery(text, session_id, DELEGATED_NOTICE_KEY, agent, current)
    return text, "原本を全文読み、現行要求と「暫定規範」を確かめて続行へ適用してください。"


def notice(session_id: str, *, budget: int = NOTICE_BODY_LIMIT) -> str | None:
    """既存の作業契約の本文を参照資料として返す。要求の統合と達成はエージェントが判定する。

    本文を毎回届けるのは、所在だけの通知では質問へ回答した後に契約を読み直さず、元の工程へ戻らない事例があったためである。
    `budget`を超える場合と読取に失敗した場合は、本文の代わりに非遮断の案内を返す。
    """
    path = record_path(session_id)
    if path is None or not path.is_file():
        return None
    try:
        body = path.read_bytes().decode("utf-8").rstrip("\n")
    except (OSError, UnicodeDecodeError) as error:
        return (
            f"現行の作業契約を読めない（{type(error).__name__}: {error}）。\n"
            f"権限や文字コードの原因を解消した後、`{path}`を読み、現在の目的・要件を確かめてください。"
            "解消できなければ、会話の原文と計画・WIから現在の目的・要件を確かめて作業を続け、"
            "所在と診断を委譲元（委譲元が無ければユーザー）へ報告してください。"
            f"{RETURN_CRITERION}"
        )
    if len(body) > budget:
        return (
            f"現行の作業契約は通知の上限{budget}文字を超える。`{path}`を読み、現在の目的・要件を確かめてください。"
            "発話の転記、時刻、経緯、完了した要求、保存済みのAWIへ移した要求が残っていれば、"
            "`agent-toolkit:atk-mode/references/work-contract.md`「更新する時点」に従って現在の目的・要件だけに書き直してください。"
            f"{RETURN_CRITERION}"
        )
    return f"現行の作業契約（機械生成の参照資料。原本: `{path}`）:\n{body}\n\n{RETURN_CRITERION}"
