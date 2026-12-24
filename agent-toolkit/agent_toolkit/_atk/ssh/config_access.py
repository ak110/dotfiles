"""SSH先のatkの設定の取得と操作。設定画面、従量課金の共有、WIの所有の照合が同じ経路を使う。  pyfltr: allow-comment"""

import base64
import json
import logging
import math
import re
import subprocess
import time
import typing

from agent_toolkit._atk import config, config_screen, config_settings, git_sync
from agent_toolkit._atk.ssh import ssh_mux, ssh_transport
from agent_toolkit._atk.ssh.remote import SSH_CREATIONFLAGS, SSH_SESSION_OPTIONS
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._common import network_failures, network_retry, usage_settings
from agent_toolkit._common.process_tree import run_with_timeout
lazy from agent_toolkit._atk.loop_state import service as _loop_service


def remote_hosts() -> tuple[str, ...]:
    return config.parse_remote_hosts(config.resolve_mutable_setting("remote_hosts"))


def setting_timeout(operation: str, payload: dict[str, typing.Any] | None) -> int:
    if operation == "atk config update" and payload is not None:
        action, key = payload.get("action"), payload.get("key")
        writes_shared = (
            action in ("set", "clear", "array-add", "array-remove")
            and isinstance(key, str)
            and key in config_settings.SHARED_SETTING_KEYS
        )
        if action in ("set", "clear") and key == config_settings.PROCESS_LOOP_SERVICE_SETTING:
            # 保存の前にサービスをそろえ、失敗時は戻し終えるため、その上限に応答の余裕を足して待つ。  # pyfltr: allow-comment
            return int(_loop_service.SAVE_SECONDS) + 60
        if action in ("set", "temporary", "temporary-value") and key in usage_settings.STAGE_MODEL_KEYS:
            return (int(git_sync.LOCK_WAIT_TIMEOUT_SECONDS + git_sync.LOCK_HOLD_TIMEOUT_SECONDS) if writes_shared else 0) + 100
        if action in ("repo", "reset-reissue") or writes_shared:
            return int(git_sync.LOCK_WAIT_TIMEOUT_SECONDS + git_sync.LOCK_HOLD_TIMEOUT_SECONDS) + 20
    return 100 if operation.startswith("atk config snapshot --read-only") else 20


class RemoteNotSent(WebInputError):
    pass


def _settings_control_path(host: str, timeout: float) -> str | None:
    try:
        return ssh_transport.control_path(host, timeout)
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
        raise RemoteNotSent("SSH先に接続できません", next_action="接続先とSSHの接続を確認する") from error


def run_posix(
    host: str, operation: str, payload: dict[str, typing.Any] | None = None, *, timeout: int | None = None
) -> subprocess.CompletedProcess[bytes]:
    # pyfltr: allow-comment Windowsのcmd.exeとPOSIXシェルで同じコマンドを使えるように、自由入力は標準入力で渡す。
    timeout = setting_timeout(operation, payload) if timeout is None else timeout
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
            except RemoteNotSent as error:
                if retry and isinstance(failure := error.__cause__, subprocess.CalledProcessError):
                    return subprocess.CompletedProcess(failure.cmd, failure.returncode, b"", failure.stderr)
                raise
            if socket is not None or ssh_transport.enabled():
                remaining -= time.monotonic() - start
            if remaining <= 0:
                raise RemoteNotSent("SSH先への接続が時間内に完了しませんでした", next_action="接続先とSSHの接続を確認する")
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


def run_unelevated(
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
    timeout = setting_timeout(operation, payload) if timeout is None else timeout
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


type ConfigRunner = typing.Callable[[str, str, dict[str, typing.Any] | None], subprocess.CompletedProcess[bytes]]


LEGACY_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_,./:@+-]*")
_SETTING_KEY = re.compile(r"[a-z][a-z0-9_]*")
_PATH_KEYS = {"config_dir", "state_dir", "data_dir", "private_notes"}


class ReadOnlyUnsupported(Exception):
    pass


def is_posix_host(host: str) -> bool:
    """SSH先がPOSIXシェルのホストか。Windowsなど判別できないホストは非昇格で操作する。  pyfltr: allow-comment"""
    platform = run_posix(host, "uname -s")
    if platform.returncode == 255:
        raise WebInputError("SSH先に接続できません", next_action="接続先とSSHの接続を確認する")
    return platform.returncode == 0 and platform.stdout.strip() in {b"Linux", b"Darwin", b"FreeBSD", b"OpenBSD", b"NetBSD"}


def run_remote_atk(host: str, operation: str, *, timeout: int) -> subprocess.CompletedProcess[bytes]:
    """SSH先でatkの操作を実行する。Windowsでは昇格したSSHのセッションで書かず、非昇格で実行する。  pyfltr: allow-comment"""
    runner = run_posix if is_posix_host(host) else run_unelevated
    return runner(host, operation, None, timeout=timeout)


def wallet_rpc(host: str, payload: dict[str, typing.Any]) -> dict[str, typing.Any]:
    if host not in remote_hosts():
        raise ValueError("共有財布の接続先が登録されていない")
    runner = run_posix if is_posix_host(host) else run_unelevated
    result = runner(host, "atk config update --wallet-rpc", payload, timeout=90)
    if result.returncode or not isinstance(response := json.loads(result.stdout), dict):
        raise ValueError("共有財布の応答を確認できない")
    return response


def remote_snapshot(
    host: str, *, read_only: bool = False, observe_usage: bool = False
) -> tuple[dict[str, typing.Any], ConfigRunner]:
    # pyfltr: allow-comment 接続先のsnapshot・showが旧設定を移行して書き込む実装の場合があるため、OSを判別してから実行する。
    runner: ConfigRunner = run_posix if is_posix_host(host) else run_unelevated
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
    if runner is run_unelevated and result.returncode == 125:
        raise ValueError("非昇格の設定取得に失敗しました。SSH先でユーザーがログオンしているかを確認してください")
    if result.returncode == 124:
        stage = "非昇格の設定取得" if runner is run_unelevated else "設定取得"
        level = logging.INFO if read_only else logging.WARNING
        logging.getLogger(__name__).log(level, "%s: %sで時間切れ（終了124）", host, stage)
    if result.returncode != 2:
        raise ValueError("SSH先で設定を取得できません。接続とSSH先のatkの起動を確認してください")

    if read_only:
        capability = runner(host, "atk config snapshot --help", None)
        if capability.returncode == 2 or (capability.returncode == 0 and b"--read-only" not in capability.stdout):
            raise ReadOnlyUnsupported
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
            "read_only": not known or key == "repositories" or not LEGACY_TOKEN.fullmatch(value),
        }
    if not settings:
        raise ValueError("SSH先の設定を解釈できません。SSH先のatkのバージョンを確認してください")
    return {"legacy": True, "settings": settings, "paths": paths}, runner
