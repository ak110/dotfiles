"""コマンドフックからセッションの種別と自動名を管理する。

`process-wi`の全リポジトリの実行に別の名前を付けるのは、一覧でほかの実行と区別できるようにするためである
（2026年11月29日のユーザー指摘）。Function hooksで命名する案は組織向け設定で省略されると命名できず、
SessionStartだけで命名する案はclear後を取りこぼすため採らない。
`add-awi-by-user`は種別だけの名前を付けず、依頼の内容を区別できるClaude Codeの自動題名に任せる。
pyfltr: allow-comment(判断の理由)
"""

from agent_toolkit._common import skill_modes
from agent_toolkit._common.session_state import read_state, update_state

_ALL_REPOS_TITLE = "process-wi all-repos"


def observe_add_awi(session_id: str, skill: str) -> None:
    if skill.removeprefix("agent-toolkit:") == "add-awi-by-user":
        update_state(session_id, lambda state: {**state, "add_awi_skill_invoked": True})


def observe_prompt(session_id: str, typed_name: str, work: str | None) -> None:
    """通常の返答では前の作業を保ち、次の作業が分かった時だけ切り替える。
    入れ子のスキルと区別するため、発話ごとに最初の作業を起点とする。
    pyfltr: allow-comment(判断の理由)
    """
    if work or typed_name == "agent-toolkit:atk-mode":
        update_state(session_id, lambda state: {**state, "wi_source": work, "wi_source_pending": not work})
    else:
        update_state(
            session_id,
            lambda state: (
                {**state, "wi_source_pending": True} if state.get("wi_source") and not state.get("wi_source_pending") else None
            ),
        )


def observe_skill(session_id: str, skill: str, arguments: str | None = None) -> None:
    resolved, _ = skill_modes.resolve_work(skill, arguments)
    if work := skill_modes.entry_work(resolved):
        update_state(
            session_id,
            lambda state: (
                {**state, "wi_source": work, "wi_source_pending": False}
                if state.get("wi_source_pending") or not state.get("wi_source")
                else None
            ),
        )
    if skill.removeprefix("agent-toolkit:") != "process-wi":
        return
    mode, _ = skill_modes.split_mode(skill, arguments)
    update_state(session_id, lambda state: {**state, "session_title_kind": mode or "process-wi"})


def proposed_title(session_id: str, current: object) -> str | None:
    state = read_state(session_id)
    kind = state.get("session_title_kind", "")
    title = _ALL_REPOS_TITLE if kind == "all-repos" else kind if isinstance(kind, str) else ""
    if not title or title == current or current and current != state.get("last_hook_session_title"):
        return None

    def save(record: dict) -> dict:
        record["last_hook_session_title"] = title
        return record

    return title if update_state(session_id, save) else None
