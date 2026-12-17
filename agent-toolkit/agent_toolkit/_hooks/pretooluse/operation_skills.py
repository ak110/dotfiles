"""書込先と検証操作の解析と、操作の直前に起動を求めるスキルの案内。  pyfltr: allow-comment

書込先と検証操作の解析は、成果作業と実際の失敗の観測にも使う。
案内の表（`OPERATION_SKILLS`）は、`agent-basics:bugfix`の原因分析の記述と、`agent-toolkit:draft-wi`を経ないAWIの保存を持つ。
案内は主体と文脈（会話圧縮・clearで初期化）ごとに1回の非遮断の警告とし、起動を観測したスキルについては操作を判定しない。
"""

from __future__ import annotations

import dataclasses
import os
import pathlib
import re
lazy from collections.abc import Callable, Sequence

lazy from agent_toolkit._common import delegated_session as _delegated_session
lazy from agent_toolkit._common import write_targets
lazy from agent_toolkit._common.bash_invocations import atk_advisory_tokens, extract_bash_effects, extract_bash_invocations
lazy from agent_toolkit._common.session_state import read_state, update_state
lazy from agent_toolkit._common.shell_segments import extract_execution_segments
lazy from agent_toolkit._common.shell_tokens import ATK_SHELL_TOOLS, is_atk_command
lazy from agent_toolkit._common.uv_arguments import is_python_token
lazy from agent_toolkit._hooks import agent_id as _agent_id
lazy from agent_toolkit._hooks import notice as _notice
lazy from agent_toolkit._hooks import tool_input as _tool_input
lazy from agent_toolkit._hooks.notice_text import DRAFT_WI_NOT_READ, ROOT_CAUSE_BUGFIX_NOT_STARTED

BUGFIX_SKILL = "agent-basics:bugfix"
INTAKE_REQUEST_SKILL = "agent-toolkit:intake-request"
FETCH_SOURCES_SKILL = "agent-basics:fetch-sources"
DRAFT_WI_SKILL = "agent-toolkit:draft-wi"
PUBLISH_SKILL = "agent-toolkit:publish-changes"
_OBSERVED_SKILLS = (BUGFIX_SKILL, INTAKE_REQUEST_SKILL, FETCH_SOURCES_SKILL, DRAFT_WI_SKILL)

_ROOT_CAUSE_HEADING = re.compile(r"^## 原因分析[ \t]*$", re.MULTILINE)


def _is_root_cause_writing(tool_name: str, tool_input: dict) -> bool:
    """編集ツールは変更後の断片、Bashはコマンド文字列に`## 原因分析`だけの行がある場合を対象とする。  pyfltr: allow-comment"""
    if tool_name == "Bash":
        command = tool_input.get("command")
        return isinstance(command, str) and _ROOT_CAUSE_HEADING.search(command) is not None
    fields = _tool_input.new_content_fields(tool_name, tool_input)
    return fields is not None and any(_ROOT_CAUSE_HEADING.search(value) for _, value in fields)


def _saves_awi(tokens: Sequence[str]) -> bool:
    """`atk wi add`のうち、AWIを保存する呼び出しか。UWI・`--dry-run`・ヘルプは除く。  pyfltr: allow-comment"""
    if tuple(tokens[1:3]) != ("wi", "add"):
        return False
    args = list(tokens[3:])
    if {"--help", "-h", "--dry-run", "--type=uwi"} & set(args) or any(arg.startswith("--question-file") for arg in args):
        return False
    return not any(arg == "--type" and args[index + 1 : index + 2] == ["uwi"] for index, arg in enumerate(args))


def _is_awi_save(tool_name: str, tool_input: dict) -> bool:
    command = tool_input.get("command")
    if tool_name not in ATK_SHELL_TOOLS or not isinstance(command, str):
        return False
    if tool_name == "Bash":
        commands = (atk_advisory_tokens(invocation) for invocation in extract_bash_effects(command))
    else:
        commands = (
            segment.tokens
            for segment in extract_execution_segments(command)
            if segment.resolved and is_atk_command(segment.tokens)
        )
    return any(_saves_awi(tokens) for tokens in commands)


def written_paths(tool_name: str, tool_input: dict, cwd: str) -> list[str]:
    if tool_name == "Bash":
        command = tool_input.get("command")
        return write_targets.bash_write_paths(command, cwd) if isinstance(command, str) else []
    operations = _tool_input.parse_operations(tool_name, tool_input, cwd)
    return [
        str(pathlib.Path(operation.path).resolve())
        for operation in operations or []
        if operation.path and not write_targets.is_discard_path(pathlib.Path(operation.path))
    ]


_PYFLTR_RUN_SUBCOMMANDS = frozenset({"run", "fast", "ci", "run-for-agent"})


_TASK_TARGETS = frozenset({"test", "check", "lint", "format", "verify"})


_QUERY_OPTIONS = frozenset({"--help", "-h", "--version", "--collect-only", "--co"})


_UV_VALUE_OPTIONS = frozenset(
    {"--with", "--with-editable", "--with-requirements", "--python", "-p", "--project", "--directory", "--package"}
    | {"--extra", "--group", "--env-file", "--from", "--index", "-w"}
)


def _skip_runner_options(tokens: Sequence[str]) -> Sequence[str]:
    index = 0
    while index < len(tokens) and tokens[index].startswith("-"):
        index += 2 if tokens[index] in _UV_VALUE_OPTIONS else 1
    return tokens[index:]


def _is_task_target(target: str) -> bool:
    return target in _TASK_TARGETS or target.startswith(("test-", "test:"))


def _is_verification_tokens(tokens: Sequence[str]) -> bool:
    if not tokens or _QUERY_OPTIONS.intersection(tokens):
        return False
    name = pathlib.PurePath(tokens[0]).name
    rest = tokens[1:]
    if name == "uv" and tuple(rest[:1]) == ("run",):
        return _is_verification_tokens(_skip_runner_options(rest[1:]))
    if name in {"uvx", "npx", "pnpx"}:
        return _is_verification_tokens(_skip_runner_options(rest))
    if is_python_token(name) and tuple(rest[:1]) == ("-m",):
        return _is_verification_tokens(rest[1:])
    if name in {"npm", "pnpm", "yarn"}:
        if tuple(rest[:1]) == ("exec",):
            return _is_verification_tokens(rest[1:])
        targets = rest[1:] if tuple(rest[:1]) == ("run",) else rest
        return bool(targets) and _is_task_target(targets[0])
    if name == "make" or name == "mise" and tuple(rest[:1]) == ("run",):
        targets = rest[1:] if name == "mise" else rest
        return any(_is_task_target(target) for target in targets if not target.startswith("-") and "=" not in target)
    if name == "pyfltr":
        return bool(rest) and rest[0] in _PYFLTR_RUN_SUBCOMMANDS
    if name in {"pytest", "py.test", "vitest"}:
        return True
    return name in {"playwright", "cargo", "dotnet"} and tuple(rest[:1]) == ("test",)


def is_verification_operation(tool_name: str, tool_input: dict) -> bool:
    if tool_name != "Bash":
        return False
    command = tool_input.get("command")
    if not isinstance(command, str):
        return False
    return any(_is_verification_tokens(invocation.segment.tokens) for invocation in extract_bash_invocations(command))


@dataclasses.dataclass(frozen=True)
class OperationSkill:
    skill_name: str
    source: str
    """案内の発行元。`atk run-script warning-count -- --source <名前>`で数える。  pyfltr: allow-comment"""
    matches: Callable[[str, dict, str], bool]
    notice: Callable[[], _notice.NoticeText]


OPERATION_SKILLS: tuple[OperationSkill, ...] = (
    OperationSkill(
        BUGFIX_SKILL,
        "bugfix-root-cause",
        lambda name, data, _cwd: _is_root_cause_writing(name, data),
        lambda: ROOT_CAUSE_BUGFIX_NOT_STARTED,
    ),
    OperationSkill(
        DRAFT_WI_SKILL,
        "draft-wi-unread-add",
        lambda name, data, _cwd: _is_awi_save(name, data),
        lambda: DRAFT_WI_NOT_READ,
    ),
)

_OBSERVED_KEY = "operation_skills_observed"


def canonical_skill_name(skill_name: object) -> str | None:
    if skill_name == PUBLISH_SKILL:
        return PUBLISH_SKILL
    return next(
        (name for name in _OBSERVED_SKILLS if skill_name in {name, name.split(":", 1)[1]}),
        None,
    )


def notices(payload: dict, tool_name: str, tool_input: dict, session_id: str) -> list[str]:
    if not session_id or _delegated_session.is_lightweight_delegated(os.environ):
        return []
    subject = _agent_id.resolve_hook_agent_id(payload)
    cwd = str(payload.get("cwd", ""))
    texts = []
    for entry in OPERATION_SKILLS:
        if observation(session_id, subject, entry.skill_name) is not None or not entry.matches(tool_name, tool_input, cwd):
            continue
        # pyfltr: allow-comment -- 同じ主体と文脈への再送は通知の指紋が止め、会話圧縮・clearで指紋ごと初期化される。
        text = _notice.warning_formatter(entry.source)(
            entry.notice(),
            cause=entry.source,
            session_id=session_id,
            removable_cause=True,
        )
        if text:
            texts.append(text)
    return texts


def observation(session_id: str, subject: str, skill_name: str) -> dict | None:
    if not session_id:
        return None
    records = read_state(session_id).get(_OBSERVED_KEY)
    values = records.get(subject) if isinstance(records, dict) else None
    value = values.get(skill_name) if isinstance(values, dict) else None
    return value if isinstance(value, dict) else None


def observe_skill(
    session_id: str, subject: str, skill_name: object, *, human_id: str | None = None, position: int | None = None
) -> None:
    """`human_id`と`position`（セッション記録の長さ）は、発話や作業の開始より後の起動かの判定に使う。  pyfltr: allow-comment"""
    name = canonical_skill_name(skill_name)
    if name is None or not session_id:
        return

    def record(state: dict) -> dict:
        records = state.get(_OBSERVED_KEY)
        records = dict(records) if isinstance(records, dict) else {}
        values = records.get(subject)
        values = dict(values) if isinstance(values, dict) else {}
        values[name] = {"human": human_id, "position": position}
        records[subject] = values
        state[_OBSERVED_KEY] = records
        return state

    update_state(session_id, record)


def forget_subject(session_id: str, subject: str) -> None:

    def forget(state: dict) -> dict | None:
        records = state.get(_OBSERVED_KEY)
        if not isinstance(records, dict) or subject not in records:
            return None
        kept = {name: value for name, value in records.items() if name != subject}
        if isinstance(observations := records[subject], dict) and PUBLISH_SKILL in observations:
            kept[subject] = {PUBLISH_SKILL: observations[PUBLISH_SKILL]}
        state[_OBSERVED_KEY] = kept
        return state

    update_state(session_id, forget)
