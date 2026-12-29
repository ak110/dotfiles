import copy
import json
import os
import shlex
import stat
import subprocess
from pathlib import Path

from agent_toolkit._atk.lane_cleanup import PROJECTION_MANIFEST, projection_manifest
from agent_toolkit._common import plugin_environment, plugin_manifest, published_distribution

from pytools._internal import common, local_plugin_release, post_apply_outcome, setup_agy_cli

PLUGIN_DIRECTORY = "agent-toolkit-agy"
PLUGIN_NAMES = ("agent-toolkit", "agent-basics")

# Antigravityはスキル本文を24,000バイトまでしか読み込まない。
# 超えるSKILL.mdは本文を`references/`へ分ける。
# バイト数はトークン数の目安であり、上限内の取得を保証しない。 pyfltr: allow-comment(判断の理由)
RULE_FILE_BYTES = 24_000
# 更新元コミットからの更新検証（`scripts/check_update_dotfiles_upgrade.py`）も同じ文言だけを許容する。
# pyfltr: allow-comment(連動先)
UPDATED_NOTICE = "Antigravityのプラグインを更新しました。新しいagyセッションから反映されます。"
EVENTS = ("SessionStart", "PreInvocation", "PreToolUse", "PostToolUse", "PostInvocation", "Stop")
_SOURCE_DIRECTORIES = ("skills", "agents", "agent_toolkit", "scripts")
# agent-toolkitの`task_documents.ROLE_DOCUMENT_DIRECTORY`と同じ値を保つ（試験が確かめる）。
# pyfltr: allow-comment(連動先)
ROLE_DOCUMENT_DIRECTORY = "skills/delegate/roles"


def _json(value: object) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _command(arguments: list[str]) -> str:
    return subprocess.list2cmdline(arguments) if os.name == "nt" else shlex.join(arguments)


def _project_paths(value: object, target: Path) -> object:
    if isinstance(value, str):
        return value.replace("${CLAUDE_PLUGIN_ROOT}", str(target))
    if isinstance(value, list):
        return [_project_paths(item, target) for item in value]
    if isinstance(value, dict):
        return {key: _project_paths(item, target) for key, item in value.items()}
    return value


# agyのサブエージェントはツールの指定がないとコマンド実行と書き込みができない（2026-12-15）。
# ツール名の誤りは担当を止めるため、agy 1.5.31で確かめた名前だけを並べる。 pyfltr: allow-comment(外部制約)
_AGENT_CAPABILITIES = (
    "tools:\n  - read_file\n  - write_file\n  - edit_file\n  - run_command\n  - send_message\ncommandExecutionPolicy: auto\n"
)


def plugin_directory(plugin_name: str) -> str:
    if plugin_name not in PLUGIN_NAMES:
        raise ValueError(f"未対応のAntigravity配布物: {plugin_name}")
    return f"{plugin_name}-agy"


def _reading_ranges(body: str) -> str:
    ranges = []
    lines = body.splitlines(keepends=True)
    start = 1
    size = 0
    for number, line in enumerate(lines, 1):
        length = len(line.encode("utf-8"))
        if size and size + length > RULE_FILE_BYTES:
            ranges.append(f"{start}-{number - 1}")
            start = number
            size = 0
        size += length
    ranges.append(f"{start}-{len(lines)}")
    return "、".join(ranges)


def _split_skills(result: dict[Path, tuple[bytes, int]], target: Path) -> None:
    # SKILL.md本体にも同じ読込上限がある。 pyfltr: allow-comment(外部制約)
    for relative, (data, mode) in list(result.items()):
        if relative.name != "SKILL.md" or len(data) <= RULE_FILE_BYTES:
            continue
        text = data.decode("utf-8")
        if not text.startswith("---\n") or "\n---\n" not in text[4:]:
            raise ValueError(f"スキルのfrontmatterが不正です: {relative}")
        metadata, body = text[4:].split("\n---\n", 1)
        full_path = relative.parent / "references/antigravity-full-instructions.md"
        instruction = (
            f"---\n{metadata}\n---\n\n"
            f"このスキルを起動したら、`{target / full_path}`を次の行範囲の順に全文読み、その指示に従う。\n"
            f"行範囲（両端を含む）: {_reading_ranges(body)}\n"
            f"本文の相対パスはスキルディレクトリ`{target / relative.parent}`を基準に解決する。\n"
        )
        entry = instruction.encode("utf-8")
        if len(entry) > RULE_FILE_BYTES:
            raise ValueError(f"スキルの入口が読込上限を超えています: {relative}")
        result[relative] = (entry, mode)
        result[full_path] = (body.encode("utf-8"), 0o644)


def outputs(root: Path, plugin_name: str = "agent-toolkit") -> dict[Path, tuple[bytes, int]]:
    source = root / plugin_name
    target = (root / plugin_directory(plugin_name)).resolve()
    summary = {key: plugin_manifest.required_text(source, key) for key in ("name", "version", "description")}
    result: dict[Path, tuple[bytes, int]] = {}
    directories = _SOURCE_DIRECTORIES if plugin_name == "agent-toolkit" else ("skills",)
    for directory in directories:
        for path in sorted((source / directory).rglob("*")):
            relative = path.relative_to(source)
            if (
                not path.is_file()
                or common.RUNTIME_CACHE_DIRECTORIES.intersection(relative.parts)
                or not published_distribution.is_distributed(relative)
            ):
                continue
            data = path.read_bytes()
            if path.suffix == ".md":
                data = data.decode("utf-8").replace("\r\n", "\n").replace("${CLAUDE_PLUGIN_ROOT}", str(target)).encode("utf-8")
            result[relative] = (data, stat.S_IMODE(path.stat().st_mode))
    for name in ("README.md", "LICENSE"):
        result[Path(name)] = ((source / name).read_bytes(), 0o644)
    _split_skills(result, target)
    result[Path("plugin.json")] = (_json(summary), 0o644)
    manifest = json.loads((source / ".claude-plugin/plugin.json").read_text(encoding="utf-8"))
    manifest.pop("types", None)
    result[Path(".claude-plugin/plugin.json")] = (_json(manifest), 0o644)
    if plugin_name == "agent-basics":
        result[PROJECTION_MANIFEST] = projection_manifest(target.name, result)
        return result
    codex_hooks = Path("hooks/hooks.codex.json")
    result[codex_hooks] = ((source / codex_hooks).read_bytes(), 0o644)
    for role in sorted((source / ROLE_DOCUMENT_DIRECTORY).glob("*.subagent.md"), key=lambda path: path.name):
        name = role.name.removesuffix(".subagent.md")
        definition = (
            f"---\nname: {name}\ndescription: agent-toolkitの{name}担当を実行する\n{_AGENT_CAPABILITIES}---\n\n"
            f"最初に`{target / role.relative_to(source)}`を全文読み、担当の入力契約と手順に従う。\n"
            "必要な入力を委譲元から受け取ってから担当作業を実行する。\n"
        )
        result[Path("agents") / f"{name}.md"] = (definition.encode("utf-8"), 0o644)
    handlers = {}
    native = plugin_environment.native_launcher()
    for event in EVENTS:
        args = (
            [str(native), str(target), "--hook", "agent_toolkit/hook.py", "antigravity", event]
            if native is not None
            else [str(target / ("scripts/atk-hook.cmd" if os.name == "nt" else "scripts/atk-hook")), "antigravity", event]
        )
        handler = {
            "type": "command",
            "command": _command(args),
            "timeout": 30,
        }
        handlers[event] = [{"matcher": "*", "hooks": [handler]}] if event.endswith("ToolUse") else [handler]
    result[Path("hooks.json")] = (_json({"agent-toolkit": handlers}), 0o644)
    mcp = json.loads((source / ".mcp.json").read_text(encoding="utf-8"))
    servers = {"agents_server": mcp["mcpServers"]["agents_server"]}
    if native is not None:
        servers["agents_server"]["command"] = str(native)
        servers["agents_server"]["args"] = [str(target), "agent_toolkit/agents_server_mcp.py"]

    servers = _project_paths(servers, target)
    result[Path("mcp_config.json")] = (_json({"mcpServers": servers}), 0o644)
    result[PROJECTION_MANIFEST] = projection_manifest(target.name, result)
    return result


def check_diagnostics(root: Path, plugin_name: str = "agent-toolkit") -> tuple[str, ...]:
    expected = outputs(root, plugin_name)
    directory = plugin_directory(plugin_name)
    target = root / directory
    existing = {
        relative
        for path in target.rglob("*")
        if (path.is_file() or path.is_symlink())
        and not common.RUNTIME_CACHE_DIRECTORIES.intersection((relative := path.relative_to(target)).parts)
    }
    diagnostics = []
    for relative in sorted(existing | set(expected)):
        path = target / relative
        if relative not in expected:
            diagnostics.append(f"{directory}/{relative}: 余剰")
        elif relative not in existing:
            diagnostics.append(f"{directory}/{relative}: 欠落")
        elif (
            path.is_symlink()
            or path.read_bytes() != expected[relative][0]
            or (os.name != "nt" and stat.S_IMODE(path.stat().st_mode) != expected[relative][1])
        ):
            diagnostics.append(f"{directory}/{relative}: 内容またはmodeの差")
    return tuple(diagnostics)


def sync(root: Path, plugin_name: str = "agent-toolkit") -> bool:
    expected = outputs(root, plugin_name)
    directory = plugin_directory(plugin_name)
    target = root / directory
    changed = False
    for path in target.rglob("*"):
        if (path.is_file() or path.is_symlink()) and path.relative_to(target) not in expected:
            path.unlink()

            if not common.RUNTIME_CACHE_DIRECTORIES.intersection(path.relative_to(target).parts):
                changed = True

    for path in sorted(target.rglob("*"), reverse=True):
        if path.is_dir() and not path.is_symlink() and not any(path.iterdir()):
            path.rmdir()
    for relative, (data, mode) in expected.items():
        path = target / relative
        if (
            path.is_file()
            and not path.is_symlink()
            and path.read_bytes() == data
            and (os.name == "nt" or stat.S_IMODE(path.stat().st_mode) == mode)
        ):
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.is_symlink():
            path.unlink()
        if not common.atomic_write_bytes(path, data, mode=mode, tag="Antigravity plugin"):
            raise OSError(f"Antigravityプラグインの書き込みに失敗: {path}")
        changed = True
    return changed


def run(plugins: tuple[str, ...] = PLUGIN_NAMES) -> post_apply_outcome.PostApplyOutcome:
    if not setup_agy_cli.is_installed() and common.resolve_executable("agy") is None:
        return post_apply_outcome.PostApplyOutcome()
    root = common.find_dotfiles_root()
    if root is None:
        raise FileNotFoundError("Antigravityプラグインの生成元を解決できません")
    release = local_plugin_release.local_release(root)
    if release is None:
        return post_apply_outcome.PostApplyOutcome()
    registry = Path.home() / ".gemini/config/plugins.json"
    return _install(root.resolve(), release.resolve(), plugins, registry)


def _install(checkout: Path, root: Path, plugins: tuple[str, ...], registry: Path) -> post_apply_outcome.PostApplyOutcome:
    changed = False
    for plugin_name in plugins:
        if sync(root, plugin_name):
            changed = True
    source, value = common.read_settings(registry)
    original = copy.deepcopy(value)
    if not isinstance(value.get("entries", []), list):
        raise ValueError(f"Antigravityプラグイン登録の構造が不正です: {registry}")
    entries = value.setdefault("entries", [])
    selected = [plugin_directory(name) for name in plugins]
    managed = {plugin_directory(name) for name in PLUGIN_NAMES}
    selected_path = str(root)
    releases = checkout / local_plugin_release.LOCAL_MARKETPLACE / local_plugin_release.LOCAL_RELEASES
    previous = next(
        (
            item
            for item in entries
            if isinstance(item, dict)
            and set(item) == {"path", "include_only"}
            and isinstance(item["path"], str)
            and (Path(item["path"]) == checkout or Path(item["path"]).parent == releases)
            and isinstance(item["include_only"], list)
            and all(isinstance(name, str) and name in managed for name in item["include_only"])
        ),
        None,
    )
    names = set(selected) | (set(previous["include_only"]) if previous is not None else set())
    entry = {
        "path": selected_path,
        "include_only": [plugin_directory(name) for name in PLUGIN_NAMES if plugin_directory(name) in names],
    }
    local_plugin_release.record_registration_target(root, registry)
    if previous != entry:
        if previous is None:
            entries.append(entry)
        else:
            entries[entries.index(previous)] = entry
        if not common.write_settings_hybrid(registry, original, value, tag="Antigravity plugins", source=source):
            raise OSError(f"Antigravityプラグイン登録の書き込みに失敗: {registry}")
        changed = True
    notices = (post_apply_outcome.PostApplyNotice(message=UPDATED_NOTICE, warning=False),) if changed else ()
    return post_apply_outcome.PostApplyOutcome(changed=changed, notices=notices)
