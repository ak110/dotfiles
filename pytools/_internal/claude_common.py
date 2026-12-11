"""Claude Code固有の定数と`claude` CLIの呼び出し。

Claudeに依存しない汎用部品は`pytools._internal.common`が持つ。
"""

import json
import logging
import subprocess
from dataclasses import dataclass
from pathlib import Path

from pytools._internal import common, log_format

logger = logging.getLogger(__name__)

CLAUDE_HOME = Path.home() / ".claude"
CLAUDE_CONFIG_PATH = Path.home() / ".claude.json"
SETTINGS_JSON_PATH = CLAUDE_HOME / "settings.json"
PLANS_DIR = CLAUDE_HOME / "plans"

# CLI 呼び出しを回避するための直接読み取り用
INSTALLED_PLUGINS_PATH = CLAUDE_HOME / "plugins" / "installed_plugins.json"

# marketplace.json の `name` と一致させる (.claude-plugin/marketplace.json を参照)
MARKETPLACE_NAME = "ak110-dotfiles"

CLAUDE_TIMEOUT = 30
PLUGIN_OPERATION_TIMEOUT = 300


def resolve_claude() -> Path | None:
    """post-applyが操作する`claude`を返す。公式導入先の`~/.local/bin`をPATHより優先する。  pyfltr: allow-comment"""
    return common.resolve_executable("claude", preferred_directories=(Path.home() / ".local" / "bin",))


def run_claude(
    args: list[str],
    *,
    cwd: Path | None = None,
    timeout: float | None = CLAUDE_TIMEOUT,
) -> subprocess.CompletedProcess[str] | None:
    """`claude` CLIを呼び出す共通ヘルパー。

    タイムアウト・例外・非ゼロ終了をすべて吸収して呼び出し元に返す。
    `cwd` を指定すると project scope など cwd で動作が変わるサブコマンドに対応できる。
    `timeout`を省略した場合は30秒とし、長時間を要する操作だけ呼び出し元が上書きする。
    原因追跡のため、実行コマンドと戻り値を永続ログに残す。ユーザーの判断には使わないため、
    post-applyの画面へは出力しない。
    """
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
    """`claude plugin list --json`と`claude plugin marketplace list --json`の結果。  pyfltr: allow-comment

    post-applyのClaude Code plugin工程は、外部pluginと管理対象pluginの処理で同じ一覧を共有し、
    CLIの起動（1回約0.7秒）を重ねない。各処理は自分が管理するplugin・marketplaceの項目だけを変更するため、
    他の処理が先に変更しても、各処理が読む項目は取得時と同じ値を保つ。
    """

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
