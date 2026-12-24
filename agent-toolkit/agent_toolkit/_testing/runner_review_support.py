"""runnerで動いた実行レビューの記録を作る、レーンの試験の補助。  pyfltr: allow-comment"""

from __future__ import annotations

from agent_toolkit._agents_server import peer_sessions, service_state, state_resume
from agent_toolkit._common import agents_db


def record_review(tree: str, *bodies: str, name: str = "conversation", active: str = "2099-01-01") -> None:
    """runnerで動いた実行レビューの、返却までの記録を担当のDBへ置く。  pyfltr: allow-comment"""
    requests = [f"再レビューせよ\nround: {number}" for number in range(2, len(bodies) + 1)]
    resume = state_resume.SessionResumeState(
        session_id=name,
        cwd=tree,
        model=None,
        effort=None,
        engine="claude",
        prompt="次の文書の手順を実行せよ。\n入力:\nレビュー基準: WI\n",
        task_role="exec-review.subagent.md",
        created_at="2099-01-01T00:00:00+00:00",
        last_model_response_at=f"{active}T00:00:00+00:00",
        followup_prompts=tuple(requests),
        final_responses=tuple(enumerate(bodies, 1)),
        turn_seq=len(bodies),
        status="completed",
    )
    with agents_db.connect() as connection:
        agents_db.adopt(
            connection,
            name,
            caller={},
            resume=service_state._StateCodec().encode(resume),  # pylint: disable=protected-access
            row={},
            owner_root="root",
            owner_writer="writer",
            launcher=None,
            cwd=tree,
            plugin_root="",
        )
    assert isinstance(peer_sessions.launch_records()[name]["final_responses"], tuple)
