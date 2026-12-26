import collections.abc
import contextlib
import errno
import logging
import os
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from agent_toolkit._common import dotfiles_mode, network_retry
lazy import httpx

from pytools._internal import common, log_format, post_apply_outcome, setup_cli_common

logger = logging.getLogger(__name__)

_COMMAND_TIMEOUT = 300.0
_TAG = "herdr"
_POSIX_INSTALLER_URL = "https://herdr.dev/install.sh"
_WINDOWS_INSTALLER_URL = "https://herdr.dev/install.ps1"
_DETACHED_UPDATE_MARKER = "outside herdr after detaching from the session"

_NOT_UPDATED_MARKER = "Herdr was not updated."

_MANIFEST_FAILURE_MARKER = "failed to fetch update manifest"
_MANIFEST_RETRIES = 2


def _launcher_path() -> Path:
    if value := os.environ.get("HERDR_INSTALL_DIR"):
        return Path(value) / ("herdr.exe" if sys.platform == "win32" else "herdr")
    if sys.platform == "win32":
        local_app_data = os.environ.get("LOCALAPPDATA")
        base = Path(local_app_data) if local_app_data else Path.home() / "AppData" / "Local"
        return base / "Programs" / "Herdr" / "bin" / "herdr.exe"
    return Path.home() / ".local" / "bin" / "herdr"


def _find_launcher() -> Path | None:
    visible = _launcher_path()
    if sys.platform != "win32":
        return visible if visible.is_file() else None
    home = Path(os.environ.get("HERDR_HOME") or Path.home() / ".herdr")
    standalone = home / "packages" / "standalone"
    for link in (standalone / "current", visible.parent):
        try:
            try:
                stored = link.readlink()
            except OSError as error:
                if error.errno == errno.EINVAL:
                    continue
                raise
            release = (stored if stored.is_absolute() else link.parent / stored).resolve(strict=True)
            releases = (standalone / "releases").resolve(strict=True)
            executable = (release / "herdr.exe").resolve(strict=True)
            if (
                common.windows_comparison_path(release) != common.windows_comparison_path(releases)
                and common.windows_comparison_path(release).is_relative_to(common.windows_comparison_path(releases))
                and common.windows_comparison_path(executable).is_relative_to(common.windows_comparison_path(release))
                and stat.S_ISREG(executable.stat().st_mode)
            ):
                return executable
        except OSError as error:
            if error.errno not in {errno.ENOENT, errno.ENOTDIR, errno.ELOOP}:
                raise
            continue
        except RuntimeError:
            continue
    return None


def run(client: httpx.Client | None = None) -> post_apply_outcome.PostApplyOutcome:
    if dotfiles_mode.is_minimal():
        return post_apply_outcome.PostApplyOutcome()
    if is_usable():
        setup_cli_common.prepend_path(_launcher_path().parent)
        return post_apply_outcome.PostApplyOutcome()
    return _install(client)


def is_installed() -> bool:
    return _find_launcher() is not None


def is_usable() -> bool:
    return setup_cli_common.is_usable(_find_launcher(), tag=_TAG)


def update(client: httpx.Client | None = None) -> post_apply_outcome.PostApplyOutcome:
    if dotfiles_mode.is_minimal():
        return post_apply_outcome.PostApplyOutcome()
    return _install(client)


def _install(client: httpx.Client | None) -> post_apply_outcome.PostApplyOutcome:
    with _curl_env_overrides() as env_overrides:
        return _run(client, env_overrides)


@contextlib.contextmanager
def _curl_env_overrides() -> collections.abc.Generator[dict[str, str] | None]:
    """curlは`-q`がないと最初に`CURL_HOME`配下の`.curlrc`を読む。
    公式インストーラーに加えて`herdr update`自身もマニフェストと配布物の取得で`-q`を付けずに`curl`を起動するため、分岐ご
    とに用意せずステップ全体の子プロセスへ同じ設定を渡す。 pyfltr: allow-comment(外部制約)
    """
    if sys.platform != "win32":
        yield None
        return
    with tempfile.TemporaryDirectory(prefix="herdr-curl-") as curl_home:
        (Path(curl_home) / ".curlrc").write_text("ssl-revoke-best-effort\n", encoding="ascii")
        yield {"CURL_HOME": curl_home}


def _run(client: httpx.Client | None, env_overrides: dict[str, str] | None) -> post_apply_outcome.PostApplyOutcome:
    launcher = _find_launcher()
    update_deferred = False
    restart_deferred = False
    if launcher is not None:
        result = _run_update(launcher, env_overrides)
        update_error = result.stderr if result is not None and isinstance(result.stderr, str) else ""
        update_deferred = (
            result is not None
            and result.returncode != 0
            and "herdr update" in update_error
            and _DETACHED_UPDATE_MARKER in update_error
        )
        restart_deferred = result is not None and result.returncode == 0 and _NOT_UPDATED_MARKER in update_error
    else:
        result, reason = setup_cli_common.run_official_installer(
            client,
            posix_url=_POSIX_INSTALLER_URL,
            windows_url=_WINDOWS_INSTALLER_URL,
            tag=_TAG,
            timeout=_COMMAND_TIMEOUT,
            env_overrides=env_overrides,
        )
        if reason:
            logger.warning(log_format.format_status(_TAG, f"{reason}。`update-dotfiles`を再実行する"))
            return post_apply_outcome.PostApplyOutcome()
        launcher = _find_launcher()
    if result is None or (result.returncode != 0 and not update_deferred):
        logger.warning(
            log_format.format_status(
                _TAG,
                f"導入または更新に失敗: {common.format_cli_error(result)}。`update-dotfiles`を再実行する",
            ),
        )
        return post_apply_outcome.PostApplyOutcome()
    verification = (
        common.run_subprocess([str(launcher), "--version"], timeout=30, tag=_TAG, env_overrides=env_overrides)
        if launcher is not None
        else None
    )
    if verification is None or verification.returncode != 0:
        detail = common.format_cli_error(verification)
        logger.warning(
            log_format.format_status(_TAG, f"導入または更新後の確認に失敗: {detail}。`update-dotfiles`を再実行する"),
        )
        return post_apply_outcome.PostApplyOutcome()
    setup_cli_common.prepend_path(_launcher_path().parent)
    if update_deferred or restart_deferred:
        return post_apply_outcome.PostApplyOutcome(
            changed=False,
            notices=(_deferred_notice(inside_session=update_deferred),),
        )
    return post_apply_outcome.PostApplyOutcome(changed=True)


def _run_update(launcher: Path, env_overrides: dict[str, str] | None) -> subprocess.CompletedProcess[str] | None:
    """`herdr update`は更新情報をcurlの`--retry 3`で取るが、curlは名前解決や接続の失敗を取り直さない。
    失敗の理由は出力に残らないため、この文だけで取り直す（herdr 0.9.5で観測）。 pyfltr: allow-comment(外部制約)
    """
    result: subprocess.CompletedProcess[str] | None = None

    def attempt(remaining: float) -> None:
        nonlocal result
        result = common.run_subprocess([str(launcher), "update"], timeout=remaining, tag=_TAG, env_overrides=env_overrides)
        if result is not None and result.returncode != 0:
            raise subprocess.CalledProcessError(result.returncode, _TAG, stderr=result.stderr)

    common.check_deadline()
    deadline = time.monotonic() + _COMMAND_TIMEOUT
    if (limit := common.current_deadline()) is not None:
        deadline = min(deadline, limit)
    with contextlib.suppress(subprocess.CalledProcessError):
        network_retry.retry_call(
            attempt,
            deadline=deadline,
            max_retries=_MANIFEST_RETRIES,
            initial_delay=2.0,
            retry_if=_manifest_unavailable,
            logger=logger,
            loglevel=logging.INFO,
        )
    return result


def _manifest_unavailable(error: Exception) -> bool:
    return isinstance(error, subprocess.CalledProcessError) and _MANIFEST_FAILURE_MARKER in (error.stderr or "")


def _deferred_notice(*, inside_session: bool) -> post_apply_outcome.PostApplyNotice:
    if inside_session:
        reason = "Herdrセッション内では自己更新できないため、更新を保留しました。"
        manual = "更新担当はHerdr外の端末から次のコマンドを実行する。安全に離脱できない場合は延期する。"
    else:
        reason = "稼働中のHerdrサーバーの再起動を要する更新のため、稼働中のセッションを保って更新を保留しました。"
        manual = "更新担当は進行中の作業が終わるまで待ち、安全に全セッションを終了できた場合だけ次のコマンドを実行する。"
    return post_apply_outcome.PostApplyNotice(message=reason + manual, command="herdr update")
