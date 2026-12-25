import logging
import pathlib
import shlex
import stat
import time

from agent_toolkit._atk import config as toolkit_config
from agent_toolkit._atk import serve_config, service_versions
from agent_toolkit._common import plugin_environment, published_distribution

from pytools._internal import common, host_roles, log_format, post_apply_outcome, systemd_user_unit

logger = logging.getLogger(__name__)

_SERVICE_UNIT = "atk-serve.service"

_LEGACY_SERVICE_UNIT = "claude-plans-viewer.service"
_LAUNCHER_RELATIVE = pathlib.PurePath(".local") / "bin" / "atk-serve"
_UNIT_PATH_RELATIVE = pathlib.PurePath(".config") / "systemd" / "user" / _SERVICE_UNIT
_LEGACY_UNIT_PATH_RELATIVE = pathlib.PurePath(".config") / "systemd" / "user" / _LEGACY_SERVICE_UNIT
_IDENTITY_WAIT_SECONDS = 60.0
_IDENTITY_POLL_SECONDS = 1.0
_STALE_NEXT_ACTION = (
    "`systemctl --user status atk-serve.service`と`journalctl --user -u atk-serve.service`で起動の失敗を確かめ、"
    "直してから`update-dotfiles`を再実行する。"
)

# ランチャー本文のテンプレート。起動は dotfiles 作業ツリーの agent-toolkit から始め、
# 起動した`atk serve`が`update-dotfiles`の公開中の配布物へ移って動く。
# 依存が変わる更新の途中で起動し直しても失敗を繰り返さないよう、依存環境が未準備なら準備してから始める。
# 配布物の場所は公開のたびに変わり、使われなくなると消えるため、ランチャーにもunitにも書き込まない。
# uv は systemd user service の PATH に存在しないため、導入時に解決した絶対パスを埋め込む。
# miseのshimはサービス実行環境でバージョン未解決となり起動しないため使わない。
# ~/.local/bin/atk は旧 install-claude.sh が生成したラッパーで内容が競合したため、本モジュールは
# サービス専用の別名を用いる。dotfiles ホストでは post_apply の旧配布物削除が ~/.local/bin/atk を除去する。
# pyfltr: allow-comment(判断の理由)
_LAUNCHER_TEMPLATE = """#!/bin/sh
set -eu
exec "{uv}" run --no-cache --no-config --no-project --python 3.15 python \\
  "{dotfiles}/agent-toolkit/scripts/launch.py" --prepare-if-missing agent_toolkit/atk.py serve "$@"
"""

_SERVE_SETTINGS = {"serve_installed": "true"}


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
        command = shlex.join(
            [str(native), str(dotfiles / "agent-toolkit"), "--prepare-if-missing", "agent_toolkit/atk.py", "serve"]
        )
        uv_directory = shlex.quote(str(pathlib.Path(uv).parent))
        content = f'#!/bin/sh\nset -eu\nPATH={uv_directory}:"$PATH" exec {command} "$@"\n'
    launcher_changed = _read_text(launcher) != content
    if launcher_changed and not common.atomic_write_text(launcher, content, mode=0o755, tag="atk-serve"):
        raise OSError(f"{launcher} の書き込みに失敗")
    launcher.chmod(launcher.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    # 文書やほかのツールだけの更新で画面を止めないよう、commitでなく中身の世代を比べる。
    # 世代を返さないサービスは、作業ツリーから直接動く古い版なので起動し直す。
    # pyfltr: allow-comment(判断の理由)
    generation = published_distribution.serving_generation(
        published_distribution.serving_root((dotfiles / "agent-toolkit").resolve())
    )
    address = _serve_address()
    running = service_versions.serve_identity(*address) if address is not None else None
    code_changed = running is not None and running.generation != generation
    reasons = [
        reason
        for reason, needed in (
            ("ランチャー更新", launcher_changed),
            ("設定更新", settings_changed),
            ("コード更新", code_changed),
        )
        if needed
    ]
    stale = None
    try:
        changed = _apply_unit(launcher, reasons)
        if changed and address is not None:
            running = _wait_for_generation(address, generation, accept_other=not reasons)
            if not reasons and running is not None and running.generation != generation:
                # 起動の途中で上の照会に答えなかったサーバーが、公開の前の版で始まっていた。 pyfltr: allow-comment(判断の理由)
                _apply_unit(launcher, ["コード更新"])
                running = _wait_for_generation(address, generation)
            if running is None or running.generation != generation:
                stale = _stale_message(running, generation)
    except systemd_user_unit.UserManagerUnavailableError as error:
        failure = str(error) if legacy_failure is None else f"{legacy_failure} / {error}"
        return post_apply_outcome.PostApplyOutcome(failure=failure, next_action=error.next_action)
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


def _apply_unit(launcher: pathlib.Path, reasons: list[str]) -> bool:
    return systemd_user_unit.setup(
        unit_path=_unit_path(),
        executable_path=launcher,
        unit_content=_UNIT_CONTENT,
        log_tag="atk-serve",
        service_name=_SERVICE_UNIT,
        restart_needed=bool(reasons),
        restart_reason=", ".join(reasons),
        journal_identifier="atk-serve-setup",
    )


def _wait_for_generation(
    address: tuple[str, int], generation: str, *, accept_other: bool = False
) -> service_versions.ServeIdentity | None:
    deadline = time.monotonic() + _IDENTITY_WAIT_SECONDS
    while (running := service_versions.serve_identity(*address)) is None or running.generation != generation:
        if time.monotonic() >= deadline or (accept_other and running is not None):
            break
        time.sleep(_IDENTITY_POLL_SECONDS)
    return running


def _stale_message(running: service_versions.ServeIdentity | None, generation: str) -> str:
    return (
        f"atk serveが公開中の配布物で動いていない（稼働: {(running and running.generation) or '取得不能'}、"
        f"配布物: {generation}、"
        f"{int(_IDENTITY_WAIT_SECONDS)}秒待った）"
    )


def _remove_legacy_unit() -> str | None:
    """削除より先にunitファイルを除去すると、稼働中のサービスを停止も無効化もできないまま残すため、停止と無効化を済ませ
    てから削除する本工程で扱い、`post_apply`の一括削除の対象に含めない。 pyfltr: allow-comment(判断の理由)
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
