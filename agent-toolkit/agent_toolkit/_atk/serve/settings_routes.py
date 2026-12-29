import asyncio
import contextlib
import datetime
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
from agent_toolkit._atk.serve import read_thread, remote_reads, retained
from agent_toolkit._atk.serve.shell_routes import (
    json_no_store,
    no_store,
    reason_without_cli_guidance,
    render_index,
    safe_base_path,
)
from agent_toolkit._atk.serve_config import ServeConfig
from agent_toolkit._atk.ssh import config_access
from agent_toolkit._atk.wi.web_input import WebInputError, web_input_error_from
from agent_toolkit._common import env_values, storage_locations, usage_settings
from agent_toolkit._common.next_action import GENERIC_ACTION, for_error


def _check_expected(payload: dict[str, typing.Any], expected: typing.Any, saved: typing.Callable[[str], typing.Any]) -> None:
    key = payload.get("key")
    if payload.get("action") not in ("set", "clear") or not isinstance(expected, str) or not isinstance(key, str):
        return
    config_screen.check_expected(expected, saved(key))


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
    temporary = snapshot.get("temporary", {})
    checked = action in config_screen.TEMPORARY_ACTIONS and (
        payload.keys() & {"expected", "expected_values", "expected_until", "expected_reserve_until"}
    )
    if (checked and not temporary.get("checked_updates")) or (
        action in ("temporary-remove", "temporary-value") and not temporary.get("individual")
    ):
        raise ValueError("この操作を設定画面から行うにはSSH先のatkを更新してください")
    update_payload: dict[str, typing.Any] | None = payload
    if not snapshot.get("legacy"):
        operation = "atk config update"
    else:
        if action != "set" or payload.get("key") in env_values.GEMINI_KEYS:
            raise ValueError("この操作を設定画面から行うにはSSH先のatkを更新してください")
        key, value = config_screen.operation_text(payload, "key"), config_screen.operation_text(payload, "value")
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
    if result.returncode == 255:
        raise _unconfirmed_remote_save()
    if runner is config_access.run_unelevated and result.returncode in {124, 125}:
        reason = config_access.known_failure_reason(result)
        raise _unconfirmed_remote_save(f"（{reason}）" if reason else "")
    if result.returncode != 0:
        if (failure := config_access.remote_failure(result.stderr)) is not None:
            if action in config_screen.TEMPORARY_ACTIONS and failure[1] == config_screen.temporary_conflict_action(action):
                raise config_screen.SettingConflict(failure[0], next_action=failure[1])
            if failure[1].startswith(GENERIC_ACTION):
                raise ValueError(failure[0])
            refused = WebInputError(failure[0], next_action=failure[1])
            # SSH先は失敗を文だけで返すため、送った値から決める。 pyfltr: allow-comment(外部制約)
            if action == "set" and config_stage_models.missing_engines(payload.get("key"), payload.get("value")):
                refused.code = config_stage_models.MissingCandidatesError.code
            raise refused
        raise ValueError("SSH先のatkが設定を保存できませんでした。SSH先で設定と値の書式を確認してください")

    return (result.stderr or b"").decode("utf-8", errors="replace")


def _unsent_remote_save() -> WebInputError:
    return WebInputError(
        "SSH先に接続できず、保存要求は送信されませんでした",
        next_action="接続先とSSHの接続を確認する",
    )


def _unconfirmed_remote_save(detail: str = "") -> WebInputError:
    return WebInputError(
        f"保存処理の結果を確認できません{detail}",
        next_action="設定画面を再読み込みし、SSH先の現在の値を確認する",
    )


def _request_host() -> str:
    host = quart.request.args.get("host", "")
    if host and host not in config_access.remote_hosts():
        raise WebInputError(
            "指定したホストはこのホストのremote_hostsに登録されていません",
            next_action="設定画面を再読み込みし、登録済みのホストを選び直す",
        )
    return host


class LocalSettings(config_screen.SettingsSnapshot):
    listen: dict[str, list[str | int]]


def register_settings_routes(
    app: quart.Quart, serve: ServeConfig, synchronize: typing.Callable[[], typing.Awaitable[object]] | None = None
) -> None:
    locks: dict[str, asyncio.Lock] = {}
    observations = retained.for_app(app)

    async def read_local(host: str) -> LocalSettings:
        async with locks.setdefault(host, asyncio.Lock()):
            # 画面を開いていない間も、変えた接続先へ合わせる。 pyfltr: allow-comment(判断の理由)
            await observations.follow_hosts("settings")
            # 利用枠の確認でclaudeやcodexを起動することがあり、終わりを待つと停止の上限を超える。
            # pyfltr: allow-comment(判断の理由)
            snapshot = await remote_reads.run(app, config_screen.settings_snapshot, storage_locations.process_home())
            listen: dict[str, list[str | int]] = {
                "serve_host": [serve.host, serve.host_source],
                "serve_port": [serve.port, serve.port_source],
                "serve_encrypted_transport": [str(serve.encrypted_transport).lower(), "atk config"],
            }
            return {**snapshot, "listen": listen}

    observations.register("local-settings", read_local, 30)

    async def read_remote(host: str) -> dict[str, typing.Any]:
        async with locks.setdefault(host, asyncio.Lock()):
            try:
                snapshot, _runner = await remote_reads.run(app, config_access.remote_snapshot, host, read_only=True)
            except subprocess.TimeoutExpired as error:
                command = error.cmd if isinstance(error.cmd, list) else []
                stage = "OS判定" if "uname -s" in command else "設定取得"
                if "--emit-request" in command:
                    stage = "非昇格要求の準備"
                elif "--interpret-result" in command:
                    stage = "非昇格の結果受信"
                error.add_note(stage)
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
        await observations.follow_hosts("settings")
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
            hosts = await observations.follow_hosts("settings")
            if host:
                return select_remote(host, hosts)
            snapshot = await observations.local("local-settings")
            return with_host_status(snapshot, hosts)
        except (ValueError, TypeError, OSError, subprocess.TimeoutExpired) as error:
            message = error if isinstance(error, ValueError) else ValueError("設定を読み込めませんでした")
            raise web_input_error_from(
                message, next_action=for_error(error, hint="ホストの設定とSSHの接続を確認する")
            ) from error

    async def read_again(shares_budget: bool) -> None:
        observations.request("local-settings", invalidate=True)
        observations.request("budget")
        observations.request("local-usage", invalidate=True)
        if shares_budget:
            for name in await read_thread.run(config_access.remote_hosts):
                observations.request("settings", name, invalidate=True)
                observations.request("usage", name, invalidate=True)

    async def read_synchronized_budget() -> None:
        assert synchronize is not None
        # 失敗した同期は裏でやり直す。 pyfltr: allow-comment(判断の理由)
        with contextlib.suppress(Exception):
            await synchronize()
        await read_again(True)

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
            raise WebInputError("アカウントの指定が必要です", next_action="設定画面の「接続・利用枠」で対象のアカウントを選ぶ")
        # 書き込みと同じ排他の中で照合する操作には、照合する値を残す。 pyfltr: allow-comment(判断の理由)
        checked_on_write = payload.get("key") == "account_settings" or payload.get("action") in config_screen.TEMPORARY_ACTIONS
        expected = payload.get("expected") if checked_on_write else payload.pop("expected", None)
        warnings: list[str] = []
        host = ""
        try:
            host = await read_thread.run(_request_host)
            async with locks.setdefault(host, asyncio.Lock()):
                if host:
                    try:
                        warnings.append(await asyncio.to_thread(_remote_update, host, payload, expected) or "")
                    finally:
                        observations.request("settings", host, invalidate=True)
                        observations.request("usage", host, invalidate=True)
                else:
                    await read_thread.run(_check_expected, payload, expected, _local_saved_value)
                    with (
                        outcome.recording_stderr_warnings(warnings.append),
                        contextlib.suppress(config_defaults.SettingOverriddenError),
                    ):
                        await asyncio.to_thread(config_screen.update_settings, payload)
        except config_screen.SettingConflict as error:
            if host and payload.get("action") in config_screen.TEMPORARY_ACTIONS:
                # 競合の再読込が取得中で終わると、別行で保存できた期限と入力が等しくなり、次の通知で入力を失う。
                # pyfltr: allow-comment(判断の理由)
                await observations.reread("settings", host)
            response = json_no_store({"error": str(error), "next_action": error.next_action})
            response.status_code = 409
            return response
        except (ValueError, TypeError, OSError, subprocess.TimeoutExpired) as error:
            if type(error) is ValueError and for_error(error).startswith(GENERIC_ACTION):
                # 理由の文だけでは直し方が分からない失敗には、原因の側が次の操作を持つ。 pyfltr: allow-comment(判断の理由)
                response = json_no_store({"error": reason_without_cli_guidance(str(error))})
                response.status_code = 400
                return response
            # ほかの型の例外は、画面とサーバーのバージョンの違いなどで、値の形が合わない時に起きる。
            # pyfltr: allow-comment(判断の理由)
            known = config_screen.RELOAD_ACTION if isinstance(error, (TypeError, ValueError)) else None
            raise web_input_error_from(error, next_action=for_error(error, known=known)) from error
        shares_budget = payload.get("key") in config_settings.PAYG_BUDGET_KEYS
        if host and shares_budget and synchronize is not None:
            # SSH先が共有の設定へ送った値は、同期するまでこのホストの設定に入らない。共有先が応答しない時も、済んだ保存の
            # 応答を待たせない。 pyfltr: allow-comment(判断の理由)
            app.add_background_task(read_synchronized_budget)
        elif not host or shares_budget:
            await read_again(shares_budget)
        if not host and payload.get("key") == "remote_hosts":
            await observations.follow_hosts("settings")
        key, value = payload.get("key"), payload.get("value")
        if payload.get("action") in ("set", "temporary", "temporary-value") and isinstance(key, str) and isinstance(value, str):
            public = env_values.public(key, value)
            if key in config_settings.PAYG_BUDGET_KEYS or key in config_settings.PAYG_ACCOUNT_KEYS:
                public = config_settings.normalize_setting(key, value)
            if public != value:
                return json_no_store({"saved": True, "public_value": public})
        if key in usage_settings.STAGE_MODEL_KEYS:
            prefix = f"{outcome.WARNING_PREFIX}{key} の "
            notes = [line for text in warnings for line in text.splitlines() if line.startswith(prefix)]
            if notes:
                return json_no_store({"saved": True, "warning": " ".join(notes)})
        return json_no_store({"saved": True})


def _local_saved_value(key: str) -> str | None:
    return config_screen.saved_setting_value(key) if key in config_settings.MUTABLE_KEY_DEFAULTS else None
