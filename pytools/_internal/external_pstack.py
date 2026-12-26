import logging

from agent_toolkit._common import dotfiles_mode

from pytools._internal import claude_common, common, post_apply_cache

logger = logging.getLogger(__name__)
PLUGIN = "pstack@pstack-claude"
MARKETPLACE = "pstack-claude"
SOURCE = "michael-denyer/pstack-claude"


def _command(args: list[str], *, next_action: str = "update-dotfilesで再試行する") -> bool:
    result = claude_common.run_claude(args, timeout=claude_common.PLUGIN_OPERATION_TIMEOUT)
    if result is None or result.returncode != 0:
        logger.warning("pstack-claude: `claude %s`に失敗: %s。%s", " ".join(args), common.format_cli_error(result), next_action)
        return False
    return True


def run(listing: claude_common.PluginListing | None) -> bool:
    if dotfiles_mode.is_minimal():
        return False
    if listing is None:
        logger.warning("pstack-claude: 導入状態を取得できず保留する。update-dotfilesで再試行する")
        return False
    plugins, marketplaces = listing.plugins, listing.marketplaces
    installed = next((entry for entry in plugins if isinstance(entry, dict) and entry.get("id") == PLUGIN), None)
    registered = any(isinstance(entry, dict) and entry.get("name") == MARKETPLACE for entry in marketplaces)
    if installed is not None and registered and post_apply_cache.external_is_fresh(MARKETPLACE):
        return False
    if not (
        _command(["plugin", "marketplace", "update", MARKETPLACE])
        if registered
        else _command(["plugin", "marketplace", "add", SOURCE])
    ):
        return False
    if installed is not None:
        latest = claude_common.advertised_version(marketplaces, MARKETPLACE, PLUGIN.partition("@")[0])
        if latest is not None and installed.get("version") == latest:
            post_apply_cache.mark_external_refreshed(MARKETPLACE)
            return False
        updated = _command(["plugin", "update", PLUGIN, "--scope=user"])
        if updated:
            post_apply_cache.mark_external_refreshed(MARKETPLACE)
        return updated
    if not _command(["plugin", "install", PLUGIN, "--scope=user"]):
        return False
    disable = ["plugin", "disable", PLUGIN, "--scope=user"]
    if _command(disable, next_action="導入を取り消し、次のupdate-dotfilesで導入し直す"):
        post_apply_cache.mark_external_refreshed(MARKETPLACE)
        return True
    _command(
        ["plugin", "uninstall", PLUGIN, "--scope=user"],
        next_action=f"導入を取り消せず、全てのセッションで有効なまま残った。`claude {' '.join(disable)}`を実行する",
    )
    return False
