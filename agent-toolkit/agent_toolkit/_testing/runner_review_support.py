from __future__ import annotations

import pathlib

from agent_toolkit._agents_server import peer_sessions, service_state, state_resume
from agent_toolkit._common import agents_db, task_documents

_PLUGIN_ROOT = pathlib.Path(__file__).resolve().parents[2]


def record_review(tree: str, *bodies: str, name: str = "conversation", active: str = "2099-01-01") -> str:
    requests = [f"再レビューせよ\nround: {number}" for number in range(2, len(bodies) + 1)]
    resume = state_resume.SessionResumeState(
        session_id=name,
        cwd=tree,
        model=None,
        effort=None,
        engine="claude",
        prompt=f"{task_documents.task_prompt_header(task_documents.require_role_document(_PLUGIN_ROOT, 'exec-review'))}\n入力:\nレビュー基準: WI\n",
        task_role="exec-review.subagent.md",
        created_at="2099-01-01T00:00:00+00:00",
        last_model_response_at=f"{active}T00:00:00+00:00",
        followup_prompts=tuple(requests),
        final_responses=tuple(enumerate(bodies, 1)),
        turn_seq=len(bodies),
        status="completed",
        finalized_at=f"{active}T00:00:00+00:00",
    )
    with agents_db.connect() as connection:
        agent_id = agents_db.adopt(
            connection,
            name,
            caller={},
            resume=service_state._StateCodec().encode(resume),  # pylint: disable=protected-access
            row={
                name: getattr(resume, name)
                for name in ("engine", "cwd", "model", "effort", "model_type", "launch_kind", "prompt", "turn_seq", "status")
            },
            owner_root="root",
            owner_writer="writer",
            launcher=None,
            cwd=tree,
            plugin_root="",
        )
    assert isinstance(peer_sessions.launch_records()[name]["final_responses"], tuple)
    return agent_id
