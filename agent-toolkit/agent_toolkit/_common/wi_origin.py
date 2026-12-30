from collections.abc import Mapping

from agent_toolkit._common import delegated_session, mcp_environment, skill_modes
lazy from agent_toolkit._common import session_state


def name(value: str | None) -> str | None:
    work = (value or "").strip().removeprefix("agent-toolkit:")
    if work in ("", "agent", "human", "user", "all", skill_modes.ENTRY_SKILL):
        return None
    return "session-review" if work == "review-session" else work


def current(environment: Mapping[str, str]) -> str | None:
    if inherited := environment.get(delegated_session.WI_SOURCE_ENV):
        return name(inherited)
    if scope := skill_modes.launched_scope(environment.get(mcp_environment.SESSION_START_INPUT_ENV, "")):
        return name(scope.partition(" ")[0])
    if session := delegated_session.current_conversation_session_id(environment):
        work = session_state.read_state(session).get("wi_source")
        return name(work) if isinstance(work, str) else None
    return None
