import asyncio
import collections.abc
import html
import http.cookies
import ipaddress
import json
import logging
import secrets
import time
import typing
import urllib.parse

import fido2.server
import fido2.utils
import fido2.webauthn
import quart

from agent_toolkit._atk import auth_store
from agent_toolkit._atk import service_versions as versions
from agent_toolkit._atk.serve import assets, retained
from agent_toolkit._atk.serve.shell_routes import json_no_store, safe_base_path
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._common.next_action import ActionableError, for_error

logger = logging.getLogger(__name__)

LOGIN_OPTIONS_PATH = "/api/auth/login/options"
LOGIN_PATH = "/api/auth/login"
_PUBLIC_PATHS = frozenset(
    {
        versions.IDENTITY_PATH,
        LOGIN_OPTIONS_PATH,
        LOGIN_PATH,
        "/static/login.js",
        "/static/passkey.js",
        "/static/app.css",
        "/favicon.svg",
    }
)
_ATTEMPT_SECONDS = 5 * 60
_ATTEMPT_LIMIT = 256
_RECENT_SECONDS = 5 * 60
_REPLACED_SECONDS = 10
# 画面が操作と関係なく送る記録で、ユーザーのデータを変えない。 pyfltr: allow-comment(判断の理由)
_TIMINGS_PATH = "/api/timings"

_CROSS_SITE = {"error": "別のサイトからは操作できません。atk serveの画面を直接開いて操作してください。"}
_NO_EMBEDDING = (b"content-security-policy", b"frame-ancestors 'none'")

_OUTER_ORIGIN = "atk_serve.outer_origin"

_LOGIN_REQUIRED = {
    "error": "ログインが必要です。別のタブでこの画面を開いてログインすると、入力を残したまま続けられます。",
    "code": "login_required",
}


def _headers(scope: dict[str, typing.Any]) -> dict[bytes, bytes]:
    return {name.lower(): value for name, value in scope["headers"]}


def _session_token(scope: dict[str, typing.Any], record: auth_store.Record) -> str | None:
    wanted = auth_store.cookie_name(record)
    for name, value in scope["headers"]:
        if name.lower() != b"cookie":
            continue
        for part in value.decode("latin-1").split(";"):
            key, _, content = part.strip().partition("=")
            if key == wanted:
                return content
    return None


def _cookie(record: auth_store.Record, token: str, *, secure: bool) -> str:
    morsel: http.cookies.Morsel[str] = http.cookies.Morsel()
    morsel.set(auth_store.cookie_name(record), token, token)
    morsel["path"] = "/"
    morsel["max-age"] = str(auth_store.SESSION_SECONDS if token else 0)
    morsel["httponly"] = True
    morsel["samesite"] = "Lax"
    if secure:
        morsel["secure"] = True
    return morsel.OutputString()


class SiteGuard:
    """CookieのSameSiteは同じサイトの別のホスト・ポートを区別しないため、ログインの有無によらず確かめる。
    暗号化した通信では、別のサイトのフォーム送信もService Workerが同じサイトの要求として送り直し、ログインの
    Cookieが付く。
    送信元は復号した後の`Origin`に残るため、自分の画面の送信元を示す外側の`Origin`と比べる。
    画面の応答ヘッダーも内側だけにある。
    このため、最も外側と、復号した後の両方へ置く。 pyfltr: allow-comment(判断の理由)
    """

    def __init__(self, inner: typing.Any) -> None:
        self._inner = inner

    async def __call__(self, scope: dict[str, typing.Any], receive: typing.Any, send: typing.Any) -> None:
        if scope.get("type") != "http":
            await self._inner(scope, receive, send)
            return

        async def guarded_send(message: dict[str, typing.Any]) -> None:
            if message["type"] == "http.response.start":
                headers = [item for item in message.get("headers", ()) if item[0].lower() != _NO_EMBEDDING[0]]
                message = {**message, "headers": [*headers, _NO_EMBEDDING]}
            await send(message)

        headers = _headers(scope)
        origin = headers.get(b"origin")
        outer_origin = scope.setdefault(_OUTER_ORIGIN, origin)
        other_site = headers.get(b"sec-fetch-site") in (b"cross-site", b"same-site") or (
            origin is not None and origin != outer_origin
        )
        if other_site and scope["method"] not in ("GET", "HEAD"):
            body = json.dumps(_CROSS_SITE, ensure_ascii=False)
            await _respond(guarded_send, 403, b"application/json; charset=utf-8", body)
            return
        await self._inner(scope, receive, guarded_send)


class Gate:
    def __init__(self, inner: typing.Any, hostname: str) -> None:
        self._inner = inner
        self.hostname = hostname
        self._enabled = auth_store.enabled()
        self._replaced: dict[str, tuple[str, float]] = {}

    def replacing(self, record: auth_store.Record, token: str) -> None:
        """ログインし直す前に送った読み取りと所要の記録は、Cookieを入れ替えた後に届くことがある。
        断ると、画面が読み直され、操作の結果が消える。 pyfltr: allow-comment(判断の理由)
        """
        now = time.monotonic()
        self._replaced = {key: item for key, item in self._replaced.items() if now - item[1] < _REPLACED_SECONDS}
        if (session := auth_store.find_session(record, token)) is not None:
            self._replaced[session["digest"]] = (session["id"], now)

    def _replacement(self, record: auth_store.Record, token: str) -> auth_store.Session | None:
        login, replaced_at = self._replaced.get(auth_store.token_digest(token), ("", 0.0))
        if not login or time.monotonic() - replaced_at >= _REPLACED_SECONDS:
            return None
        return next((item for item in record["sessions"] if item["id"] == login), None)

    def enabled(self) -> bool:
        try:
            self._enabled = auth_store.enabled()
        except (OSError, ValueError) as error:
            logger.warning("認証の設定を読めないため、直前の値（%s）を使います: %s", self._enabled, error)
        return self._enabled

    def _session(self, scope: dict[str, typing.Any]) -> tuple[auth_store.Record, str, auth_store.Session] | None:
        try:
            record = auth_store.load()
        except ValueError as error:
            logger.error("%s", error)  # noqa: TRY400  # 記録を読めない理由だけを残し、要求は断る
            return None
        if record is None or not (token := _session_token(scope, record)):
            return None
        session = auth_store.find_session(record, token)
        if session is None and (scope.get("method") in ("GET", "HEAD") or _route_path(scope) == _TIMINGS_PATH):
            session = self._replacement(record, token)
        return (record, token, session) if session is not None else None

    def _current(self, scope: dict[str, typing.Any]) -> bool:
        """応答を待つ間にログインし直すと、延長のCookieが新しいCookieを古いものへ戻す。
        pyfltr: allow-comment(判断の理由)
        """
        found = self._session(scope)
        return found is not None and found[2]["digest"] == auth_store.token_digest(found[1])

    def _allowed(self, scope: dict[str, typing.Any]) -> bool:
        return not self.enabled() or _route_path(scope) in _PUBLIC_PATHS or self._session(scope) is not None

    async def __call__(self, scope: dict[str, typing.Any], receive: typing.Any, send: typing.Any) -> None:
        if scope.get("type") == "websocket" and not self._allowed(scope):
            await send({"type": "websocket.close", "code": 1008})
            return
        if scope.get("type") != "http":
            await self._inner(scope, receive, send)
            return
        if not self._allowed(scope):
            await self._refuse(scope, send)
            return
        renewed: str | None = None
        if self.enabled() and (found := self._session(scope)) is not None:
            record, token, session = found
            scope = {**scope, "atk_session": session}
            if auth_store.needs_touch(session):
                await asyncio.to_thread(auth_store.touch_session, token)
                renewed = _cookie(record, token, secure=scope.get("scheme") == "https")
        streaming = False

        async def guarded_send(message: dict[str, typing.Any]) -> None:
            nonlocal streaming
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", ()))
                streaming = any(
                    name.lower() == b"content-type" and value.startswith(b"text/event-stream") for name, value in headers
                )
                if (
                    renewed is not None
                    and not any(name.lower() == b"set-cookie" for name, _value in headers)
                    and self._current(scope)
                ):
                    headers.append((b"set-cookie", renewed.encode("latin-1")))
                message = {**message, "headers": headers}
            elif streaming and not self._allowed(scope):
                await send({"type": "http.response.body", "body": b"", "more_body": False})
                raise asyncio.CancelledError
            await send(message)

        await self._inner(scope, receive, guarded_send)

    async def _refuse(self, scope: dict[str, typing.Any], send: typing.Any) -> None:
        headers = _headers(scope)
        mode = headers.get(b"sec-fetch-mode")
        navigation = mode == b"navigate" if mode is not None else b"text/html" in headers.get(b"accept", b"")
        if navigation and scope["method"] == "GET" and not _route_path(scope).startswith(("/api/", "/static/")):
            body = await asyncio.to_thread(_login_page, scope, self.hostname)
            content_type = b"text/html; charset=utf-8"
        else:
            body = json.dumps(_LOGIN_REQUIRED, ensure_ascii=False)
            content_type = b"application/json; charset=utf-8"
        await _respond(send, 401, content_type, body, (b"x-atk-login", b"required"))


async def _respond(send: typing.Any, status: int, content_type: bytes, body: str, *headers: tuple[bytes, bytes]) -> None:
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [(b"content-type", content_type), (b"cache-control", b"no-store"), *headers],
        }
    )
    await send({"type": "http.response.body", "body": body.encode("utf-8"), "more_body": False})


def _route_path(scope: dict[str, typing.Any]) -> str:
    root = scope.get("root_path") or ""
    path: str = scope["path"]
    return path[len(root) :] if root and path.startswith(root + "/") else path


def _login_page(scope: dict[str, typing.Any], hostname: str) -> str:
    try:
        record = auth_store.load()
    except ValueError:
        record = None
    passkeys = record["passkeys"] if record else []
    host = _hostname(_headers(scope).get(b"host", b"").decode("latin-1"))
    base_path = safe_base_path(scope.get("root_path") or "")
    bootstrap = {
        "base_path": base_path,
        "registered": any(item["rp_id"] == host for item in passkeys),
        "registered_hosts": sorted({item["rp_id"] for item in passkeys}),
    }
    return (
        assets.LOGIN_HTML.replace("__BASE_PATH_HTML__", html.escape(base_path, quote=True))
        .replace("__HOST_NAME__", html.escape(hostname))
        .replace("__LOGIN_BOOTSTRAP_JSON__", json.dumps(bootstrap, ensure_ascii=False).replace("</", "<\\/"))
    )


def _hostname(host: str) -> str:
    try:
        return urllib.parse.urlsplit(f"//{host}").hostname or ""
    except ValueError:
        return ""


def _is_address(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def _is_localhost(host: str) -> bool:
    return host == "localhost" or host.endswith(".localhost")


def _server(host: str) -> fido2.server.Fido2Server:
    if not host or _is_address(host):
        raise WebInputError(
            "IPアドレスのURLではパスキーを使えません",
            next_action="`http://localhost:<ポート>/`か、HTTPSのホスト名のURLで開き直す",
        )

    def verify_origin(origin: str) -> bool:
        parts = urllib.parse.urlsplit(origin)
        return parts.hostname == host and (parts.scheme == "https" or (parts.scheme == "http" and _is_localhost(host)))

    return fido2.server.Fido2Server(
        fido2.webauthn.PublicKeyCredentialRpEntity(id=host, name="atk serve"),
        attestation=fido2.webauthn.AttestationConveyancePreference.NONE,
        verify_origin=verify_origin,
        verify_top_origin=fido2.server.reject_cross_origin,
        timeout=_ATTEMPT_SECONDS * 1000,
    )


class _Attempt(typing.NamedTuple):
    purpose: str
    host: str
    state: typing.Any
    name: str
    started: float


class _Attempts:
    def __init__(self) -> None:
        self._items: dict[str, _Attempt] = {}

    def add(self, purpose: str, host: str, state: typing.Any, name: str = "") -> str:
        now = time.monotonic()
        self._items = {key: item for key, item in self._items.items() if now - item.started < _ATTEMPT_SECONDS}
        while len(self._items) >= _ATTEMPT_LIMIT:
            del self._items[next(iter(self._items))]
        key = secrets.token_urlsafe(16)
        self._items[key] = _Attempt(purpose, host, state, name, now)
        return key

    def take(self, key: object, purpose: str, host: str) -> _Attempt:
        item = self._items.pop(key, None) if isinstance(key, str) else None
        if item is None or item.purpose != purpose or item.host != host or time.monotonic() - item.started >= _ATTEMPT_SECONDS:
            raise WebInputError("確認の期限が切れました", next_action="もう一度やり直す")
        return item


def _credential_data(passkey: auth_store.Passkey) -> fido2.webauthn.AttestedCredentialData:
    return fido2.webauthn.AttestedCredentialData(fido2.utils.websafe_decode(passkey["credential"]))


def _descriptors(passkeys: list[auth_store.Passkey]) -> list[fido2.webauthn.PublicKeyCredentialDescriptor]:
    return [
        fido2.webauthn.PublicKeyCredentialDescriptor(
            type=fido2.webauthn.PublicKeyCredentialType.PUBLIC_KEY,
            id=fido2.utils.websafe_decode(item["id"]),
            transports=[fido2.webauthn.AuthenticatorTransport(value) for value in item["transports"]] or None,
        )
        for item in passkeys
    ]


def _transports(credential: dict[str, typing.Any]) -> list[str]:
    known = {item.value for item in fido2.webauthn.AuthenticatorTransport}
    response = credential.get("response")
    values = response.get("transports") if isinstance(response, dict) else None
    return [value for value in values if isinstance(value, str) and value in known] if isinstance(values, list) else []


def _finish_login(attempt: _Attempt, credential: dict[str, typing.Any], replaces: str | None) -> tuple[auth_store.Record, str]:
    with auth_store.editing() as record:
        candidates = [item for item in record["passkeys"] if item["rp_id"] == attempt.host]
        verified = _server(attempt.host).authenticate_complete(
            attempt.state, [_credential_data(item) for item in candidates], credential
        )
        response = fido2.webauthn.AuthenticationResponse.from_dict(credential).response
        if response.user_handle and auth_store.base64_text(response.user_handle) != record["user"]:
            raise ValueError("Unknown user handle.")
        passkey = next(item for item in candidates if _credential_data(item).credential_id == verified.credential_id)
        counter = response.authenticator_data.counter
        if (counter or passkey["sign_count"]) and counter <= passkey["sign_count"]:
            logger.warning("パスキー「%s」の使用回数が増えていません。複製の疑いがあります", passkey["name"])
        passkey["sign_count"] = counter
        passkey["last_used_at"] = time.time()
        return record, auth_store.start_session(record, passkey["id"], replaces=replaces)


class _ConfirmationRequired(Exception):
    pass


def _finish_registration(
    attempt: _Attempt, credential: dict[str, typing.Any], confirm: collections.abc.Callable[[auth_store.Record], None]
) -> None:
    with auth_store.editing() as record:
        confirm(record)
        data = _server(attempt.host).register_complete(attempt.state, credential)
        found = data.credential_data
        assert found is not None  # noqa: S101  # register_completeが確かめている
        identifier = auth_store.base64_text(found.credential_id)
        if any(item["id"] == identifier for item in record["passkeys"]):
            raise ValueError("The credential is already registered.")
        record["passkeys"].append(
            {
                "id": identifier,
                "credential": auth_store.base64_text(bytes(found)),
                "rp_id": attempt.host,
                "name": attempt.name,
                "created_at": time.time(),
                "last_used_at": None,
                "sign_count": data.counter,
                "transports": _transports(credential),
            }
        )


def register(app: quart.Quart, gate: Gate) -> None:
    attempts = _Attempts()

    def host() -> str:
        return _hostname(quart.request.host)

    def current_session() -> auth_store.Session | None:
        return quart.request.scope.get("atk_session")  # type: ignore[union-attr]

    def token(record: auth_store.Record | None) -> str | None:
        return _session_token(typing.cast(dict[str, typing.Any], quart.request.scope), record) if record else None

    def confirm(record: auth_store.Record) -> None:
        """要求の最初に確かめるだけでは、本文を待つ間に有効になった後も保存してしまう。
        pyfltr: allow-comment(判断の理由)
        """
        session = current_session()
        if not gate.enabled():
            return
        found = next((item for item in record["sessions"] if session is not None and item["id"] == session["id"]), None)
        if found is None or time.time() - found["authenticated_at"] >= _RECENT_SECONDS:
            raise _ConfirmationRequired

    async def require_recent() -> None:
        confirm(await asyncio.to_thread(auth_store.load) or {"id": "", "user": "", "passkeys": [], "sessions": []})

    @app.errorhandler(_ConfirmationRequired)
    async def confirmation_required(_error: _ConfirmationRequired) -> tuple[quart.Response, int]:
        return json_no_store({"error": "パスキーでの確認が必要です。", "code": "reauthenticate"}), 403

    async def body() -> dict[str, typing.Any]:
        data = await quart.request.get_json(silent=True)
        if not isinstance(data, dict):
            raise WebInputError("JSONオブジェクトを指定してください", next_action="画面からやり直す")
        return data

    def credential_of(data: dict[str, typing.Any]) -> dict[str, typing.Any]:
        credential = data.get("credential")
        if not isinstance(credential, dict):
            raise WebInputError("パスキーの応答がありません", next_action="もう一度やり直す")
        return credential

    def options_response(options: typing.Any, attempt: str) -> quart.Response:
        return json_no_store({"attempt": attempt, "options": dict(options)["publicKey"]})

    def changed() -> None:
        retained.for_app(app).request("local-settings", invalidate=True)

    @app.post(LOGIN_OPTIONS_PATH)
    async def login_options() -> quart.Response:
        name = host()
        server = _server(name)
        record = await asyncio.to_thread(auth_store.load)
        passkeys = [item for item in record["passkeys"] if item["rp_id"] == name] if record else []
        if not passkeys:
            raise WebInputError(
                f"このURLのホスト名（{name}）に登録したパスキーはありません", next_action="登録した時のホスト名のURLで開く"
            )
        options, state = server.authenticate_begin(
            _descriptors(passkeys), user_verification=fido2.webauthn.UserVerificationRequirement.REQUIRED
        )
        return options_response(options, attempts.add("login", name, state))

    @app.post(LOGIN_PATH)
    async def login() -> quart.Response:
        data = await body()
        attempt = attempts.take(data.get("attempt"), "login", host())
        previous = await asyncio.to_thread(auth_store.load)
        replaces = token(previous)
        if previous is not None and replaces:
            gate.replacing(previous, replaces)
        try:
            record, value = await asyncio.to_thread(_finish_login, attempt, credential_of(data), replaces)
        except WebInputError, ActionableError:
            raise
        except (ValueError, KeyError, TypeError) as error:
            logger.warning("パスキーでのログインを断りました: %s", error)
            raise WebInputError(
                "パスキーを確認できませんでした",
                next_action=for_error(error, known="このatk serveに登録したパスキーを選んでやり直す"),
            ) from error
        response = json_no_store({"signed_in": True})
        response.headers.add("Set-Cookie", _cookie(record, value, secure=quart.request.scheme == "https"))
        return response

    @app.post("/api/auth/logout")
    async def logout() -> quart.Response:
        record = await asyncio.to_thread(auth_store.load)
        response = json_no_store({"signed_in": False})
        if record is not None and (value := token(record)):
            await asyncio.to_thread(auth_store.end_session, value)
            response.headers.add("Set-Cookie", _cookie(record, "", secure=quart.request.scheme == "https"))
        return response

    @app.post("/api/auth/passkeys/options")
    async def registration_options() -> quart.Response:
        data = await body()
        await require_recent()
        raw = data.get("name")
        label = raw.strip() if isinstance(raw, str) else ""
        if not label or len(label) > 60 or not label.isprintable():
            raise WebInputError("名前は1〜60文字で入力してください", next_action="どの端末のパスキーか分かる名前を入れる")
        name = host()
        server = _server(name)

        def prepare() -> auth_store.Record:
            with auth_store.editing() as record:
                return record

        record = await asyncio.to_thread(prepare)
        account = f"atk serve（{gate.hostname}）"
        options, state = server.register_begin(
            fido2.webauthn.PublicKeyCredentialUserEntity(
                id=fido2.utils.websafe_decode(record["user"]), name=account, display_name=account
            ),
            credentials=_descriptors([item for item in record["passkeys"] if item["rp_id"] == name]),
            resident_key_requirement=fido2.webauthn.ResidentKeyRequirement.REQUIRED,
            user_verification=fido2.webauthn.UserVerificationRequirement.REQUIRED,
        )
        return options_response(options, attempts.add("register", name, state, label))

    @app.post("/api/auth/passkeys")
    async def registration() -> quart.Response:
        data = await body()
        await require_recent()
        attempt = attempts.take(data.get("attempt"), "register", host())
        try:
            await asyncio.to_thread(_finish_registration, attempt, credential_of(data), confirm)
        except WebInputError, ActionableError:
            raise
        except (ValueError, KeyError, TypeError) as error:
            logger.warning("パスキーの登録を断りました: %s", error)
            raise WebInputError(
                "パスキーを登録できませんでした", next_action=for_error(error, known="もう一度やり直す")
            ) from error
        changed()
        return json_no_store({"registered": True})

    @app.post("/api/auth/passkeys/<passkey>/delete")
    async def deletion(passkey: str) -> quart.Response:
        try:
            await asyncio.to_thread(auth_store.delete_passkey, passkey, confirm)
        except ActionableError as error:
            raise WebInputError(error.reason, next_action=error.next_action) from error
        changed()
        return json_no_store({"deleted": True})
