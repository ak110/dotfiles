from __future__ import annotations

import json
import pathlib
import time
from typing import Any

import httpx
import pytest

from agent_toolkit._atk import glatasks
from agent_toolkit._atk.wi import glatasks_cli


def _mock_transport(handlers: dict[tuple[str, str], Any]) -> httpx.MockTransport:
    def handle(request: httpx.Request) -> httpx.Response:
        key = (request.method, str(request.url))
        if key in handlers:
            value = handlers[key]
            return value(request) if callable(value) else value
        return httpx.Response(404, json={"error": f"unexpected {key}"})

    return httpx.MockTransport(handle)


@pytest.mark.parametrize("borrowed", [False, True])
@pytest.mark.parametrize("success", [False, True])
def test_oauth_closes_only_its_own_client(monkeypatch: pytest.MonkeyPatch, borrowed: bool, success: bool) -> None:
    base = "https://tasks.example.com"
    transport = _mock_transport(
        {
            ("POST", f"{base}/oauth/register"): httpx.Response(201 if success else 503, json={"client_id": "cid"}),
        }
    )
    with httpx.Client(transport=transport) as http:

        def create(*, timeout: float) -> httpx.Client:
            assert timeout == 30
            return http

        monkeypatch.setattr(httpx, "Client", create)
        client = http if borrowed else None
        if success:
            _, pending = glatasks.start_oauth(base, "http://localhost/callback", client=client)
            assert pending["client_id"] == "cid"
        else:
            with pytest.raises(glatasks.GlatasksError, match="503"):
                glatasks.start_oauth(base, "http://localhost/callback", client=client)
        assert http.is_closed is not borrowed


def test_oauth_start_finish_and_list_update_tasks(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_STORAGE_ROOT", str(tmp_path / "storage"))
    base = "https://tasks.example.com"
    updated_calls: list[dict[str, Any]] = []
    deleted_sessions: list[str] = []

    def mcp_handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("Authorization") == "Bearer tok-1"
        body = json.loads(request.content.decode("utf-8"))
        if body["method"] == "initialize":
            return httpx.Response(
                200,
                headers={"mcp-session-id": "sess-1"},
                json={"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "2025-03-26"}},
            )
        name = body["params"]["name"]
        args = body["params"]["arguments"]
        if name == "lists.list":
            payload: Any = [{"id": 10, "title": "AI依頼", "sortOrder": 1, "status": "active", "todoCount": 0}]
        elif name == "tasks.list":
            payload = {
                "status": 200,
                "data": [
                    {
                        "id": 101,
                        "title": "https://x.com/example/status/1",
                        "notes": "メモ",
                        "status": "active",
                        "kind": "normal",
                        "tags": [],
                    },
                    {"id": 102, "title": "処理中タスク", "notes": "", "status": "running", "kind": "normal", "tags": []},
                    {"id": 103, "title": "完了済み", "notes": "", "status": "completed", "kind": "normal", "tags": []},
                ],
                "lastModified": "2026-12-16T00:00:00.000Z",
            }
        elif name == "tasks.update":
            updated_calls.append(args)
            payload = {"id": args["taskId"], "status": args.get("status")}
        else:
            return httpx.Response(400, json={"error": name})
        return httpx.Response(
            200,
            json={"jsonrpc": "2.0", "id": 2, "result": {"content": [{"type": "text", "text": json.dumps(payload)}]}},
        )

    def mcp_delete_handler(request: httpx.Request) -> httpx.Response:
        deleted_sessions.append(str(request.headers.get("mcp-session-id") or ""))
        return httpx.Response(204)

    transport = _mock_transport(
        {
            ("GET", f"{base}/.well-known/oauth-authorization-server"): httpx.Response(
                200,
                json={
                    "authorization_endpoint": f"{base}/oauth/authorize",
                    "token_endpoint": f"{base}/oauth/token",
                    "registration_endpoint": f"{base}/oauth/register",
                },
            ),
            ("POST", f"{base}/oauth/register"): httpx.Response(201, json={"client_id": "cid-1"}),
            ("POST", f"{base}/oauth/token"): httpx.Response(
                200,
                json={"access_token": "tok-1", "refresh_token": "ref-1", "expires_in": 3600},
            ),
            ("POST", f"{base}/mcp"): mcp_handler,
            ("DELETE", f"{base}/mcp"): mcp_delete_handler,
        }
    )

    with httpx.Client(transport=transport) as client:
        authorize_url, pending = glatasks.start_oauth(base, "http://127.0.0.1:28766/api/glatasks/oauth/callback", client=client)
        assert authorize_url.startswith(f"{base}/oauth/authorize?")
        assert "code_challenge_method=S256" in authorize_url

        saved = glatasks.finish_oauth(pending, "code-xyz", client=client)
        assert saved["access_token"] == "tok-1"
        status = glatasks.auth_status(base)
        assert status["connected"] is True and status["url_matches"] is True

        listed = glatasks.list_open_tasks(base, "AI依頼", client=client)
        assert listed["list_id"] == 10
        assert listed["count"] == 2
        assert [(task["id"], task["status"]) for task in listed["tasks"]] == [(101, "active"), (102, "running")]
        assert listed["tasks"][0]["text"] == "https://x.com/example/status/1\nメモ"

        glatasks.update_task_status(base, 10, 101, status="running", client=client)
        glatasks.update_task_status(base, 10, 101, status="completed", append_note="UWI: 20261216-090000-001.md", client=client)

        with pytest.raises(glatasks.GlatasksError):
            glatasks.update_task_status(
                base, 10, 999, status="completed", append_note="UWI: 20261216-090000-001.md", client=client
            )

    assert updated_calls[0] == {"listId": 10, "taskId": 101, "status": "running"}
    assert updated_calls[1]["status"] == "completed"
    assert updated_calls[1]["text"] == "https://x.com/example/status/1\nメモ\nUWI: 20261216-090000-001.md"
    assert deleted_sessions == ["sess-1"] * 6


@pytest.mark.parametrize("change", ["disconnect", "reconnect", "refresh"])
def test_reconnect_checks_previous_connection(change: str) -> None:
    base = "https://tasks.example.com"
    original = {"url": base, "client_id": "previous", "access_token": "old"}
    glatasks.save_auth(original)
    replacement = {**original, "client_id": "another", "access_token": "new"}

    def exchange(_request: httpx.Request) -> httpx.Response:
        if change == "disconnect":
            assert glatasks.clear_auth()
        elif change == "reconnect":
            glatasks.save_auth(replacement)
        else:
            glatasks.save_auth({**original, "access_token": "renewed"}, expected=original)
        return httpx.Response(200, json={"access_token": "exchanged"})

    transport = _mock_transport(
        {
            ("POST", f"{base}/oauth/register"): httpx.Response(201, json={"client_id": "pending"}),
            ("POST", f"{base}/oauth/token"): exchange,
        }
    )
    with httpx.Client(transport=transport) as client:
        _, pending = glatasks.start_oauth(base, "http://localhost/callback", client=client)
        if change == "refresh":
            saved = glatasks.finish_oauth(pending, "code", client=client)
            assert saved["access_token"] == "exchanged" and glatasks.load_auth() == saved
        else:
            with pytest.raises(glatasks.GlatasksError):
                glatasks.finish_oauth(pending, "code", client=client)
            assert glatasks.load_auth() == (None if change == "disconnect" else replacement)


def test_token_refreshed_by_another_process_is_used() -> None:
    expired: dict[str, Any] = {
        "url": "https://tasks.example.com",
        "client_id": "same",
        "token_endpoint": "https://tasks.example.com/token",
    }
    expired |= {"access_token": "old", "refresh_token": "again", "expires_at": 0}
    glatasks.save_auth(expired)
    renewed = expired | {"access_token": "first", "expires_at": time.time() + 3600}

    def exchange(_request: httpx.Request) -> httpx.Response:
        glatasks.save_auth(renewed, expected=expired)
        return httpx.Response(200, json={"access_token": "second"})

    with httpx.Client(transport=httpx.MockTransport(exchange)) as client:
        assert glatasks.refresh_access_token(expired, client=client) == renewed
    assert glatasks.load_auth() == renewed


def test_disconnect_invalidates_other_pending_oauth_from_unconnected_state() -> None:
    base = "https://tasks.example.com"
    redirect = "http://localhost/callback"
    clients = iter(["first", "second", "fresh"])

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/oauth/register":
            return httpx.Response(201, json={"client_id": next(clients)})
        if request.url.path == "/oauth/token":
            if b"client_id=first" in request.content:
                glatasks.finish_oauth(second, "code2", client=client)
                assert glatasks.clear_auth()
            return httpx.Response(200, json={"access_token": "exchanged"})
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        assert glatasks.load_auth() is None
        _, first = glatasks.start_oauth(base, redirect, client=client)
        _, second = glatasks.start_oauth(base, redirect, client=client)
        with pytest.raises(glatasks.GlatasksError):
            glatasks.finish_oauth(first, "code1", client=client)
        assert not glatasks.auth_file_path().exists()
        _, fresh = glatasks.start_oauth(base, redirect, client=client)
        saved = glatasks.finish_oauth(fresh, "code3", client=client)
        assert saved["client_id"] == "fresh" and glatasks.load_auth() == saved


def test_discover_oauth_rejects_non_http_metadata_and_handles_invalid_json(tmp_path: pathlib.Path) -> None:
    base = "https://tasks.example.com"
    transport = _mock_transport(
        {
            ("GET", f"{base}/.well-known/oauth-authorization-server"): httpx.Response(
                200,
                json={"authorization_endpoint": "javascript:alert(1)"},
            ),
            ("POST", f"{base}/oauth/register"): httpx.Response(200, content=b"not-json"),
        }
    )
    with httpx.Client(transport=transport) as client:
        with pytest.raises(glatasks.GlatasksConfigError):
            glatasks.discover_oauth(base, client=client)
        with pytest.raises(glatasks.GlatasksConfigError):
            glatasks.validate_http_url("javascript:alert(1)")


def test_refresh_token_on_expiry_and_auth_error_on_failure(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_STORAGE_ROOT", str(tmp_path / "storage"))
    base = "https://tasks.example.com"
    glatasks.save_auth(
        {
            "url": base,
            "client_id": "cid-1",
            "token_endpoint": f"{base}/oauth/token",
            "mcp_endpoint": f"{base}/mcp",
            "access_token": "expired-tok",
            "refresh_token": "ref-1",
            "expires_at": time.time() - 10,
        }
    )

    transport = _mock_transport(
        {
            ("POST", f"{base}/oauth/token"): httpx.Response(401, json={"error": "invalid_grant"}),
        }
    )
    with httpx.Client(transport=transport) as client, pytest.raises(glatasks.GlatasksAuthError):
        glatasks.list_open_tasks(base, "AI依頼", client=client)


@pytest.mark.parametrize("trigger", ["expiry", "initialize", "tools/call"])
@pytest.mark.parametrize("change", ["disconnect", "reconnect", "none"])
def test_refresh_preserves_newer_connection(trigger: str, change: str) -> None:
    base = "https://tasks.example.com"
    original = {
        "url": base,
        "client_id": "cid",
        "token_endpoint": f"{base}/oauth/token",
        "access_token": "old",
        "refresh_token": "ref",
        "expires_at": 0 if trigger == "expiry" else time.time() + 3600,
    }
    glatasks.save_auth(original)
    replacement = {**original, "access_token": "new"}
    refreshed = []

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/oauth/token":
            refreshed.append(request)
            if change == "disconnect":
                assert glatasks.clear_auth()
            elif change == "reconnect":
                glatasks.save_auth(replacement)
            return httpx.Response(200, json={"access_token": "renewed", "refresh_token": "rotated"})
        method = json.loads(request.content)["method"]
        if request.headers["Authorization"] == "Bearer old" and method == trigger:
            return httpx.Response(401)
        return httpx.Response(200, json={"result": {"ok": True}})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        if change == "none":
            assert glatasks.call_mcp_tool(base, "lists.list", {}, client=client) == {"ok": True}
            saved = glatasks.load_auth()
            assert saved is not None and saved["access_token"] == "renewed" and saved["refresh_token"] == "rotated"
        else:
            with pytest.raises(glatasks.GlatasksError):
                glatasks.call_mcp_tool(base, "lists.list", {}, client=client)
            assert glatasks.load_auth() == (None if change == "disconnect" else replacement)
    assert len(refreshed) == 1


def test_cli_check_returns_unconfigured_when_settings_empty(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_STORAGE_ROOT", str(tmp_path / "storage"))
    monkeypatch.setattr(glatasks, "configured_settings", lambda: ("", ""))
    assert glatasks_cli._cmd_check(as_json=True) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "unconfigured" and out["count"] == 0
