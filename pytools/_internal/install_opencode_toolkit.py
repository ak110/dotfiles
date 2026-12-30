import logging
import os
import re
import shutil
from collections.abc import Callable
from pathlib import Path

import yaml
from agent_toolkit._common import published_distribution

from pytools._internal import (
    common,
    local_plugin_release,
    log_format,
    plugin_registrations,
    post_apply_outcome,
    setup_opencode_cli,
)

logger = logging.getLogger(__name__)

_BEGIN = '<atk-auto source="dotfiles" kind="opencode-host">'
_END = "</atk-auto><!-- opencode-host -->"
_OWNER = plugin_registrations.OPENCODE_SKILL_OWNER
_PLUGINS = plugin_registrations.PLUGIN_NAMES


def config_dir() -> Path:
    # OpenCodeはWindowsでもXDG形式のホーム配下を使う（公式troubleshootingのStorage/Config）。
    # pyfltr: allow-comment(外部制約)
    if custom := os.environ.get("OPENCODE_CONFIG_DIR"):
        return Path(custom).expanduser()
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "opencode"


def _skill_body(root: Path, path: Path, plugin: str) -> str:
    text = path.read_text(encoding="utf-8")
    matched = re.fullmatch(r"---\n(.*?)\n---(?:\n(.*))?", text, re.DOTALL)
    if matched is None:
        raise ValueError(f"スキルのfrontmatterを取得できない: {path}")
    frontmatter = yaml.safe_load(matched[1])
    if not isinstance(frontmatter, dict) or frontmatter.get("name") != path.parent.name:
        raise ValueError(f"スキル名がディレクトリ名と一致しない: {path}")
    name = plugin_registrations.opencode_skill_name(plugin, path.parent.name)
    if len(name) > 64 or re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name) is None:
        raise ValueError(f"OpenCodeのスキル名として受理できない: {name}")
    frontmatter["name"] = name
    metadata = dict(frontmatter.get("metadata") or {})
    if frontmatter.get("disable-model-invocation") is True:
        metadata["opencode/autoinvoke"] = "false"
    if frontmatter.get("user-invocable") is not False:
        metadata["opencode/slash"] = "true"
    if metadata:
        frontmatter["metadata"] = metadata
    origin = (
        "このスキルの資料と実行資源は、起動時の案内より次の配布元を優先する。\n"
        f"{_plugin_roots(root)}\n"
        f"`${{CLAUDE_PLUGIN_ROOT}}`は{plugin_registrations.opencode_plugin_reference(root, plugin)}。\n"
        f"`${{CLAUDE_SKILL_DIR}}`と相対参照の起点は`{path.parent.as_posix()}`。\n\n"
    )
    return "---\n" + yaml.safe_dump(frontmatter, allow_unicode=True, sort_keys=False) + "---\n" + origin + (matched[2] or "")


def _plugin_roots(root: Path) -> str:
    return "".join(
        f"{plugin} plugin root: {plugin_registrations.opencode_plugin_reference(root, plugin)}。" for plugin in _PLUGINS
    )


def _rules_body(root: Path) -> str:
    lines = [
        _BEGIN,
        "# OpenCodeでのagent-toolkit",
        "",
        "作業の前と会話の圧縮の後に、`agent-toolkit-atk-mode`のスキルを読む。",
        "",
        _plugin_roots(root),
        "スキルを読み込んだら、そのスキルの冒頭にあるルートと参照の起点を使う。",
        "`agent-toolkit:<名前>`はOpenCodeの`agent-toolkit-<名前>`、"
        "`agent-basics:<名前>`は`agent-basics-<名前>`に対応し、`skill`ツールのnameへ渡す。",
        "参照資料と実行資源は対応するプラグインルートから解決する。",
        "モデルの自動選択を無効にしたスキルは、ユーザーが明示した時にだけ同じ名前で読み込む。",
        "この導入はスキルを提供する。MCPサーバーとClaude Code用フックの登録は含まない。",
        "OpenCodeからagents_serverを呼ばない。ホストに無い操作が必要なら、"
        "必要な操作と未完了の成果をユーザーまたは委譲元へ返す。",
        _END,
    ]
    return "\n".join(lines) + "\n"


def _write(path: Path, data: bytes) -> bool:
    if path.is_file() and path.read_bytes() == data:
        return False
    if path.is_symlink():
        raise ValueError(f"管理対象がシンボリックリンクであるため同期できない: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    if not common.atomic_write_bytes(path, data, tag="OpenCode toolkit"):
        raise OSError(f"書き込みに失敗: {path}")
    return True


def _registration(destination: Path, path: Path, replaced: str | None) -> Callable[[], bool]:
    config = destination / "opencode.jsonc"
    if not config.exists() and (destination / "opencode.json").exists():
        config = destination / "opencode.json"
    source, original = common.read_settings(config)
    instructions = original.get("instructions", [])
    if not isinstance(instructions, list) or not all(isinstance(item, str) for item in instructions):
        raise ValueError(f"OpenCode設定のinstructionsが文字列配列でない: {config}")
    current = path.as_posix()
    updated: list[str] = []
    for item in instructions:
        if item not in (replaced, current):
            updated.append(item)
        elif current not in updated:
            updated.append(current)
    if current not in updated:
        updated.append(current)

    def register() -> bool:
        if updated == instructions:
            return False
        if not common.write_settings_hybrid(
            config, original, {**original, "instructions": updated}, tag="OpenCode toolkit", source=source
        ):
            raise OSError(f"OpenCode設定の書き込みに失敗: {config}")
        return True

    return register


def sync_instructions(destination: Path, path: Path, text: str, *, replaced: str) -> bool:
    register = _registration(destination, path, replaced)
    changed = _write(path, text.encode("utf-8"))
    return register() or changed


def sync(root: Path, destination: Path) -> bool:
    expected: dict[Path, bytes] = {}
    skill_names: set[str] = set()
    for plugin in _PLUGINS:
        skills = root / plugin / "skills"
        if not skills.is_dir():
            raise ValueError(f"配布元のスキルが見つからない: {skills}")
        for skill in sorted(skills.iterdir()):
            if not (skill / "SKILL.md").is_file():
                continue
            name = plugin_registrations.opencode_skill_name(plugin, skill.name)
            target = destination / "skills" / name
            marker = target / _OWNER
            if target.is_symlink():
                raise ValueError(f"配置先スキルがシンボリックリンクであるため同期できない: {target}")
            if target.exists() and (not marker.is_file() or marker.read_text(encoding="utf-8") != plugin):
                raise ValueError(f"ユーザー所有のスキルと配置先が重なる: {target}")
            skill_names.add(name)
            expected[marker] = plugin.encode("utf-8")
            for source in sorted(skill.rglob("*")):
                relative = source.relative_to(skill)
                if not source.is_file() or "__pycache__" in relative.parts or source.suffix == ".pyc":
                    continue
                data = (
                    _skill_body(root, source, plugin).encode("utf-8") if relative == Path("SKILL.md") else source.read_bytes()
                )
                expected[target / relative] = data
    if not (root / "agent-toolkit/skills/atk-mode/SKILL.md").is_file():
        raise ValueError("agent-toolkitの入口のスキル`atk-mode`が配布元に見つからない")
    rules = destination / plugin_registrations.OPENCODE_RULES
    if rules.is_file() and not rules.read_text(encoding="utf-8").startswith(_BEGIN + "\n"):
        raise ValueError(f"ユーザー所有の規範と配置先が重なる: {rules}")
    expected[rules] = _rules_body(root).encode("utf-8")
    register = _registration(destination, rules, None)
    if published_distribution.is_released(root / "agent-toolkit"):
        local_plugin_release.record_registration_target(root, rules)

    changed = False
    for path, data in expected.items():
        changed = _write(path, data) or changed
    changed = register() or changed
    for marker in sorted((destination / "skills").glob(f"*/{_OWNER}")):
        plugin = marker.read_text(encoding="utf-8")
        if plugin not in _PLUGINS or not marker.parent.name.startswith(plugin_registrations.opencode_skill_name(plugin, "")):
            continue
        if marker.parent.name not in skill_names:
            shutil.rmtree(marker.parent)
            changed = True
            continue
        for existing in sorted(marker.parent.rglob("*"), reverse=True):
            if existing.is_file() and existing not in expected:
                existing.unlink()
                changed = True
            elif existing.is_dir() and not any(existing.iterdir()):
                existing.rmdir()
    return changed


def run() -> post_apply_outcome.PostApplyOutcome:
    if setup_opencode_cli.find_launcher() is None:
        logger.info(
            log_format.format_status("OpenCode toolkit", "CLIが無いためスキップ。`update-dotfiles`で導入を再試行する"),
            extra=log_format.SHOW,
        )
        return post_apply_outcome.PostApplyOutcome()
    root = common.find_dotfiles_root()
    if root is None:
        return post_apply_outcome.PostApplyOutcome(
            failure="dotfilesの配布元が見つからない", next_action="dotfilesの作業ツリーから`update-dotfiles`を再実行する"
        )
    release = local_plugin_release.local_release(root)
    if release is None:
        return post_apply_outcome.PostApplyOutcome()
    return post_apply_outcome.PostApplyOutcome(changed=sync(release, config_dir()))
