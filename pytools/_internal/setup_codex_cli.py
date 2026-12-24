"""Codex CLIの公式パッケージを導入または更新する。"""

import contextlib
import json
import logging
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from agent_toolkit._common import dotfiles_mode
lazy import httpx
lazy from agent_toolkit._atk.loop_state import service as loop_service

from pytools._internal import (
    codex_runtime,
    common,
    http_retry,
    log_format,
    post_apply_outcome,
    prune_codex_packages,
    setup_cli_common,
)

logger = logging.getLogger(__name__)

_PACKAGE = "@openai/codex"
_HTTP_TIMEOUT = 30.0
_COMMAND_TIMEOUT = 300.0
_ADMIN_SKILLS = Path("/etc/codex/skills")


def run(client: httpx.Client | None = None) -> post_apply_outcome.PostApplyOutcome:
    """未導入か実行できない時だけ、公式のCodexを導入する。導入済みの更新は`update`が行う。  pyfltr: allow-comment"""
    if dotfiles_mode.is_minimal():
        return post_apply_outcome.PostApplyOutcome()
    if is_usable():
        setup_cli_common.prepend_path(codex_runtime.visible_bin_dir())
        return post_apply_outcome.PostApplyOutcome()
    return _install(client)


def is_installed() -> bool:
    return codex_runtime.find_standalone_launcher() is not None


def is_usable() -> bool:
    return setup_cli_common.is_usable(codex_runtime.find_standalone_launcher(), tag="codex")


def update(client: httpx.Client | None = None) -> post_apply_outcome.PostApplyOutcome:
    if dotfiles_mode.is_minimal():
        return post_apply_outcome.PostApplyOutcome()
    return _install(client)


def _install(client: httpx.Client | None) -> post_apply_outcome.PostApplyOutcome:
    """公式のCodexを導入または更新する。

    動作確認後にnpmで導入したCLIを案内し、miseから移行する。
    取得・導入・更新と動作確認の失敗は警告を出力してスキップと数える。
    miseで導入したCodexの撤去、公式パッケージの整理、中継の再生成の失敗は失敗と数える。
    """
    _report_missing_admin_skills()
    # 公式インストーラーは、導入先の配置が不完全な場合に導入先のパッケージを削除して入れ直すため、
    # 公式パッケージ全体を置き換える。移行元の削除先は移行の中で照会して判定する。
    if running := setup_cli_common.find_windows_cli_processes("codex", native=(codex_runtime.standalone_root(),)):
        logger.warning(
            log_format.format_status(
                "codex",
                f"導入と移行を次回へ延期: {setup_cli_common.describe_processes(running, 'Codex')}。"
                "Codexを終了して`update-dotfiles`を再実行する",
            ),
            extra=log_format.SHOW,
        )
        return post_apply_outcome.PostApplyOutcome()
    result = _run_installer(client)
    if result is None or result.returncode != 0:
        logger.warning(
            log_format.format_status(
                "codex",
                f"導入または更新に失敗: {common.format_cli_error(result)}。`update-dotfiles`を再実行する",
            ),
        )
        return post_apply_outcome.PostApplyOutcome()
    launcher = codex_runtime.find_standalone_launcher()
    if launcher is None:
        current = codex_runtime.standalone_root() / "current"
        message = f"管理対象のCodexが見つからないため移行元を保持: {current}。`update-dotfiles`を再実行する"
        logger.warning(log_format.format_status("codex", message))
        return post_apply_outcome.PostApplyOutcome()
    verification = common.run_subprocess([str(launcher), "--version"], timeout=30, tag="codex")
    if verification is None or verification.returncode != 0:
        logger.warning(
            log_format.format_status(
                "codex",
                f"公式のCodexを実行できることを確認できないため移行元を保持: {common.format_cli_error(verification)}。"
                "`update-dotfiles`を再実行する",
            ),
        )
        return post_apply_outcome.PostApplyOutcome()
    setup_cli_common.prepend_path(codex_runtime.visible_bin_dir())
    windows = sys.platform == "win32"
    canonical = launcher
    failures, removed = _remove_mise_versions(canonical)
    setup_cli_common.warn_about_npm_launchers(
        "codex",
        _PACKAGE,
        canonical,
        codex_runtime.standalone_root(),
        extra_search_directories=_nvm_bin_directories(),
        excluded_launchers=codex_runtime.wrapper_launchers(),
    )
    orphaned_shims: list[Path] = []
    if not removed and not failures:
        orphan_failures, orphaned_shims = _find_orphaned_mise_shims()
        failures.extend(orphan_failures)

    if removed or orphaned_shims:
        reshim_failures = _reshim_mise()
        failures.extend(reshim_failures)
        if not reshim_failures:
            for shim in orphaned_shims:
                if shim.is_file():
                    logger.warning(
                        log_format.format_status(
                            "codex",
                            f"mise管理外の中継を保持: {shim}。"
                            "mise管理外のため自動削除しない。"
                            "不要な中継と確認できた場合だけ、このファイルを手動削除する",
                        ),
                    )
    pruning = prune_codex_packages.run()
    if pruning.failure:
        failures.append(pruning.failure)
    try:
        restore_native_launcher(launcher, windows=windows)
    except (OSError, RuntimeError) as error:
        failures.append(str(error))
    if failures:
        return post_apply_outcome.PostApplyOutcome(
            changed=True,
            failure=" / ".join(failures),
            next_action="問題を解消した後に`update-dotfiles`を再実行する。",
        )
    return post_apply_outcome.PostApplyOutcome(changed=True)


def _report_missing_admin_skills() -> None:
    """Codexを多く動かすホストに、`/etc`全体の見張りを防ぐディレクトリが無ければ、作るコマンドを示す。

    Codexは`/etc/codex/skills`が無いと`/etc`を見張り、ほかのプログラムが1つ起動するたびに全部のCodexが起きる。
    root権限が要るため、ここでは作らない。
    pyfltr: allow-comment
    """
    if sys.platform == "linux" and loop_service.unit_path().exists() and not _ADMIN_SKILLS.is_dir():
        logger.info(
            log_format.format_status(
                "codex",
                f"{_ADMIN_SKILLS} がない: 動いている全部のCodexが`/etc`全体を見張り、ホストの負荷が上がる。"
                f"`sudo mkdir -p {_ADMIN_SKILLS}` を手動実行する",
            ),
            extra=log_format.SHOW,
        )


def _run_installer(client: httpx.Client | None) -> subprocess.CompletedProcess[str] | None:
    """公式インストーラーを取得して非対話で実行する。

    公式インストーラーは未導入なら新規導入、導入済みなら更新として同じ処理経路を使うため、
    導入済み判定による分岐を設けない。
    """
    windows = sys.platform == "win32"
    executable = setup_cli_common.find_powershell() if windows else "sh"
    suffix = ".ps1" if sys.platform == "win32" else ".sh"
    url = "https://chatgpt.com/codex/install.ps1" if sys.platform == "win32" else "https://chatgpt.com/codex/install.sh"
    temp_path: Path | None = None
    with contextlib.ExitStack() as resources:
        try:
            active_client = (
                client
                if client is not None
                else resources.enter_context(
                    httpx.Client(
                        timeout=_HTTP_TIMEOUT,
                        follow_redirects=True,
                        verify=setup_cli_common.installer_ssl_verify(windows=windows),
                    )
                )
            )
            response = http_retry.get(active_client, url, timeout=_HTTP_TIMEOUT)
            with tempfile.NamedTemporaryFile(mode="wb", suffix=suffix, delete=False) as temp:
                temp_path = Path(temp.name)
                temp.write(response.content)
            command = (
                [executable, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(temp_path)]
                if sys.platform == "win32"
                else [executable, str(temp_path)]
            )
            # 公式マニュアルはスクリプト化した導入と更新に`CODEX_NON_INTERACTIVE=1`を使うと定める。
            env_overrides = {"CODEX_NON_INTERACTIVE": "1"}
            if sys.platform != "win32":
                env_overrides["PATH"] = _installer_path()
            return common.run_subprocess(
                command,
                timeout=_COMMAND_TIMEOUT,
                tag="codex",
                env_overrides=env_overrides,
            )
        except (httpx.HTTPError, OSError) as error:
            logger.warning(
                log_format.format_status(
                    "codex",
                    f"公式インストーラーの取得に失敗: {error}。`update-dotfiles`を再実行する",
                ),
            )
            return None
        finally:
            if temp_path is not None:
                with contextlib.suppress(OSError):
                    temp_path.unlink()


def _installer_path() -> str:
    """公式インストーラーへ渡すPATHを返す。"""
    visible_bin = str(codex_runtime.visible_bin_dir())
    inherited_entries = os.environ.get("PATH", "").split(os.pathsep)
    # 移行元を競合として検出すると、可視binがPATHにあってもシェル設定を追記するため除外する。
    retained_entries = [
        entry for entry in inherited_entries if entry and entry != visible_bin and shutil.which("codex", path=entry) is None
    ]
    return os.pathsep.join([visible_bin, *retained_entries])


def restore_native_launcher(native: Path, *, windows: bool) -> None:
    """POSIXの旧置換を、実体の確認が済んだ公式コマンドへ戻す。"""
    if windows:
        # 公式インストーラー自身のjunctionは変更しない。旧cmdは配布元から撤去する。
        return
    visible = codex_runtime.visible_bin_dir()
    visible.mkdir(parents=True, exist_ok=True)
    target = visible / "codex"
    root = common.find_dotfiles_root()
    legacy = root / "bin/codex" if root is not None else None
    legacy_target = None
    if target.is_symlink():
        legacy_target = Path(os.path.abspath(target.parent / target.readlink()))
    if target.exists() or target.is_symlink():
        if target.exists() and target.samefile(native):
            pass
        elif legacy is None or legacy_target != legacy.absolute():
            raise RuntimeError(f"管理外のCodex起動コマンドを保持: {target}。導入先を確認してください")
    if not target.exists() or not target.samefile(native):
        temporary = target.with_name(f".{target.name}-{secrets.token_hex(8)}")
        try:
            temporary.symlink_to(native.absolute())
            temporary.replace(target)
        finally:
            temporary.unlink(missing_ok=True)

    reference = visible / ".dotfiles-codex-native"
    if reference.is_symlink() and reference.exists() and reference.samefile(native):
        reference.unlink()


def _nvm_bin_directories() -> tuple[Path, ...]:
    nvm_dir = Path(os.environ.get("NVM_DIR", Path.home() / ".nvm"))
    versions = nvm_dir / "versions" / "node"
    if not versions.is_dir():
        return ()
    return tuple(sorted(path for path in versions.glob("*/bin") if path.is_dir()))


def _find_mise() -> Path | None:
    mise_name = shutil.which("mise")
    return Path(mise_name).absolute() if mise_name is not None else None


def _remove_mise_versions(canonical: Path) -> tuple[list[str], bool]:
    """miseで既に導入しているCodexがある場合だけ全バージョンを除去し、失敗の説明と除去有無を返す。

    一覧を取得できない場合と、Windowsで除去するmiseの導入先から起動したプロセスがある場合は、その回は除去しない。
    `canonical`は除去を延期した場合に案内する更新済みの起動先である。
    """
    mise = _find_mise()
    if mise is None:
        return [], False
    target = f"npm:{_PACKAGE}"
    listing = common.run_subprocess([str(mise), "ls", "--json", target], timeout=common.COMMAND_TIMEOUT, tag="mise")
    skipped = f'miseのCodex導入一覧を取得できないため移行を見送り（`"{mise}" ls --json {target}`'
    if listing is None or listing.returncode != 0:
        return [f"{skipped}: {common.format_cli_error(listing)}）"], False
    try:
        listed = json.loads(listing.stdout or "")
    except json.JSONDecodeError as error:
        return [f"{skipped}: 解析に失敗: {error}）"], False
    if not isinstance(listed, list):
        return [f"{skipped}: 配列ではない）"], False

    installed = [entry for entry in listed if isinstance(entry, dict) and entry.get("installed")]
    if not installed:
        return [], False
    paths = [Path(path) for entry in installed if isinstance(path := entry.get("install_path"), str)]
    if running := setup_cli_common.find_windows_cli_processes("codex", packages=paths):
        logger.warning(
            log_format.format_status(
                "codex",
                f"miseで導入したCodexの移行を次回へ延期: {', '.join(map(str, paths))}。"
                f"{setup_cli_common.describe_processes(running, 'miseで導入したCodex')}。"
                "表示したプロセスがmiseで導入したCodexなら終了してから、"
                f"{setup_cli_common.format_user_command(mise, f'uninstall --all --yes {target}')}を実行して"
                "miseで導入したCodexを削除する。"
                f"削除するまでは`{canonical}`で導入先のCodexを起動する",
            )
        )
        return [], False
    removal = common.run_subprocess([str(mise), "uninstall", "--all", "--yes", target], timeout=_COMMAND_TIMEOUT, tag="mise")
    if removal is None or removal.returncode != 0:
        return [f"miseで導入したCodexの削除に失敗: {common.format_cli_error(removal)}"], False
    return [], True


def _find_orphaned_mise_shims() -> tuple[list[str], list[Path]]:
    """miseがCodexを提供していない状態で実在するCodex中継を返す。"""
    mise = _find_mise()
    if mise is None:
        return [], []
    listing = common.run_subprocess([str(mise), "ls", "--json"], timeout=common.COMMAND_TIMEOUT, tag="mise")
    if listing is None or listing.returncode != 0:
        return [f"mise全体の一覧取得に失敗: {common.format_cli_error(listing)}"], []
    try:
        listed = json.loads(listing.stdout or "")
    except json.JSONDecodeError as error:
        return [f"mise全体の一覧解析に失敗: {error}"], []
    if not isinstance(listed, dict):
        return ["mise全体の一覧がオブジェクトではない"], []
    if f"npm:{_PACKAGE}" in listed:
        return [], []
    names = ("codex", "codex.exe") if sys.platform == "win32" else ("codex",)
    shims = [shim for directory in common.mise_shim_directories() for name in names if (shim := directory / name).is_file()]
    return [], shims


def _reshim_mise() -> list[str]:
    """mise管理のshimを再生成し、失敗の説明を返す。"""
    mise = _find_mise()
    if mise is None:
        return []
    reshim = common.run_subprocess([str(mise), "reshim", "--force"], timeout=common.COMMAND_TIMEOUT, tag="mise")
    if reshim is None or reshim.returncode != 0:
        return [f"mise reshimに失敗: {common.format_cli_error(reshim)}"]
    return []
