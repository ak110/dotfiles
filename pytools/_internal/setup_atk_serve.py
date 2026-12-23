"""`atk serve`のLinux向け自動起動セットアップ。

`chezmoi apply`後処理（`pytools.post_apply`）から呼ばれ、
特定ホストでのみsystemd user serviceユニットをべき等に配置・有効化する。
"""

import logging
import pathlib
import shlex
import stat
import time

from agent_toolkit._atk import config as toolkit_config
from agent_toolkit._atk.serve import config as serve_config
from agent_toolkit._atk.serve import versions as serve_versions
from agent_toolkit._common import plugin_environment, plugin_manifest

from pytools._internal import common, host_roles, log_format, post_apply_outcome, systemd_user_unit

logger = logging.getLogger(__name__)

_SERVICE_UNIT = "atk-serve.service"

_LEGACY_SERVICE_UNIT = "claude-plans-viewer.service"
_LAUNCHER_RELATIVE = pathlib.PurePath(".local") / "bin" / "atk-serve"
_UNIT_PATH_RELATIVE = pathlib.PurePath(".config") / "systemd" / "user" / _SERVICE_UNIT
_LEGACY_UNIT_PATH_RELATIVE = pathlib.PurePath(".config") / "systemd" / "user" / _LEGACY_SERVICE_UNIT
# 再起動後に更新先のコミットOIDを返すまでの待ち上限。uvの環境確認を含む起動に十分な値とする。  # pyfltr: allow-comment
_IDENTITY_WAIT_SECONDS = 60.0
_IDENTITY_POLL_SECONDS = 1.0
_STALE_NEXT_ACTION = (
    "`systemctl --user status atk-serve.service`と`journalctl --user -u atk-serve.service`で起動の失敗を確かめ、"
    "直してから`update-dotfiles`を再実行する。"
)

# ランチャー本文のテンプレート。dotfiles 作業ツリーの agent-toolkit を直接参照し、
# Claude Code のプラグインキャッシュ配置を前提とせず解決先を1点に定める。
# プラグインはバージョン付きディレクトリへ展開されるため、unitへ絶対パスを固定で書き込めない。  pyfltr: allow-comment
# uv は systemd user service の PATH に存在しないため、導入時に解決した絶対パスを埋め込む。
# miseのshimはサービス実行環境でバージョン未解決となり起動しないため使わない。  pyfltr: allow-comment
# ~/.local/bin/atk は旧 install-claude.sh が生成したラッパーで内容が競合したため、本モジュールは
# サービス専用の別名を用いる。dotfiles ホストでは post_apply の旧配布物削除が ~/.local/bin/atk を除去する。
_LAUNCHER_TEMPLATE = """#!/bin/sh
set -eu
exec "{uv}" run --no-cache --no-config --no-project --python 3.15 python \\
  "{dotfiles}/agent-toolkit/scripts/launch.py" agent_toolkit/atk.py serve "$@"
"""

# 適用ごとに保存するのはホストの役割から決まる導入状態だけとする。  # pyfltr: allow-comment
# `serve_host`・`remote_hosts`はユーザーが`atk config`か設定画面で保存した値を正とし、書き換えない。  # pyfltr: allow-comment
_SERVE_SETTINGS = {"serve_installed": "true"}


# CPUが混むと、試験などを動かす重み100（既定）のサービスと順番を待つため、先に使わせる。  # pyfltr: allow-comment
_UNIT_CONTENT = f"""[Unit]
Description=agent-toolkit work item server
After=network.target

[Service]
Type=simple
{systemd_user_unit.USER_UNIT_PATH_ENVIRONMENT}ExecStart=%h/.local/bin/atk-serve
Restart=on-failure
RestartSec=5
KillMode=control-group
TimeoutStopSec=10
CPUWeight=1000

[Install]
WantedBy=default.target
"""


def _save_settings(settings: dict[str, str]) -> post_apply_outcome.PostApplyOutcome:
    try:
        changed = toolkit_config.save_mutable_settings(settings)
    except (ValueError, OSError) as error:
        return post_apply_outcome.PostApplyOutcome(
            failure=f"atk serveの設定を統一設定へ保存できない: {error}",
            next_action=getattr(error, "next_action", None)
            or "`atk config show`で設定ファイルの状態を確かめて直し、`update-dotfiles`を再実行する。",
        )
    return post_apply_outcome.PostApplyOutcome(changed=changed)


def run() -> post_apply_outcome.PostApplyOutcome:
    """`atk serve`の導入有無を設定し、役割linux_serverのホストでは自動起動状態を整える。

    対象ホストで状態を確認した場合は変更あり、非対象ホストでは導入有無の設定を変更したかどうかを返す。
    旧unitの撤去の失敗は失敗と数え、ランチャーとunitの配置は続ける。
    ホスト固有の設定を統一設定へ保存できない場合は、配置へ進まず失敗として返す。
    ユーザーマネージャーへ接続できない場合は、復旧手順を次の操作とする失敗として返す。

    Raises:
        systemd_user_unit.SetupError: restart 後にサービスが常駐状態へ至らない場合に送出する。
        OSError: ランチャーを書き込めない場合に送出する。

    pyfltr: allow-comment
    """
    if not host_roles.is_linux_server():
        return _save_settings({"serve_installed": "false"})

    uv = common.resolve_uv_path()
    if uv is None:
        logger.warning(
            log_format.format_status(
                "atk-serve",
                "uvが見つからないため設定を見送る。"
                "https://docs.astral.sh/uv/getting-started/installation/ の手順でuvを導入し、"
                "`update-dotfiles`を再実行する",
            ),
            extra=log_format.SHOW,
        )
        return post_apply_outcome.PostApplyOutcome()
    dotfiles = common.find_dotfiles_root()
    if dotfiles is None:
        logger.info(
            log_format.format_status(
                "atk-serve",
                "dotfilesルートが見つからないため設定を見送る。`update-dotfiles`を再実行して導入と設定をやり直す",
            ),
            extra=log_format.SHOW,
        )
        return post_apply_outcome.PostApplyOutcome()

    legacy_failure = _remove_legacy_unit()

    settings = _save_settings(_SERVE_SETTINGS)
    if settings.failure is not None:
        return post_apply_outcome.PostApplyOutcome(
            failure=settings.failure if legacy_failure is None else f"{legacy_failure} / {settings.failure}",
            next_action=settings.next_action,
        )
    settings_changed = settings.changed

    launcher = _launcher_path()
    native = plugin_environment.native_launcher()
    if native is None:
        content = _LAUNCHER_TEMPLATE.format(uv=uv, dotfiles=dotfiles)
    else:
        command = shlex.join([str(native), str(dotfiles / "agent-toolkit"), "agent_toolkit/atk.py", "serve"])
        uv_directory = shlex.quote(str(pathlib.Path(uv).parent))
        content = f'#!/bin/sh\nset -eu\nPATH={uv_directory}:"$PATH" exec {command} "$@"\n'
    launcher_changed = _read_text(launcher) != content
    if launcher_changed and not common.atomic_write_text(launcher, content, mode=0o755, tag="atk-serve"):
        raise OSError(f"{launcher} の書き込みに失敗")
    launcher.chmod(launcher.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    plugin_version = plugin_manifest.required_text(dotfiles / "agent-toolkit", "version")

    unit_content = f"{_UNIT_CONTENT}# agent-toolkit version: {plugin_version}\n"
    # unitやランチャーに出ない差分があるため、稼働中のコミットOIDとHEADを比べる。  # pyfltr: allow-comment
    # 未commitの変更がある間に始めたサービスは版を返さず、放置すると古いコードで動き続ける。  # pyfltr: allow-comment
    checkout_revision = serve_versions.startup_revision(dotfiles)
    address = _serve_address() if checkout_revision is not None else None
    running_revision = serve_versions.serve_running(*address) if address is not None else None
    code_changed = (
        running_revision != checkout_revision
        if running_revision is not None
        else address is not None and serve_versions.serves_without_revision(*address)
    )
    reasons = [
        reason
        for reason, needed in (
            ("ランチャー更新", launcher_changed),
            ("設定更新", settings_changed),
            ("コード更新", code_changed),
        )
        if needed
    ]
    try:
        changed = systemd_user_unit.setup(
            unit_path=_unit_path(),
            executable_path=launcher,
            unit_content=unit_content,
            log_tag="atk-serve",
            service_name=_SERVICE_UNIT,
            restart_needed=bool(reasons),
            restart_reason=", ".join(reasons),
            journal_identifier="atk-serve-setup",
        )
    except systemd_user_unit.UserManagerUnavailableError as error:
        # 環境の異常のため、汎用の例外経路ではなく復旧手順を次の操作として返す。
        failure = str(error) if legacy_failure is None else f"{legacy_failure} / {error}"
        return post_apply_outcome.PostApplyOutcome(failure=failure, next_action=error.next_action)
    stale = None
    if changed and address is not None and checkout_revision is not None:
        stale = _wait_for_revision(address, checkout_revision)
    failures = [failure for failure in (legacy_failure, stale) if failure is not None]
    next_actions = []
    if legacy_failure is not None:
        next_actions.append("`update-dotfiles`を再実行して旧unitの撤去とサービス設定をやり直す。")
    if stale is not None:
        next_actions.append(_STALE_NEXT_ACTION)
    return post_apply_outcome.PostApplyOutcome(
        changed=changed,
        failure=" / ".join(failures) if failures else None,
        next_action=" ".join(next_actions) if next_actions else None,
    )


def _serve_address() -> tuple[str, int] | None:
    try:
        config = serve_config.resolve_config()
    except ValueError, OSError:
        return None
    return config.host, config.port


def _wait_for_revision(address: tuple[str, int], revision: str) -> str | None:
    deadline = time.monotonic() + _IDENTITY_WAIT_SECONDS
    running = serve_versions.serve_running(*address)
    while running != revision and time.monotonic() < deadline:
        time.sleep(_IDENTITY_POLL_SECONDS)
        running = serve_versions.serve_running(*address)
    if running == revision:
        return None
    return (
        f"atk serveがcheckoutのコードで動いていない（稼働: {running or '取得不能'}、checkout: {revision}、"
        f"{int(_IDENTITY_WAIT_SECONDS)}秒待った）"
    )


def _remove_legacy_unit() -> str | None:
    """旧計画ビューアーのsystemd unitを停止・無効化してから削除し、失敗した場合はその内容を返す。

    停止、無効化または削除に失敗した場合はunitファイルを残し、後続の配置を続ける。
    失敗は撤去の失敗として工程の失敗に数えるが、主目的であるサービス設定の配置は止めない。
    削除より先にunitファイルを除去すると、稼働中のサービスを停止も無効化もできないまま残すため、
    停止と無効化を済ませてから削除する本工程で扱い、`post_apply`の一括削除の対象に含めない。
    """
    unit_path = _legacy_unit_path()
    if not unit_path.exists():
        return None
    result = common.run_subprocess(
        ["systemctl", "--user", "disable", "--now", _LEGACY_SERVICE_UNIT],
        timeout=30.0,
        tag="atk-serve",
    )
    if result is None or result.returncode != 0:
        return f"{_LEGACY_SERVICE_UNIT}を停止できないためunitを残した: {common.format_cli_error(result)}"
    try:
        unit_path.unlink(missing_ok=True)
    except OSError as error:
        return f"{_LEGACY_SERVICE_UNIT}のunitファイルを削除できないため残した: {error}"
    common.run_subprocess(["systemctl", "--user", "daemon-reload"], timeout=30.0, tag="atk-serve")
    logger.info(log_format.format_status("atk-serve", f"{_LEGACY_SERVICE_UNIT}を停止して削除した"))
    return None


def _read_text(path: pathlib.Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None


def _unit_path() -> pathlib.Path:
    return pathlib.Path.home() / _UNIT_PATH_RELATIVE


def _legacy_unit_path() -> pathlib.Path:
    return pathlib.Path.home() / _LEGACY_UNIT_PATH_RELATIVE


def _launcher_path() -> pathlib.Path:
    return pathlib.Path.home() / _LAUNCHER_RELATIVE
