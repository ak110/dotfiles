import contextlib
import json
import ntpath
import os
import re
import shutil
import tempfile
import time
from pathlib import Path

lazy import httpx

from pytools._internal import (
    common,
    http_retry,
    log_format,
    post_apply_cache,
    setup_mise_common,
    winget,
)


def ensure_mise_installed(client: httpx.Client | None = None) -> bool:
    if setup_mise_common.is_windows():
        try:
            result = common.run_subprocess(
                [
                    "winget",
                    "install",
                    "--accept-package-agreements",
                    "--accept-source-agreements",
                    "--disable-interactivity",
                    "jdx.mise",
                ],
                timeout=setup_mise_common.MISE_INSTALL_TIMEOUT,
                tag="mise",
            )
        except Exception as error:  # noqa: BLE001  # 導入失敗で後続のセットアップ全体を止めない
            setup_mise_common.logger.warning(
                log_format.format_status(
                    "mise",
                    f"本体の導入に失敗: {error}。https://mise.jdx.dev/getting-started.html の手順でmiseを手動導入する",
                ),
            )
            return False
        if result is None or result.returncode != 0:
            setup_mise_common.logger.warning(
                log_format.format_status(
                    "mise",
                    f"本体の導入に失敗: {common.format_cli_error(result)}。"
                    "https://mise.jdx.dev/getting-started.html の手順でmiseを手動導入する",
                ),
            )
            return False
        return True

    temp_path: Path | None = None
    with contextlib.ExitStack() as resources:
        try:
            active_client = (
                client if client is not None else resources.enter_context(httpx.Client(timeout=30.0, follow_redirects=True))
            )
            response = http_retry.get(active_client, "https://mise.run")
            with tempfile.NamedTemporaryFile(mode="wb", suffix=".sh", delete=False) as temp:
                temp_path = Path(temp.name)
                temp.write(response.content)
            result = common.run_subprocess(
                ["sh", str(temp_path)],
                timeout=setup_mise_common.MISE_INSTALL_TIMEOUT,
                tag="mise",
                env_overrides={"MISE_INSTALL_PATH": str(Path.home() / ".local" / "bin" / "mise")},
            )
            if result is None or result.returncode != 0:
                setup_mise_common.logger.warning(
                    log_format.format_status(
                        "mise",
                        f"本体の導入に失敗: {common.format_cli_error(result)}。"
                        "https://mise.jdx.dev/getting-started.html の手順でmiseを手動導入する",
                    ),
                )
                return False
            return True
        except Exception as error:  # noqa: BLE001  # 取得・保存・実行の失敗を1件の警告へ集約する
            setup_mise_common.logger.warning(
                log_format.format_status(
                    "mise",
                    f"本体の導入に失敗: {error}。https://mise.jdx.dev/getting-started.html の手順でmiseを手動導入する",
                ),
            )
            return False
        finally:
            if temp_path is not None:
                with contextlib.suppress(OSError):
                    temp_path.unlink()


def find_mise_binary() -> Path | None:
    from_path = shutil.which("mise")
    if from_path is not None:
        return Path(from_path).absolute()

    candidates: list[Path] = []
    if setup_mise_common.is_windows():
        localappdata = os.environ.get("LOCALAPPDATA")
        if localappdata:
            candidates.append(Path(localappdata) / "Microsoft" / "WinGet" / "Links" / "mise.exe")
            candidates.append(Path(localappdata) / "mise" / "bin" / "mise.exe")
    else:
        candidates.append(Path.home() / ".local" / "bin" / "mise")

    for candidate in candidates:
        if candidate.is_file():
            return candidate.absolute()
    return None


# `mise self-update`は公式インストーラーで導入したmiseだけが使える。 pyfltr: allow-comment(外部制約)
_SELF_UPDATE_FALLBACK = "手動でも失敗する場合は、miseを導入した手段（パッケージマネージャーや公式インストーラー）で更新する"


def _is_winget_managed(mise_bin: Path) -> bool:
    r"""Mise実行ファイルがWinGetの配置先（`WinGet\\Links`や`WinGet\\Packages`）にあるかを返す。
    WinGetで導入したmiseは`mise self-update`を拒否するため、更新操作の選択に使う。 pyfltr: allow-comment(外部制約)
    """
    if not setup_mise_common.is_windows():
        return False
    parts = [part.lower() for part in ntpath.normpath(str(mise_bin)).split("\\")]

    winget_dirs = (["microsoft", "winget", "links"], ["microsoft", "winget", "packages"])
    return any(parts[i : i + 3] in winget_dirs for i in range(len(parts)))


def ensure_mise_up_to_date(mise_bin: Path) -> bool:
    current = setup_mise_common.run_mise(mise_bin, ["--version"])
    if _is_winget_managed(mise_bin):
        match = (
            re.search(r"\b(\d{4}\.\d+\.\d+)\b", current.stdout, re.ASCII)
            if current is not None and current.returncode == 0
            else None
        )
        if match is not None:
            record = common.load_json_dict(post_apply_cache.record_path("mise-winget"))
            if record is not None and record.get("version") == match[1]:
                checked = record.get("checked")
                if isinstance(checked, (int, float)) and 0 <= time.time() - checked < 86400:
                    return False
            candidate = common.run_subprocess(
                [
                    "winget",
                    "show",
                    "--id",
                    "jdx.mise",
                    "--exact",
                    "--versions",
                    "--accept-source-agreements",
                    "--disable-interactivity",
                ],
                timeout=setup_mise_common.MISE_TIMEOUT,
                tag="mise",
            )
            versions = (
                re.findall(r"(?m)^\s*(\d{4}\.\d+\.\d+)\s*$", common.strip_ansi(candidate.stdout))
                if candidate is not None and candidate.returncode == 0
                else []
            )
            if versions and tuple(map(int, match[1].split("."))) >= max(
                tuple(map(int, value.split("."))) for value in versions
            ):
                common.atomic_write_text(
                    post_apply_cache.record_path("mise-winget"),
                    json.dumps({"version": match[1], "checked": time.time()}),
                    tag="mise",
                )
                setup_mise_common.logger.info(log_format.format_status("mise", "本体がWinGetの更新候補以上のため更新を省略"))
                return False
        return _upgrade_mise_with_winget()
    result = setup_mise_common.run_mise(mise_bin, ["self-update", "-y"], timeout=setup_mise_common.MISE_INSTALL_TIMEOUT)
    if result is None:
        setup_mise_common.logger.warning(
            log_format.format_status(
                "mise",
                "`self-update` がタイムアウトまたは例外で中断（処理は継続した）。`mise self-update -y`を手動実行する。"
                f"{_SELF_UPDATE_FALLBACK}",
            ),
        )
        return False
    if result.returncode != 0:
        setup_mise_common.logger.warning(
            log_format.format_status(
                "mise",
                setup_mise_common.with_mise_output(
                    f"`self-update` に失敗（処理は継続した）。`mise self-update -y`を手動実行する。{_SELF_UPDATE_FALLBACK}",
                    result,
                ),
            ),
        )
        return False
    setup_mise_common.logger.info(log_format.format_status("mise", "`self-update` を実行しました"))
    updated = setup_mise_common.run_mise(mise_bin, ["--version"])
    return (
        current is not None
        and current.returncode == 0
        and updated is not None
        and updated.returncode == 0
        and current.stdout.strip() != updated.stdout.strip()
    )


def _upgrade_mise_with_winget() -> bool:
    return winget.upgrade("jdx.mise", tag="mise", label="本体", failure_hint=_mise_in_use_hint)


def _mise_in_use_hint(output: str) -> str | None:
    if "remove_all" not in output or "access is denied" not in output.lower():
        return None
    return (
        "miseの配置先を使用中の可能性があるため、miseを使うターミナルやエディターを終了し、"
        "新しいターミナルで`update-dotfiles`を再実行する。"
        "同じ拒否が続く場合は、`update-dotfiles logs`で拒否された配置先と本体の終了結果を確認する。"
        "非昇格のPowerShellで`Get-Process -Name mise -ErrorAction SilentlyContinue"
        " | Select-Object -ExpandProperty Path`を実行する。"
        "表示されたパスが拒否された配置先の配下なら、使用元の通常終了を待つ。"
        "パスが確認できなくても占有がないとは限らない。"
        "使用元を確認できないか拒否が続く場合は、再実行を繰り返さず、配置先とWinGetの出力を調査用に残す。"
        "プロセスの強制終了や自動昇格は行わない"
    )


# 同梱プラグインが`require("python")`を解決できず、gcloudの導入と実行が失敗するmiseのバージョン。
# pyfltr: allow-comment(外部制約)
_GCLOUD_PLUGIN_BROKEN_VERSIONS = frozenset({"2026.10.20", "2026.10.21"})

_GCLOUD_PLUGIN_URL = "https://github.com/jdx/vfox-gcloud"


def ensure_gcloud_plugin_usable(mise_bin: Path) -> bool:
    version_result = setup_mise_common.run_mise(mise_bin, ["--version"])
    if version_result is None or version_result.returncode != 0:
        return False
    match = re.search(r"\b(\d{4}\.\d+\.\d+)\b", version_result.stdout, re.ASCII)
    if match is None:
        return False
    setup_mise_common.logger.info(log_format.format_status("mise", f"本体 {match[1]} を使う: {mise_bin}"))
    if match[1] not in _GCLOUD_PLUGIN_BROKEN_VERSIONS:
        return False

    listed = setup_mise_common.run_mise(mise_bin, ["plugins", "ls", "--urls"])
    if listed is not None and listed.returncode == 0:
        for line in listed.stdout.splitlines():
            fields = line.split()
            if len(fields) >= 2 and fields[0] == "gcloud" and fields[1].removesuffix(".git") == _GCLOUD_PLUGIN_URL:
                return False

    result = setup_mise_common.run_mise(
        mise_bin, ["plugins", "install", "gcloud", _GCLOUD_PLUGIN_URL], timeout=setup_mise_common.MISE_INSTALL_TIMEOUT
    )
    if result is None or result.returncode != 0:
        setup_mise_common.logger.warning(
            log_format.format_status(
                "mise",
                setup_mise_common.with_mise_output(
                    f"mise {match[1]}の同梱gcloudプラグインの不具合を回避するGit配布プラグインの導入に失敗"
                    f"（処理は継続した）。`mise plugins install gcloud {_GCLOUD_PLUGIN_URL}`を手動実行するか、"
                    "miseを2026.10.22以降へ更新する",
                    result,
                ),
            ),
        )
        return False
    setup_mise_common.logger.info(
        log_format.format_status(
            "mise",
            f"mise {match[1]}の同梱gcloudプラグインの不具合を回避するため、Git配布のプラグインを導入しました",
        ),
    )
    return True
