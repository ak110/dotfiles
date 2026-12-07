"""Agent Plugins・Codex向け配布物を生成し、生成物との差を検査する。

生成器の起動スクリプト`scripts/sync_codex_plugin_manifests.py`と、post-applyの「Codex plugin snapshot の生成」工程が使う。
pyfltr: allow-comment
"""

import contextlib
import datetime
import hashlib
import io
import json
import os
import shlex
import shutil
import stat
import subprocess
import tarfile
import time
from collections.abc import Generator
from pathlib import Path
from typing import Any, NamedTuple

from agent_toolkit._atk import config as toolkit_config
from agent_toolkit._atk.lane_cleanup import PROJECTION_MANIFEST, projection_manifest
from agent_toolkit._common import mcp_environment, next_action, plugin_environment, private_directory

from pytools._internal import claude_plugin_references, common

PLUGIN_SOURCE = Path("agent-toolkit/.claude-plugin/plugin.json")
BASICS_PLUGIN_SOURCE = Path("agent-basics/.claude-plugin/plugin.json")
MARKETPLACE_SOURCE = Path(".claude-plugin/marketplace.json")
HOOKS_SOURCE = Path("agent-toolkit/hooks/hooks.json")
MCP_SOURCE = Path("agent-toolkit/.mcp.json")
MCP_CODEX_TARGET = Path("agent-toolkit/.mcp.codex.json")
AGENT_PLUGIN_TARGET = Path("agent-toolkit/plugin.json")
BASICS_AGENT_PLUGIN_TARGET = Path("agent-basics/plugin.json")
AGENT_MCP_TARGET = Path("agent-toolkit/mcp.json")
PLUGIN_TARGET = Path("agent-toolkit/.codex-plugin/plugin.json")
BASICS_PLUGIN_TARGET = Path("agent-basics/.codex-plugin/plugin.json")
MARKETPLACE_TARGET = Path(".agents/plugins/marketplace.json")
HOOKS_TARGET = Path("agent-toolkit/hooks/hooks.codex.json")
CODEX_PLUGIN_ROOT_TARGET = Path("agent-toolkit-codex")
LOCAL_MARKETPLACE = ".local-plugin-marketplace"
LOCAL_RELEASES = Path("releases")
# 置き換えた配布物を使い続ける会話のため、切り替えから回収まで少なくともこの期間を空ける。  pyfltr: allow-comment
LOCAL_RELEASE_RETENTION = datetime.timedelta(days=7)
_LEGACY_LOCAL_ROOTS = (Path("agent-toolkit"), Path("agent-basics"), CODEX_PLUGIN_ROOT_TARGET)
_RETIREMENTS = Path("retired-releases.json")
_LOCAL_CATALOGS = (MARKETPLACE_TARGET, MARKETPLACE_SOURCE)
DEVELOPMENT_MARKETPLACE_SUFFIX = "-development"
OPTIONAL_TARGETS = frozenset((MCP_CODEX_TARGET, AGENT_MCP_TARGET, HOOKS_TARGET))
CODEX_ROOT_EXCLUDED = frozenset((Path("plugin.json"), Path("mcp.json")))
CODEX_ROOT_NOTICE = (
    "# 自動生成ファイル\n\n"
    "このディレクトリは`scripts/sync_codex_plugin_manifests.py`が`agent-toolkit/`から生成する。"
    "手動編集しない。\n"
)
SHARED_MCP_SERVER_NAMES = frozenset({"agents_server"})
# `update-dotfiles --published-head`が子へ渡す公開OID。送り手は`libexec/update_dotfiles_runtime.py`。  pyfltr: allow-comment
PUBLISHED_HEAD_ENV = "UPDATE_DOTFILES_PUBLISHED_HEAD"
# 公開OIDのスナップショットへ書き出す範囲。配布物の生成が読むファイルはこの中にある。  pyfltr: allow-comment
_SNAPSHOT_PATHS = (Path("agent-toolkit"), Path("agent-basics"), MARKETPLACE_SOURCE.parent)


class _Published(NamedTuple):
    git_root: Path
    oid: str


def _codex_mcp_launch_args(cache: Path | None) -> list[str]:
    return [*plugin_environment.launch_uv_arguments(cache)[1:], "scripts/launch.py", "agent_toolkit/agents_server_mcp.py"]


# hookの起動自体の失敗（uvやPythonの起動失敗、スクリプト不在）は終了コード2で終わることがあり、
# ホストはPreToolUse・UserPromptSubmit・Stopの終了コード2を遮断として扱う。起動の失敗で全操作が
# 止まらないよう、非0を非遮断のhookエラー（終了コード1）へ変換する。hook.pyは判定をJSONで返し、
# 終了コード2を使わないため判定結果は変わらない。
HOOK_FAILURE_SUFFIX = " || exit 1"
# pyfltr: allow-comment hookの故障で操作を止めないことを、Codexの既定値に頼らず定義で明示する。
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


def _local_codex_hook_manifest(content: str, launcher: Path | None = None) -> str:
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
                # local用はWindowsのCodexが使うシェルを確かめられないため、末尾の変換を付けない。
                subcommand = command.removesuffix(HOOK_FAILURE_SUFFIX).rsplit(" ", maxsplit=1)[-1]
                if launcher is None:
                    hook["command"] = f"atk-hook {subcommand}"
                else:
                    executable = launcher.stem if launcher.suffix == ".exe" else shlex.quote(str(launcher))
                    hook["command"] = f"{executable} --codex-root --hook agent_toolkit/hook.py {subcommand}"
    return json.dumps(value, ensure_ascii=False, indent=2) + "\n"


def _local_claude_native_mcp(content: bytes, launcher: Path) -> bytes:
    value = json.loads(content)
    server = value["mcpServers"].get("agents_server")
    if server is not None:
        server["command"] = str(launcher)
        server["args"] = ["${CLAUDE_PLUGIN_ROOT}", "agent_toolkit/agents_server_mcp.py"]
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode()


def _local_claude_native_hooks(content: bytes, launcher: Path) -> bytes:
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

# CodexのSessionEndは同期実行のため上限が短い。投影時に明示して超過を避ける。
CODEX_SESSION_END_TIMEOUT_SECONDS = 3


class CodexHookProjection(NamedTuple):
    """Codexへ射影するhandlerと、ホスト差に合わせた上書き値。

    `matcher`が`None`の場合は`agent-toolkit/hooks/hooks.json`のmatcherをそのまま引き継ぐ。
    Claude向けの空matcher（全ツール対象）をそのまま配布すると、
    入力契約を確認していないCodexのツールでもhandlerが起動するため、
    ツール名を限定する場合は明示する。

    Codexは上限を指定しない場合、およそ2,500トークンを超える`additionalContext`を退避する。
    条文全文を渡す射影は`additional_context_limit=0`で無効化する。この指定は、
    handlerの出力量が条文ファイルで固定され、`rules_context_test.py`の上限検査で
    拘束される場合に限る。
    """

    commands: tuple[str, ...]
    matcher: str | None = None
    timeout: int | None = None
    output_command: str | None = None
    additional_context_limit: int | None = None

    def project(self, group: dict[str, Any], handlers: list[dict[str, Any]]) -> dict[str, Any]:
        """`hooks.json`のmatcher groupへ上書き値を適用した射影結果を返す。"""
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
        matcher=(
            r"Bash|Edit|Write|exec_command|functions\.exec_command|functions\.exec|"
            "mcp__agents_server__start|mcp__agents_server__start_submit|mcp__agents_server__start_status|"
            "mcp__agents_server__send_message|mcp__agents_server__kill|"
            "mcp__agents_server__send_to_user|"
            "mcp__agents_server__stop|mcp__agents_server__list|mcp__agents_server__show"
        ),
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
# InterruptはCodexだけが生成するイベントで、Claude向け原本へ登録しない。
CODEX_ONLY_HOOKS: dict[str, list[dict[str, Any]]] = {
    "Interrupt": [
        {"hooks": [{"type": "command", "command": _codex_hook_command("session_activity"), **CODEX_HOOK_FAILURE_POLICY}]}
    ],
}
# Codex 0.147.0が発火するhookイベント。handlerを持たないイベントは生成しない。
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
AGENT_PLUGIN_SCHEMA = "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json"
AGENT_MCP_SCHEMA = "https://agent-plugins.org/schemas/1.0.0/mcp.schema.json"
PLUGIN_METADATA_FIELDS = (
    "name",
    "version",
    "description",
    "author",
    "homepage",
    "repository",
    "license",
    "keywords",
)
STDIO_SOURCE_FIELDS = {"command", "args", "env", "cwd"}


def _replace_plugin_root(value: str) -> str:
    return value.replace("${CLAUDE_PLUGIN_ROOT}", "${PLUGIN_ROOT}")


def _load(root: Path, relative: Path) -> dict[str, Any]:
    value = json.loads((root / relative).read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"JSON objectが必要: {relative}")
    return value


def _agent_mcp(source: dict[str, Any]) -> dict[str, Any]:
    if set(source) != {"mcpServers"} or not isinstance(source["mcpServers"], dict):
        raise ValueError("agent-toolkit/.mcp.jsonはmcpServersだけを持つJSON objectである必要がある")

    servers: dict[str, dict[str, Any]] = {}
    for name, value in source["mcpServers"].items():
        if not isinstance(value, dict):
            raise ValueError(f"MCP serverはJSON objectである必要がある: {name}")
        unknown = set(value) - STDIO_SOURCE_FIELDS
        if unknown:
            fields = ", ".join(sorted(unknown))
            raise ValueError(f"stdioへ変換できないMCP field: {name}: {fields}")
        command = value.get("command")
        args = value.get("args", [])
        env = value.get("env")
        cwd = value.get("cwd")
        if not isinstance(command, str):
            raise ValueError(f"MCP commandは文字列である必要がある: {name}")
        command = _replace_plugin_root(command)
        if not command:
            raise ValueError(f"MCP commandは空文字列にできない: {name}")
        if not isinstance(args, list) or not all(isinstance(item, str) for item in args):
            raise ValueError(f"MCP argsは文字列の配列である必要がある: {name}")
        args = [_replace_plugin_root(item) for item in args]
        if env is not None and (
            not isinstance(env, dict) or not all(isinstance(key, str) and isinstance(item, str) for key, item in env.items())
        ):
            raise ValueError(f"MCP envは文字列を値に持つJSON objectである必要がある: {name}")
        if env is not None:
            env = {key: _replace_plugin_root(item) for key, item in env.items()}
        if env is not None and {"PLUGIN_ROOT", "PLUGIN_DATA"} & set(env):
            raise ValueError(f"MCP envにAgent Pluginsの予約名は指定できない: {name}")
        if cwd is not None:
            if not isinstance(cwd, str):
                raise ValueError(f"MCP cwdは文字列である必要がある: {name}")
            cwd = _replace_plugin_root(cwd)
            if not (
                cwd.startswith("./")
                or cwd == "${PLUGIN_ROOT}"
                or cwd.startswith("${PLUGIN_ROOT}/")
                or cwd == "${PLUGIN_DATA}"
                or cwd.startswith("${PLUGIN_DATA}/")
            ):
                raise ValueError(f"MCP cwdはAgent Plugins schemaのpatternに一致する必要がある: {name}")

        server: dict[str, Any] = {"type": "stdio", "command": command}
        if "args" in value:
            server["args"] = args
        if env is not None:
            server["env"] = env
        if cwd is not None:
            server["cwd"] = cwd
        servers[name] = server
    return {"$schema": AGENT_MCP_SCHEMA, "mcpServers": servers}


def _codex_mcp(source: dict[str, Any]) -> dict[str, Any]:
    """Codex plugin rootをcwdとして解決できるMCP設定へ投影する。"""
    projected = _agent_mcp(source)
    servers = projected["mcpServers"]
    agents_server = servers.get("agents_server")
    if agents_server is not None:
        agents_server.clear()
        # 配布元ではユーザーのキャッシュの絶対パスが未確定。直接導入でも配布物の中には作らない。  # pyfltr: allow-comment
        agents_server.update(
            {
                "type": "stdio",
                "command": "uv",
                "args": _codex_mcp_launch_args(None),
                "cwd": "./",
            }
        )
    for server in servers.values():
        server["env_vars"] = list(
            mcp_environment.environment_variable_names(toolkit_config.config_environment_variable_names())
        )
    return projected


def _outputs(root: Path) -> dict[Path, str]:
    plugin = _load(root, PLUGIN_SOURCE)
    basics_plugin = _load(root, BASICS_PLUGIN_SOURCE)
    marketplace = _load(root, MARKETPLACE_SOURCE)
    for source_plugin in (plugin, basics_plugin):
        entries = [item for item in marketplace.get("plugins", []) if item.get("name") == source_plugin.get("name")]
        if len(entries) != 1:
            raise ValueError(f"Claude Codeのmarketplaceの{source_plugin.get('name')}エントリは1件である必要がある")
        for key in ("version", "description"):
            if entries[0].get(key) != source_plugin.get(key):
                raise ValueError(f"{source_plugin.get('name')}のplugin.jsonとmarketplace.jsonで{key}が一致しない")

    selected: dict[str, list[dict[str, Any]]] = {}
    if (root / HOOKS_SOURCE).exists():
        hooks = _load(root, HOOKS_SOURCE)
        source_hooks = hooks.get("hooks", {})
        for event, projection in CODEX_HOOK_ALLOWLIST.items():
            if event not in CODEX_EVENTS or event not in source_hooks:
                raise ValueError(f"未知のCodex hookイベント: {event}")
            projected = []
            for group in source_hooks[event]:
                handlers = group.get("hooks", [])
                chosen = [handler for handler in handlers if handler.get("command") in projection.commands]
                if len(chosen) != len(projection.commands):
                    continue
                projected.append(projection.project(group, chosen))
            if not projected:
                raise ValueError(f"許可済みハンドラーがhooks.jsonに存在しない: {event}")
            selected[event] = projected
        selected.update(CODEX_ONLY_HOOKS)

    metadata = {key: plugin[key] for key in PLUGIN_METADATA_FIELDS}
    basics_metadata = {key: basics_plugin[key] for key in PLUGIN_METADATA_FIELDS}
    agent_plugin = {"$schema": AGENT_PLUGIN_SCHEMA, **metadata}
    basics_agent_plugin = {"$schema": AGENT_PLUGIN_SCHEMA, **basics_metadata}
    codex_plugin = dict(metadata)
    codex_plugin["skills"] = "./skills/"
    codex_plugin["hooks"] = "./hooks/hooks.codex.json" if selected else {"hooks": {}}
    if (root / MCP_SOURCE).exists():
        codex_plugin["mcpServers"] = "./.mcp.codex.json"
    codex_plugin["interface"] = {
        "displayName": "agent-toolkit",
        "shortDescription": "WI・委譲・承認・記録・完了報告の運用",
        "longDescription": ("WI・委譲・承認・記録・完了報告の運用を提供する。成果物の品質判断にはagent-basicsを使う。"),
        "developerName": "aki",
        "category": "Developer Tools",
        "capabilities": ["Skills"],
        "defaultPrompt": [
            "このリポジトリの変更を計画にまとめて",
            "直前の変更をレビューして",
            "溜まっているAWIを処理して",
        ],
    }
    basics_codex_plugin = {
        **basics_metadata,
        "skills": "./skills/",
        "interface": {
            "displayName": "agent-basics",
            "shortDescription": "コード、文書、設計、テスト、レビューの品質基準",
            "longDescription": "コード、文書、設計、テスト、レビューの品質基準を提供する。",
            "developerName": "aki",
            "category": "Developer Tools",
            "capabilities": ["Skills"],
        },
    }
    codex_marketplace = {
        "name": marketplace["name"] + DEVELOPMENT_MARKETPLACE_SUFFIX,
        "interface": {"displayName": "ak110 dotfiles (開発用)"},
        "plugins": [
            {
                "name": basics_plugin["name"],
                "source": {"source": "local", "path": "./agent-basics"},
                "policy": {"installation": "AVAILABLE", "authentication": "ON_INSTALL"},
                "category": "Developer Tools",
            },
            {
                "name": plugin["name"],
                "source": {"source": "local", "path": "./agent-toolkit-codex"},
                "policy": {"installation": "AVAILABLE", "authentication": "ON_INSTALL"},
                "category": "Developer Tools",
            },
        ],
    }
    result = {
        AGENT_PLUGIN_TARGET: json.dumps(agent_plugin, ensure_ascii=False, indent=2) + "\n",
        BASICS_AGENT_PLUGIN_TARGET: json.dumps(basics_agent_plugin, ensure_ascii=False, indent=2) + "\n",
        PLUGIN_TARGET: json.dumps(codex_plugin, ensure_ascii=False, indent=2) + "\n",
        BASICS_PLUGIN_TARGET: json.dumps(basics_codex_plugin, ensure_ascii=False, indent=2) + "\n",
        MARKETPLACE_TARGET: json.dumps(codex_marketplace, ensure_ascii=False, indent=2) + "\n",
    }
    if (root / MCP_SOURCE).exists():
        source = _load(root, MCP_SOURCE)
        # `.mcp.json`全体のschemaを先に検証する。Codex向けへ射影しないClaude専用serverも
        # 不正な定義を残したままにしないため、allowlist適用前に検査する。
        _agent_mcp(source)
        servers = source.get("mcpServers")
        if not isinstance(servers, dict):
            raise ValueError("agent-toolkit/.mcp.jsonはmcpServers objectを持つ必要がある")
        shared = {name: value for name, value in servers.items() if name in SHARED_MCP_SERVER_NAMES}
        shared_source = {"mcpServers": shared}
        result[MCP_CODEX_TARGET] = json.dumps(_codex_mcp(shared_source), ensure_ascii=False, indent=2) + "\n"
        result[AGENT_MCP_TARGET] = json.dumps(_agent_mcp(shared_source), ensure_ascii=False, indent=2) + "\n"
    if selected:
        result[HOOKS_TARGET] = json.dumps({"hooks": selected}, ensure_ascii=False, indent=2) + "\n"
    return result


def _existing_outputs(root: Path, expected: dict[Path, str]) -> dict[Path, str]:
    paths = set(expected) | OPTIONAL_TARGETS
    return {path: (root / path).read_text(encoding="utf-8") for path in paths if (root / path).exists()}


def _output_difference_details(expected: dict[Path, str], existing: dict[Path, str]) -> tuple[tuple[Path, str], ...]:
    differences = []
    for path in sorted(set(expected) | set(existing), key=str):
        if path not in existing:
            differences.append((path, "欠落"))
        elif path not in expected:
            differences.append((path, "余剰"))
        elif expected[path] != existing[path]:
            differences.append((path, "内容差"))
    return tuple(differences)


def _differences(expected: dict[Path, str], existing: dict[Path, str]) -> tuple[Path, ...]:
    """通常の派生JSONで同期を要するパスを返す。"""
    return tuple(path for path, _kind in _output_difference_details(expected, existing))


def _codex_root_outputs(
    root: Path,
    generated: dict[Path, str],
    *,
    files: dict[Path, tuple[bytes, int]] | None = None,
    launch_cache: Path | None = None,
    launcher: Path | None = None,
) -> dict[Path, tuple[bytes, int]]:
    """`agent-toolkit-codex/`へ通常ファイルとして投影する内容とmodeを返す。"""
    if files is None:
        files = _plugin_files(root, Path("agent-toolkit"), generated)
    outputs = {path: item for path, item in files.items() if path not in CODEX_ROOT_EXCLUDED}
    hooks = HOOKS_TARGET.relative_to("agent-toolkit")
    if hooks in outputs:
        outputs[hooks] = (_local_codex_hook_manifest(generated[HOOKS_TARGET], launcher).encode(), outputs[hooks][1])
    mcp_path = MCP_CODEX_TARGET.relative_to("agent-toolkit")
    if launch_cache is not None and mcp_path in outputs:
        content, mode = outputs[mcp_path]
        config = json.loads(content)
        if "agents_server" in config["mcpServers"]:
            server = config["mcpServers"]["agents_server"]
            if launcher is None:
                server["args"] = _codex_mcp_launch_args(launch_cache)
            else:
                server["command"] = str(launcher)
                server["args"] = [".", "agent_toolkit/agents_server_mcp.py"]
        outputs[mcp_path] = ((json.dumps(config, ensure_ascii=False, indent=2) + "\n").encode(), mode)
    outputs[Path("GENERATED.md")] = (CODEX_ROOT_NOTICE.encode(), 0o644)
    outputs[PROJECTION_MANIFEST] = projection_manifest(CODEX_PLUGIN_ROOT_TARGET.name, outputs)
    return outputs


def _plugin_files(
    root: Path, source_root: Path, generated: dict[Path, str], *, snapshot: bool = False
) -> dict[Path, tuple[bytes, int]]:
    if snapshot:
        paths = sorted(path.relative_to(root) for path in (root / source_root).rglob("*") if not path.is_dir())
    else:
        result = subprocess.run(  # noqa: S603
            ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", str(source_root)],
            cwd=root,
            check=True,
            capture_output=True,
        )
        paths = [Path(item.decode()) for item in result.stdout.split(b"\0") if item]
    outputs = {}
    for path in paths:
        source = root / path
        try:
            metadata = source.stat()
        except OSError:
            continue
        if not stat.S_ISREG(metadata.st_mode):
            raise ValueError(f"プラグイン原本が通常ファイルではない: {path}")
        relative = path.relative_to(source_root)
        if path in OPTIONAL_TARGETS and path not in generated:
            continue
        content = generated[path].encode() if path in generated else source.read_bytes()
        outputs[relative] = (content, stat.S_IMODE(metadata.st_mode))
    return outputs


def local_marketplace(root: Path) -> Path:
    local = root / LOCAL_MARKETPLACE
    if not local.is_dir():
        return root
    if not (local / MARKETPLACE_SOURCE).is_file():
        raise RuntimeError("ローカル導入用の配布物が未完成です。生成のエラーを解消してupdate-dotfilesを再実行してください")
    return local


def _develop_revision(root: Path, commit: str = "HEAD") -> str | None:
    branch = subprocess.run(  # noqa: S603
        ["git", "branch", "--show-current"], cwd=root, check=True, capture_output=True, text=True
    ).stdout.strip()
    if branch != "develop":
        return None
    return subprocess.run(  # noqa: S603
        ["git", "rev-list", "--count", commit], cwd=root, check=True, capture_output=True, text=True
    ).stdout.strip()


def _local_marketplace_outputs(
    root: Path, generated: dict[Path, str], *, published: _Published | None = None
) -> dict[Path, tuple[bytes, int]]:
    marketplace = _load(root, MARKETPLACE_SOURCE)
    revision = _develop_revision(root) if published is None else _develop_revision(published.git_root, published.oid)
    for entry in marketplace["plugins"]:
        source = Path(entry["source"])
        if source not in {Path("agent-toolkit"), Path("agent-basics")}:
            raise ValueError(f"ローカル配布元が不明: {source}")
        if revision is not None:
            version = f"{entry['version']}.{revision}"
            entry["version"] = version
            for path in (".codex-plugin/plugin.json", ".claude-plugin/plugin.json", "plugin.json"):
                manifest = source / path
                content = json.loads(generated[manifest]) if manifest in generated else _load(root, manifest)
                content["version"] = version
                generated[manifest] = json.dumps(content, ensure_ascii=False, indent=2) + "\n"
    codex_marketplace = json.loads(generated[MARKETPLACE_TARGET])
    codex_marketplace["name"] = marketplace["name"]
    codex_marketplace["interface"]["displayName"] = "ak110 dotfiles"
    result = {
        MARKETPLACE_SOURCE: ((json.dumps(marketplace, ensure_ascii=False, indent=2) + "\n").encode(), 0o644),
        MARKETPLACE_TARGET: ((json.dumps(codex_marketplace, ensure_ascii=False, indent=2) + "\n").encode(), 0o644),
    }
    snapshot = published is not None
    toolkit_files = _plugin_files(root, Path("agent-toolkit"), generated, snapshot=snapshot)
    basics_files = _plugin_files(root, Path("agent-basics"), generated, snapshot=snapshot)
    result.update({Path("agent-toolkit") / path: item for path, item in toolkit_files.items()})
    result.update({Path("agent-basics") / path: item for path, item in basics_files.items()})
    launcher = plugin_environment.native_launcher()
    if launcher is not None:
        for path, project in ((MCP_SOURCE, _local_claude_native_mcp), (HOOKS_SOURCE, _local_claude_native_hooks)):
            if path in result:
                content, mode = result[path]
                result[path] = (project(content, launcher), mode)
    result.update(
        {
            CODEX_PLUGIN_ROOT_TARGET / path: item
            for path, item in _codex_root_outputs(
                root, generated, files=toolkit_files, launch_cache=plugin_environment.launch_uv_cache(), launcher=launcher
            ).items()
        }
    )
    return result


def _codex_root_difference_details(root: Path, expected: dict[Path, tuple[bytes, int]]) -> tuple[tuple[Path, str], ...]:
    """`agent-toolkit-codex/`について、相対パスと不一致の種類を返す。"""
    target_root = root / CODEX_PLUGIN_ROOT_TARGET
    # Windowsのchmodが保存できるのは書き込み可否だけ。  # pyfltr: allow-comment
    compared_mode = stat.S_IWRITE if os.name == "nt" else 0o7777
    existing = {}
    for path in target_root.rglob("*"):
        try:
            metadata = path.lstat()
        except OSError:
            continue
        if stat.S_ISREG(metadata.st_mode) or stat.S_ISLNK(metadata.st_mode):
            existing[path.relative_to(target_root)] = metadata
    differences = []
    for relative in sorted(existing.keys() | expected.keys(), key=str):
        if relative not in existing:
            differences.append((relative, "欠落"))
            continue
        if relative not in expected:
            differences.append((relative, "余剰"))
            continue
        path = target_root / relative
        content, mode = expected[relative]
        metadata = existing[relative]
        if stat.S_ISLNK(metadata.st_mode):
            differences.append((relative, "mode差"))
            continue
        if metadata.st_size != len(content) or path.read_bytes() != content:
            differences.append((relative, "内容差"))
        if metadata.st_mode & compared_mode != mode & compared_mode:
            differences.append((relative, "mode差"))
    return tuple(differences)


def _codex_root_differences(root: Path, expected: dict[Path, tuple[bytes, int]]) -> tuple[Path, ...]:
    """`agent-toolkit-codex/`で同期を要するパスを返す。"""
    return tuple(dict.fromkeys(path for path, _kind in _codex_root_difference_details(root, expected)))


def _sync_codex_root(root: Path, expected: dict[Path, tuple[bytes, int]]) -> bool:
    """`agent-toolkit-codex/`を期待集合へ同期する。"""
    target_root = root / CODEX_PLUGIN_ROOT_TARGET
    stale = {path for path, _kind in _codex_root_difference_details(root, expected)}
    if not stale:
        return False
    for relative in sorted(stale - set(expected), key=str, reverse=True):
        (target_root / relative).unlink()
    for relative in sorted(stale & set(expected), key=str):
        content, mode = expected[relative]
        target = target_root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        if not common.atomic_write_bytes(target, content, mode=mode, tag="Codex plugin root"):
            raise OSError(f"Codex plugin rootの書き込みに失敗: {relative}")
    if target_root.exists():
        directories = sorted(
            (path for path in target_root.rglob("*") if path.is_dir()),
            key=lambda path: len(path.parts),
            reverse=True,
        )
        for directory in directories:
            with contextlib.suppress(OSError):
                directory.rmdir()
    return True


def marketplace_plugin_root(marketplace: Path, name: str) -> Path:
    try:
        catalog = json.loads((marketplace / MARKETPLACE_SOURCE).read_text(encoding="utf-8"))
        source = Path(next(item["source"] for item in catalog["plugins"] if item["name"] == name))
    except (OSError, ValueError, KeyError, TypeError, StopIteration) as error:
        raise ValueError(f"{marketplace / MARKETPLACE_SOURCE}から{name}のsourceを読めない: {error}") from error
    return marketplace / source


def local_release(root: Path) -> Path | None:
    local = root / LOCAL_MARKETPLACE
    try:
        source = marketplace_plugin_root(local, "agent-toolkit").relative_to(local)
    except ValueError:
        return None
    if len(source.parts) != 3 or source.parts[0] != LOCAL_RELEASES.name:
        return None
    return local / LOCAL_RELEASES / source.parts[1]


def _publish_local_release(root: Path, outputs: dict[Path, tuple[bytes, int]]) -> bool:
    """配布物を公開ごとの不変ディレクトリへ置き、marketplaceの参照先をそこへ切り替える。

    Claude Codeはdirectory型marketplaceのpluginをcacheへ複製せず、sourceのディレクトリからhookとMCPを起動する。
    公開済みのディレクトリを書き換えると、更新の途中で起動したhookが新旧の混ざったモジュールを読む。
    そのため完成した配布物を別名で用意してから、1ファイルのmarketplace記述を原子的に置き換えて切り替える。
    起動中の会話は開始時の参照先を使い続けるため、旧版は切り替えの完了を記録し、
    `LOCAL_RELEASE_RETENTION`を過ぎて参照するプロセスが無くなるまで残す。pyfltr: allow-comment
    """
    local = root / LOCAL_MARKETPLACE
    files = {path: item for path, item in outputs.items() if path not in _LOCAL_CATALOGS}
    release_id = _release_id(files)
    release = local / LOCAL_RELEASES / release_id
    previous = local_release(root)
    changed = False
    if not _release_is_complete(release, files):
        _stage_release(release, files, previous=previous)
        changed = True
    _reinstate(local, release)
    # local_marketplace()はClaude Code向けの存在を完成とみなすため、Claude Code向けを後に置く。  pyfltr: allow-comment
    for path in _LOCAL_CATALOGS:
        content, mode = outputs[path]
        content = _point_catalog(path, content, release_id)
        target = local / path
        with contextlib.suppress(OSError):
            if target.read_bytes() == content:
                continue
        target.parent.mkdir(parents=True, exist_ok=True)
        if not common.atomic_write_bytes(target, content, mode=mode, tag="local plugin marketplace"):
            raise OSError(f"ローカル導入用marketplaceの書き込みに失敗: {path}")
        changed = True
    if previous != release:
        retired = [previous] if previous is not None else [local / path for path in _LEGACY_LOCAL_ROOTS]
        _record_retirement(local, [path for path in retired if path.exists()])
    _remove_expired_releases(local, release)
    return changed


def _release_id(files: dict[Path, tuple[bytes, int]]) -> str:
    digest = hashlib.sha256()
    for path in sorted(files, key=lambda item: item.as_posix()):
        content, mode = files[path]
        digest.update(f"{path.as_posix()}\0{mode:o}\0{len(content)}\0".encode())
        digest.update(content)
    return digest.hexdigest()[:16]


def _release_is_complete(release: Path, files: dict[Path, tuple[bytes, int]]) -> bool:
    if not release.is_dir():
        return False
    for path, (content, _mode) in files.items():
        try:
            if (release / path).stat().st_size != len(content):
                break
        except OSError:
            break
    else:
        return True
    _discard(release, release.parent)
    return False


def _stage_release(release: Path, files: dict[Path, tuple[bytes, int]], *, previous: Path | None) -> None:
    release.parent.mkdir(parents=True, exist_ok=True)
    staging = private_directory.make_temporary(release.parent, ".staging-")
    try:
        for relative, (content, mode) in sorted(files.items(), key=lambda item: item[0].as_posix()):
            target = staging / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            if previous is not None and _link_unchanged(previous / relative, target, content, mode):
                continue
            target.write_bytes(content)
            target.chmod(mode)
        staging.rename(release)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def _link_unchanged(source: Path, target: Path, content: bytes, mode: int) -> bool:
    compared_mode = stat.S_IWRITE if os.name == "nt" else 0o7777
    try:
        metadata = source.lstat()
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_size != len(content)
            or metadata.st_mode & compared_mode != mode & compared_mode
            or source.read_bytes() != content
        ):
            return False
        os.link(source, target)
    except OSError:
        return False
    return True


def _point_catalog(path: Path, content: bytes, release_id: str) -> bytes:
    catalog = json.loads(content)
    prefix = (LOCAL_RELEASES / release_id).as_posix()
    for plugin in catalog["plugins"]:
        if path == MARKETPLACE_SOURCE:
            plugin["source"] = f"./{prefix}/{Path(plugin['source']).as_posix().removeprefix('./')}"
        else:
            plugin["source"]["path"] = f"./{prefix}/{Path(plugin['source']['path']).as_posix().removeprefix('./')}"
    return (json.dumps(catalog, ensure_ascii=False, indent=2) + "\n").encode()


def _retirements(local: Path) -> dict[str, float]:
    try:
        record = json.loads((local / _RETIREMENTS).read_text(encoding="utf-8"))
    except OSError, ValueError:
        return {}
    if not isinstance(record, dict):
        return {}
    return {
        name: retired_at
        for name, retired_at in record.items()
        if isinstance(retired_at, (int, float))
        and not isinstance(retired_at, bool)
        and (Path(name) in _LEGACY_LOCAL_ROOTS or (len(Path(name).parts) == 2 and Path(name).parent == LOCAL_RELEASES))
    }


def _save_retirements(local: Path, record: dict[str, float]) -> None:
    content = (json.dumps(record, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode()
    if not common.atomic_write_bytes(local / _RETIREMENTS, content, mode=0o644, tag="local plugin retirements"):
        raise OSError(f"旧版の退役記録の書き込みに失敗: {local / _RETIREMENTS}")


def _reinstate(local: Path, release: Path) -> None:
    """再び公開する旧版の退役を、参照先を切り替える前に取り消す。pyfltr: allow-comment"""
    record = _retirements(local)
    if record.pop(release.relative_to(local).as_posix(), None) is not None:
        claude_plugin_references.mark_current(release)
        _save_retirements(local, record)


def _record_retirement(local: Path, retired: list[Path]) -> None:
    record = _retirements(local)
    now = time.time()
    for path in retired:
        record[path.relative_to(local).as_posix()] = now
    _save_retirements(local, record)


def _remove_expired_releases(local: Path, current: Path) -> None:
    """退役の記録から保持期間を過ぎ、参照するプロセスも無い旧版だけを回収する。pyfltr: allow-comment"""
    now = time.time()
    releases = local / LOCAL_RELEASES
    for path in releases.iterdir():
        try:
            modified = path.stat().st_mtime
        except OSError:
            continue
        if path.name.startswith((".staging-", ".trash-")) and now - modified >= datetime.timedelta(days=1).total_seconds():
            _discard(path, releases)
    record = _retirements(local)
    expired = [
        name
        for name, retired_at in record.items()
        if local / name != current and now - retired_at >= LOCAL_RELEASE_RETENTION.total_seconds()
    ]
    if not expired:
        return
    processes = claude_plugin_references.scan()
    for name in expired:
        path = local / name
        if path.exists() and (
            claude_plugin_references.holding_reasons(processes, path, retired=True) or not _discard(path, releases)
        ):
            continue
        del record[name]
    _save_retirements(local, record)


def _discard(path: Path, releases: Path) -> bool:
    # Windowsで使用中の配布物は改名できないため、次の回収まで残す。  pyfltr: allow-comment
    trash = releases / f".trash-{path.name}-{os.getpid()}-{time.monotonic_ns()}"
    try:
        path.rename(trash)
    except OSError:
        return False
    shutil.rmtree(trash, ignore_errors=True)
    return True


def repo_root() -> Path:
    root = common.find_dotfiles_root()
    if root is None:
        raise FileNotFoundError(
            next_action.with_next_action(
                "dotfilesの作業ツリーを解決できない",
                "dotfilesの作業ツリーのパスを確かめ、その作業ツリー内で同じコマンドを再実行する",
            )
        )
    return root


class InstallSync(NamedTuple):
    changed: bool
    held_commits: int


def _unpublished_commits(root: Path) -> int | None:
    upstream = subprocess.run(  # noqa: S603
        ["git", "rev-parse", "--verify", "--quiet", "@{upstream}"], cwd=root, check=False, capture_output=True, text=True
    )
    if upstream.returncode != 0:
        return None
    return int(
        subprocess.run(  # noqa: S603
            ["git", "rev-list", "--count", "@{upstream}..HEAD"], cwd=root, check=True, capture_output=True, text=True
        ).stdout.strip()
    )


def _precedes_head(root: Path, commit: str) -> bool:
    """`commit`が追跡先の先端かつHEADの祖先で、HEADと異なる（手元の統合が先行している）かを返す。

    追跡先との一致も求めるのは、環境変数が後続の操作へ残っても、追跡先より古い版で配布物を作らないためである。
    pyfltr: allow-comment
    """
    upstream = subprocess.run(  # noqa: S603
        ["git", "rev-parse", "--verify", "--quiet", "@{upstream}^{commit}"],
        cwd=root,
        check=False,
        capture_output=True,
        text=True,
    ).stdout.strip()
    head = subprocess.run(  # noqa: S603
        ["git", "rev-parse", "--verify", "HEAD"], cwd=root, check=True, capture_output=True, text=True
    ).stdout.strip()
    if upstream != commit or head == commit:
        return False
    return (
        subprocess.run(  # noqa: S603
            ["git", "merge-base", "--is-ancestor", commit, head], cwd=root, check=False, capture_output=True
        ).returncode
        == 0
    )


@contextlib.contextmanager
def _published_snapshot(root: Path, commit: str) -> Generator[Path]:
    """`commit`のGitオブジェクトから配布物の原本を書き出した一時ディレクトリを渡す。

    作業ツリーとHEADに触れずに公開OIDの内容を読むためにある。
    `git archive`は公開OIDの`.gitattributes`の改行変換（`*.cmd`のCRLFなど）を作業ツリーへのcheckoutと同じく適用する。
    modeは実行ビットの有無から0755か0644に決め、同じcommitの作業ツリーから作る配布物と同じ`release_id`になるようにする。
    途中で止まって残った一時ディレクトリは、`.staging-`の接頭辞により`_remove_expired_releases`が回収する。pyfltr: allow-comment
    """
    archive = subprocess.run(  # noqa: S603
        ["git", "archive", "--format=tar", commit, "--", *(path.as_posix() for path in _SNAPSHOT_PATHS)],
        cwd=root,
        check=True,
        capture_output=True,
    ).stdout
    releases = root / LOCAL_MARKETPLACE / LOCAL_RELEASES
    releases.mkdir(parents=True, exist_ok=True)
    with (
        private_directory.temporary(releases, ".staging-snapshot-") as snapshot,
        tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as package,
    ):
        for member in package:
            if member.isdir():
                continue
            contents = package.extractfile(member) if member.isfile() else None
            if contents is None:
                raise ValueError(f"プラグイン原本が通常ファイルではない: {member.name}")
            target = snapshot / Path(member.name)
            target.parent.mkdir(parents=True, exist_ok=True)
            with contents:
                target.write_bytes(contents.read())
            target.chmod(0o755 if member.mode & 0o111 else 0o644)
        yield snapshot


def sync_install(root: Path, *, published_head: str | None = None) -> InstallSync:
    """派生JSONを同期し、ローカル導入用の配布物を公開する。

    HEADに追跡先に無いcommit（push前の統合など）があれば、CIを経ていない内容を配布物にしないため、
    公開中の配布物を残して新しい配布物の公開を見送り、その件数を`held_commits`に返す。
    作業ツリーを読み終えた後に判定するので、読み取りの間にHEADが進んだ場合も見送る。
    追跡先が無い作業ツリー（初回導入の直後など）は判定できず、配布物が無いと導入できないため公開する。

    `published_head`（`update-dotfiles --published-head`の検収済み公開OID）がHEADより前にある時は、
    作業ツリーを戻さずに公開OIDの内容と版から配布物を作って公開する。作業ツリーの派生JSONは今のHEADに合わせる。
    pyfltr: allow-comment
    """
    expected, stale = _sync_outputs(root)
    if published_head is not None and _precedes_head(root, published_head):
        with _published_snapshot(root, published_head) as snapshot:
            snapshot_expected, _ = _sync_outputs(snapshot)
            outputs = _local_marketplace_outputs(snapshot, snapshot_expected, published=_Published(root, published_head))
        return InstallSync(changed=_publish_local_release(root, outputs) or stale, held_commits=0)
    outputs = _local_marketplace_outputs(root, expected)
    held = _unpublished_commits(root) or 0
    if held:
        return InstallSync(changed=stale, held_commits=held)
    return InstallSync(changed=_publish_local_release(root, outputs) or stale, held_commits=0)


def _sync_outputs(root: Path) -> tuple[dict[Path, str], bool]:
    expected = _outputs(root)
    existing = _existing_outputs(root, expected)
    stale = _differences(expected, existing)
    for path, content in expected.items():
        if path in stale and not common.atomic_write_text(root / path, content, tag="plugin manifests"):
            raise OSError(f"派生JSONの書き込みに失敗: {path}")
    for path in set(existing) - set(expected):
        (root / path).unlink(missing_ok=True)
    return expected, bool(stale)


def sync(root: Path, *, for_install: bool = False) -> bool:
    """派生JSONを同期し、差分があった場合は`True`を返す。"""
    if for_install:
        return sync_install(root).changed
    expected, stale = _sync_outputs(root)
    return _sync_codex_root(root, _codex_root_outputs(root, expected)) or stale


def check(root: Path) -> bool:
    return not check_diagnostics(root)


def check_diagnostics(root: Path, *, include_codex_root: bool = True) -> tuple[str, ...]:
    expected = _outputs(root)
    normal = _output_difference_details(expected, _existing_outputs(root, expected))
    diagnostics = tuple(f"{path}: {kind}" for path, kind in normal)
    if not include_codex_root:
        return diagnostics
    codex = _codex_root_difference_details(root, _codex_root_outputs(root, expected))
    return diagnostics + tuple(f"{CODEX_PLUGIN_ROOT_TARGET / path}: {kind}" for path, kind in codex)
