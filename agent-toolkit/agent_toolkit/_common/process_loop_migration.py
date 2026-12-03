from __future__ import annotations

import dataclasses
import json
import os
import pathlib
import re
from collections.abc import Mapping

from agent_toolkit._common import (
    delegated_session,
    process_loop_session,
    runtime_environment,
    service_distribution,
    state_paths,
)

MIGRATION_ENV = "AGENT_TOOLKIT_PROCESS_LOOP_MIGRATION"
ACTIVE_HOME_ENV = "AGENT_TOOLKIT_PROCESS_LOOP_ACTIVE_MIGRATION_HOME"
SESSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,199}\Z")
CONTROL_TOOLS = frozenset({"send_message", "show", "kill"})


class LegacyInspectionError(RuntimeError):
    pass


def state_home_key() -> str:
    return "LOCALAPPDATA" if os.name == "nt" else "XDG_STATE_HOME"


def absolute_home(value: object) -> str:
    if not isinstance(value, str) or not pathlib.Path(value).is_absolute() or "\0" in value:
        raise ValueError("状態ホームには絶対パスを指定する")
    return str(pathlib.Path(value).resolve())


@dataclasses.dataclass(frozen=True)
class Migration:
    session: str
    claim: str
    old_home: str
    new_home: str
    lanes: tuple[str, ...]

    def install(self, environment: dict[str, str]) -> None:
        environment[state_home_key()] = self.new_home
        environment[process_loop_session.CONTROL_ROOT_ENV] = str(pathlib.Path(self.old_home) / "agent-toolkit")
        environment[MIGRATION_ENV] = json.dumps(dataclasses.asdict(self), ensure_ascii=False)

    def legacy_caller(self, caller: runtime_environment.CallerContext) -> runtime_environment.CallerContext:
        environment = {**caller.environment, state_home_key(): self.old_home}
        environment.pop(MIGRATION_ENV, None)
        environment.pop(process_loop_session.CONTROL_ROOT_ENV, None)
        return dataclasses.replace(caller, environment=environment)

    def routes(self, name: object, session: object, conversation: object, environment: Mapping[str, str]) -> bool:
        identities = (
            conversation,
            environment.get("CLAUDE_CODE_SESSION_ID"),
            environment.get("CODEX_THREAD_ID"),
            environment.get("AGENT_TOOLKIT_STATUS_HOST_SESSION"),
        )
        return (
            isinstance(name, str)
            and name in CONTROL_TOOLS
            and isinstance(session, str)
            and session in self.lanes
            and self.session in identities
            and all(value is None or value == self.session for value in identities)
            and not delegated_session.is_delegated(environment)
            and environment.get(process_loop_session.CLAIM_ENV) == self.claim
            and process_loop_session.is_identified_process_loop_session(self.session, environment)
        )


def from_caller(caller: runtime_environment.CallerContext) -> Migration | None:
    value = caller.environment.get(MIGRATION_ENV)
    if value is None:
        return None
    try:
        raw = json.loads(value)
        if not isinstance(raw, dict) or set(raw) != {"session", "claim", "old_home", "new_home", "lanes"}:
            return None
        session, claim, lanes = raw["session"], raw["claim"], raw["lanes"]
        if (
            not isinstance(session, str)
            or not SESSION_ID.fullmatch(session)
            or not isinstance(claim, str)
            or not re.fullmatch(r"[0-9a-f]{32}", claim)
            or not isinstance(lanes, list)
            or not all(isinstance(lane, str) and SESSION_ID.fullmatch(lane) for lane in lanes)
        ):
            return None
        old, new = absolute_home(raw["old_home"]), absolute_home(raw["new_home"])
        if (
            old == new
            or caller.environment.get(state_home_key()) != new
            or caller.environment.get(process_loop_session.CONTROL_ROOT_ENV) != str(pathlib.Path(old) / "agent-toolkit")
            or caller.environment.get(service_distribution.SCOPE_ENV)
        ):
            return None
    except OSError, RuntimeError, ValueError:
        return None
    return Migration(session, claim, old, new, tuple(lanes))


def current_state_home() -> str:
    return str(state_paths.state_dir().parent.resolve())
