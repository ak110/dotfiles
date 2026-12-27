from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import os
import pathlib
import secrets
import time
import urllib.parse
from typing import Any

import httpx

from agent_toolkit._atk import config, config_settings
from agent_toolkit._common import json_file, storage_locations
from agent_toolkit._common.atomic_file import atomic_write

AUTH_FILENAME = "glatasks-auth.json"
OAUTH_STATE_TTL_SECONDS = 600.0
REQUEST_TIMEOUT_SECONDS = 30.0
VALID_TASK_STATUSES = frozenset({"active", "running", "completed", "archived"})
OPEN_TASK_STATUSES = ("active", "running")
_PROTOCOL_VERSION = "2025-03-26"


class GlatasksError(Exception):
    pass


class GlatasksConfigError(GlatasksError):
    pass


class GlatasksAuthError(GlatasksError):
    pass


def normalize_url(url: str) -> str:
    return url.strip().rstrip("/")


def validate_http_url(url: str, *, label: str = "URL") -> str:
    normalized = normalize_url(url)
    if not normalized:
        raise GlatasksConfigError(f"{label}が設定されていません")
    parsed = urllib.parse.urlsplit(normalized)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise GlatasksConfigError(f"{label}はhttp://またはhttps://で始まる有効なURLを指定してください")
    return normalized


def configured_settings() -> tuple[str, str]:
    url = normalize_url(config.resolve_mutable_setting("glatasks_url"))
    list_name = config.resolve_mutable_setting("glatasks_list_name").strip()
    return url, list_name


def auth_file_path() -> pathlib.Path:
    return storage_locations.config_dir() / AUTH_FILENAME


def load_auth() -> dict[str, Any] | None:
    return json_file.read_object(auth_file_path())


def _auth_generation(path: pathlib.Path) -> str:
    try:
        return path.with_suffix(".generation").read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""


def _invalidate_pending_oauth(path: pathlib.Path) -> None:
    atomic_write(path.with_suffix(".generation"), secrets.token_hex(16))


def save_auth(
    data: dict[str, Any],
    *,
    expected: dict[str, Any] | None = None,
    generation: str | None = None,
) -> pathlib.Path:
    path = auth_file_path()
    with config_settings.local_config_lock(path):
        if (expected is not None and load_auth() != expected) or (
            generation is not None and _auth_generation(path) != generation
        ):
            raise GlatasksError("GLATasksの連携情報が変わったため、処理を中止しました")
        if expected is None:
            _invalidate_pending_oauth(path)
        atomic_write(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        if os.name != "nt":
            with contextlib.suppress(OSError):
                path.chmod(0o600)
    return path


def clear_auth() -> bool:
    path = auth_file_path()
    with config_settings.local_config_lock(path):
        _invalidate_pending_oauth(path)
        try:
            path.unlink()
        except FileNotFoundError:
            return False
    return True


def auth_status(configured_url: str | None = None) -> dict[str, Any]:
    url = normalize_url(configured_url) if configured_url is not None else configured_settings()[0]
    auth = load_auth()
    if auth is None or not auth.get("access_token"):
        return {"connected": False, "url_matches": False, "auth_url": None, "has_refresh_token": False}
    auth_url = normalize_url(str(auth.get("url", "")))
    return {
        "connected": True,
        "url_matches": bool(url) and auth_url == url,
        "auth_url": auth_url or None,
        "has_refresh_token": bool(auth.get("refresh_token")),
    }


def _pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def discover_oauth(base_url: str, *, client: httpx.Client | None = None) -> dict[str, str]:
    base = validate_http_url(base_url, label="GLATasksのURL")
    defaults = {
        "authorization_endpoint": f"{base}/oauth/authorize",
        "token_endpoint": f"{base}/oauth/token",
        "registration_endpoint": f"{base}/oauth/register",
        "mcp_endpoint": f"{base}/mcp",
    }
    own_client = client is None
    http = httpx.Client(timeout=REQUEST_TIMEOUT_SECONDS) if client is None else client
    try:
        response = http.get(f"{base}/.well-known/oauth-authorization-server")
        if response.status_code == 200:
            meta = response.json()
            if isinstance(meta, dict):
                for key in ("authorization_endpoint", "token_endpoint", "registration_endpoint"):
                    raw_value = meta.get(key)
                    if isinstance(raw_value, str) and raw_value.strip():
                        defaults[key] = validate_http_url(raw_value, label=f"OAuthメタデータの{key}")
    except httpx.HTTPError, ValueError:
        pass
    finally:
        if own_client:
            http.close()
    return defaults


def start_oauth(
    base_url: str,
    redirect_uri: str,
    *,
    client: httpx.Client | None = None,
) -> tuple[str, dict[str, Any]]:
    base = validate_http_url(base_url, label="GLATasksのURL")
    path = auth_file_path()
    with config_settings.local_config_lock(path):
        generation = _auth_generation(path)
    own_client = client is None
    http = httpx.Client(timeout=REQUEST_TIMEOUT_SECONDS) if client is None else client
    try:
        endpoints = discover_oauth(base, client=http)
        reg_response = http.post(
            endpoints["registration_endpoint"],
            json={
                "client_name": "atk",
                "redirect_uris": [redirect_uri],
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
                "token_endpoint_auth_method": "none",
            },
        )
        if reg_response.status_code >= 400:
            raise GlatasksError(f"GLATasksのOAuthクライアント登録に失敗しました（HTTP {reg_response.status_code}）")
        reg_data = reg_response.json()
        if not isinstance(reg_data, dict):
            raise GlatasksError("GLATasksのOAuthクライアント登録応答がJSONオブジェクトではありません")
        client_id = reg_data.get("client_id")
        if not isinstance(client_id, str) or not client_id:
            raise GlatasksError("GLATasksのOAuthクライアント登録応答にclient_idがありません")
    except (httpx.HTTPError, ValueError) as error:
        raise GlatasksError(f"GLATasksへ接続できません: {error}") from error
    finally:
        if own_client:
            http.close()

    verifier, challenge = _pkce_pair()
    state = secrets.token_urlsafe(32)
    params = urllib.parse.urlencode(
        {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "scope": "mcp",
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
    )
    authorize_url = f"{endpoints['authorization_endpoint']}?{params}"
    pending = {
        "generation": generation,
        "url": base,
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "code_verifier": verifier,
        "state": state,
        "token_endpoint": endpoints["token_endpoint"],
        "mcp_endpoint": endpoints["mcp_endpoint"],
        "created_at": time.time(),
    }
    return authorize_url, pending


def finish_oauth(
    pending: dict[str, Any],
    code: str,
    *,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    own_client = client is None
    http = httpx.Client(timeout=REQUEST_TIMEOUT_SECONDS) if client is None else client
    try:
        response = http.post(
            str(pending["token_endpoint"]),
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": str(pending["redirect_uri"]),
                "client_id": str(pending["client_id"]),
                "code_verifier": str(pending["code_verifier"]),
            },
        )
        if response.status_code >= 400:
            raise GlatasksAuthError(f"GLATasksのトークン交換に失敗しました（HTTP {response.status_code}）")
        token_data = response.json()
        if not isinstance(token_data, dict):
            raise GlatasksError("GLATasksのトークン応答がJSONオブジェクトではありません")
    except (httpx.HTTPError, ValueError) as error:
        raise GlatasksError(f"GLATasksのトークン取得に失敗しました: {error}") from error
    finally:
        if own_client:
            http.close()

    access_token = token_data.get("access_token")
    if not isinstance(access_token, str) or not access_token:
        raise GlatasksAuthError("GLATasksのトークン応答にaccess_tokenがありません")
    expires_in = token_data.get("expires_in", 3600)
    expires_at = time.time() + (float(expires_in) if isinstance(expires_in, (int, float)) else 3600.0)
    record = {
        "url": normalize_url(str(pending["url"])),
        "client_id": str(pending["client_id"]),
        "token_endpoint": str(pending["token_endpoint"]),
        "mcp_endpoint": str(pending["mcp_endpoint"]),
        "access_token": access_token,
        "refresh_token": token_data.get("refresh_token") or "",
        "expires_at": expires_at,
    }
    save_auth(record, generation=pending["generation"])
    return record


def refresh_access_token(auth: dict[str, Any], *, client: httpx.Client | None = None) -> dict[str, Any]:
    refresh_token = str(auth.get("refresh_token") or "")
    if not refresh_token:
        raise GlatasksAuthError("GLATasksのリフレッシュトークンがありません。atk serveの設定画面から再連携してください")
    generation = _auth_generation(auth_file_path())
    own_client = client is None
    http = httpx.Client(timeout=REQUEST_TIMEOUT_SECONDS) if client is None else client
    try:
        response = http.post(
            str(auth["token_endpoint"]),
            data={
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": str(auth["client_id"]),
            },
        )
        if response.status_code in (400, 401, 403):
            raise GlatasksAuthError("GLATasksの認証期限が過ぎました。atk serveの設定画面から再連携してください")
        if response.status_code >= 400:
            raise GlatasksError(f"GLATasksのトークン更新に失敗しました（HTTP {response.status_code}）")
        token_data = response.json()
        if not isinstance(token_data, dict):
            raise GlatasksError("GLATasksのトークン更新応答がJSONオブジェクトではありません")
    except (httpx.HTTPError, ValueError) as error:
        raise GlatasksError(f"GLATasksのトークン更新に接続できません: {error}") from error
    finally:
        if own_client:
            http.close()

    access_token = token_data.get("access_token")
    if not isinstance(access_token, str) or not access_token:
        raise GlatasksAuthError("GLATasksのトークン更新応答にaccess_tokenがありません")
    expires_in = token_data.get("expires_in", 3600)
    updated = {
        **auth,
        "access_token": access_token,
        "refresh_token": token_data.get("refresh_token") or refresh_token,
        "expires_at": time.time() + (float(expires_in) if isinstance(expires_in, (int, float)) else 3600.0),
    }
    try:
        save_auth(updated, expected=auth)
    except GlatasksError:
        # 再連携と解除をせずに、同じ連携のトークンを別のプロセスが先に更新した時は、保存された方で続ける。
        # pyfltr: allow-comment(判断の理由)
        saved = load_auth()
        if saved is None or _auth_generation(auth_file_path()) != generation:
            raise
        return saved
    return updated


def _require_auth(base_url: str, *, client: httpx.Client | None = None) -> dict[str, Any]:
    base = validate_http_url(base_url, label="GLATasksのURL")
    auth = load_auth()
    if auth is None or not auth.get("access_token"):
        raise GlatasksAuthError("GLATasksと未連携です。atk serveの設定画面からOAuth連携を行ってください")
    if normalize_url(str(auth.get("url", ""))) != base:
        raise GlatasksAuthError("設定されたGLATasksのURLと連携済みURLが一致しません。atk serveの設定画面から再連携してください")
    expires_at = auth.get("expires_at")
    if isinstance(expires_at, (int, float)) and expires_at - 60 <= time.time():
        return refresh_access_token(auth, client=client)
    return auth


def _parse_mcp_response(response: httpx.Response) -> dict[str, Any]:
    content_type = response.headers.get("content-type", "")
    try:
        if "text/event-stream" in content_type:
            messages = []
            for line in response.text.splitlines():
                if line.startswith("data:"):
                    payload = line[5:].strip()
                    if payload:
                        messages.append(json.loads(payload))
            if not messages or not isinstance(messages[-1], dict):
                raise GlatasksError("GLATasks MCPから空または不正なストリーム応答が返りました")
            return messages[-1]
        data = response.json()
    except ValueError as error:
        raise GlatasksError(f"GLATasks MCPの応答をJSONとして解析できません: {error}") from error
    if not isinstance(data, dict):
        raise GlatasksError("GLATasks MCPの応答がJSONオブジェクトではありません")
    return data


def _extract_tool_payload(rpc_response: dict[str, Any]) -> Any:
    if "error" in rpc_response:
        error = rpc_response["error"]
        message = error.get("message") if isinstance(error, dict) else str(error)
        raise GlatasksError(f"GLATasks MCPエラー: {message}")
    result = rpc_response.get("result")
    if not isinstance(result, dict):
        return result
    if result.get("isError"):
        texts = [item.get("text", "") for item in result.get("content", []) if isinstance(item, dict)]
        raise GlatasksError(f"GLATasksツール失敗: {' '.join(texts).strip() or '不明なエラー'}")
    if "structuredContent" in result and result["structuredContent"] is not None:
        return result["structuredContent"]
    for item in result.get("content", []):
        if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str):
            try:
                return json.loads(item["text"])
            except ValueError:
                return item["text"]
    return result


def call_mcp_tool(
    base_url: str,
    tool_name: str,
    arguments: dict[str, Any],
    *,
    client: httpx.Client | None = None,
) -> Any:
    own_client = client is None
    http = httpx.Client(timeout=REQUEST_TIMEOUT_SECONDS) if client is None else client
    try:
        auth = _require_auth(base_url, client=http)
        for attempt in range(2):
            endpoint = str(auth.get("mcp_endpoint") or f"{normalize_url(base_url)}/mcp")
            headers = {
                "Authorization": f"Bearer {auth['access_token']}",
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
            }
            init_resp = http.post(
                endpoint,
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": _PROTOCOL_VERSION,
                        "capabilities": {},
                        "clientInfo": {"name": "atk", "version": "1.0"},
                    },
                },
            )
            if init_resp.status_code == 401 and attempt == 0:
                auth = refresh_access_token(auth, client=http)
                continue
            if init_resp.status_code == 401:
                raise GlatasksAuthError("GLATasksの認証が無効です。atk serveの設定画面から再連携してください")
            if init_resp.status_code >= 400:
                raise GlatasksError(f"GLATasks MCP初期化に失敗しました（HTTP {init_resp.status_code}）")
            session_id = init_resp.headers.get("mcp-session-id")
            call_headers = {**headers, **({"mcp-session-id": session_id} if session_id else {})}
            try:
                tool_resp = http.post(
                    endpoint,
                    headers=call_headers,
                    json={
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {"name": tool_name, "arguments": arguments},
                    },
                )
                if tool_resp.status_code == 401 and attempt == 0:
                    auth = refresh_access_token(auth, client=http)
                    continue
                if tool_resp.status_code == 401:
                    raise GlatasksAuthError("GLATasksの認証が無効です。atk serveの設定画面から再連携してください")
                if tool_resp.status_code >= 400:
                    raise GlatasksError(f"GLATasksツール{tool_name}の呼び出しに失敗しました（HTTP {tool_resp.status_code}）")
                return _extract_tool_payload(_parse_mcp_response(tool_resp))
            finally:
                if session_id:
                    with contextlib.suppress(httpx.HTTPError):
                        http.delete(endpoint, headers=call_headers)
        raise GlatasksAuthError("GLATasksの認証に失敗しました")
    except httpx.HTTPError as error:
        raise GlatasksError(f"GLATasksへ接続できません: {error}") from error
    finally:
        if own_client:
            http.close()


def _extract_items(payload: Any, *keys: str) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict):
        for key in keys:
            if isinstance(payload.get(key), list):
                return [item for item in payload[key] if isinstance(item, dict)]
    return []


def _task_text(task: dict[str, Any]) -> str:
    if isinstance(task.get("text"), str):
        return task["text"]
    title = str(task.get("title", ""))
    notes = str(task.get("notes", ""))
    return f"{title}\n{notes}" if notes else title


def list_open_tasks(
    base_url: str,
    list_name: str,
    *,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    lists_payload = call_mcp_tool(base_url, "lists.list", {"showType": "active"}, client=client)
    lists = _extract_items(lists_payload, "lists", "data")
    matched = next((row for row in lists if row.get("title") == list_name), None)
    if matched is None:
        raise GlatasksConfigError(f"GLATasksに使用中のリスト「{list_name}」が見つかりません")
    list_id = int(matched["id"])
    tasks_payload = call_mcp_tool(base_url, "tasks.list", {"listId": list_id, "showType": "active"}, client=client)
    tasks = _extract_items(tasks_payload, "data", "tasks")
    open_tasks = [
        {
            "id": int(task["id"]),
            "text": _task_text(task),
            "status": str(task.get("status", "")),
            "tags": task.get("tags", []),
            "kind": str(task.get("kind", "normal")),
        }
        for task in tasks
        if task.get("status") in OPEN_TASK_STATUSES
    ]
    return {"list_id": list_id, "list_name": list_name, "count": len(open_tasks), "tasks": open_tasks}


def update_task_status(
    base_url: str,
    list_id: int,
    task_id: int,
    *,
    status: str,
    append_note: str | None = None,
    client: httpx.Client | None = None,
) -> Any:
    if status not in VALID_TASK_STATUSES:
        raise GlatasksConfigError(f"不正なタスク状態です: {status}")
    arguments: dict[str, Any] = {"listId": list_id, "taskId": task_id, "status": status}
    if append_note:
        tasks_payload = call_mcp_tool(base_url, "tasks.list", {"listId": list_id, "showType": "all"}, client=client)
        tasks = _extract_items(tasks_payload, "data", "tasks")
        current = next((row for row in tasks if int(row.get("id", -1)) == task_id), None)
        if current is None:
            raise GlatasksError(f"GLATasksの対象タスクが見つかりません（list_id={list_id}, task_id={task_id}）")
        current_text = _task_text(current)
        note_line = append_note.strip()
        if note_line and note_line not in current_text:
            arguments["text"] = f"{current_text.rstrip()}\n{note_line}" if current_text.strip() else note_line
    return call_mcp_tool(base_url, "tasks.update", arguments, client=client)
