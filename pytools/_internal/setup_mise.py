"""miseセットアップをまとめるモジュール。

`chezmoi apply`後処理（`pytools.post_apply`）から呼ばれる。
"""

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
    """mise本体と、どの版も導入していない管理ツールを導入する。導入済みのツールの更新は`update`が行う。  pyfltr: allow-comment

    導入の失敗は警告を出力してスキップと数え、`mise trust`とユーザーPATHの書き換えの失敗は失敗と数える。
    """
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
        # 古いmiseは設定の`min_version`を満たさず、一覧も返さない。本体の更新から行う。  pyfltr: allow-comment
        changed |= _maintain(mise_bin)
    else:
        if not dotfiles_mode.is_minimal():
            changed |= setup_mise_tools.ensure_global_node(mise_bin)
        if missing.absent:
            changed |= setup_mise_binary.ensure_gcloud_plugin_usable(mise_bin) if not dotfiles_mode.is_minimal() else False
            # 案内は、後で必ず動く`update`が1回だけ出す。  pyfltr: allow-comment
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
    """mise本体と管理ツールを更新し、使わない版を整理する。  pyfltr: allow-comment

    失敗は警告を出力してスキップと数える。
    更新が済まなかったツールは、導入済みの版のまま使えるようにする。
    """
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
    """dotfilesの作業ツリーの設定だけが選び、更新が済むまで起動しないツールを伝える。  pyfltr: allow-comment

    作業ツリーのlockはGitで管理するため、導入済みの版へ替えない。
    """
    mise_bin = find_mise_binary()
    names = () if mise_bin is None else setup_mise_tools.unusable_working_tree_tools(mise_bin)
    if not names:
        return ()
    return (
        post_apply_outcome.PostApplyNotice(
            f"dotfilesの作業ツリーの中でmiseから使う開発用のツール（{'、'.join(names)}）は、新しい版が未導入のため起動しない。"
            "次回の`update-dotfiles`で導入する。",
            warning=False,
        ),
    )


def is_installed() -> bool:
    return find_mise_binary() is not None


def is_usable() -> bool:
    """本体と、導入済みのツールを起動できるかを返す。  pyfltr: allow-comment"""
    mise_bin = find_mise_binary()
    if not setup_cli_common.is_usable(mise_bin, tag="mise"):
        return False
    assert mise_bin is not None
    missing = setup_mise_tools.missing_tools(mise_bin, cwd=Path.home())
    return missing is not None and not missing.outdated


def _maintain(mise_bin: Path) -> bool:
    changed = setup_mise_binary.ensure_mise_up_to_date(mise_bin)
    if not dotfiles_mode.is_minimal():
        changed |= setup_mise_tools.ensure_global_node(mise_bin)
        changed |= setup_mise_binary.ensure_gcloud_plugin_usable(mise_bin)
    skipped = setup_mise_gcloud.skip_install(mise_bin, cwd=working_tree_with_config())
    maintenance_key = _maintenance_key(mise_bin)
    unchanged = skipped is None and maintenance_key is not None and post_apply_cache.matches("mise-tools", maintenance_key)
    installed = False
    if unchanged:
        setup_mise_common.logger.info(
            log_format.format_status("mise", "設定・lock・導入状態が同じためinstall・prune・reshimを省略")
        )
    else:
        installed = setup_mise_tools.ensure_tools_installed(mise_bin, enabled_tools=skipped.enabled_tools if skipped else None)
        changed |= installed
    repaired = setup_mise_tools.ensure_tool_bin_paths_present(mise_bin, keep_gcloud=skipped is not None)
    changed |= repaired
    if not unchanged or repaired:
        keep_mcp = setup_mise_common.is_windows() and setup_desktop_commander_mcp.needs_shared_tools()
        pruned = (
            dotfiles_mode.is_minimal()
            or not keep_mcp
            and setup_mise_tools.ensure_orphan_shims_removed(mise_bin, prune_tools=skipped.prune_tools if skipped else None)
        )
        changed |= pruned and not dotfiles_mode.is_minimal()
        if skipped is None and installed and pruned and (key := _maintenance_key(mise_bin)) is not None:
            post_apply_cache.save("mise-tools", key)
    return changed


def _maintenance_key(mise_bin: Path) -> str | None:
    cwd = setup_mise_tools.working_tree_with_config()
    configs = setup_mise_common.run_mise(mise_bin, ["config", "ls", "--json", "--tracked-configs"], cwd=cwd)
    installed = setup_mise_common.run_mise(mise_bin, ["ls", "--json"], cwd=cwd)
    version = setup_mise_common.run_mise(mise_bin, ["--version"])
    if (
        configs is None
        or installed is None
        or version is None
        or configs.returncode
        or installed.returncode
        or version.returncode
    ):
        return None
    try:
        entries = json.loads(configs.stdout)
        tools = json.loads(installed.stdout)
    except json.JSONDecodeError:
        return None
    if not isinstance(entries, list) or not isinstance(tools, dict):
        return None
    paths = [
        Path(__file__),
        Path(setup_mise_binary.__file__),
        Path(setup_mise_common.__file__),
        Path(setup_mise_tools.__file__),
    ]
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
            return None
        config = Path(entry["path"])
        paths.extend((config, config.with_suffix(".lock"), config.parent / "mise.lock"))
    data = Path(os.environ.get("MISE_DATA_DIR") or platformdirs.user_data_dir("mise", appauthor=False))
    paths.append(data / "shims")

    return post_apply_cache.fingerprint(
        paths,
        values=[
            str(mise_bin),
            version.stdout,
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
