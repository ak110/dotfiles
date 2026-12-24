import asyncio
import base64
import contextlib
import datetime
import json
import logging
import math
import re
import subprocess
import time
import typing
from collections.abc import Mapping

import quart

from agent_toolkit._atk import (
    config,
    config_defaults,
    config_screen,
    config_settings,
    config_stage_models,
    git_sync,
    outcome,
)
from agent_toolkit._atk.serve import read_thread, remote_reads, retained, sessions_models, ssh_mux, ssh_transport
from agent_toolkit._atk.serve.config import ServeConfig
from agent_toolkit._atk.serve.remote import SSH_CREATIONFLAGS, SSH_SESSION_OPTIONS
from agent_toolkit._atk.serve.shell_routes import json_no_store, no_store, render_index, safe_base_path
from agent_toolkit._atk.wi.web_input import WebInputError, web_input_error_from
from agent_toolkit._common import env_values, network_failures, network_retry, storage_locations, usage_settings
from agent_toolkit._common.process_tree import run_with_timeout
lazy from agent_toolkit._atk.loop import service as loop_service


def _remote_hosts() -> tuple[str, ...]:
    return config.parse_remote_hosts(config.resolve_mutable_setting("remote_hosts"))


def _setting_timeout(operation: str, payload: dict[str, typing.Any] | None) -> int:
    if operation == "atk config update" and payload is not None:
        action, key = payload.get("action"), payload.get("key")
        writes_shared = (
            action in ("set", "clear", "array-add", "array-remove")
            and isinstance(key, str)
            and key in config_settings.SHARED_SETTING_KEYS
        )
        if action in ("set", "clear") and key == config_settings.PROCESS_LOOP_SERVICE_SETTING:
            # 保存の前にサービスをそろえ、失敗時は戻し終えるため、その上限に応答の余裕を足して待つ。  # pyfltr: allow-comment
            return int(loop_service.SAVE_SECONDS) + 60
        if action in ("set", "temporary", "temporary-value") and key in usage_settings.STAGE_MODEL_KEYS:
            return (int(git_sync.LOCK_WAIT_TIMEOUT_SECONDS + git_sync.LOCK_HOLD_TIMEOUT_SECONDS) if writes_shared else 0) + 100
        if action in ("repo", "reset-reissue") or writes_shared:
            return int(git_sync.LOCK_WAIT_TIMEOUT_SECONDS + git_sync.LOCK_HOLD_TIMEOUT_SECONDS) + 20
    return 100 if operation.startswith("atk config snapshot --read-only") else 20


class _RemoteNotSent(WebInputError):
    pass


def _settings_control_path(host: str, timeout: float) -> str | None:
    try:
        return ssh_transport.control_path(host, timeout)
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
        raise _RemoteNotSent("SSH先に接続できません", next_action="接続先とSSHの接続を確認する") from error


def _ssh(
    host: str, operation: str, payload: dict[str, typing.Any] | None = None, *, timeout: int | None = None
) -> subprocess.CompletedProcess[bytes]:
    # pyfltr: allow-comment Windowsのcmd.exeとPOSIXシェルで同じコマンドを使えるように、自由入力は標準入力で渡す。
    timeout = _setting_timeout(operation, payload) if timeout is None else timeout
    packet = json.dumps(payload).encode("ascii") if payload is not None else b""

    def attempt(socket: str | None, remaining: float) -> subprocess.CompletedProcess[bytes]:
        command = ["ssh", *ssh_transport.client_options(socket), *SSH_SESSION_OPTIONS, "--", host, operation]
        if ssh_mux.is_token(socket):
            return ssh_mux.run(command, input=packet, timeout=remaining)
        return run_with_timeout(
            command,
            input=packet,
            capture_output=True,
            timeout=remaining,
            check=False,
            creationflags=SSH_CREATIONFLAGS,
        )

    return _run_setting_attempts(host, operation, payload, timeout, attempt)


def _can_retry_setting_read(operation: str, payload: dict[str, typing.Any] | None) -> bool:
    return payload is None and (
        operation in {"uname -s", "atk config snapshot --help"} or operation.startswith("atk config snapshot --read-only")
    )


def _run_setting_attempts(
    host: str,
    operation: str,
    payload: dict[str, typing.Any] | None,
    timeout: int,
    launch: typing.Callable[[str | None, float], subprocess.CompletedProcess[bytes]],
) -> subprocess.CompletedProcess[bytes]:
    retry = _can_retry_setting_read(operation, payload)
    use_shared = True

    def attempt(remaining: float) -> subprocess.CompletedProcess[bytes]:
        nonlocal use_shared
        socket = None
        if use_shared:
            use_shared = False
            start = time.monotonic()
            try:
                socket = _settings_control_path(host, remaining)
            except _RemoteNotSent as error:
                if retry and isinstance(failure := error.__cause__, subprocess.CalledProcessError):
                    return subprocess.CompletedProcess(failure.cmd, failure.returncode, b"", failure.stderr)
                raise
            if socket is not None or ssh_transport.enabled():
                remaining -= time.monotonic() - start
            if remaining <= 0:
                raise _RemoteNotSent("SSH先への接続が時間内に完了しませんでした", next_action="接続先とSSHの接続を確認する")
        return launch(socket, remaining)

    if not retry:
        return attempt(timeout)
    return network_retry.retry_result(
        attempt,
        deadline=time.monotonic() + timeout,
        max_retries=2,
        retry_if=lambda error: (
            isinstance(error, subprocess.CalledProcessError)
            and network_failures.is_transient_process_failure(error.returncode, error.stderr, ssh=True)
        ),
        # 再試行の後も失敗した時は、定期の取得が連続した回数に応じて記録する。 pyfltr: allow-comment
        loglevel=logging.INFO,
    )


def _ssh_unelevated(
    host: str, operation: str, payload: dict[str, typing.Any] | None = None, *, timeout: int | None = None
) -> subprocess.CompletedProcess[bytes]:
    # pyfltr: allow-comment 配列の引数とbase64の本文は、PowerShellのコードとして展開しない。
    arguments = ", ".join("'" + arg.replace("'", "''") + "'" for arg in operation.removeprefix("atk ").split())
    script = "$env:PYTHONIOENCODING = 'utf-8'\n$global:LASTEXITCODE = 1\n"
    script += f"$atkArgs = @({arguments})\n"
    if payload is not None:
        encoded = base64.b64encode(json.dumps(payload).encode("ascii")).decode("ascii")
        script += f"$packet = [Text.Encoding]::ASCII.GetString([Convert]::FromBase64String('{encoded}'))\n"
        script += "$packet | "
    script += "& atk @atkArgs 2>$null\nexit $global:LASTEXITCODE\n"
    timeout = _setting_timeout(operation, payload) if timeout is None else timeout
    retry = _can_retry_setting_read(operation, payload)

    def launch(socket: str | None, remaining: float) -> subprocess.CompletedProcess[bytes]:
        if ssh_mux.is_token(socket):
            assert socket is not None
            multiplexed = _ssh_unelevated_multiplexed(host, socket, script, remaining, retry=retry)
            if multiplexed is not None:
                return multiplexed
            socket = None
        command = ["ssh-unelevated", "--timeout", str(math.ceil(remaining))]
        if socket is not None:
            command.extend(("--control-path", socket))
        command.extend(("--", host, "-"))
        return run_with_timeout(
            command,
            input=script.encode("utf-8"),
            capture_output=True,
            timeout=remaining if retry else None,
            check=False,
        )

    try:
        return _run_setting_attempts(host, operation, payload, timeout, launch)
    except FileNotFoundError as error:
        raise ValueError("SSH先の設定を非昇格で操作するため、このホストにssh-unelevatedを導入してください") from error


_UNELEVATED_LOCAL_TIMEOUT = 30


def _ssh_unelevated_multiplexed(
    host: str, socket: str, script: str, remaining: float, *, retry: bool
) -> subprocess.CompletedProcess[bytes] | None:
    """ssh-unelevatedの接続先での実行だけを集約した接続のチャネルで行い、同じ終了コード・出力・診断を返す。

    pyfltr: allow-comment

    ssh-unelevatedに要求の組み立て（`--emit-request`）と結果の解釈（`--interpret-result`）を任せ、その間のsshだけを置き換える。
    ssh-unelevatedがこの2つに対応しなければ`None`を返し、呼び出し側は直接のsshで実行する。
    """
    timeout = str(math.ceil(remaining))
    prepared = run_with_timeout(
        ["ssh-unelevated", "--emit-request", "--timeout", timeout, "--", host, "-"],
        input=script.encode("utf-8"),
        capture_output=True,
        timeout=_UNELEVATED_LOCAL_TIMEOUT,
        check=False,
    )
    if prepared.returncode == 2:
        return None
    if prepared.returncode != 0:
        return subprocess.CompletedProcess(prepared.args, prepared.returncode, prepared.stdout, prepared.stderr)
    request = json.loads(prepared.stdout)
    limit = float(request["limit"])
    command = ["ssh", *ssh_transport.client_options(socket), "--", host, request["command"]]
    result: dict[str, typing.Any] = {"timed_out": False}
    try:
        channel = ssh_mux.run(
            command, input=base64.b64decode(request["stdin"]), timeout=min(limit, remaining) if retry else limit
        )
    except subprocess.TimeoutExpired:
        if retry:
            raise
        result.update(timed_out=True, returncode=124, stdout="", stderr="")
    else:
        result.update(
            returncode=channel.returncode,
            stdout=base64.b64encode(channel.stdout).decode("ascii"),
            stderr=base64.b64encode(channel.stderr).decode("ascii"),
        )
    interpreted = run_with_timeout(
        ["ssh-unelevated", "--interpret-result", request["run_id"], "--timeout", timeout, "--", host],
        input=json.dumps(result).encode("ascii"),
        capture_output=True,
        timeout=_UNELEVATED_LOCAL_TIMEOUT,
        check=False,
    )
    return subprocess.CompletedProcess(command, interpreted.returncode, interpreted.stdout, interpreted.stderr)


type _ConfigRunner = typing.Callable[[str, str, dict[str, typing.Any] | None], subprocess.CompletedProcess[bytes]]


_LEGACY_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_,./:@+-]*")
_SETTING_KEY = re.compile(r"[a-z][a-z0-9_]*")
_PATH_KEYS = {"config_dir", "state_dir", "data_dir", "private_notes"}


class _ReadOnlyUnsupported(Exception):
    pass


class _SettingConflict(Exception):
    def __init__(self, latest: str) -> None:
        super().__init__(f"保存値が他で変更されました。最新の保存値: {latest or '未指定'}")


def _check_expected(payload: dict[str, typing.Any], expected: typing.Any, saved: typing.Callable[[str], typing.Any]) -> None:
    """画面が表示した保存値と現在の保存値が異なれば、別の主体の変更を上書きせず保存を拒む。  pyfltr: allow-comment"""
    key = payload.get("key")
    if payload.get("action") not in ("set", "clear") or not isinstance(expected, str) or not isinstance(key, str):
        return
    latest = saved(key)
    if latest is not None and latest != expected:
        raise _SettingConflict(str(latest))


def _read_failure_reason(error: Exception) -> str:
    if isinstance(error, WebInputError):
        return f"{error.reason}。{error.next_action}"
    if isinstance(error, subprocess.TimeoutExpired):
        return "SSH先が時間内に応答しませんでした。接続先の状態を確認してください"
    if isinstance(error, OSError):
        return "SSHを実行できません。このホストのsshの導入を確認してください"
    return str(error) or "設定を取得できません"


def _posix_runner(host: str) -> bool:
    """SSH先がPOSIXシェルのホストか。Windowsなど判別できないホストは非昇格で操作する。  pyfltr: allow-comment"""
    platform = _ssh(host, "uname -s")
    if platform.returncode == 255:
        raise WebInputError("SSH先に接続できません", next_action="接続先とSSHの接続を確認する")
    return platform.returncode == 0 and platform.stdout.strip() in {b"Linux", b"Darwin", b"FreeBSD", b"OpenBSD", b"NetBSD"}


def run_remote_atk(host: str, operation: str, *, timeout: int) -> subprocess.CompletedProcess[bytes]:
    """SSH先でatkの操作を実行する。Windowsでは昇格したSSHのセッションで書かず、非昇格で実行する。  pyfltr: allow-comment"""
    runner = _ssh if _posix_runner(host) else _ssh_unelevated
    return runner(host, operation, None, timeout=timeout)


def wallet_rpc(host: str, payload: dict[str, typing.Any]) -> dict[str, typing.Any]:
    if host not in _remote_hosts():
        raise ValueError("共有財布の接続先が登録されていない")
    runner = _ssh if _posix_runner(host) else _ssh_unelevated
    result = runner(host, "atk config update --wallet-rpc", payload, timeout=90)
    if result.returncode or not isinstance(response := json.loads(result.stdout), dict):
        raise ValueError("共有財布の応答を確認できない")
    return response


def _remote_snapshot(
    host: str, *, read_only: bool = False, observe_usage: bool = False
) -> tuple[dict[str, typing.Any], _ConfigRunner]:
    # pyfltr: allow-comment 接続先のsnapshot・showが旧設定を移行して書き込む実装の場合があるため、OSを判別してから実行する。
    runner: _ConfigRunner = _ssh if _posix_runner(host) else _ssh_unelevated
    operation = "atk config snapshot --read-only" if read_only else "atk config snapshot"
    if observe_usage and read_only:
        operation += " --observe-usage"
    result = runner(host, operation, None)
    if result.returncode == 0:
        snapshot = json.loads(result.stdout)
        if not isinstance(snapshot, dict) or not isinstance(snapshot.get("settings"), dict):
            raise ValueError("SSH先の設定一覧を解釈できません")
        for key, item in snapshot["settings"].items():
            if not isinstance(item, dict):
                raise ValueError("SSH先の設定一覧を解釈できません")
            if item.get("temporary") and not config_screen.temporary_key_available(key):
                item["temporary"] = False
            if key not in config_settings.MUTABLE_KEY_DEFAULTS:
                item["read_only"] = True
        return snapshot, runner
    if runner is _ssh_unelevated and result.returncode == 125:
        raise ValueError("非昇格の設定取得に失敗しました。SSH先でユーザーがログオンしているかを確認してください")
    if result.returncode == 124:
        stage = "非昇格の設定取得" if runner is _ssh_unelevated else "設定取得"
        level = logging.INFO if read_only else logging.WARNING
        logging.getLogger(__name__).log(level, "%s: %sで時間切れ（終了124）", host, stage)
    if result.returncode != 2:
        raise ValueError("SSH先で設定を取得できません。接続とSSH先のatkの起動を確認してください")

    if read_only:
        capability = runner(host, "atk config snapshot --help", None)
        if capability.returncode == 2 or (capability.returncode == 0 and b"--read-only" not in capability.stdout):
            raise _ReadOnlyUnsupported
        raise ValueError("SSH先の読み取り専用の設定取得に失敗しました")
    legacy = runner(host, "atk config show", None)
    if legacy.returncode != 0:
        raise ValueError("SSH先で設定を取得できません。SSH先でatk config showの実行結果を確認してください")
    settings, paths = {}, {}
    for line in legacy.stdout.decode("utf-8", errors="replace").splitlines():
        key, sep, value = line.partition(" ")
        if not sep or not _SETTING_KEY.fullmatch(key):
            continue
        if key in _PATH_KEYS:
            paths[key] = value
            continue
        known = key in config_settings.MUTABLE_KEY_DEFAULTS
        settings[key] = {
            "effective": value,
            "saved": value,
            "description": config_settings.setting_description(key) if known else "",
            "format": config_settings.setting_format(key) if known else "",
            "choices": config_settings.SETTING_CHOICES.get(key),
            "read_only": not known or key == "repositories" or not _LEGACY_TOKEN.fullmatch(value),
        }
    if not settings:
        raise ValueError("SSH先の設定を解釈できません。SSH先のatkのバージョンを確認してください")
    return {"legacy": True, "settings": settings, "paths": paths}, runner


def _remote_update(host: str, payload: dict[str, typing.Any], expected: typing.Any = None) -> str:
    try:
        snapshot, runner = _remote_snapshot(host)
    except _RemoteNotSent as error:
        raise _unsent_remote_save() from error
    _check_expected(payload, expected, lambda key: snapshot["settings"].get(key, {}).get("saved"))
    action = payload.get("action")
    if action in ("set", "clear", "temporary", "temporary-value", "temporary-remove", "array-add", "array-remove"):
        key = config_screen.operation_text(payload, "key")
        if key not in config_settings.MUTABLE_KEY_DEFAULTS or snapshot["settings"].get(key, {"read_only": True}).get(
            "read_only"
        ):
            raise ValueError("このホストで変更できる設定を選んでください")
    if action in ("temporary-remove", "temporary-value") and not snapshot.get("temporary", {}).get("individual"):
        raise ValueError("この操作を設定画面から行うにはSSH先のatkを更新してください")
    update_payload: dict[str, typing.Any] | None = payload
    if not snapshot.get("legacy"):
        operation = "atk config update"
    else:
        if action != "set" or payload.get("key") in env_values.GEMINI_KEYS:
            raise ValueError("この操作を設定画面から行うにはSSH先のatkを更新してください")
        key, value = config_screen.operation_text(payload, "key"), config_screen.operation_text(payload, "value")
        # pyfltr: allow-comment 接続先のCLIが標準入力に対応しないため、cmd.exe・POSIXシェルの両方で引用が不要な1引数に限る。
        if action != "set" or key is None or value is None or not _LEGACY_TOKEN.fullmatch(value):
            raise ValueError("この値を設定画面から保存するにはSSH先のatkを更新してください")
        config_settings.validate_mutable_setting(key, value)
        operation = f"atk config set {key} {value}"
        update_payload = None
    try:
        result = runner(host, operation, update_payload)
    except _RemoteNotSent as error:
        raise _unsent_remote_save() from error
    except subprocess.TimeoutExpired as error:
        raise _unconfirmed_remote_save() from error
    # pyfltr: allow-comment SSHの255は相手の開始通知を失った切断でも返る。起動後は未送信と断定しない。
    if result.returncode == 255 or (runner is _ssh_unelevated and result.returncode in {124, 125}):
        raise _unconfirmed_remote_save()
    if result.returncode != 0:
        if (failure := _remote_failure(result.stderr)) is not None:
            raise WebInputError(failure[0], next_action=failure[1])
        raise ValueError("SSH先のatkが設定を保存できませんでした。SSH先で設定と値の書式を確認してください")

    return (result.stderr or b"").decode("utf-8", errors="replace")


def _remote_failure(stderr: bytes | None) -> tuple[str, str] | None:
    """SSH先のatkが標準エラーへ書いた`失敗:`と`次の操作:`の行を、画面へ出す理由と次の操作として返す。  pyfltr: allow-comment"""
    lines = iter((stderr or b"").decode("utf-8", errors="replace").splitlines())
    reason = next((line.removeprefix("失敗: ") for line in lines if line.startswith("失敗: ")), None)
    action = next((line.removeprefix("次の操作: ") for line in lines if line.startswith("次の操作: ")), None)
    if not reason or not action:
        return None
    return reason, action


def _unsent_remote_save() -> WebInputError:
    return WebInputError(
        "SSH先に接続できず、保存要求は送信されませんでした",
        next_action="接続先とSSHの接続を確認する",
    )


def _unconfirmed_remote_save() -> WebInputError:
    return WebInputError(
        "保存処理の結果を確認できません",
        next_action="設定画面を再読み込みし、SSH先の現在の値を確認する",
    )


def _request_host() -> str:
    host = quart.request.args.get("host", "")
    if host and host not in _remote_hosts():
        raise ValueError("このホストの設定のremote_hostsに登録したホストを選んでください")
    return host


class LocalSettings(config_screen.SettingsSnapshot):
    listen: dict[str, list[str | int]]


def register_settings_routes(app: quart.Quart, serve: ServeConfig) -> None:
    locks: dict[str, asyncio.Lock] = {}
    observations = retained.for_app(app)

    async def read_local(host: str) -> LocalSettings:
        async with locks.setdefault(host, asyncio.Lock()):
            # 利用枠の確認でclaudeやcodexを起動することがあり、終わりを待つと停止の上限を超える。  # pyfltr: allow-comment
            snapshot = await remote_reads.run(app, config_screen.settings_snapshot, storage_locations.process_home())
            listen: dict[str, list[str | int]] = {
                "serve_host": [serve.host, serve.host_source],
                "serve_port": [serve.port, serve.port_source],
                "serve_encrypted_transport": [str(serve.encrypted_transport).lower(), "atk config"],
            }
            return {**snapshot, "listen": listen}

    observations.register("local-settings", read_local, 30)

    async def read_remote(host: str) -> dict[str, typing.Any]:
        sample = observations.get("settings", host)
        # 前回の値がなければ、1回目の失敗から画面に示す。  # pyfltr: allow-comment
        level = logging.WARNING if sample.value is None else sessions_models.failure_level(sample.failures + 1)
        async with locks.setdefault(host, asyncio.Lock()):
            try:
                snapshot, _runner = await remote_reads.run(app, _remote_snapshot, host, read_only=True)
            except _RemoteNotSent as error:
                reason = (
                    "時間切れ"
                    if isinstance(error.__cause__, (TimeoutError, subprocess.TimeoutExpired)) or not error.__cause__
                    else "失敗"
                )
                logging.getLogger(__name__).log(level, "%s: SSH接続の準備で%s", host, reason)
                raise
            except subprocess.TimeoutExpired as error:
                command = error.cmd if isinstance(error.cmd, list) else []
                stage = "OS判定" if "uname -s" in command else "設定取得"
                if "--emit-request" in command:
                    stage = "非昇格要求の準備"
                elif "--interpret-result" in command:
                    stage = "非昇格の結果受信"
                logging.getLogger(__name__).log(level, "%s: %sで時間切れ（%.1f秒）", host, stage, error.timeout)
                raise
            except _ReadOnlyUnsupported:
                raise
            except Exception as error:
                logging.getLogger(__name__).log(level, "%s: 設定の取得に失敗: %s", host, error)
                raise
            snapshot["fetched_at"] = datetime.datetime.now().astimezone().isoformat()
            return snapshot

    observations.register("settings", read_remote, 60, lambda: _remote_hosts())

    def with_host_status(snapshot: Mapping[str, typing.Any], hosts: tuple[str, ...], **status: str) -> quart.Response:
        errors = {
            name: _read_failure_reason(error)
            for name in hosts
            if (error := observations.get("settings", name).shown_error) is not None
        }
        return json_no_store({**snapshot, **status, "hosts": hosts, "automatic_errors": errors})

    def select_remote(host: str, hosts: tuple[str, ...]) -> quart.Response:
        sample = observations.get("settings", host)
        if isinstance(sample.shown_error, _ReadOnlyUnsupported):
            state = "legacy"
        elif sample.shown_error is not None:
            state = "error"
        else:
            state = "pending" if sample.value is None else "ready"
        if quart.request.args.get("selection") == "1":
            return with_host_status(sample.value or {}, hosts, settings_state=state)
        if sample.value is None:
            response = json_no_store(
                {"error": _read_failure_reason(sample.shown_error) if sample.shown_error else "設定を取得中です。"}
            )
            response.status_code = 503
            return response
        return with_host_status(sample.value, hosts, settings_state=state)

    async def refresh_catalogs(_host: str) -> dict[str, typing.Any]:
        await remote_reads.run(app, config_stage_models.refresh_model_catalogs)
        return {}

    observations.register("catalog", refresh_catalogs, 60)

    @app.get("/settings")
    async def settings_index() -> quart.Response:
        return no_store(
            render_index(app.config["PLANS_CONTEXT"], safe_base_path(quart.request.root_path), "settings"),
            "text/html; charset=utf-8",
        )

    @app.post("/api/settings/refresh")
    async def settings_refresh() -> quart.Response:
        host = await read_thread.run(_request_host)
        if host:
            sample = observations.get("settings", host)
            if sample.shown_error is not None:
                sample.error = None
                observations.request("settings", host, invalidate=True)
                return json_no_store({"requested": True})
        observations.request("settings", host or None)
        return json_no_store({"requested": True})

    @app.get("/api/settings")
    async def settings_get() -> quart.Response:
        try:
            host = await read_thread.run(_request_host)
            hosts = await read_thread.run(_remote_hosts)
            if host:
                return select_remote(host, hosts)
            snapshot = await observations.local("local-settings")
            return with_host_status(snapshot, hosts)
        except (ValueError, TypeError, OSError, subprocess.TimeoutExpired) as error:
            message = error if isinstance(error, ValueError) else ValueError("設定を読み込めませんでした")
            raise web_input_error_from(message, next_action="ホストの設定とSSHの接続を確認する") from error

    @app.post("/api/settings")
    async def settings_post() -> quart.Response:
        payload = await quart.request.get_json(silent=True)
        if not isinstance(payload, dict):
            raise WebInputError("JSONオブジェクトを指定してください", next_action="画面から値を入力して保存する")
        if payload.get("action") == "reset-reissue" or payload.get("key") in config_settings.RETIRED_RESET_KEYS:
            raise WebInputError("撤去済みのリセット設定は変更できません", next_action="設定画面の他の項目を変更する")
        if payload.get("action") in ("temporary", "temporary-value", "temporary-remove"):
            key = payload.get("key")
            if not isinstance(key, str) or not config_screen.temporary_key_available(key):
                raise WebInputError("一時指定の対象外です", next_action="一覧から一時指定できる項目を選ぶ")
        elif payload.get("action") != "account-setting" and payload.get("key") in config_settings.ACCOUNT_SETTING_ENGINE:
            raise WebInputError("アカウントの指定が必要です", next_action="設定画面の「利用枠」で対象のアカウントを選ぶ")
        expected = payload.pop("expected", None)
        warnings: list[str] = []
        try:
            host = await read_thread.run(_request_host)
            async with locks.setdefault(host, asyncio.Lock()):
                if host:
                    # 失敗時も遠隔で変更が行われたか分からないため、保存前の値を再利用しない。 pyfltr: allow-comment
                    try:
                        warnings.append(await asyncio.to_thread(_remote_update, host, payload, expected) or "")
                    finally:
                        observations.request("settings", host, invalidate=True)
                        observations.request("usage", host, invalidate=True)
                else:
                    await read_thread.run(_check_expected, payload, expected, _local_saved_value)
                    # 保存は済んでいて優先元は行の注記が示すため、保存の失敗と同じ警告にしない。 pyfltr: allow-comment
                    with (
                        outcome.recording_stderr_warnings(warnings.append),
                        contextlib.suppress(config_defaults.SettingOverriddenError),
                    ):
                        await asyncio.to_thread(config_screen.update_settings, payload)
        except _SettingConflict as error:
            response = json_no_store(
                {"error": str(error), "next_action": "最新の値を確かめ、入力した値で上書きするならもう一度保存する"}
            )
            response.status_code = 409
            return response
        except (ValueError, TypeError, OSError, subprocess.TimeoutExpired) as error:
            raise web_input_error_from(error, next_action="説明で受理される値を確認し、入力を直して保存する") from error
        if not host:
            observations.request("local-settings", invalidate=True)
            observations.request("budget")
            observations.request("local-usage", invalidate=True)
        if payload.get("key") in config_settings.PAYG_BUDGET_KEYS:
            # 同じアカウント名の端末は1つの値を共有するため、保存した端末以外の値も読み直す。 pyfltr: allow-comment
            for name in await read_thread.run(_remote_hosts):
                observations.request("settings", name, invalidate=True)
                observations.request("usage", name, invalidate=True)
        if not host and payload.get("key") == "remote_hosts":
            await observations.replace_hosts(await read_thread.run(_remote_hosts))
        key, value = payload.get("key"), payload.get("value")
        if (
            payload.get("action") == "set"
            and isinstance(key, str)
            and isinstance(value, str)
            and (public := env_values.public(key, value)) != value
        ):
            # 画面が読み直す前に示す値にも、秘匿値を残さない。 pyfltr: allow-comment
            return json_no_store({"saved": True, "public_value": public})
        if key in usage_settings.STAGE_MODEL_KEYS:
            prefix = f"{outcome.WARNING_PREFIX}{key} の "
            notes = [line for text in warnings for line in text.splitlines() if line.startswith(prefix)]
            if notes:
                return json_no_store({"saved": True, "warning": " ".join(notes)})
        return json_no_store({"saved": True})


def _local_saved_value(key: str) -> str | None:
    return config_screen.saved_setting_value(key) if key in config_settings.MUTABLE_KEY_DEFAULTS else None
