from __future__ import annotations

import base64
import contextlib
import dataclasses
import json
import os
import pathlib
import secrets
import threading
import time
import urllib.parse
from collections.abc import Iterator, Mapping
from typing import Any

import httpx
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from agent_toolkit._atk import config, oauth
from agent_toolkit._common import json_file, storage_locations
from agent_toolkit._common.atomic_file import atomic_write

AUTH_FILENAME = "entra-auth.json"
_OLD_AUTH_FILENAME = "mail-auth.json"
LOGIN_URL = "https://login.microsoftonline.com"
GRAPH_URL = "https://graph.microsoft.com/v1.0"
SCOPE = "https://graph.microsoft.com/Mail.Read https://graph.microsoft.com/Mail.Send offline_access"
REQUEST_TIMEOUT_SECONDS = 15.0
_ASSERTION_SECONDS = 300
_ASSERTION_TYPE = "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"
SENT_MESSAGES = "/me/mailFolders/sentitems/messages"
_AUTH_LOCK = threading.RLock()


class MailError(Exception):
    pass


class MailConfigError(MailError):
    pass


class MailLoginError(MailError):
    """ログインし直すまで直らない失敗。 pyfltr: allow-comment(判断の理由)"""


class SyncLostError(MailError):
    pass


class NotFoundError(MailError):
    pass


@dataclasses.dataclass(frozen=True)
class Settings:
    tenant: str
    client: str
    certificate: str

    @property
    def complete(self) -> bool:
        return bool(self.tenant and self.client and self.certificate)


def configured_settings() -> Settings:
    return Settings(
        *(
            config.resolve_mutable_setting(key).strip()
            for key in ("entra_tenant_id", "entra_client_id", "entra_certificate_file")
        )
    )


def auth_file_path() -> pathlib.Path:
    return storage_locations.config_dir() / AUTH_FILENAME


def load_auth() -> dict[str, Any] | None:
    path = auth_file_path()
    if not path.exists():
        with contextlib.suppress(FileNotFoundError):
            path.with_name(_OLD_AUTH_FILENAME).replace(path)
    return json_file.read_object(path)


def save_auth(data: dict[str, Any]) -> None:
    path = auth_file_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with _AUTH_LOCK:
        atomic_write(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        if os.name != "nt":
            with contextlib.suppress(OSError):
                path.chmod(0o600)


def clear_auth() -> bool:
    with _AUTH_LOCK:
        try:
            auth_file_path().unlink()
        except FileNotFoundError:
            return False
        return True


def usable_auth(settings: Settings) -> dict[str, Any] | None:
    auth = load_auth()
    if not settings.complete or auth is None or auth.get("expired"):
        return None
    return auth if (auth.get("tenant"), auth.get("client")) == (settings.tenant, settings.client) else None


def _encoded(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _read_certificate(location: str) -> tuple[rsa.RSAPrivateKey, x509.Certificate]:
    path = pathlib.Path(location).expanduser()
    try:
        data = path.read_bytes()
        key = serialization.load_pem_private_key(data, password=None)
        certificate = x509.load_pem_x509_certificate(data)
    except OSError as error:
        raise MailConfigError(f"証明書のファイルを読めません: {path}（{error.strerror}）") from error
    except (ValueError, TypeError) as error:
        raise MailConfigError(
            f"証明書のファイルに、パスフレーズのない秘密鍵と証明書をPEM形式で入れてください: {path}"
        ) from error
    if not isinstance(key, rsa.RSAPrivateKey) or key.public_key() != certificate.public_key():
        raise MailConfigError(f"証明書と、対になるRSAの秘密鍵を1つのファイルに入れてください: {path}")
    return key, certificate


def _token_url(settings: Settings) -> str:
    return f"{LOGIN_URL}/{settings.tenant}/oauth2/v2.0/token"


def _client_assertion(settings: Settings) -> str:
    key, certificate = _read_certificate(settings.certificate)
    now = int(time.time())
    header = {"alg": "PS256", "typ": "JWT", "x5t#S256": _encoded(certificate.fingerprint(hashes.SHA256()))}
    claims = {
        "aud": _token_url(settings),
        "iss": settings.client,
        "sub": settings.client,
        "jti": secrets.token_urlsafe(16),
        "iat": now,
        "nbf": now,
        "exp": now + _ASSERTION_SECONDS,
    }
    signed = ".".join(_encoded(json.dumps(part, separators=(",", ":")).encode()) for part in (header, claims))
    signature = key.sign(
        signed.encode("ascii"), padding.PSS(padding.MGF1(hashes.SHA256()), hashes.SHA256().digest_size), hashes.SHA256()
    )
    return f"{signed}.{_encoded(signature)}"


def start_login(settings: Settings, redirect_uri: str) -> tuple[str, dict[str, Any]]:
    if not settings.complete:
        raise MailConfigError("entra_tenant_id・entra_client_id・entra_certificate_fileを全部保存してください")
    _read_certificate(settings.certificate)
    verifier, challenge = oauth.pkce_pair()
    state = secrets.token_urlsafe(32)
    query = urllib.parse.urlencode(
        {
            "client_id": settings.client,
            "response_type": "code",
            "redirect_uri": redirect_uri,
            "response_mode": "query",
            "scope": SCOPE,
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
    )
    pending = {"state": state, "redirect_uri": redirect_uri, "code_verifier": verifier, "created_at": time.time()}
    return f"{LOGIN_URL}/{settings.tenant}/oauth2/v2.0/authorize?{query}", pending


def _request_token(settings: Settings, fields: Mapping[str, str], client: httpx.Client) -> dict[str, Any]:
    try:
        response = client.post(
            _token_url(settings),
            data={
                "client_id": settings.client,
                "scope": SCOPE,
                "client_assertion_type": _ASSERTION_TYPE,
                "client_assertion": _client_assertion(settings),
                **fields,
            },
        )
        payload = response.json()
    except (httpx.HTTPError, ValueError) as error:
        raise MailError(f"Microsoftのログインへ接続できません: {error}") from error
    if not isinstance(payload, dict):
        raise MailError("Microsoftのログインの応答を読めません")
    if response.status_code < 400 and isinstance(payload.get("access_token"), str):
        return payload
    reason = next(iter(str(payload.get("error_description") or payload.get("error") or "").splitlines()), "")
    failure = f"Microsoftがログインを断りました（HTTP {response.status_code}）。{reason}"
    if payload.get("error") in ("invalid_grant", "interaction_required"):
        raise MailLoginError(failure)
    raise MailError(failure)


def _token_fields(payload: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "access_token": payload["access_token"],
        "refresh_token": payload.get("refresh_token"),
        "expires_at": time.time() + float(payload.get("expires_in", 3600)),
    }


def finish_login(settings: Settings, pending: Mapping[str, Any], code: str, *, client: httpx.Client | None = None) -> None:
    with client or httpx.Client(timeout=REQUEST_TIMEOUT_SECONDS) as http:
        payload = _request_token(
            settings,
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": str(pending["redirect_uri"]),
                "code_verifier": str(pending["code_verifier"]),
            },
            http,
        )
        if not payload.get("refresh_token"):
            raise MailError("ログインを保つ許可（offline_access）がありません。アプリの許可を確かめてください")
        auth = {"tenant": settings.tenant, "client": settings.client, **_token_fields(payload), "since": time.time()}
        auth["address"] = _own_address(Mailbox(settings, auth, http))
    save_auth(auth)


def _own_address(mailbox: Mailbox) -> str:
    page = mailbox.get(SENT_MESSAGES, {"$select": "sender", "$orderby": "sentDateTime desc", "$top": "25"})
    for message in page.get("value", ()):
        if address := addresses([message.get("sender")]):
            return address.pop()
    raise MailError(
        "「送信済み」にメールがないため、自分のアドレスを確かめられません。自分宛てにメールを1通送ってから、もう一度ログインしてください"
    )


def addresses(recipients: object) -> set[str]:
    found = set()
    for recipient in recipients if isinstance(recipients, list) else []:
        email = recipient.get("emailAddress") if isinstance(recipient, dict) else None
        address = email.get("address") if isinstance(email, dict) else None
        # Exchangeの内部形式（`/O=...`）で返ることがある。 pyfltr: allow-comment(外部制約)
        if isinstance(address, str) and "@" in address:
            found.add(address.casefold())
    return found


class Mailbox:
    def __init__(self, settings: Settings, auth: dict[str, Any], client: httpx.Client) -> None:
        self._settings = settings
        self._auth = auth
        self._client = client

    @property
    def address(self) -> str:
        return str(self._auth["address"])

    @property
    def since(self) -> float:
        return float(self._auth["since"])

    def logged_in(self) -> bool:
        auth = load_auth()
        return auth is not None and auth.get("refresh_token") == self._auth["refresh_token"]

    def _refresh(self) -> None:
        try:
            payload = _request_token(
                self._settings,
                {"grant_type": "refresh_token", "refresh_token": str(self._auth["refresh_token"])},
                self._client,
            )
        except MailLoginError:
            self._store({"expired": True})
            raise
        self._store({key: value for key, value in _token_fields(payload).items() if value is not None})

    def _store(self, changes: dict[str, Any]) -> None:
        used = self._auth["refresh_token"]
        self._auth.update(changes)
        # 待つ間に解除か別のログインが済んでいれば、その結果を古い値で戻さない。 pyfltr: allow-comment(判断の理由)
        with _AUTH_LOCK:
            current = load_auth()
            if current is not None and current.get("refresh_token") == used:
                save_auth(self._auth)

    def _send(self, method: str, url: str, **options: Any) -> httpx.Response:
        if self._auth["expires_at"] - 60 <= time.time():
            self._refresh()
        headers = {
            "Authorization": f"Bearer {self._auth['access_token']}",
            "Prefer": 'IdType="ImmutableId", outlook.body-content-type="text"',
        }
        target = url if url.startswith("https://") else GRAPH_URL + url
        try:
            response = self._client.request(method, target, headers=headers, **options)
        except httpx.HTTPError as error:
            raise MailError(f"Microsoft Graphへ接続できません: {error}") from error
        if response.status_code < 400:
            return response
        reason = _graph_reason(response)
        if response.status_code == 410 or "syncstatenotfound" in reason.casefold():
            raise SyncLostError("メールの続きの位置が失われました")
        if response.status_code == 401:
            self._store({"expires_at": 0})
        failure = NotFoundError if response.status_code == 404 else MailError
        raise failure(f"Microsoft Graphが断りました（HTTP {response.status_code}）。{reason}")

    def get(self, url: str, params: Mapping[str, str] | None = None) -> dict[str, Any]:
        try:
            payload = self._send("GET", url, params=params).json()
        except ValueError as error:
            raise MailError("Microsoft Graphの応答を読めません") from error
        if not isinstance(payload, dict):
            raise MailError("Microsoft Graphの応答を読めません")
        return payload

    def changes(self, link: str | None, since: str) -> Iterator[tuple[list[dict[str, Any]], str | None]]:
        params: Mapping[str, str] | None = None
        url = link
        if url is None:
            url = f"{SENT_MESSAGES}/delta"
            params = {
                "$select": "subject,toRecipients,ccRecipients,bccRecipients,sender,sentDateTime,hasAttachments",
                "$filter": f"receivedDateTime ge {since}",
            }
        while url is not None:
            page = self.get(url, params)
            params = None
            url = page.get("@odata.nextLink")
            yield [item for item in page.get("value", ()) if isinstance(item, dict)], page.get("@odata.deltaLink")

    def new_text(self, message: str) -> str:
        payload = self.get(f"/me/messages/{urllib.parse.quote(message, safe='')}", {"$select": "uniqueBody"})
        body = payload.get("uniqueBody")
        return str(body.get("content") or "") if isinstance(body, dict) else ""

    def send(self, subject: str, text: str, *, reply_to: str | None = None) -> None:
        message = {
            "subject": subject,
            "body": {"contentType": "Text", "content": text},
            "toRecipients": [{"emailAddress": {"address": self.address}}],
        }
        if reply_to is not None:
            # ユーザーが返信を消していれば、新しいメールで送る。 pyfltr: allow-comment(判断の理由)
            with contextlib.suppress(NotFoundError):
                self._send("POST", f"/me/messages/{urllib.parse.quote(reply_to, safe='')}/reply", json={"message": message})
                return
        self._send("POST", "/me/sendMail", json={"message": message})


def _graph_reason(response: httpx.Response) -> str:
    try:
        error = response.json()["error"]
        return f"{error['code']}: {error['message']}"
    except ValueError, KeyError, TypeError:
        return ""


def open_mailbox(settings: Settings, client: httpx.Client) -> Mailbox | None:
    auth = usable_auth(settings)
    return Mailbox(settings, auth, client) if auth is not None else None
