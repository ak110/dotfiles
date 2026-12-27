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
_MISE_RELEASES_INDEX_URL = "https://mise.jdx.dev/releases.tsv"
_MISE_INSTALLER_URL = "https://mise.run"
_MISE_MIN_RELEASE_AGE_SECONDS = 86400
_VERSION_RE = re.compile(r"\b(\d{4}\.\d+\.\d+)\b", re.ASCII)
_RELEASE_LINE_RE = re.compile(r"^v(\d{4}\.\d+\.\d+)\s+(\d+)$", re.ASCII)


def _version_tuple(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def _parse_mise_version(output: str) -> str | None:
    match = _VERSION_RE.search(output)
    return match[1] if match is not None else None


def _select_release_version(index_text: str, *, now: float, min_age_seconds: int) -> str | None:
    cutoff = now - min_age_seconds
    selected: str | None = None
    for raw_line in index_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        match = _RELEASE_LINE_RE.fullmatch(line)
        if match is None:
            return None
        version, published_at = match[1], int(match[2])
        if published_at <= cutoff and (selected is None or _version_tuple(version) > _version_tuple(selected)):
            selected = version
    return selected


def _is_direct_updatable_unix_binary(mise_bin: Path) -> bool:
    if setup_mise_common.is_windows():
        return False
    return mise_bin.is_file() and not mise_bin.is_symlink() and os.access(mise_bin.parent, os.W_OK)


def _update_unix_binary_via_installer(
    mise_bin: Path,
    current_version: str | None,
    *,
    require_latest: bool,
    client: httpx.Client | None,
) -> bool:
    script_path: Path | None = None
    # miseは実行ファイル名がmiseまたはmise-で始まらないとshimとして扱い--versionが終了1になるためmise-で始める。 pyfltr: allow-comment(外部制約)
    staging_path = mise_bin.with_name(f"mise-update-{os.getpid()}")
    with contextlib.ExitStack() as resources:
        try:
            active_client = (
                client if client is not None else resources.enter_context(httpx.Client(timeout=30.0, follow_redirects=True))
            )
            index_response = http_retry.get(active_client, _MISE_RELEASES_INDEX_URL)
            min_age = 0 if require_latest else _MISE_MIN_RELEASE_AGE_SECONDS
            target_version = _select_release_version(index_response.text, now=time.time(), min_age_seconds=min_age)
            if target_version is None:
                setup_mise_common.logger.warning(
                    log_format.format_status(
                        "mise",
                        "公式リリース一覧から更新対象バージョンを選定できなかった（処理は継続した）。"
                        f"`mise self-update -y`を手動実行する。{_SELF_UPDATE_FALLBACK}",
                    ),
                )
                return False
            if current_version is not None and _version_tuple(current_version) >= _version_tuple(target_version):
                setup_mise_common.logger.info(
                    log_format.format_status("mise", f"本体が最新の安定版（{target_version}）以上のため更新を省略")
                )
                return False

            installer_response = http_retry.get(active_client, _MISE_INSTALLER_URL)
            with tempfile.NamedTemporaryFile(mode="wb", suffix=".sh", delete=False) as temp:
                script_path = Path(temp.name)
                temp.write(installer_response.content)

            result = common.run_subprocess(
                ["sh", str(script_path)],
                timeout=setup_mise_common.MISE_INSTALL_TIMEOUT,
                tag="mise",
                env_overrides={
                    "MISE_VERSION": target_version,
                    "MISE_INSTALL_PATH": str(staging_path),
                    "MISE_INSTALL_HELP": "0",
                },
            )
            if result is None or result.returncode != 0:
                setup_mise_common.logger.warning(
                    log_format.format_status(
                        "mise",
                        f"公式インストーラーによる本体更新（{target_version}）に失敗（既存のmiseを維持して継続した）: "
                        f"{common.format_cli_error(result)}。`mise self-update -y`を手動実行する。{_SELF_UPDATE_FALLBACK}",
                    ),
                )
                return False

            staged_version_result = setup_mise_common.run_mise(staging_path, ["--version"])
            staged_version = (
                _parse_mise_version(staged_version_result.stdout)
                if staged_version_result is not None and staged_version_result.returncode == 0
                else None
            )
            if staged_version is None:
                setup_mise_common.logger.warning(
                    log_format.format_status(
                        "mise",
                        f"取得したmise（{target_version}）の起動確認に失敗（既存のmiseを維持して継続した）。"
                        f"`mise self-update -y`を手動実行する。{_SELF_UPDATE_FALLBACK}",
                    ),
                )
                return False

            os.replace(staging_path, mise_bin)
            setup_mise_common.logger.info(
                log_format.format_status("mise", f"本体を {current_version or '不明'} → {staged_version} へ更新しました")
            )
            plugin_result = setup_mise_common.run_mise(mise_bin, ["plugins", "update", "-y"])
            if plugin_result is None or plugin_result.returncode != 0:
                setup_mise_common.logger.warning(
                    log_format.format_status(
                        "mise",
                        setup_mise_common.with_mise_output(
                            "本体更新後の`plugins update`に失敗（処理は継続した）。`mise plugins update -y`を手動実行する",
                            plugin_result,
                        ),
                    ),
                )
            return current_version != staged_version
        except Exception as error:  # noqa: BLE001  # 取得・検証・置換の失敗を1件の警告へ集約し既存のmiseと後続工程を守る
            setup_mise_common.logger.warning(
                log_format.format_status(
                    "mise",
                    f"公式インストーラーによる本体更新に失敗（既存のmiseを維持して継続した）: {error}。"
                    f"`mise self-update -y`を手動実行する。{_SELF_UPDATE_FALLBACK}",
                ),
            )
            return False
        finally:
            if script_path is not None:
                with contextlib.suppress(OSError):
                    script_path.unlink()
            with contextlib.suppress(OSError):
                staging_path.unlink()


def _is_winget_managed(mise_bin: Path) -> bool:
    r"""Mise実行ファイルがWinGetの配置先（`WinGet\\Links`や`WinGet\\Packages`）にあるかを返す。
    WinGetで導入したmiseは`mise self-update`を拒否するため、更新操作の選択に使う。 pyfltr: allow-comment(外部制約)
    """
    if not setup_mise_common.is_windows():
        return False
    parts = [part.lower() for part in ntpath.normpath(str(mise_bin)).split("\\")]

    winget_dirs = (["microsoft", "winget", "links"], ["microsoft", "winget", "packages"])
    return any(parts[i : i + 3] in winget_dirs for i in range(len(parts)))


def ensure_mise_up_to_date(
    mise_bin: Path,
    *,
    require_latest: bool = False,
    client: httpx.Client | None = None,
) -> bool:
    current = setup_mise_common.run_mise(mise_bin, ["--version"])
    current_version = _parse_mise_version(current.stdout) if current is not None and current.returncode == 0 else None
    if _is_winget_managed(mise_bin):
        if current_version is not None:
            record = common.load_json_dict(post_apply_cache.record_path("mise-winget"))
            if not require_latest and record is not None and record.get("version") == current_version:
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
            if versions and _version_tuple(current_version) >= max(_version_tuple(value) for value in versions):
                common.atomic_write_text(
                    post_apply_cache.record_path("mise-winget"),
                    json.dumps({"version": current_version, "checked": time.time()}),
                    tag="mise",
                )
                setup_mise_common.logger.info(log_format.format_status("mise", "本体がWinGetの更新候補以上のため更新を省略"))
                return False
        return _upgrade_mise_with_winget()
    if _is_direct_updatable_unix_binary(mise_bin):
        return _update_unix_binary_via_installer(mise_bin, current_version, require_latest=require_latest, client=client)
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
