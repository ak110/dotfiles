import asyncio
import contextlib
import datetime
import logging
import subprocess
import typing
from collections.abc import Mapping

import quart

from agent_toolkit._atk import (
    config_defaults,
    config_screen,
    config_settings,
    config_stage_models,
    outcome,
)
from agent_toolkit._atk.serve import read_thread, remote_reads, retained, sessions_models
from agent_toolkit._atk.serve.config import ServeConfig
from agent_toolkit._atk.serve.shell_routes import json_no_store, no_store, render_index, safe_base_path
from agent_toolkit._atk.ssh import config_access
from agent_toolkit._atk.wi.web_input import WebInputError, web_input_error_from
from agent_toolkit._common import env_values, storage_locations, usage_settings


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


def _remote_update(host: str, payload: dict[str, typing.Any], expected: typing.Any = None) -> str:
    try:
        snapshot, runner = config_access.remote_snapshot(host)
    except config_access.RemoteNotSent as error:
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
        if action != "set" or key is None or value is None or not config_access.LEGACY_TOKEN.fullmatch(value):
            raise ValueError("この値を設定画面から保存するにはSSH先のatkを更新してください")
        config_settings.validate_mutable_setting(key, value)
        operation = f"atk config set {key} {value}"
        update_payload = None
    try:
        result = runner(host, operation, update_payload)
    except config_access.RemoteNotSent as error:
        raise _unsent_remote_save() from error
    except subprocess.TimeoutExpired as error:
        raise _unconfirmed_remote_save() from error
    # pyfltr: allow-comment SSHの255は相手の開始通知を失った切断でも返る。起動後は未送信と断定しない。
    if result.returncode == 255 or (runner is config_access.run_unelevated and result.returncode in {124, 125}):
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
    if host and host not in config_access.remote_hosts():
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
                snapshot, _runner = await remote_reads.run(app, config_access.remote_snapshot, host, read_only=True)
            except config_access.RemoteNotSent as error:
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
            except config_access.ReadOnlyUnsupported:
                raise
            except Exception as error:
                logging.getLogger(__name__).log(level, "%s: 設定の取得に失敗: %s", host, error)
                raise
            snapshot["fetched_at"] = datetime.datetime.now().astimezone().isoformat()
            return snapshot

    observations.register("settings", read_remote, 60, lambda: config_access.remote_hosts())

    def with_host_status(snapshot: Mapping[str, typing.Any], hosts: tuple[str, ...], **status: str) -> quart.Response:
        errors = {
            name: _read_failure_reason(error)
            for name in hosts
            if (error := observations.get("settings", name).shown_error) is not None
        }
        return json_no_store({**snapshot, **status, "hosts": hosts, "automatic_errors": errors})

    def select_remote(host: str, hosts: tuple[str, ...]) -> quart.Response:
        sample = observations.get("settings", host)
        if isinstance(sample.shown_error, config_access.ReadOnlyUnsupported):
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
            hosts = await read_thread.run(config_access.remote_hosts)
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
            for name in await read_thread.run(config_access.remote_hosts):
                observations.request("settings", name, invalidate=True)
                observations.request("usage", name, invalidate=True)
        if not host and payload.get("key") == "remote_hosts":
            await observations.replace_hosts(await read_thread.run(config_access.remote_hosts))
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
