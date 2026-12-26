from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import time
from collections.abc import Callable, Mapping
from dataclasses import asdict
from typing import Any

from agent_toolkit._atk import claude_connection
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
        raise ValueError(f"auth statusが終了{auth.returncode}で失敗した。claude auth statusで認証状態を確認してください")
    profile = json.loads(auth.stdout)
    if not isinstance(profile, dict) or not profile.get("email") or profile.get("loggedIn") is False:
        raise ValueError("auth statusから認証済みアカウントを確認できない。claude auth statusで認証状態を確認してください")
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
        requested_at if force else None,
        lambda: _request_claude_usage(settings, environment, identity, contract),
    )


def _share_claude_usage(
    key: str,
    identity: str,
    contract: str,
    requested_at: float | None,
    request: Callable[[], list[usage_observation.QuotaWindow]],
) -> list[usage_observation.QuotaWindow]:
    path = usage_settings.settings_path().with_suffix(".claude-refresh.lock")
    with contextlib.ExitStack() as resources:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            lock = resources.enter_context(path.open("a+b"))
            acquire_with_deadline(
                lambda: acquire_lock(lock, blocking=False),
                timeout=_CLAUDE_USAGE_TIMEOUT_SECONDS,
                poll_interval=0.1,
                target=str(path),
            )
        except OSError:
            return request()
        resources.callback(release_lock, lock)
        now = time.time()
        cached = _shared_claude_windows(key, identity, contract, now)
        if cached and (requested_at is None or all(window.observed_at > requested_at for window in cached)):
            return cached
        windows = request()
        if windows:
            usage_settings.record_metadata(key, {"windows": [asdict(window) for window in windows]})
        return windows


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
            "--",
            "/usage",
        ],
        env=environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=_CLAUDE_USAGE_TIMEOUT_SECONDS,
        check=False,
    )
    if result.returncode != 0:
        raise ValueError(f"/usageが終了{result.returncode}で失敗した")
    windows = None
    for line in json_lines.split_lines(result.stdout):
        with contextlib.suppress(json.JSONDecodeError):
            event = json.loads(line)
            report = event.get("usage_report") if isinstance(event, dict) else None
            if report is None and isinstance(event, dict) and isinstance(event.get("message"), dict):
                report = event["message"].get("usage_report")
            if isinstance(report, dict):
                windows = usage_refresh.record_claude_report(report, account=identity, contract=contract)
    if windows is None:
        raise ValueError("/usageから構造化した利用枠を取得できない")
    return windows
