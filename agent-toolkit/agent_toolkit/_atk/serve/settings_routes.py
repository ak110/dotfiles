import asyncio
import base64
import contextlib
import datetime
import json
import math
import re
import subprocess
import time
import typing

import quart

from agent_toolkit._atk import (
    config,
    config_defaults,
    config_screen,
    config_settings,
    config_stage_models,
    git_sync,
    usage_refresh,
)
from agent_toolkit._atk.serve import remote_reads, ssh_mux, ssh_transport
from agent_toolkit._atk.serve.config import ServeConfig
from agent_toolkit._atk.serve.remote import SSH_CREATIONFLAGS, SSH_SESSION_OPTIONS
from agent_toolkit._atk.serve.shell_routes import json_no_store, no_store, render_index, safe_base_path
from agent_toolkit._atk.wi.web_input import WebInputError, web_input_error_from
from agent_toolkit._common import network_failures, network_retry, storage_locations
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
        if action in ("engine-order", "repo", "reset-reissue") or writes_shared:
            return int(git_sync.LOCK_WAIT_TIMEOUT_SECONDS + git_sync.LOCK_HOLD_TIMEOUT_SECONDS) + 20
    if operation.endswith(" --observe-model-catalog"):
        return 60
    return 100 if operation.endswith(" --observe-usage") else 20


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


def _remote_update(host: str, payload: dict[str, typing.Any], expected: typing.Any = None) -> None:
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
        if action != "set":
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


def _remote_failure(stderr: bytes | None) -> tuple[str, str] | None:
    """SSH先のatkが標準エラーへ書いた`失敗:`と`次の操作:`の行を、画面へ出す理由と次の操作として返す。  pyfltr: allow-comment"""
    lines = (stderr or b"").decode("utf-8", errors="replace").splitlines()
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


def register_settings_routes(app: quart.Quart, serve: ServeConfig) -> None:
    locks: dict[str, asyncio.Lock] = {}
    snapshots: dict[str, dict[str, typing.Any]] = {}

    unsupported: set[str] = set()
    errors: dict[str, str] = {}

    catalog_pending: set[str] = set()
    catalog_next_attempt: dict[str, float] = {}

    async def refresh_remote_catalog(host: str, runner: _ConfigRunner) -> None:
        try:
            result = await remote_reads.run(app, runner, host, "atk config snapshot --read-only --observe-model-catalog", None)
            if result.returncode == 0:
                data = json.loads(result.stdout)
                candidates = data.get("model_candidates") if isinstance(data, dict) else None
                if isinstance(candidates, dict) and (snapshot := snapshots.get(host)) is not None and host not in errors:
                    snapshot["model_candidates"] = candidates
        except ValueError, TypeError, OSError, subprocess.TimeoutExpired:
            # 候補の取得失敗は、そのホストの設定を表示できるかとは別に扱う。  # pyfltr: allow-comment
            pass
        finally:
            catalog_next_attempt[host] = time.monotonic() + 60
            catalog_pending.discard(host)

    def remember_snapshot(host: str, snapshot: dict[str, typing.Any], runner: _ConfigRunner) -> None:
        snapshot["fetched_at"] = datetime.datetime.now(datetime.UTC).isoformat()
        snapshots[host] = snapshot
        errors.pop(host, None)
        engines = snapshot.get("model_candidate_engines")
        candidates = snapshot.get("model_candidates")
        if (
            isinstance(engines, list)
            and isinstance(candidates, dict)
            and any(engine not in candidates for engine in engines)
            and host not in catalog_pending
            and time.monotonic() >= catalog_next_attempt.get(host, 0.0)
        ):
            catalog_pending.add(host)
            app.add_background_task(refresh_remote_catalog, host, runner)

    def with_host_status(snapshot: dict[str, typing.Any], hosts: tuple[str, ...], **status: str) -> quart.Response:
        return json_no_store(
            {
                **snapshot,
                **status,
                "hosts": hosts,
                "automatic_errors": {key: errors[key] for key in hosts if key in errors},
            }
        )

    async def read_remote(host: str, observe_usage: bool) -> None:
        async with locks.setdefault(host, asyncio.Lock()):
            try:
                if observe_usage:
                    snapshot, runner = await remote_reads.run(app, _remote_snapshot, host, read_only=True, observe_usage=True)
                else:
                    snapshot, runner = await remote_reads.run(app, _remote_snapshot, host, read_only=True)
            except remote_reads.Stopped:
                return
            except _ReadOnlyUnsupported:
                unsupported.add(host)
                errors.pop(host, None)
            except (ValueError, TypeError, OSError, subprocess.TimeoutExpired, WebInputError) as error:
                errors[host] = _read_failure_reason(error)
            else:
                unsupported.discard(host)
                remember_snapshot(host, snapshot, runner)

    pending: dict[str, asyncio.Task[None]] = {}

    def start_remote(host: str, *, observe_usage: bool = False) -> asyncio.Task[None]:
        task = pending.get(host)
        if task is None:
            task = asyncio.create_task(read_remote(host, observe_usage))
            pending[host] = task
            task.add_done_callback(lambda _: pending.pop(host, None))
        return task

    async def refresh_remote(host: str, *, observe_usage: bool = False) -> None:
        await asyncio.shield(start_remote(host, observe_usage=observe_usage))

    async def select_remote(host: str, hosts: tuple[str, ...]) -> quart.Response:
        args = quart.request.args
        task = pending.get(host)
        current = snapshots.get(host)
        waiting = args.get("wait") == "1"
        retry = args.get("retry") == "1"
        if task is None and not waiting:
            known = host in unsupported or host in errors
            if retry or (not known and (current is None or current["fetched_at"] == args.get("after"))):
                task = start_remote(host)
        if task is not None and waiting:
            await asyncio.shield(task)
        state = (
            "pending"
            if task is not None and not task.done()
            else "legacy"
            if host in unsupported
            else "error"
            if host in errors or host not in snapshots
            else "ready"
        )
        return with_host_status(snapshots.get(host, {}), hosts, settings_state=state)

    async def refresh_remotes() -> None:
        shutdown = typing.cast(asyncio.Event, app.shutdown_event)
        while not shutdown.is_set():
            try:
                hosts = await asyncio.to_thread(_remote_hosts)
            except ValueError, OSError:
                app.logger.warning("自動更新の対象ホストを取得できません")
            else:
                await asyncio.gather(*(refresh_remote(host) for host in hosts if host not in unsupported))
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(shutdown.wait(), 60)

    background_started = False
    next_catalog_refresh = 0.0
    catalog_refreshing = False

    async def refresh_catalogs() -> None:
        nonlocal catalog_refreshing
        try:
            await asyncio.to_thread(config_stage_models.refresh_model_catalogs)
        finally:
            catalog_refreshing = False

    def start_catalog_refresh() -> None:
        nonlocal next_catalog_refresh, catalog_refreshing
        now = time.monotonic()
        if not catalog_refreshing and now >= next_catalog_refresh:
            next_catalog_refresh = now + 60
            catalog_refreshing = True
            app.add_background_task(refresh_catalogs)

    def start_refresh() -> None:
        nonlocal background_started
        if not background_started:
            background_started = True
            app.add_background_task(refresh_remotes)

    @app.get("/settings")
    async def settings_index() -> quart.Response:
        start_refresh()
        start_catalog_refresh()
        return no_store(
            render_index(app.config["PLANS_CONTEXT"], safe_base_path(quart.request.root_path), "settings"),
            "text/html; charset=utf-8",
        )

    @app.post("/api/settings/prepare")
    async def settings_prepare() -> quart.Response:
        start_refresh()
        return json_no_store({})

    @app.get("/api/settings")
    async def settings_get() -> quart.Response:
        try:
            host = await asyncio.to_thread(_request_host)
            if host and quart.request.args.get("selection") == "1":
                hosts = await asyncio.to_thread(_remote_hosts)
                return await select_remote(host, hosts)
            background = quart.request.args.get("background") == "1"
            observe_usage = background and quart.request.args.get("observe_usage") == "1"
            if observe_usage and not host:
                await asyncio.to_thread(usage_refresh.refresh_for_display)
            if observe_usage and host and snapshots.get(host, {}).get("can_observe_usage"):
                await refresh_remote(host, observe_usage=True)
            elif background and quart.request.args.get("retry") == "1":
                hosts = (host,) if host else await asyncio.to_thread(_remote_hosts)
                if not host:
                    hosts = tuple(name for name in hosts if name in errors)
                await asyncio.gather(*(refresh_remote(name) for name in hosts if name not in unsupported))
            if background and host:
                current = snapshots.get(host)
                if current is None or host in errors:
                    response = json_no_store({"error": errors.get(host, "設定を取得できません。")})
                    response.status_code = 503
                    return response
                hosts = await asyncio.to_thread(_remote_hosts)
                return with_host_status(current, hosts)
            if host and quart.request.args.get("cached") == "1" and host in snapshots:
                hosts = await asyncio.to_thread(_remote_hosts)
                cached = snapshots.get(host)
                if cached is not None and host in hosts:
                    return json_no_store({**cached, "cached": True, "hosts": hosts})
            async with locks.setdefault(host, asyncio.Lock()):
                if host:
                    snapshot, runner = await asyncio.to_thread(_remote_snapshot, host, read_only=True)
                    remember_snapshot(host, snapshot, runner)
                else:
                    start_catalog_refresh()
                    snapshot = await asyncio.to_thread(config_screen.settings_snapshot, storage_locations.process_home())
                    snapshot["listen"] = {
                        "serve_host": [serve.host, serve.host_source],
                        "serve_port": [serve.port, serve.port_source],
                        "serve_encrypted_transport": [str(serve.encrypted_transport).lower(), "atk config"],
                    }
                hosts = await asyncio.to_thread(_remote_hosts)
                return with_host_status(snapshot, hosts)
        except _ReadOnlyUnsupported as error:
            raise web_input_error_from(
                ValueError("SSH先のatkが旧バージョンです"), next_action="SSH先のatkを更新する"
            ) from error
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
            raise WebInputError(
                "アカウントごとの設定は設定画面から変更できません", next_action="利用枠画面の「アカウントの設定」で変更する"
            )
        expected = payload.pop("expected", None)
        try:
            host = await asyncio.to_thread(_request_host)
            async with locks.setdefault(host, asyncio.Lock()):
                if host:
                    # 失敗時も遠隔で変更が行われたか分からないため、保存前の値を再利用しない。 pyfltr: allow-comment
                    snapshots.pop(host, None)
                    await asyncio.to_thread(_remote_update, host, payload, expected)
                else:
                    await asyncio.to_thread(_check_expected, payload, expected, _local_saved_value)
                    # 保存は済んでいて優先元は行の注記が示すため、保存の失敗と同じ警告にしない。 pyfltr: allow-comment
                    with contextlib.suppress(config_defaults.SettingOverriddenError):
                        await asyncio.to_thread(config_screen.update_settings, payload)
        except _SettingConflict as error:
            response = json_no_store(
                {"error": str(error), "next_action": "最新の値を確かめ、入力した値で上書きするならもう一度保存する"}
            )
            response.status_code = 409
            return response
        except (ValueError, TypeError, OSError, subprocess.TimeoutExpired) as error:
            raise web_input_error_from(error, next_action="説明で受理される値を確認し、入力を直して保存する") from error
        return json_no_store({"saved": True})


def _local_saved_value(key: str) -> str | None:
    return config_screen.saved_setting_value(key) if key in config_settings.MUTABLE_KEY_DEFAULTS else None
