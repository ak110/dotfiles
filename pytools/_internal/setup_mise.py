import json
import os
from pathlib import Path

import platformdirs
from agent_toolkit._common import dotfiles_mode

from pytools._internal import (
    common,
    log_format,
    post_apply_cache,
    post_apply_outcome,
    setup_cli_common,
    setup_desktop_commander_mcp,
    setup_mise_binary,
    setup_mise_common,
    setup_mise_gcloud,
    setup_mise_tools,
)
from pytools._internal.setup_mise_binary import ensure_mise_installed, find_mise_binary
from pytools._internal.setup_mise_tools import (
    ensure_tools_installed,
    ensure_windows_user_path_has_shims,
    working_tree_with_config,
)


def run() -> post_apply_outcome.PostApplyOutcome:
    mise_bin = find_mise_binary()
    if mise_bin is None:
        setup_mise_binary.ensure_mise_installed()
        mise_bin = find_mise_binary()
        if mise_bin is None:
            setup_mise_common.logger.info(
                log_format.format_status(
                    "mise",
                    "未検出のためスキップ。"
                    "https://mise.jdx.dev/getting-started.html の手順でmiseを導入して`update-dotfiles`を再実行する",
                ),
                extra=log_format.SHOW,
            )
            return post_apply_outcome.PostApplyOutcome()

    changed = False
    failures: list[str] = []
    try:
        changed |= setup_mise_tools.ensure_working_tree_trusted(mise_bin)
    except setup_mise_common.SettingError as error:
        failures.append(str(error))
    cwd = working_tree_with_config()
    missing = setup_mise_tools.missing_tools(mise_bin, cwd=cwd)
    if missing is None:
        # 古いmiseは設定の`min_version`を満たさず、一覧も返さない。 pyfltr: allow-comment(外部制約)
        changed |= _maintain(mise_bin, require_latest=True)
    else:
        if not dotfiles_mode.is_minimal():
            changed |= setup_mise_tools.ensure_global_node(mise_bin)
        if missing.absent:
            changed |= setup_mise_binary.ensure_gcloud_plugin_usable(mise_bin) if not dotfiles_mode.is_minimal() else False
            skipped = setup_mise_gcloud.skip_install(mise_bin, cwd=cwd, announce=False)
            targets = tuple(
                name for name in missing.absent if skipped is None or not skipped.enabled_tools or name in skipped.enabled_tools
            )
            if targets:
                changed |= setup_mise_tools.ensure_tools_installed(mise_bin, enabled_tools=targets)
        setup_mise_tools.keep_installed_versions(mise_bin)
    if setup_mise_common.is_windows():
        try:
            changed |= setup_mise_tools.ensure_windows_user_path_has_shims()
        except setup_mise_common.SettingError as error:
            failures.append(str(error))
    return post_apply_outcome.PostApplyOutcome(
        changed=changed,
        failure=" / ".join(failures) or None,
        next_action="問題を解消した後に`update-dotfiles`を再実行する。" if failures else None,
    )


def update() -> post_apply_outcome.PostApplyOutcome:
    mise_bin = find_mise_binary()
    if mise_bin is None:
        return post_apply_outcome.PostApplyOutcome()
    setup_mise_tools.restore_shipped_lock()
    try:
        changed = _maintain(mise_bin)
    finally:
        with common.deadline(None):
            setup_mise_tools.keep_installed_versions(mise_bin)
    return post_apply_outcome.PostApplyOutcome(changed=changed, notices=working_tree_notices())


def working_tree_notices() -> tuple[post_apply_outcome.PostApplyNotice, ...]:
    mise_bin = find_mise_binary()
    names = () if mise_bin is None else setup_mise_tools.unusable_working_tree_tools(mise_bin)
    if not names:
        return ()
    return (
        post_apply_outcome.PostApplyNotice(
            f"dotfilesの作業ツリーの中でmiseから使う開発用のツール（{'、'.join(names)}）は、新しいバージョンが未導入のため起動しない。"
            "次回の`update-dotfiles`で導入する。",
            warning=False,
        ),
    )


def is_installed() -> bool:
    return find_mise_binary() is not None


def is_usable() -> bool:
    mise_bin = find_mise_binary()
    if not setup_cli_common.is_usable(mise_bin, tag="mise"):
        return False
    assert mise_bin is not None
    missing = setup_mise_tools.missing_tools(mise_bin, cwd=Path.home())
    return missing is not None and not missing.outdated


def update_key() -> str | None:
    mise_bin = find_mise_binary()
    paths = None if mise_bin is None else setup_mise_tools.update_inputs(mise_bin)
    return None if paths is None else post_apply_cache.fingerprint(paths, values=[str(dotfiles_mode.is_minimal())])


def _maintain(mise_bin: Path, *, require_latest: bool = False) -> bool:
    changed = setup_mise_binary.ensure_mise_up_to_date(mise_bin, require_latest=require_latest)
    if not dotfiles_mode.is_minimal():
        changed |= setup_mise_tools.ensure_global_node(mise_bin)
        changed |= setup_mise_binary.ensure_gcloud_plugin_usable(mise_bin)
    skipped = setup_mise_gcloud.skip_install(mise_bin, cwd=working_tree_with_config())
    keep_mcp = setup_mise_common.is_windows() and setup_desktop_commander_mcp.needs_shared_tools()
    maintenance_key = _maintenance_key(mise_bin, keep_mcp=keep_mcp)
    unchanged = skipped is None and maintenance_key is not None and post_apply_cache.matches("mise-tools", maintenance_key)
    installed = False
    if unchanged:
        setup_mise_common.logger.info(
            log_format.format_status("mise", "設定・ロック・導入状態が同じためinstall・prune・reshimを省略")
        )
    else:
        installed = setup_mise_tools.ensure_tools_installed(mise_bin, enabled_tools=skipped.enabled_tools if skipped else None)
        changed |= installed
    repaired = setup_mise_tools.ensure_tool_bin_paths_present(mise_bin, keep_gcloud=skipped is not None)
    changed |= repaired
    if not unchanged or repaired:
        maintained = True
        if not dotfiles_mode.is_minimal():
            maintained = (
                setup_mise_tools.reshim(mise_bin)
                if keep_mcp
                else setup_mise_tools.ensure_orphan_shims_removed(
                    mise_bin, prune_tools=skipped.prune_tools if skipped else None
                )
            )
            changed |= maintained
        if skipped is None and installed and maintained and (key := _maintenance_key(mise_bin, keep_mcp=keep_mcp)) is not None:
            post_apply_cache.save("mise-tools", key)
    return changed


def _maintenance_key(mise_bin: Path, *, keep_mcp: bool) -> str | None:
    cwd = setup_mise_tools.working_tree_with_config()
    configs = setup_mise_tools.config_paths(mise_bin)
    installed = setup_mise_common.run_mise(mise_bin, ["ls", "--json"], cwd=cwd)
    version = setup_mise_common.run_mise(mise_bin, ["--version"])
    if configs is None or installed is None or version is None or installed.returncode or version.returncode:
        return None
    try:
        tools = json.loads(installed.stdout)
    except json.JSONDecodeError:
        return None
    if not isinstance(tools, dict):
        return None
    paths = [
        Path(__file__),
        Path(setup_mise_binary.__file__),
        Path(setup_mise_common.__file__),
        Path(setup_mise_gcloud.__file__),
        Path(setup_mise_tools.__file__),
        *configs,
    ]
    data = Path(os.environ.get("MISE_DATA_DIR") or platformdirs.user_data_dir("mise", appauthor=False))
    paths.append(data / "shims")

    return post_apply_cache.fingerprint(
        paths,
        values=[
            str(mise_bin),
            version.stdout,
            str(keep_mcp),
            str(cwd),
            str(dotfiles_mode.is_minimal()),
            json.dumps(tools, sort_keys=True),
            json.dumps(setup_mise_common.mise_env_overrides(), sort_keys=True),
        ],
    )


__all__ = [
    "ensure_mise_installed",
    "ensure_tools_installed",
    "ensure_windows_user_path_has_shims",
    "working_tree_with_config",
    "find_mise_binary",
]
