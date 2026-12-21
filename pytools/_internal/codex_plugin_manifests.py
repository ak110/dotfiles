"""Agent Plugins・Codex向け配布物を生成し、生成物との差を検査する。

生成器の起動スクリプト`scripts/sync_codex_plugin_manifests.py`と、post-applyの「Codex plugin snapshot の生成」工程が使う。
pyfltr: allow-comment
"""

import contextlib
import json
import os
import stat
import subprocess
from pathlib import Path
from typing import Any, Literal, NamedTuple, NotRequired, TypedDict

from agent_toolkit._atk import config as toolkit_config
from agent_toolkit._atk.lane_cleanup import PROJECTION_MANIFEST, projection_manifest
from agent_toolkit._common import mcp_environment, next_action, plugin_environment

from pytools._internal import common, local_plugin_release
from pytools._internal.codex_hook_projection import CODEX_EVENTS as CODEX_EVENTS
from pytools._internal.codex_hook_projection import CODEX_HOOK_ALLOWLIST as CODEX_HOOK_ALLOWLIST
from pytools._internal.codex_hook_projection import CODEX_HOOK_FAILURE_POLICY as CODEX_HOOK_FAILURE_POLICY
from pytools._internal.codex_hook_projection import CODEX_INTERRUPT_TIMEOUT_SECONDS as CODEX_INTERRUPT_TIMEOUT_SECONDS
from pytools._internal.codex_hook_projection import CODEX_ONLY_HOOKS as CODEX_ONLY_HOOKS
from pytools._internal.codex_hook_projection import CODEX_POST_TOOL_USE_COMMAND as CODEX_POST_TOOL_USE_COMMAND
from pytools._internal.codex_hook_projection import CODEX_PRE_TOOL_USE_COMMAND as CODEX_PRE_TOOL_USE_COMMAND
from pytools._internal.codex_hook_projection import CODEX_RULES_CONTEXT_COMMAND as CODEX_RULES_CONTEXT_COMMAND
from pytools._internal.codex_hook_projection import CODEX_SESSION_END_COMMAND as CODEX_SESSION_END_COMMAND
from pytools._internal.codex_hook_projection import CODEX_SESSION_END_TIMEOUT_SECONDS as CODEX_SESSION_END_TIMEOUT_SECONDS
from pytools._internal.codex_hook_projection import CODEX_SESSION_START_COMMAND as CODEX_SESSION_START_COMMAND
from pytools._internal.codex_hook_projection import CODEX_STOP_COMMAND as CODEX_STOP_COMMAND
from pytools._internal.codex_hook_projection import CODEX_SUBAGENT_STOP_COMMAND as CODEX_SUBAGENT_STOP_COMMAND
from pytools._internal.codex_hook_projection import CODEX_USER_PROMPT_SUBMIT_COMMAND as CODEX_USER_PROMPT_SUBMIT_COMMAND
from pytools._internal.codex_hook_projection import HOOK_FAILURE_SUFFIX as HOOK_FAILURE_SUFFIX
from pytools._internal.codex_hook_projection import CodexHookProjection as CodexHookProjection
from pytools._internal.codex_hook_projection import (
    local_claude_native_hooks,
    local_claude_native_mcp,
    local_codex_hook_manifest,
)
from pytools._internal.local_plugin_release import CODEX_PLUGIN_ROOT_TARGET as CODEX_PLUGIN_ROOT_TARGET
from pytools._internal.local_plugin_release import LOCAL_MARKETPLACE as LOCAL_MARKETPLACE
from pytools._internal.local_plugin_release import LOCAL_RELEASES as LOCAL_RELEASES
from pytools._internal.local_plugin_release import MARKETPLACE_SOURCE as MARKETPLACE_SOURCE
from pytools._internal.local_plugin_release import MARKETPLACE_TARGET as MARKETPLACE_TARGET
from pytools._internal.local_plugin_release import local_marketplace as local_marketplace
from pytools._internal.local_plugin_release import local_release as local_release
from pytools._internal.local_plugin_release import marketplace_plugin_root as marketplace_plugin_root

PLUGIN_SOURCE = Path("agent-toolkit/.claude-plugin/plugin.json")
BASICS_PLUGIN_SOURCE = Path("agent-basics/.claude-plugin/plugin.json")
HOOKS_SOURCE = Path("agent-toolkit/hooks/hooks.json")
MCP_SOURCE = Path("agent-toolkit/.mcp.json")
MCP_CODEX_TARGET = Path("agent-toolkit/.mcp.codex.json")
AGENT_PLUGIN_TARGET = Path("agent-toolkit/plugin.json")
BASICS_AGENT_PLUGIN_TARGET = Path("agent-basics/plugin.json")
AGENT_MCP_TARGET = Path("agent-toolkit/mcp.json")
PLUGIN_TARGET = Path("agent-toolkit/.codex-plugin/plugin.json")
BASICS_PLUGIN_TARGET = Path("agent-basics/.codex-plugin/plugin.json")
HOOKS_TARGET = Path("agent-toolkit/hooks/hooks.codex.json")
DEVELOPMENT_MARKETPLACE_SUFFIX = "-development"
OPTIONAL_TARGETS = frozenset((MCP_CODEX_TARGET, AGENT_MCP_TARGET, HOOKS_TARGET))
TRACKED_OUTPUT_TARGETS = (
    AGENT_PLUGIN_TARGET,
    BASICS_AGENT_PLUGIN_TARGET,
    PLUGIN_TARGET,
    BASICS_PLUGIN_TARGET,
    MARKETPLACE_TARGET,
    MCP_CODEX_TARGET,
    AGENT_MCP_TARGET,
    HOOKS_TARGET,
)
CODEX_ROOT_EXCLUDED = frozenset((Path("plugin.json"), Path("mcp.json")))
CODEX_ROOT_NOTICE = (
    "# 自動生成ファイル\n\n"
    "このディレクトリは`scripts/sync_codex_plugin_manifests.py`が`agent-toolkit/`から生成する。"
    "手動編集しない。\n"
)
SHARED_MCP_SERVER_NAMES = frozenset({"agents_server"})
# `update-dotfiles --published-head`が子へ渡す公開OID。送り手は`libexec/update_dotfiles_runtime.py`。  pyfltr: allow-comment
PUBLISHED_HEAD_ENV = "UPDATE_DOTFILES_PUBLISHED_HEAD"


class _Published(NamedTuple):
    git_root: Path
    oid: str


def _codex_mcp_launch_args(cache: Path | None) -> list[str]:
    return [*plugin_environment.launch_uv_arguments(cache)[1:], "scripts/launch.py", "agent_toolkit/agents_server_mcp.py"]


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


class StdioServer(TypedDict):
    """配布するMCP設定の1サーバー。Agent PluginsとCodexが読む固定の項目だけを持つ。  pyfltr: allow-comment"""

    type: Literal["stdio"]
    command: str
    args: NotRequired[list[str]]
    env: NotRequired[dict[str, str]]
    cwd: NotRequired[str]
    env_vars: NotRequired[list[str]]


McpDocument = TypedDict("McpDocument", {"$schema": str, "mcpServers": dict[str, StdioServer]})


def _replace_plugin_root(value: str) -> str:
    return value.replace("${CLAUDE_PLUGIN_ROOT}", "${PLUGIN_ROOT}")


def _load(root: Path, relative: Path) -> dict[str, Any]:
    """配布元のJSONを読む。項目は各利用先が検査するため、外部の入力として型を固定しない。  pyfltr: allow-comment"""
    value = json.loads((root / relative).read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"JSON objectが必要: {relative}")
    return value


def _agent_mcp(source: dict[str, Any]) -> McpDocument:
    if set(source) != {"mcpServers"} or not isinstance(source["mcpServers"], dict):
        raise ValueError("agent-toolkit/.mcp.jsonはmcpServersだけを持つJSON objectである必要がある")

    servers: dict[str, StdioServer] = {}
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

        server: StdioServer = {"type": "stdio", "command": command}
        if "args" in value:
            server["args"] = args
        if env is not None:
            server["env"] = env
        if cwd is not None:
            server["cwd"] = cwd
        servers[name] = server
    return {"$schema": AGENT_MCP_SCHEMA, "mcpServers": servers}


def _codex_mcp(source: dict[str, Any]) -> McpDocument:
    """Codex plugin rootをcwdとして解決できるMCP設定へ投影する。"""
    projected = _agent_mcp(source)
    servers = projected["mcpServers"]
    if "agents_server" in servers:
        # 配布元ではユーザーのキャッシュの絶対パスが未確定。直接導入でも配布物の中には作らない。  # pyfltr: allow-comment
        servers["agents_server"] = {
            "type": "stdio",
            "command": "uv",
            "args": _codex_mcp_launch_args(None),
            "cwd": "./",
        }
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
        outputs[hooks] = (local_codex_hook_manifest(generated[HOOKS_TARGET], launcher).encode(), outputs[hooks][1])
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
        for path, project in ((MCP_SOURCE, local_claude_native_mcp), (HOOKS_SOURCE, local_claude_native_hooks)):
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
    kept_reason: str | None = None


def sync_install(root: Path, *, published_head: str | None = None) -> InstallSync:
    """派生JSONを同期し、ローカル導入用の配布物を公開する。

    HEADに追跡先にないcommit（push前の統合など）があれば、CIを経ていない内容を配布物にしないため、
    公開中の配布物を残して新しい配布物の公開を見送り、その件数を`held_commits`に返す。
    作業ツリーを読み終えた後に判定するので、読み取りの間にHEADが進んだ場合も見送る。
    追跡先がない作業ツリー（初回導入の直後など）は判定できず、配布物がないと導入できないため公開する。

    `published_head`（`update-dotfiles --published-head`の検収済み公開OID）が追跡先に含まれ、HEADより前にあるときは、
    作業ツリーを戻さずに公開OIDの内容と版から配布物を作って公開する。作業ツリーの派生JSONは今のHEADに合わせる。
    公開中の配布物が`published_head`より新しい版なら作り直さず、理由を`kept_reason`に返す。
    pyfltr: allow-comment
    """
    expected, stale = _sync_outputs(root)
    if published_head is not None:
        reason = local_plugin_release.newer_release_reason(root, published_head)
        if reason is not None:
            return InstallSync(changed=stale, held_commits=0, kept_reason=reason)
        if local_plugin_release.precedes_head(root, published_head):
            with local_plugin_release.published_snapshot(root, published_head) as snapshot:
                snapshot_expected, _ = _sync_outputs(snapshot)
                outputs = _local_marketplace_outputs(snapshot, snapshot_expected, published=_Published(root, published_head))
            changed = local_plugin_release.publish(root, outputs, source_commit=published_head)
            return InstallSync(changed=changed or stale, held_commits=0)
    outputs = _local_marketplace_outputs(root, expected)
    head = subprocess.run(  # noqa: S603
        ["git", "rev-parse", "--verify", "--quiet", "HEAD"], cwd=root, check=False, capture_output=True, text=True
    ).stdout.strip()
    held = local_plugin_release.unpublished_commits(root) or 0
    if held:
        return InstallSync(changed=stale, held_commits=held)
    changed = local_plugin_release.publish(root, outputs, source_commit=head or None)
    return InstallSync(changed=changed or stale, held_commits=0)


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
