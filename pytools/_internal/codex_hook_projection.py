import json
import shlex
from pathlib import Path
from typing import Any, NamedTuple

# hookの起動自体の失敗（uvやPythonの起動失敗、スクリプト不在）は終了コード2で終わることがあり、ホストはPreToolUse・
# UserPromptSubmit・Stopの終了コード2を遮断として扱う。
# 起動の失敗で全操作が止まらないよう、非0を非遮断のhookエラー（終了コード1）へ変換する。
# pyfltr: allow-comment(外部制約)
HOOK_FAILURE_SUFFIX = " || exit 1"
CODEX_HOOK_FAILURE_POLICY = {"onFailure": "continue"}
_CLAUDE_HOOK_PREFIX = (
    'cd / && uv run --no-cache --no-config --no-project --python 3.15 python "${CLAUDE_PLUGIN_ROOT}/scripts/launch.py" '
)


def _hook_command(name: str, *, persist_environment: bool = False) -> str:
    persist = "--persist-claude-env " if persist_environment else ""
    return f"{_CLAUDE_HOOK_PREFIX}{persist}agent_toolkit/hook.py {name}{HOOK_FAILURE_SUFFIX}"


def _codex_hook_command(name: str) -> str:
    return (
        'cd / && uv run --cache-dir "${XDG_CACHE_HOME:-$HOME/.cache}/agent-toolkit/launch-uv-cache" '
        "--no-config --no-project --python 3.15 python "
        f'"${{PLUGIN_ROOT}}/scripts/launch.py" agent_toolkit/hook.py {name}{HOOK_FAILURE_SUFFIX}'
    )


def local_codex_hook_manifest(content: str, launcher: Path | None = None) -> str:
    value = json.loads(content)
    for groups in value["hooks"].values():
        for group in groups:
            for hook in group["hooks"]:
                command = hook["command"]
                if not isinstance(command, str) or " agent_toolkit/hook.py " not in command:
                    raise ValueError(
                        f"Codex hookの起動コマンドをlocal用へ変換できません: {command!r}。"
                        "agent-toolkit/hooks/hooks.jsonのcommandを確認し、"
                        "scripts/sync_codex_plugin_manifests.pyを再実行してください"
                    )
                # local用はWindowsのCodexが使うシェルを公開文書で確かめられず、
                # PowerShell 5.1では` || `が構文エラーになり全hookが常に失敗するため、
                # 末尾の変換を付けない。 pyfltr: allow-comment(判断の理由)
                subcommand = command.removesuffix(HOOK_FAILURE_SUFFIX).rsplit(" ", maxsplit=1)[-1]
                if launcher is None:
                    hook["command"] = f"atk-hook {subcommand}"
                else:
                    executable = launcher.stem if launcher.suffix == ".exe" else shlex.quote(str(launcher))
                    hook["command"] = f"{executable} --codex-root --hook agent_toolkit/hook.py {subcommand}"
    return json.dumps(value, ensure_ascii=False, indent=2) + "\n"


def local_claude_native_mcp(content: bytes, launcher: Path) -> bytes:
    value = json.loads(content)
    server = value["mcpServers"].get("agents_server")
    if server is not None:
        server["command"] = str(launcher)
        server["args"] = ["${CLAUDE_PLUGIN_ROOT}", "agent_toolkit/agents_server_mcp.py"]
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode()


def local_claude_native_hooks(content: bytes, launcher: Path) -> bytes:
    value = json.loads(content)
    executable = shlex.quote(launcher.as_posix())
    for groups in value["hooks"].values():
        for group in groups:
            for hook in group["hooks"]:
                command = hook.get("command")
                if isinstance(command, str) and command.startswith(_CLAUDE_HOOK_PREFIX):
                    suffix = command.removeprefix(_CLAUDE_HOOK_PREFIX).removesuffix(HOOK_FAILURE_SUFFIX)
                    hook["command"] = f'{executable} "${{CLAUDE_PLUGIN_ROOT}}" --hook {suffix}'
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode()


CODEX_USER_PROMPT_SUBMIT_COMMAND = _hook_command("user_prompt_submit")
CODEX_PRE_TOOL_USE_COMMAND = _hook_command("pretooluse")
CODEX_POST_TOOL_USE_COMMAND = _hook_command("posttooluse")
CODEX_STOP_COMMAND = _hook_command("stop")
CODEX_SUBAGENT_STOP_COMMAND = _hook_command("subagent_stop_advisor")
CODEX_SESSION_END_COMMAND = _hook_command("session_end_cleanup")
CODEX_RULES_CONTEXT_COMMAND = _hook_command("rules_context")
CODEX_SESSION_START_COMMAND = _hook_command("rules_context", persist_environment=True)

# CodexのSessionEndとInterruptは既定の時間切れが1秒のため、上限の3秒を明示する。 pyfltr: allow-comment(外部制約)
CODEX_SESSION_END_TIMEOUT_SECONDS = 3
CODEX_INTERRUPT_TIMEOUT_SECONDS = 3


class CodexHookProjection(NamedTuple):
    """Claude向けの空matcher（全ツール対象）をそのまま配布すると、入力契約を確認していないCodexのツールでもhandlerが起動
    するため、ツール名を限定する場合は明示する。
    Codexは上限を指定しない場合、およそ2,500トークンを超える`additionalContext`を退避する。
    pyfltr: allow-comment(外部制約)
    """

    commands: tuple[str, ...]
    matcher: str | None = None
    timeout: int | None = None
    output_command: str | None = None
    additional_context_limit: int | None = None

    def project(self, group: dict[str, Any], handlers: list[dict[str, Any]]) -> dict[str, Any]:
        chosen = []
        for handler in handlers:
            projected_handler = dict(handler)
            projected_handler.pop("async", None)
            if self.output_command is not None:
                projected_handler["command"] = self.output_command
            if self.timeout is not None:
                projected_handler["timeout"] = self.timeout
            if self.additional_context_limit is not None:
                projected_handler["additionalContextLimit"] = self.additional_context_limit
            chosen.append(projected_handler | CODEX_HOOK_FAILURE_POLICY)
        projected = {**group, "hooks": chosen}
        if self.matcher is not None:
            projected["matcher"] = self.matcher
        return projected


CODEX_HOOK_ALLOWLIST: dict[str, CodexHookProjection] = {
    "SessionStart": CodexHookProjection(
        (CODEX_SESSION_START_COMMAND,),
        output_command=_codex_hook_command("rules_context_codex"),
        additional_context_limit=0,
    ),
    "SubagentStart": CodexHookProjection(
        (CODEX_RULES_CONTEXT_COMMAND,),
        output_command=_codex_hook_command("rules_context_codex"),
        additional_context_limit=0,
    ),
    "PreToolUse": CodexHookProjection(
        (CODEX_PRE_TOOL_USE_COMMAND,),
        output_command=_codex_hook_command("pretooluse"),
        matcher=(
            r"Bash|Edit|Write|exec_command|functions\.exec_command|spawn_agent|"
            "mcp__agents_server__start|mcp__agents_server__start_submit|mcp__agents_server__send_message|"
            "mcp__agents_server__send_to_user|mcp__agents_server__send_to_user_preflight|"
            "mcp__agents_server__kill|mcp__agents_server__list|"
            "mcp__agents_server__show"
        ),
    ),
    "PostToolUse": CodexHookProjection(
        (CODEX_POST_TOOL_USE_COMMAND,),
        output_command=_codex_hook_command("posttooluse"),
        matcher="*",
    ),
    "Stop": CodexHookProjection((CODEX_STOP_COMMAND,), output_command=_codex_hook_command("stop")),
    "UserPromptSubmit": CodexHookProjection(
        (CODEX_USER_PROMPT_SUBMIT_COMMAND,), output_command=_codex_hook_command("user_prompt_submit")
    ),
    "SubagentStop": CodexHookProjection(
        (CODEX_SUBAGENT_STOP_COMMAND,), output_command=_codex_hook_command("subagent_stop_advisor")
    ),
    "SessionEnd": CodexHookProjection(
        (CODEX_SESSION_END_COMMAND,),
        timeout=CODEX_SESSION_END_TIMEOUT_SECONDS,
        output_command=_codex_hook_command("session_end_cleanup"),
    ),
}
CODEX_ONLY_HOOKS: dict[str, list[dict[str, Any]]] = {
    "Interrupt": [
        {
            "hooks": [
                {
                    "type": "command",
                    "command": _codex_hook_command("session_activity"),
                    "timeout": CODEX_INTERRUPT_TIMEOUT_SECONDS,
                    **CODEX_HOOK_FAILURE_POLICY,
                }
            ]
        }
    ],
}
CODEX_EVENTS = {
    "PreToolUse",
    "PostToolUse",
    "UserPromptSubmit",
    "Stop",
    "SubagentStart",
    "SubagentStop",
    "SessionStart",
    "SessionEnd",
    "PreCompact",
    "PostCompact",
    "PermissionRequest",
    "Interrupt",
}
