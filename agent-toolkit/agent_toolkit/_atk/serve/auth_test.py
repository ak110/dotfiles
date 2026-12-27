import asyncio
import json
import pathlib
import time
import types
import typing

import pytest

from agent_toolkit._atk import auth_store, config, config_settings
from agent_toolkit._atk import serve_config as config_module
from agent_toolkit._atk import service_versions as versions
from agent_toolkit._atk.serve import auth, state, web_push
from agent_toolkit._atk.serve.app import create_app
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing.serve_app_support import _serve_app


def _passkey(name: str = "試験の端末", host: str = "localhost") -> auth_store.Passkey:
    return {
        "id": name.encode().hex(),
        "credential": "",
        "rp_id": host,
        "name": name,
        "created_at": time.time(),
        "last_used_at": None,
        "sign_count": 0,
        "transports": [],
    }


def _signed_in() -> str:
    with auth_store.editing() as record:
        passkey = _passkey()
        record["passkeys"].append(passkey)
        token = auth_store.start_session(record, passkey["id"])
        return f"{auth_store.cookie_name(record)}={token}"


def _enable() -> None:
    config.save_mutable_settings({"serve_auth": "true"})


def test_service_change_still_requires_a_passkey(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config._loop_service, "saving", lambda _: pytest.fail("認証の確認前にサービスを変更した"))
    with pytest.raises(ActionableError, match="登録されていない"):
        config.save_mutable_settings({"process_loop_service": "true", "serve_auth": "true"})
    assert not auth_store.enabled()


def test_enabling_needs_a_passkey() -> None:
    with pytest.raises(ActionableError, match="登録されていない"):
        _enable()
    assert not auth_store.enabled()
    _signed_in()
    _enable()
    assert auth_store.enabled()


def test_last_passkey_stays_while_enabled() -> None:
    _signed_in()
    _enable()
    only = auth_store.passkey_list()["items"][0]["id"]
    with pytest.raises(ActionableError, match="最後のパスキー"):
        auth_store.delete_passkey(only, lambda _record: None)
    config.save_mutable_settings({"serve_auth": "false"})
    auth_store.delete_passkey(only, lambda _record: None)
    assert auth_store.passkey_list()["items"] == []


@pytest.mark.asyncio
async def test_every_route_needs_login_without_restart(tmp_path: pathlib.Path) -> None:
    app = _serve_app(tmp_path)
    cookie = _signed_in()
    client = app.test_client(use_cookies=False)
    assert (await client.get("/api/repos")).status_code == 200
    _enable()
    rules = [rule for rule in app.url_map.iter_rules() if "<" not in rule.rule]
    for rule in rules:
        for method in typing.cast(set[str], rule.methods) - {"HEAD", "OPTIONS"}:
            response = await client.open(rule.rule, method=method)
            refused = response.headers.get("X-Atk-Login") == "required"
            assert refused is (rule.rule not in auth._PUBLIC_PATHS), (rule.rule, method)  # noqa: SLF001
    assert (await client.get(versions.IDENTITY_PATH)).status_code != 401
    page = await client.get("/", headers={"Accept": "text/html", "Host": "localhost"})
    assert page.status_code == 401
    assert "パスキーでログイン" in await page.get_data(as_text=True)
    assert (await client.get("/api/repos", headers={"Cookie": cookie})).status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("site", ["cross-site", "same-site"])
@pytest.mark.parametrize(("enabled", "encrypted"), [(True, False), (False, False), (True, True)])
async def test_every_route_refuses_changes_and_embedding_from_other_sites(
    tmp_path: pathlib.Path, site: str, enabled: bool, encrypted: bool
) -> None:
    serve_config = config_module.ServeConfig("127.0.0.1", 28766, encrypted_transport=encrypted)
    app: typing.Any = create_app(tmp_path, serve_config, state.ServeState(tmp_path))
    headers = {"Cookie": _signed_in(), "Sec-Fetch-Site": site}
    if enabled:
        _enable()
    client = app.test_client(use_cookies=False)
    changes = [
        (rule.rule, method)
        for rule in app.url_map.iter_rules()
        for method in typing.cast(set[str], rule.methods) - {"GET", "HEAD", "OPTIONS"}
    ]
    assert changes
    for path, method in changes:
        response = await client.open(path, method=method, headers=headers)
        assert response.status_code == 403, (path, method)
        assert "別のサイト" in (await response.get_json())["error"]
    navigation = {"Accept": "text/html", "Host": "localhost", "Sec-Fetch-Mode": "navigate"}
    opened = await client.get("/", headers=navigation | headers)
    assert opened.status_code == 200
    assert (await client.get("/api/glatasks/oauth/callback", headers=headers)).status_code == 200
    unsigned = await client.get("/", headers=navigation)
    assert unsigned.status_code == (401 if enabled and not encrypted else 200)
    for page in (opened, unsigned):
        assert page.headers["Content-Security-Policy"] == "frame-ancestors 'none'"


@pytest.mark.asyncio
@pytest.mark.parametrize("site", ["same-origin", "none"])
async def test_own_screen_can_change(tmp_path: pathlib.Path, site: str) -> None:
    client = _serve_app(tmp_path).test_client(use_cookies=False)
    assert (await client.post("/api/auth/logout", headers={"Sec-Fetch-Site": site})).status_code == 200


@pytest.mark.asyncio
async def test_logout_and_expiry_end_the_login(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = _serve_app(tmp_path)
    cookie = _signed_in()
    _enable()
    client = app.test_client(use_cookies=False)
    headers = {"Cookie": cookie}
    now = time.time()
    monkeypatch.setattr(auth_store.time, "time", lambda: now + 29 * 86400)
    renewed = await client.get("/api/repos", headers=headers)
    assert renewed.status_code == 200
    assert "Max-Age=2592000" in renewed.headers["Set-Cookie"]
    monkeypatch.setattr(auth_store.time, "time", lambda: now + 58 * 86400)
    assert (await client.get("/api/repos", headers=headers)).status_code == 200
    assert (await client.post("/api/auth/logout", headers=headers)).status_code == 200
    assert (await client.get("/api/repos", headers=headers)).status_code == 401


@pytest.mark.asyncio
async def test_replaced_login_still_reads_for_a_moment(monkeypatch: pytest.MonkeyPatch) -> None:
    statuses: list[int] = []

    async def inner(_scope: dict[str, typing.Any], _receive: object, send: typing.Any) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})

    async def send(message: dict[str, typing.Any]) -> None:
        if message["type"] == "http.response.start":
            statuses.append(message["status"])

    cookie = _signed_in()
    _enable()
    gate = auth.Gate(inner, "試験")

    async def status(method: str, path: str = "/api/repos") -> int:
        await gate({"type": "http", "method": method, "path": path, "headers": [(b"cookie", cookie.encode())]}, None, send)
        return statuses.pop()

    now = time.monotonic()
    monkeypatch.setattr(auth.time, "monotonic", lambda: now)
    old = cookie.partition("=")[2]
    with auth_store.editing() as record:
        gate.replacing(record, old)
        token = auth_store.start_session(record, record["passkeys"][0]["id"], replaces=old)
    assert (await status("GET"), await status("POST"), await status("POST", "/api/timings")) == (200, 401, 200)
    now += 10
    assert await status("GET") == 401
    now -= 5
    assert await status("GET") == 200
    auth_store.end_session(token)
    assert await status("GET") == 401


@pytest.mark.asyncio
@pytest.mark.parametrize("signs_in_again", [False, True])
async def test_slow_answer_never_brings_back_the_replaced_cookie(signs_in_again: bool) -> None:
    cookie = _signed_in()
    _enable()
    with auth_store.editing() as record:
        record["sessions"][0]["used_at"] -= 2 * 86400
    answered: list[bytes] = []

    async def inner(_scope: dict[str, typing.Any], _receive: object, send: typing.Any) -> None:
        if signs_in_again:
            old = cookie.partition("=")[2]
            with auth_store.editing() as record:
                gate.replacing(record, old)
                auth_store.start_session(record, record["passkeys"][0]["id"], replaces=old)
        await send({"type": "http.response.start", "status": 200, "headers": []})

    async def send(message: dict[str, typing.Any]) -> None:
        answered.extend(name for name, _value in message["headers"])

    gate = auth.Gate(inner, "試験")
    await gate({"type": "http", "method": "GET", "path": "/slow", "headers": [(b"cookie", cookie.encode())]}, None, send)
    assert (b"set-cookie" in answered) is not signs_in_again


@pytest.mark.asyncio
async def test_registration_needs_recent_login(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = _serve_app(tmp_path)
    cookie = _signed_in()
    _enable()
    client = app.test_client(use_cookies=False)
    headers = {"Cookie": cookie, "Host": "localhost"}
    assert (await client.post("/api/auth/passkeys/options", headers=headers, json={"name": "a"})).status_code == 200
    now = time.time()
    monkeypatch.setattr(auth.time, "time", lambda: now + 600)
    refused = await client.post("/api/auth/passkeys/options", headers=headers, json={"name": "a"})
    assert refused.status_code == 403
    assert (await refused.get_json())["code"] == "reauthenticate"


class _AcceptingServer:
    def register_begin(self, *_args: object, **_kwargs: object) -> tuple[dict[str, object], None]:
        return {"publicKey": {}}, None

    def register_complete(self, *_args: object) -> types.SimpleNamespace:
        class Credential:
            credential_id = b"new"

            def __bytes__(self) -> bytes:
                return b"credential"

        return types.SimpleNamespace(credential_data=Credential(), counter=0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("operation", "timing", "signed_in", "changed"),
    [
        ("register", "never", False, True),
        ("register", "before", True, True),
        ("register", "body", False, False),
        ("register", "saving", False, False),
        ("delete", "never", False, True),
        ("delete", "before", True, True),
        ("delete", "saving", False, False),
    ],
)
async def test_passkeys_change_only_by_confirmed_people_once_enabled(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, operation: str, timing: str, signed_in: bool, changed: bool
) -> None:
    monkeypatch.setattr(auth, "_server", lambda _host: _AcceptingServer())
    app = _serve_app(tmp_path)
    accepted = asyncio.Event()

    @app.before_request
    async def accept() -> None:
        accepted.set()

    cookie = _signed_in()
    with auth_store.editing() as record:
        record["passkeys"].append(other := _passkey("別の端末"))
    client = app.test_client(use_cookies=False)
    headers = {"Host": "localhost", "Content-Type": "application/json", **({"Cookie": cookie} if signed_in else {})}
    if timing == "before":
        _enable()
    options = await client.post("/api/auth/passkeys/options", headers=headers, json={"name": "新しい端末"})
    payload = json.dumps({"attempt": (await options.get_json())["attempt"], "credential": {}}).encode()
    if timing == "saving":
        original = auth_store.editing

        def editing() -> typing.Any:
            _enable()
            return original()

        monkeypatch.setattr(auth_store, "editing", editing)
    accepted.clear()
    path = "/api/auth/passkeys" if operation == "register" else f"/api/auth/passkeys/{other['id']}/delete"
    async with client.request(path, method="POST", headers=headers) as connection:
        await connection.send(payload[:5])
        await accepted.wait()
        if timing == "body":
            _enable()
        await connection.send(payload[5:])
        await connection.send_complete()
    response = await connection.as_response()
    names = {item["name"] for item in auth_store.passkey_list()["items"]}
    before = {"試験の端末", "別の端末"}
    if changed:
        assert response.status_code == 200
        assert names == (before | {"新しい端末"} if operation == "register" else {"試験の端末"})
    else:
        assert response.status_code == 403
        assert (await response.get_json())["code"] == "reauthenticate"
        assert names == before


@pytest.mark.asyncio
async def test_open_event_stream_stops_before_the_next_event(tmp_path: pathlib.Path) -> None:
    app = _serve_app(tmp_path)
    cookie = _signed_in()
    _enable()
    sent: asyncio.Queue[dict[str, typing.Any]] = asyncio.Queue()
    connected, ended = asyncio.Event(), asyncio.Event()
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/api/updates",
        "raw_path": b"/api/updates",
        "query_string": b"",
        "root_path": "",
        "headers": [(b"host", b"localhost"), (b"cookie", cookie.encode())],
        "client": ("127.0.0.1", 1),
        "server": ("127.0.0.1", 28766),
        "extensions": {},
    }

    async def receive() -> dict[str, typing.Any]:
        if not connected.is_set():
            connected.set()
            return {"type": "http.request", "body": b"", "more_body": False}
        await ended.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, typing.Any]) -> None:
        await sent.put(message)
        if message["type"] == "http.response.body" and not message["more_body"]:
            ended.set()

    request = asyncio.create_task(app(scope, receive, send))
    assert (await sent.get())["status"] == 200
    subscribed = b""
    while subscribed.count(b".subscribed\n") < 3:
        subscribed += (await sent.get())["body"]
    with auth_store.editing() as record:
        record["sessions"].clear()
    app.config["SERVE_STATE"].publish()
    await request
    assert [sent.get_nowait() for _ in range(sent.qsize())] == [{"type": "http.response.body", "body": b"", "more_body": False}]


@pytest.mark.asyncio
async def test_unreadable_setting_keeps_login_required(tmp_path: pathlib.Path) -> None:
    app = _serve_app(tmp_path)
    _signed_in()
    _enable()
    client = app.test_client(use_cookies=False)
    assert (await client.get("/api/repos")).status_code == 401
    config_settings.config_file_path().write_text("{", encoding="utf-8")
    assert (await client.get("/api/repos")).status_code == 401


@pytest.mark.asyncio
@pytest.mark.parametrize("host", ["127.0.0.1:28766", "[::1]:28766", "192.0.2.1"])
async def test_address_cannot_register(tmp_path: pathlib.Path, host: str) -> None:
    client = _serve_app(tmp_path).test_client()
    refused = await client.post("/api/auth/passkeys/options", headers={"Host": host}, json={"name": "a"})
    assert refused.status_code == 400
    assert "IPアドレス" in (await refused.get_json())["error"]


@pytest.mark.asyncio
async def test_websocket_needs_login() -> None:
    cookie = _signed_in()
    _enable()
    reached: list[str] = []
    sent: list[dict[str, typing.Any]] = []

    async def inner(scope: dict[str, typing.Any], _receive: object, _send: object) -> None:
        reached.append(scope["path"])

    async def send(message: dict[str, typing.Any]) -> None:
        sent.append(message)

    gate = auth.Gate(inner, "試験")
    await gate({"type": "websocket", "path": "/new", "headers": []}, None, send)
    assert (reached, sent) == ([], [{"type": "websocket.close", "code": 1008}])
    await gate({"type": "websocket", "path": "/new", "headers": [(b"cookie", cookie.encode())]}, None, send)
    assert reached == ["/new"]


@pytest.mark.asyncio
async def test_web_push_reaches_only_signed_in_browsers(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = _serve_app(tmp_path)
    client = app.test_client(use_cookies=False)
    push = web_push.WebPush(web_push.default_directory())
    own, other = (f"https://fcm.googleapis.com/fcm/send/{name}" for name in ("own", "other"))
    for endpoint in (own, other):
        push.update_subscription(endpoint, {"endpoint": endpoint, "keys": {}})
    received: list[str] = []

    def deliver(subscription: dict[str, typing.Any], *_args: object) -> int:
        received.append(subscription["endpoint"])
        return 201

    monkeypatch.setattr(web_push, "_send", deliver)
    cookie = _signed_in()
    assert push.notify("題", "./").subscribed == 2
    _enable()
    received.clear()
    assert push.notify("題", "./").subscribed == 0
    checked = await client.post("/api/web-push", headers={"Cookie": cookie}, json={"endpoint": own, "check": True})
    assert await checked.get_json() == {"subscribed": True}
    assert push.notify("題", "./").delivered == 1
    assert received == [own]
    with auth_store.editing() as record:
        token = auth_store.start_session(record, record["passkeys"][0]["id"], replaces=cookie.partition("=")[2])
    assert push.notify("題", "./").subscribed == 1
    auth_store.end_session(token)
    assert push.notify("題", "./").subscribed == 0


@pytest.mark.parametrize(
    ("purpose", "host", "accepted"), [("login", "a", True), ("login", "b", False), ("register", "a", False)]
)
def test_challenge_is_used_once_for_its_purpose_and_host(purpose: str, host: str, accepted: bool) -> None:
    attempts = auth._Attempts()  # noqa: SLF001
    key = attempts.add("login", "a", None)
    if accepted:
        assert attempts.take(key, purpose, host).host == "a"
    else:
        with pytest.raises(ActionableError):
            attempts.take(key, purpose, host)
    with pytest.raises(ActionableError):
        attempts.take(key, "login", "a")
