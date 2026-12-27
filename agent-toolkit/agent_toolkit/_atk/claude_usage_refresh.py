from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import subprocess
import time
from collections.abc import Callable, Mapping
from dataclasses import asdict
from typing import Any

from agent_toolkit._atk import claude_connection, usage_failures
from agent_toolkit._common import claude_connection as claude_settings
from agent_toolkit._common import (
    host_homes,
    json_lines,
    process_tree,
    runtime_environment,
    storage_locations,
    usage_observation,
    usage_settings,
)
from agent_toolkit._common.file_lock import acquire_lock, acquire_with_deadline, release_lock
lazy from agent_toolkit._atk import launch_refresh, usage_refresh

_CLAUDE_PROXY_ENV = ("https_proxy", "HTTPS_PROXY", "http_proxy", "HTTP_PROXY", "no_proxy", "NO_PROXY")
_CLAUDE_TRANSPORT_ENV = ("CLAUDE_CODE_CERT_STORE", "NODE_TLS_REJECT_UNAUTHORIZED")
_CLAUDE_PRIVATE_TRANSPORT_ENV = (
    "NODE_EXTRA_CA_CERTS",
    "CLAUDE_CODE_CLIENT_CERT",
    "CLAUDE_CODE_CLIENT_KEY",
    "CLAUDE_CODE_CLIENT_KEY_PASSPHRASE",
)
_CLAUDE_MAX_SHARED_AGE_SECONDS = 30
_CLAUDE_USAGE_TIMEOUT_SECONDS = 30
# 子を回収できない失敗は、時間切れで止めた後に起きる。 pyfltr: allow-comment(判断の理由)
TIMEOUT_ERRORS = (TimeoutError, subprocess.TimeoutExpired, process_tree.ReclaimError)


def _claude_identity(
    selected: claude_connection.Connection,
    environment: Mapping[str, str] | None,
) -> tuple[str, str, str, Mapping[str, str], str]:
    environment = claude_connection.connection_environment(os.environ if environment is None else environment, selected)
    settings = claude_settings.merge_settings(
        None, {}, None, isolate_auth=selected.kind != "inherit", isolation_keys=claude_connection.isolation_keys(selected)
    )
    auth = process_tree.run_with_timeout(
        ["claude", "--settings", settings, "auth", "status"],
        env=environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )
    if auth.returncode != 0:
        raise usage_failures.SignInError(
            f"auth statusが終了{auth.returncode}で失敗した。claude auth statusで認証状態を確認してください"
        )
    profile = json.loads(auth.stdout)
    if not isinstance(profile, dict) or not profile.get("email") or profile.get("loggedIn") is False:
        raise usage_failures.SignInError(
            "auth statusから認証済みアカウントを確認できない。claude auth statusで認証状態を確認してください"
        )
    identity = hashlib.sha256(
        json.dumps([profile.get("email"), profile.get("organization"), environment.get("CLAUDE_CONFIG_DIR")]).encode()
    ).hexdigest()
    contract = str(profile.get("subscriptionType") or f"unknown:{time.time()}")
    return identity, contract, settings, environment, claude_account_key(profile)


def claude_account_key(profile: Mapping[str, Any]) -> str:
    # 設定ディレクトリを含めず、別のホストの同じアカウントと同じ鍵にする。 pyfltr: allow-comment(判断の理由)
    return hashlib.sha256(
        json.dumps(["claude-account", profile.get("email"), profile.get("organization")]).encode()
    ).hexdigest()


def same_login(profile: Mapping[str, object]) -> bool:
    """`claude auth status`は1秒ほどかかり、起動を待たせるため、Claude Codeの設定ファイルで比べる。
    pyfltr: allow-comment(判断の理由)
    """
    environment = runtime_environment.environment()
    configured = environment.get(host_homes.CLAUDE_CONFIG_DIR_ENV)
    directory = host_homes.claude_config_dir(environment) if configured else storage_locations.home()
    try:
        login = json.loads((directory / ".claude.json").read_text(encoding="utf-8"))["oauthAccount"]
        email = login["emailAddress"]
    except OSError, ValueError, KeyError, TypeError:
        return False
    return bool(email) and profile.get("account_key") == claude_account_key({"email": email})


def refresh_claude_later() -> None:
    launch_refresh.refresh_later("claude", lambda: refresh_claude(claude_connection.observation_connection(), None))


def claude_account_matches(selected: claude_connection.Connection, environment: Mapping[str, str] | None) -> bool:
    identity, contract, _settings, _environment, _key = _claude_identity(selected, environment)
    profile = usage_settings.read_metadata("claude")
    previous_contract = str(profile.get("contract") or "")
    same_contract = previous_contract == contract or (
        previous_contract.startswith("unknown") and contract.startswith("unknown")
    )
    return profile.get("account") == identity and same_contract


def refresh_claude(
    selected: claude_connection.Connection,
    environment: Mapping[str, str] | None,
    *,
    force: bool = False,
) -> list[usage_observation.QuotaWindow]:
    if usage_refresh.refresh_disabled():
        return []
    requested_at = time.time()
    identity, contract, settings, environment, account_key = _claude_identity(selected, environment)
    usage_settings.record_metadata("claude", {"account": identity, "contract": contract, "account_key": account_key})
    proxy = [environment.get(name, "") for name in _CLAUDE_PROXY_ENV]
    if (
        selected.kind not in {"inherit", "subscription"}
        or contract.startswith("unknown:")
        or any(
            environment.get(name)
            for name in claude_settings.AUTH_ENV | {"CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_OAUTH_REFRESH_TOKEN"}
        )
        or any("@" in value for value in proxy)
        or any(environment.get(name) for name in _CLAUDE_PRIVATE_TRANSPORT_ENV)
    ):
        return _request_claude_usage(settings, environment, identity, contract)
    context = [
        identity,
        contract,
        str(host_homes.claude_config_dir(environment)),
        storage_locations.environment_directory("HOME", environment),
        storage_locations.environment_directory("USERPROFILE", environment),
        shutil.which("claude", path=environment.get("PATH")),
        settings,
        proxy,
        [environment.get(name) for name in _CLAUDE_TRANSPORT_ENV],
    ]
    key = "claude-refresh:" + hashlib.sha256(json.dumps(context).encode()).hexdigest()
    return _share_claude_usage(
        key,
        identity,
        contract,
        requested_at,
        force,
        lambda: _request_claude_usage(settings, environment, identity, contract),
    )


def _share_claude_usage(
    key: str,
    identity: str,
    contract: str,
    requested_at: float,
    force: bool,
    request: Callable[[], list[usage_observation.QuotaWindow]],
) -> list[usage_observation.QuotaWindow]:
    path = usage_settings.settings_path().with_suffix(".claude-refresh.lock")
    with contextlib.ExitStack() as resources:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            lock = resources.enter_context(path.open("a+b"))
        except OSError:
            return request()
        try:
            acquire_with_deadline(
                lambda: acquire_lock(lock, blocking=False),
                timeout=_CLAUDE_USAGE_TIMEOUT_SECONDS,
                poll_interval=0.1,
                target=str(path),
            )
        except OSError as error:
            raise TimeoutError(f"ほかの取得が{_CLAUDE_USAGE_TIMEOUT_SECONDS}秒以内に終わらない") from error
        resources.callback(release_lock, lock)
        now = time.time()
        cached = _shared_claude_windows(key, identity, contract, now)
        if cached and (not force or all(window.observed_at > requested_at for window in cached)):
            return cached
        _raise_shared_failure(key, requested_at, now)
        try:
            windows = request()
        except (OSError, ValueError, subprocess.TimeoutExpired, process_tree.ReclaimError) as error:
            failure = {
                "at": time.time(),
                "timed_out": isinstance(error, TIMEOUT_ERRORS),
                "error": type(error).__name__,
            }
            usage_settings.record_metadata(key, {"failure": failure})
            raise
        if windows:
            usage_settings.record_metadata(key, {"windows": [asdict(window) for window in windows]})
        return windows


def _raise_shared_failure(key: str, requested_at: float, now: float) -> None:
    """待つ間に終わった取得の失敗を受け取り、待っていた数だけ起動が続くのを防ぐ。 pyfltr: allow-comment(判断の理由)"""
    failure = usage_settings.read_metadata(key).get("failure")
    if not isinstance(failure, dict):
        return
    failed_at = failure.get("at")
    if isinstance(failed_at, (int, float)) and requested_at <= failed_at <= now:
        message = f"同時に行ったほかの取得が失敗した: {failure.get('error')}"
        raise TimeoutError(message) if failure.get("timed_out") else ValueError(message)


def _shared_claude_windows(key: str, identity: str, contract: str, now: float) -> list[usage_observation.QuotaWindow]:
    try:
        windows = [usage_observation.QuotaWindow(**row) for row in usage_settings.read_metadata(key).get("windows", ())]
        if all(
            window.engine == "claude"
            and window.account == identity
            and window.contract == contract
            and now - _CLAUDE_MAX_SHARED_AGE_SECONDS <= window.observed_at <= now
            and (window.resets_at is None or window.resets_at > now)
            for window in windows
        ):
            return windows
    except OSError, TypeError, ValueError:
        pass
    return []


def _request_claude_usage(
    settings: str, environment: Mapping[str, str], identity: str, contract: str
) -> list[usage_observation.QuotaWindow]:
    """`/usage`は使い方の内訳を作るために会話の記録を全部読む（2026-12-26の測定で約5.3GB、CPU 12秒）ため、
    内訳を省ける`get_usage`で取る。 pyfltr: allow-comment(外部制約)
    """
    request = {
        "type": "control_request",
        "request_id": "usage",
        "request": {"subtype": "get_usage", "skip_behaviors": True},
    }
    deadline = time.monotonic() + _CLAUDE_USAGE_TIMEOUT_SECONDS
    events = _run_claude(settings, environment, deadline, ["--input-format", "stream-json"], json.dumps(request) + "\n")
    responses = [event["response"] for event in events if isinstance(event.get("response"), dict)]
    if any(response.get("error_code") == "unsupported_request" for response in responses):
        reports = _slash_usage_reports(settings, environment, deadline)
    else:
        reports = [_response_report(response.get("response")) for response in responses]
    windows = None
    for report in reports:
        if report is not None:
            windows = usage_refresh.record_claude_report(report, account=identity, contract=contract)
    if windows is None:
        raise ValueError("Claude Codeから構造化した利用枠を取得できない")
    return windows


def _response_report(response: object) -> dict[str, Any] | None:
    if not isinstance(response, dict) or not isinstance(limits := response.get("rate_limits"), dict):
        return None
    rows = limits.get("limits")
    if not isinstance(rows, list):
        return {"rate_limits": limits}
    return {"rate_limits": {**limits, "limits": [_report_row(row) for row in rows]}}


def _report_row(row: object) -> object:
    """観測は`scope`の全体を枠の鍵にするため、`usage_report`にない項目を除き、同じ枠を2つに分けない。
    pyfltr: allow-comment(外部制約)
    """
    if not isinstance(row, dict) or not isinstance(scope := row.get("scope"), dict):
        return row
    model = scope.get("model")
    return {
        **row,
        "scope": {
            "model": {"display_name": model.get("display_name")} if isinstance(model, dict) else model,
            "surface": scope.get("surface"),
        },
    }


def _slash_usage_reports(settings: str, environment: Mapping[str, str], deadline: float) -> list[dict[str, Any] | None]:
    reports: list[dict[str, Any] | None] = []
    for event in _run_claude(settings, environment, deadline, ["--", "/usage"], None):
        report = event.get("usage_report")
        if report is None and isinstance(event.get("message"), dict):
            report = event["message"].get("usage_report")
        reports.append(report if isinstance(report, dict) else None)
    return reports


def _run_claude(
    settings: str, environment: Mapping[str, str], deadline: float, arguments: list[str], content: str | None
) -> list[dict[str, Any]]:
    result = process_tree.run_with_timeout(
        [
            "claude",
            "--settings",
            settings,
            "-p",
            "--safe-mode",
            "--tools",
            "",
            "--no-session-persistence",
            "--strict-mcp-config",
            "--output-format",
            "stream-json",
            "--verbose",
            *arguments,
        ],
        env=environment,
        input=content,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=max(0.0, deadline - time.monotonic()),
        check=False,
    )
    if result.returncode != 0:
        raise ValueError(f"Claude Codeの利用枠の取得が終了{result.returncode}で失敗した")
    events = []
    for line in json_lines.split_lines(result.stdout):
        with contextlib.suppress(json.JSONDecodeError):
            event = json.loads(line)
            if isinstance(event, dict):
                events.append(event)
    return events
