import logging
import os
from dataclasses import dataclass
from pathlib import Path

from agent_toolkit._common import private_directory

from pytools._internal import common, git_lock_recovery, log_format, post_apply_cache, post_apply_outcome

logger = logging.getLogger(__name__)

_TMUX_PLUGINS_DIR = Path.home() / ".tmux" / "plugins"
_TAG = "tmux plugins"
_GIT_TRANSFER_TIMEOUT = 60
_GIT_ORIGIN_BASE_ENV = "DOTFILES_TMUX_PLUGIN_ORIGIN_BASE"
_GITHUB_PREFIX = "https://github.com/"


@dataclass(frozen=True)
class _Plugin:
    dest: Path
    origin: str
    pin: str
    pin_is_tag: bool


def _effective_origin(plugin: _Plugin) -> str:
    base_override = os.environ.get(_GIT_ORIGIN_BASE_ENV)
    if not base_override:
        return plugin.origin
    suffix = plugin.origin.removeprefix(_GITHUB_PREFIX)
    return f"{base_override.rstrip('/')}/{suffix}"


_PLUGINS: tuple[_Plugin, ...] = (
    _Plugin(
        dest=_TMUX_PLUGINS_DIR / "tpm",
        origin="https://github.com/tmux-plugins/tpm.git",
        pin="master",
        pin_is_tag=False,
    ),
    _Plugin(
        dest=_TMUX_PLUGINS_DIR / "tmux",
        origin="https://github.com/catppuccin/tmux.git",
        pin="v2.3.0",
        pin_is_tag=True,
    ),
    _Plugin(
        dest=_TMUX_PLUGINS_DIR / "tmux-cpu",
        origin="https://github.com/tmux-plugins/tmux-cpu.git",
        pin="master",
        pin_is_tag=False,
    ),
)


def run() -> post_apply_outcome.PostApplyOutcome:
    changed = False
    for plugin in _PLUGINS:
        if _process_plugin(plugin):
            changed = True
    return post_apply_outcome.PostApplyOutcome(changed=changed)


def _process_plugin(plugin: _Plugin) -> bool:
    if not plugin.dest.exists():
        return _clone(plugin)
    if not (plugin.dest / ".git").exists():
        logger.warning(
            log_format.format_status(
                _TAG,
                f"`.git`が無いためスキップ: {plugin.dest}。"
                "このディレクトリを別の場所へ退避して`update-dotfiles`を再実行すると再クローンされる",
            ),
        )
        return False
    if not _origin_matches(plugin):
        logger.warning(
            log_format.format_status(
                _TAG,
                f"想定外の`origin`のためスキップ: {plugin.dest}。"
                "このディレクトリを別の場所へ退避して`update-dotfiles`を再実行すると再クローンされる",
            ),
        )
        return False
    return _update(plugin)


def _refresh_record(plugin: _Plugin) -> str:
    return f"tmux-{plugin.dest.name}"


def _clone(plugin: _Plugin) -> bool:
    post_apply_cache.invalidate_refresh(_refresh_record(plugin))
    plugin.dest.parent.mkdir(parents=True, exist_ok=True)
    with private_directory.temporary(plugin.dest.parent, ".tmux-plugin-") as staging:
        checkout = staging / plugin.dest.name
        result = common.run_subprocess(
            ["git", "clone", "--depth", "1", "--branch", plugin.pin, _effective_origin(plugin), str(checkout)],
            tag=_TAG,
            timeout=_GIT_TRANSFER_TIMEOUT,
        )
        if result is None or result.returncode != 0:
            logger.warning(
                log_format.format_status(_TAG, f"クローン失敗: {plugin.dest}: {common.format_cli_error(result)}"),
            )
            return False
        try:
            checkout.rename(plugin.dest)
        except OSError:
            if not (plugin.dest / ".git").exists():
                raise
            return False
    post_apply_cache.mark_external_refreshed(_refresh_record(plugin), plugin.pin)
    logger.info(log_format.format_status(_TAG, f"クローン: {plugin.dest} ({plugin.pin})"))
    return True


def _origin_matches(plugin: _Plugin) -> bool:
    result = common.run_subprocess(
        ["git", "-C", str(plugin.dest), "remote", "get-url", "origin"],
        tag=_TAG,
    )
    if result is None or result.returncode != 0:
        return False
    return result.stdout.strip() == _effective_origin(plugin)


def _head(plugin: _Plugin) -> str | None:
    result = common.run_subprocess(["git", "-C", str(plugin.dest), "rev-parse", "HEAD"], tag=_TAG)
    if result is None or result.returncode != 0:
        logger.warning(log_format.format_status(_TAG, f"HEADの取得失敗: {plugin.dest}: {common.format_cli_error(result)}"))
        return None
    return result.stdout.strip()


def _update(plugin: _Plugin) -> bool:
    before = _head(plugin)
    if before is None:
        return False
    if post_apply_cache.automatic_update_is_fresh(_refresh_record(plugin), plugin.pin):
        logger.info(log_format.format_status(_TAG, f"前回の成功から24時間以内のため更新を省略: {plugin.dest}"))
        return False
    post_apply_cache.invalidate_refresh(_refresh_record(plugin))
    if plugin.pin_is_tag:
        if not _run_git(plugin, "fetch", "--depth", "1", "origin", plugin.pin, timeout=_GIT_TRANSFER_TIMEOUT):
            return False
        if not _run_git(plugin, "checkout", "FETCH_HEAD"):
            return False
    elif not _run_git(plugin, "pull", "--ff-only", timeout=_GIT_TRANSFER_TIMEOUT):
        return False
    after = _head(plugin)
    if after is None:
        return False
    post_apply_cache.mark_external_refreshed(_refresh_record(plugin), plugin.pin)
    if before == after:
        return False
    logger.info(log_format.format_status(_TAG, f"更新: {plugin.dest} ({plugin.pin})"))
    return True


_OPERATION_LABELS = {"fetch": "フェッチ", "checkout": "チェックアウト", "pull": "プル"}


def _run_git(plugin: _Plugin, *arguments: str, timeout: float | None = None) -> bool:
    result = git_lock_recovery.run_git_with_lock_recovery(
        ["git", "-C", str(plugin.dest), *arguments], repo=plugin.dest, tag=_TAG, timeout=timeout
    )
    if result is not None and result.returncode == 0:
        return True
    logger.warning(
        log_format.format_status(
            _TAG,
            f"{_OPERATION_LABELS[arguments[0]]}失敗: {plugin.dest}: {common.format_cli_error(result)}。"
            "`update-dotfiles`を再実行する",
        ),
    )
    return False
