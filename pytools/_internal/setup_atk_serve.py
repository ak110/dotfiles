import contextlib
import logging
import pathlib
import shlex
import stat
import sys
import time
from collections.abc import Callable

from agent_toolkit._atk import config as toolkit_config
from agent_toolkit._atk import config_settings, serve_config, service_versions
from agent_toolkit._atk import serve_service as service
from agent_toolkit._atk import serve_service_state as service_state
from agent_toolkit._common import plugin_environment, published_distribution
from agent_toolkit._common.next_action import ActionableError

from pytools._internal import common, host_roles, log_format, post_apply_outcome, systemd_user_unit

logger = logging.getLogger(__name__)

_SERVICE_UNIT = "atk-serve.service"

_LEGACY_SERVICE_UNIT = "claude-plans-viewer.service"
_LAUNCHER_RELATIVE = pathlib.PurePath(".local") / "bin" / "atk-serve"
_UNIT_PATH_RELATIVE = pathlib.PurePath(".config") / "systemd" / "user" / _SERVICE_UNIT
_LEGACY_UNIT_PATH_RELATIVE = pathlib.PurePath(".config") / "systemd" / "user" / _LEGACY_SERVICE_UNIT
_IDENTITY_WAIT_SECONDS = 60.0
_IDENTITY_POLL_SECONDS = 0.5
_STALE_NEXT_ACTION = (
    "`systemctl --user status atk-serve.service`と`journalctl --user -u atk-serve.service`で起動の失敗を確かめ、"
    "直してから`update-dotfiles`を再実行する。"
)

# ランチャー本文のテンプレート。起動は dotfiles 作業ツリーの agent-toolkit から始め、
# 起動した`atk serve`が`update-dotfiles`の公開中の配布物へ移って動く。
# 依存が変わる更新の途中で起動し直しても失敗を繰り返さないよう、依存環境が未準備なら準備してから始める。
# 配布物の場所は公開のたびに変わり、使われなくなると消えるため、ランチャーにもユニットにも書き込まない。
# uv は systemd user service の PATH に存在しないため、導入時に解決した絶対パスを埋め込む。
# miseのshimはサービス実行環境でバージョン未解決となり起動しないため使わない。
# ~/.local/bin/atk は旧 install-claude.sh が生成したラッパーで内容が競合したため、本モジュールは
# サービス専用の別名を用いる。dotfiles ホストでは post_apply の旧配布物削除が ~/.local/bin/atk を除去する。
# pyfltr: allow-comment(判断の理由)
_LAUNCHER_TEMPLATE = """#!/bin/sh
set -eu
exec {uv} run --no-cache --no-config --no-project --python 3.15 python \\
  {dotfiles}/agent-toolkit/scripts/launch.py --prepare-if-missing agent_toolkit/atk.py serve "$@"
"""

_UNIT_CONTENT = f"""[Unit]
Description=agent-toolkit work item server
After=network.target

[Service]
Type=simple
{systemd_user_unit.USER_UNIT_PATH_ENVIRONMENT}Environment={service_state.SERVICE_ENV}=1
ExecStart=%h/.local/bin/atk-serve
Restart=on-failure
RestartSec=5
KillMode=control-group
TimeoutStopSec=10
CPUWeight=1000

[Install]
WantedBy=default.target
"""


def run() -> post_apply_outcome.PostApplyOutcome:
    try:
        # 壊れた設定を既定値と読み、動いているサービスを外さないよう、先に確かめる。 pyfltr: allow-comment(判断の理由)
        config_settings.load_config_strict()
        wanted = _wanted()
        if sys.platform == "win32":
            return _run_windows() if wanted else post_apply_outcome.PostApplyOutcome(changed=service.unregister_task())
        if not wanted:
            return _remove_linux_service()
        with contextlib.ExitStack() as stack:
            with log_format.timed(logger, "ほかのサービス操作の終了待ち"):
                stack.enter_context(service.operation())
            return _run_linux()
    except ActionableError as error:
        return post_apply_outcome.PostApplyOutcome(failure=error.reason, next_action=error.next_action)


def _wanted() -> bool:
    value = toolkit_config.resolve_mutable_setting(config_settings.SERVE_SERVICE_SETTING)
    return host_roles.is_linux_server() if value == "auto" else value == "true"


def _remove_linux_service() -> post_apply_outcome.PostApplyOutcome:
    if not _unit_path().exists():
        return post_apply_outcome.PostApplyOutcome()
    with service.operation():
        removed, failure = _remove_unit(_unit_path(), _SERVICE_UNIT)
        if not removed:
            return post_apply_outcome.PostApplyOutcome(
                failure=failure, next_action="`update-dotfiles`を再実行して、サービスの撤去をやり直す。" if failure else None
            )
        # 残すと、再び常駐させる時に、止めてあると見てユニットを作らない。 pyfltr: allow-comment(判断の理由)
        service_state.clear_stopped()
    _launcher_path().unlink(missing_ok=True)
    return post_apply_outcome.PostApplyOutcome(
        changed=True, failure=failure, next_action="`systemctl --user daemon-reload`を再実行する。" if failure else None
    )


@log_format.timed(logger, "サービスを使う端末の確認")
def _left_alone(config: serve_config.ServeConfig, *, after_stop: str) -> bool:
    if service_state.stopped_by() == "user":
        logger.info(log_format.format_status("atk-serve", "`atk serve stop`で止めてあるため、起動しない"))
        return True
    if (holder := service.foreground(config)) is None:
        return False
    logger.info(
        log_format.format_status(
            "atk-serve",
            f"{holder}ため、常駐するサービスに触れない。"
            "その端末でCtrl+Cを押して（ほかのプログラムなら終了して）から"
            f"{after_stop}を実行すると、新しいバージョンのサービスになる",
        ),
        extra=log_format.SHOW,
    )
    return True


def _run_windows() -> post_apply_outcome.PostApplyOutcome:
    dotfiles = common.find_dotfiles_root()
    if dotfiles is None:
        return post_apply_outcome.PostApplyOutcome()
    root = (dotfiles / "agent-toolkit").resolve()
    changed = service.register_task(root)
    config = serve_config.resolve_config()
    if _left_alone(config, after_stop="`atk serve start`"):
        return post_apply_outcome.PostApplyOutcome(changed=changed)
    if not service.launching() and not service.interactive_session():
        logger.info(log_format.format_status("atk-serve", "Windowsへログオンしていないため、次のログオンで起動する"))
        return post_apply_outcome.PostApplyOutcome(changed=changed)
    generation = published_distribution.serving_generation(published_distribution.serving_root(root))
    address = config.host, config.port
    if service.launching() and not service_state.is_stopped():
        # ログオン時の起動がまだ待受の前なら、終わりを待ってから比べる。 pyfltr: allow-comment(判断の理由)
        running, _ = _wait_for_generation(address, generation, accept_other=True)
        if running is not None and running.generation == generation:
            return post_apply_outcome.PostApplyOutcome(changed=changed)
    with log_format.timed(logger, "サービスの再起動"):
        restarted = service.restart_for_update()
    if not restarted:
        _left_alone(config, after_stop="`atk serve start`")
        return post_apply_outcome.PostApplyOutcome(changed=changed)
    running, _ = _wait_for_generation(address, generation)
    if running is None or running.generation != generation:
        return post_apply_outcome.PostApplyOutcome(
            changed=True,
            failure=_stale_message(running, generation),
            next_action="`atk serve logs`で起動の失敗を確かめ、直してから`update-dotfiles`を再実行する。",
        )
    logger.info(log_format.format_status("atk-serve", "新しいバージョンで起動し直した"))
    return post_apply_outcome.PostApplyOutcome(changed=True)


def _run_linux() -> post_apply_outcome.PostApplyOutcome:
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

    legacy_removed, legacy_failure = _remove_legacy_unit()

    launcher = _launcher_path()
    native = plugin_environment.native_launcher()
    if native is None:
        content = _LAUNCHER_TEMPLATE.format(uv=shlex.quote(str(uv)), dotfiles=shlex.quote(str(dotfiles)))
    else:
        command = shlex.join(
            [str(native), str(dotfiles / "agent-toolkit"), "--prepare-if-missing", "agent_toolkit/atk.py", "serve"]
        )
        uv_directory = shlex.quote(str(pathlib.Path(uv).parent))
        content = f'#!/bin/sh\nset -eu\nPATH={uv_directory}:"$PATH" exec {command} "$@"\n'
    launcher_changed = _read_text(launcher) != content
    if launcher_changed and not common.atomic_write_text(launcher, content, mode=0o755, tag="atk-serve"):
        raise OSError(f"{launcher} の書き込みに失敗")
    current_mode = launcher.stat().st_mode
    executable_mode = current_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH
    if current_mode != executable_mode:
        launcher.chmod(executable_mode)
        launcher_changed = True
    changed = launcher_changed or legacy_removed

    if service_state.stopped_by() == "user":
        logger.info(log_format.format_status("atk-serve", "`atk serve stop`で止めてあるため、起動しない"))
        return _linux_outcome(changed, legacy_failure, None)

    # 文書やほかのツールだけの更新で画面を止めないよう、コミットでなく中身の世代を比べる。
    # 世代を返さないサービスは、作業ツリーから直接動く古いバージョンなので起動し直す。
    # pyfltr: allow-comment(判断の理由)
    with log_format.timed(logger, "配布物の世代の確認"):
        generation = published_distribution.serving_generation(
            published_distribution.serving_root((dotfiles / "agent-toolkit").resolve())
        )
    address = _serve_address()
    if address is not None and _left_alone(serve_config.ServeConfig(*address), after_stop="`update-dotfiles`"):
        return _linux_outcome(changed, legacy_failure, None)
    with log_format.timed(logger, "稼働中のサービスへの照会"):
        running = service_versions.serve_identity(*address) if address is not None else None
    code_changed = running is not None and running.generation != generation
    reasons = [
        reason
        for reason, needed in (
            ("ランチャー更新", launcher_changed),
            ("コード更新", code_changed),
        )
        if needed
    ]
    stale = None
    try:
        unit_changed = _apply_unit(launcher, reasons)
        changed |= unit_changed
        if address is None:
            if unit_changed:
                stale = "atk serveの待ち受け先を設定から決められず、起動を確かめられない"
        elif unit_changed or running is None:
            crash = systemd_user_unit.watch_start(_SERVICE_UNIT, "atk-serve")
            running, failed = _wait_for_generation(address, generation, accept_other=not reasons, crash=crash)
            if not reasons and running is not None and running.generation != generation:
                # 起動の途中で上の照会に答えなかったサーバーが、公開前のバージョンだった。 pyfltr: allow-comment(判断の理由)
                changed |= _apply_unit(launcher, ["コード更新"])
                crash = systemd_user_unit.watch_start(_SERVICE_UNIT, "atk-serve")
                running, failed = _wait_for_generation(address, generation, crash=crash)
            if running is None:
                stale = failed
                if stale is None:
                    _warn_unconfirmed()
            elif running.generation != generation:
                stale = _stale_message(running, generation)
            else:
                logger.info(log_format.format_status("atk-serve", f"稼働確認: {_SERVICE_UNIT}"))
    except systemd_user_unit.UserManagerUnavailableError as error:
        failure = str(error) if legacy_failure is None else f"{legacy_failure} / {error}"
        return post_apply_outcome.PostApplyOutcome(changed=changed, failure=failure, next_action=error.next_action)
    return _linux_outcome(changed, legacy_failure, stale)


def _linux_outcome(changed: bool, legacy_failure: str | None, stale: str | None) -> post_apply_outcome.PostApplyOutcome:
    failures = [failure for failure in (legacy_failure, stale) if failure is not None]
    next_actions = []
    if legacy_failure is not None:
        next_actions.append("`systemctl --user daemon-reload`の後に`update-dotfiles`を再実行する。")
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


@log_format.timed(logger, "ユニットの反映と再起動")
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


@log_format.timed(logger, "新しいバージョンの起動の確認")
def _wait_for_generation(
    address: tuple[str, int],
    generation: str,
    *,
    accept_other: bool = False,
    crash: Callable[[], str | None] | None = None,
) -> tuple[service_versions.ServeIdentity | None, str | None]:
    deadline = time.monotonic() + _IDENTITY_WAIT_SECONDS
    while (running := service_versions.serve_identity(*address)) is None or running.generation != generation:
        if accept_other and running is not None:
            break
        if crash is not None and (failed := crash()) is not None:
            return running, failed
        if time.monotonic() >= deadline:
            break
        time.sleep(_IDENTITY_POLL_SECONDS)
    return running, None


def _warn_unconfirmed() -> None:
    logger.warning(
        log_format.format_status(
            "atk-serve",
            f"{int(_IDENTITY_WAIT_SECONDS)}秒待っても応答がなく、新しいバージョンで動いたことを確かめていない"
            "（起動には失敗していない）。しばらくしてから`atk serve versions`で確かめ、"
            "応答がなければ`systemctl --user status atk-serve.service`で状態を見る",
        ),
        extra=log_format.SHOW,
    )


def _stale_message(running: service_versions.ServeIdentity | None, generation: str) -> str:
    return (
        f"atk serveが公開中の配布物で動いていない（稼働: {(running and running.generation) or '取得不能'}、"
        f"配布物: {generation}、"
        f"{int(_IDENTITY_WAIT_SECONDS)}秒待った）"
    )


def _remove_legacy_unit() -> tuple[bool, str | None]:
    """停止と無効化を済ませてから削除する本工程で扱い、`post_apply`の一括削除の対象に含めない。
    pyfltr: allow-comment(判断の理由)
    """
    return _remove_unit(_legacy_unit_path(), _LEGACY_SERVICE_UNIT)


def _remove_unit(unit_path: pathlib.Path, name: str) -> tuple[bool, str | None]:
    """先にユニットファイルを消すと、稼働中のサービスを停止も無効化もできないまま残す。 pyfltr: allow-comment(外部制約)"""
    if not unit_path.exists():
        return False, None
    result = common.run_subprocess(["systemctl", "--user", "disable", "--now", name], timeout=30.0, tag="atk-serve")
    if result is None or result.returncode != 0:
        return False, f"{name}を停止できないためユニットを残した: {common.format_cli_error(result)}"
    try:
        unit_path.unlink(missing_ok=True)
    except OSError as error:
        return False, f"{name}のユニットファイルを削除できないため残した: {error}"
    result = common.run_subprocess(["systemctl", "--user", "daemon-reload"], timeout=30.0, tag="atk-serve")
    if result is None or result.returncode != 0:
        return True, f"{name}の削除後に`systemctl --user daemon-reload`が失敗: {common.format_cli_error(result)}"
    logger.info(log_format.format_status("atk-serve", f"{name}を停止して削除した"))
    return True, None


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
