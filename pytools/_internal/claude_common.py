import json
import logging
import subprocess
from dataclasses import dataclass
from pathlib import Path

from agent_toolkit._common import host_homes

from pytools._internal import common, log_format

logger = logging.getLogger(__name__)

MARKETPLACE_NAME = "ak110-dotfiles"

CLAUDE_TIMEOUT = 30
PLUGIN_OPERATION_TIMEOUT = 300


def settings_json_path() -> Path:
    return host_homes.claude_config_dir() / "settings.json"


def installed_plugins_path() -> Path:
    return host_homes.claude_config_dir() / "plugins" / "installed_plugins.json"


def known_marketplaces_path() -> Path:
    return host_homes.claude_config_dir() / "plugins" / "known_marketplaces.json"


def resolve_claude() -> Path | None:
    return common.resolve_executable("claude", preferred_directories=(Path.home() / ".local" / "bin",))


def run_claude(
    args: list[str],
    *,
    cwd: Path | None = None,
    timeout: float | None = CLAUDE_TIMEOUT,
) -> subprocess.CompletedProcess[str] | None:
    """ユーザーの判断には使わないため、post-applyの画面へは出力しない。 pyfltr: allow-comment(判断の理由)"""
    claude = resolve_claude()
    if claude is None:
        logger.warning(
            log_format.format_status(
                "claude",
                "claudeコマンドが見つからないためスキップ。Claude Codeの導入後に`update-dotfiles`を再実行する",
            ),
        )
        return None
    logger.info(
        log_format.format_status(
            "claude",
            f"exec: {' '.join(args)}" + (f" (cwd={cwd})" if cwd is not None else ""),
        ),
        extra=log_format.LOG_ONLY,
    )
    result = common.run_subprocess([str(claude), *args], timeout=timeout, cwd=cwd, tag="claude")
    if result is None:
        return None
    logger.info(
        log_format.format_status("claude", f"exit {result.returncode}: {' '.join(args)}"),
        extra=log_format.LOG_ONLY,
    )
    return result


@dataclass(frozen=True)
class PluginListing:
    plugins: list[object]
    marketplaces: list[object]


def list_plugins() -> PluginListing | None:
    plugins = _list_json(["plugin", "list", "--json"])
    if plugins is None:
        return None
    marketplaces = _list_json(["plugin", "marketplace", "list", "--json"])
    if marketplaces is None:
        return None
    return PluginListing(plugins, marketplaces)


def _list_json(args: list[str]) -> list[object] | None:
    result = run_claude(args, timeout=PLUGIN_OPERATION_TIMEOUT)
    if result is None or result.returncode != 0:
        return None
    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError:
        return None
    entries = data.get("marketplaces") if isinstance(data, dict) else data
    return entries if isinstance(entries, list) else None


def advertised_version(marketplaces: list[object], marketplace: str, plugin: str) -> str | None:
    location = next(
        (
            entry.get("installLocation")
            for entry in marketplaces
            if isinstance(entry, dict) and entry.get("name") == marketplace
        ),
        None,
    )
    if not isinstance(location, str):
        return None
    manifest = common.load_json_dict(Path(location) / ".claude-plugin" / "marketplace.json")
    entries = manifest.get("plugins") if manifest is not None else None
    if not isinstance(entries, list):
        return None
    version = next((entry.get("version") for entry in entries if isinstance(entry, dict) and entry.get("name") == plugin), None)
    return version if isinstance(version, str) and version else None
