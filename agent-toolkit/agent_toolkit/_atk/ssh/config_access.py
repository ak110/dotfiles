import base64
import json
import logging
import math
import re
import subprocess
import time
import typing

from agent_toolkit._atk import config, config_descriptions, config_screen, config_settings, git_sync
from agent_toolkit._atk.ssh import ssh_mux, ssh_transport
from agent_toolkit._atk.ssh.remote import SSH_CREATIONFLAGS, SSH_SESSION_OPTIONS, stderr_excerpt
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._common import network_failures, network_retry, usage_settings
from agent_toolkit._common.next_action import ActionableError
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
        loglevel=logging.INFO,
    )


_REMOTE_STDERR = b"ATK_REMOTE_STDERR:"
_DIAGNOSTIC_PREFIX = "ssh-unelevated: "
_NOT_LOGGED_ON = "対話ログオンしていない"


def _restore_remote_stderr(result: subprocess.CompletedProcess[bytes]) -> subprocess.CompletedProcess[bytes]:
    output, marker, encoded = (result.stdout or b"").rpartition(_REMOTE_STDERR)
    if not marker:
        return result
    remote = base64.b64decode(encoded.strip())
    return subprocess.CompletedProcess(result.args, result.returncode, output, remote + (result.stderr or b""))


def remote_failure(stderr: bytes | None) -> tuple[str, str] | None:
    lines = iter((stderr or b"").decode("utf-8", errors="replace").splitlines())
    reason = next((line.removeprefix("失敗: ") for line in lines if line.startswith("失敗: ")), None)
    action = next((line.removeprefix("次の操作: ") for line in lines if line.startswith("次の操作: ")), None)
    if not reason or not action:
        return None
    return reason, action


def known_failure_reason(result: subprocess.CompletedProcess[bytes]) -> str | None:
    """予定タスクの中で書いた診断は、標準エラーでなく標準出力に入って戻る（`pytools/ssh_unelevated/runner.ps1`）。
    pyfltr: allow-comment(連動先)
    """
    if (failure := remote_failure(result.stderr)) is not None:
        return f"{failure[0]}。次の操作: {failure[1]}"
    lines = b"\n".join((result.stdout or b"", result.stderr or b"")).decode("utf-8", errors="replace").splitlines()
    diagnostics = [line.removeprefix(_DIAGNOSTIC_PREFIX) for line in lines if line.startswith(_DIAGNOSTIC_PREFIX)]
    if any(_NOT_LOGGED_ON in line for line in diagnostics):
        return "SSH先でユーザーがログオンしていません。SSH先のWindowsへログオンしてください"
    return " ".join(diagnostics) or None


def failure_reason(result: subprocess.CompletedProcess[bytes]) -> str:
    if (known := known_failure_reason(result)) is not None:
        return known
    return f"接続とSSH先のatkの起動を確認してください（終了コード{result.returncode}、{stderr_excerpt(result.stderr or b'')}）"


def run_unelevated(
    host: str, operation: str, payload: dict[str, typing.Any] | None = None, *, timeout: int | None = None
) -> subprocess.CompletedProcess[bytes]:
    arguments = ", ".join("'" + arg.replace("'", "''") + "'" for arg in operation.removeprefix("atk ").split())
    script = "$env:PYTHONIOENCODING = 'utf-8'\n$global:LASTEXITCODE = 1\n"
    script += f"$atkArgs = @({arguments})\n"
    # 出力は標準エラーも含めて1つのファイルで戻るため、`atk`の標準エラーは分けて末尾へ付ける。
    # pyfltr: allow-comment(判断の理由)
    script += "$errorLines = New-Object Collections.Generic.List[string]\ntry {\n"
    if payload is not None:
        encoded = base64.b64encode(json.dumps(payload).encode("ascii")).decode("ascii")
        script += f"$packet = [Text.Encoding]::ASCII.GetString([Convert]::FromBase64String('{encoded}'))\n"
        script += "$packet | "
    script += "& atk @atkArgs 2>&1 | ForEach-Object {\n"
    script += "  if ($_ -is [Management.Automation.ErrorRecord]) { $errorLines.Add($_.Exception.Message) } else { $_ }\n"
    script += "}\n} catch { $errorLines.Add([string]$_) }\n"
    script += "if ($errorLines.Count -gt 0) {\n"
    script += '  $bytes = [Text.Encoding]::UTF8.GetBytes(($errorLines -join "`n") + "`n")\n'
    script += f"  '{_REMOTE_STDERR.decode()}' + [Convert]::ToBase64String($bytes)\n}}\n"
    script += "exit $global:LASTEXITCODE\n"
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
        return _restore_remote_stderr(_run_setting_attempts(host, operation, payload, timeout, launch))
    except FileNotFoundError as error:
        raise ValueError("SSH先の設定を非昇格で操作するため、このホストにssh-unelevatedを導入してください") from error


_UNELEVATED_LOCAL_TIMEOUT = 30


def _ssh_unelevated_multiplexed(
    host: str, socket: str, script: str, remaining: float, *, retry: bool
) -> subprocess.CompletedProcess[bytes] | None:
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


_posix_hosts: dict[str, bool] = {}


def is_posix_host(host: str) -> bool:
    platform = run_posix(host, "uname -s")
    if platform.returncode == 255:
        raise WebInputError(
            "SSH先に接続できません", next_action="接続先とSSHの接続を確認する"
        ) from subprocess.CalledProcessError(platform.returncode, platform.args, stderr=platform.stderr)
    return platform.returncode == 0 and platform.stdout.strip() in {b"Linux", b"Darwin", b"FreeBSD", b"OpenBSD", b"NetBSD"}


def _run_on_host(
    host: str, operation: str, payload: dict[str, typing.Any] | None, **options: int
) -> tuple[subprocess.CompletedProcess[bytes], ConfigRunner]:
    """接続の失敗とWindowsの応答は`uname -s`の終了コードで区別できず、接続先のOSも変わりうるため、操作が成功した判定だけを覚える。
    pyfltr: allow-comment(判断の理由)
    """
    posix = _posix_hosts.get(host)
    succeeded = False
    try:
        if posix is None:
            posix = is_posix_host(host)
        runner = run_posix if posix else run_unelevated
        result = runner(host, operation, payload, **options)
        succeeded = result.returncode == 0
        return result, runner
    finally:
        if succeeded and posix is not None:
            _posix_hosts[host] = posix
        else:
            _posix_hosts.pop(host, None)


def run_remote_atk(host: str, operation: str, *, timeout: int) -> subprocess.CompletedProcess[bytes]:
    return _run_on_host(host, operation, None, timeout=timeout)[0]


def wallet_rpc(host: str, payload: dict[str, typing.Any]) -> dict[str, typing.Any]:
    if host not in remote_hosts():
        raise ValueError("共有財布の接続先が登録されていない")
    result, _runner = _run_on_host(host, "atk config update --wallet-rpc", payload, timeout=90)
    if result.returncode:
        raise ValueError(f"共有財布の応答を確認できない（{failure_reason(result)}）")
    if not isinstance(response := json.loads(result.stdout), dict):
        raise ValueError("共有財布の応答を確認できない")
    return response


def remote_snapshot(
    host: str, *, read_only: bool = False, observe_usage: bool = False
) -> tuple[dict[str, typing.Any], ConfigRunner]:
    operation = "atk config snapshot --read-only" if read_only else "atk config snapshot"
    if observe_usage and read_only:
        operation += " --observe-usage"
    result, runner = _run_on_host(host, operation, None)
    if result.returncode == 0:
        snapshot = json.loads(result.stdout)
        if not isinstance(snapshot, dict) or not isinstance(snapshot.get("settings"), dict):
            raise ActionableError("SSH先の設定一覧を解釈できません", next_action="SSH先のatkを更新する")
        for key, item in snapshot["settings"].items():
            if not isinstance(item, dict):
                raise ActionableError("SSH先の設定一覧を解釈できません", next_action="SSH先のatkを更新する")
            if item.get("temporary") and not config_screen.temporary_key_available(key):
                item["temporary"] = False
            if key not in config_settings.MUTABLE_KEY_DEFAULTS:
                item["read_only"] = True
        return snapshot, runner
    if runner is run_unelevated and result.returncode == 125:
        raise ValueError(f"非昇格の設定取得に失敗しました。{failure_reason(result)}")
    if result.returncode == 124:
        stage = "非昇格の設定取得" if runner is run_unelevated else "設定取得"
        if not read_only:
            logging.getLogger(__name__).warning("%s: %sで時間切れ（終了124）", host, stage)
        raise ValueError(f"{stage}が時間内に終わりませんでした。SSH先の負荷と接続を確認してください")
    if result.returncode != 2:
        raise ValueError(f"SSH先で設定を取得できません。{failure_reason(result)}")

    if read_only:
        capability = runner(host, "atk config snapshot --help", None)
        if capability.returncode == 2 or (capability.returncode == 0 and b"--read-only" not in capability.stdout):
            raise ReadOnlyUnsupported from ValueError("SSH先のatkが`--read-only`に対応していません")
        raise ValueError(f"SSH先の読み取り専用の設定取得に失敗しました。{failure_reason(result)}")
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
            "description": config_descriptions.setting_description(key) if known else "",
            "format": config_descriptions.setting_format(key) if known else "",
            "choices": config_settings.SETTING_CHOICES.get(key),
            "read_only": not known or key == "repositories" or not LEGACY_TOKEN.fullmatch(value),
        }
    if not settings:
        raise ValueError("SSH先の設定を解釈できません。SSH先のatkのバージョンを確認してください")
    return {"legacy": True, "settings": settings, "paths": paths}, runner
