from __future__ import annotations

import base64
import datetime
import json
import pathlib
import time
import urllib.parse
from typing import Any

import httpx
import pytest
import quart
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.x509.oid import NameOID

from agent_toolkit._atk import config, mail_graph
from agent_toolkit._atk.serve import mail_routes, mail_sync, wi_operations
from agent_toolkit._atk.wi import frontmatter, uwi_thread
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.wi_bodies import question_message
from agent_toolkit._testing.wi_entry_files import entry_path

_ME = "Me@example.com"
_UWI = "20261227-090000-001.md"
_QUESTION = "どの案を選びますか？"


def _recipients(*addresses: str) -> list[dict[str, Any]]:
    return [{"emailAddress": {"address": address}} for address in addresses]


class FakeMicrosoft:
    # 応答の形: https://learn.microsoft.com/en-us/graph/api/message-delta pyfltr: allow-comment(外部制約)
    def __init__(self, certificate: x509.Certificate) -> None:
        self._certificate = certificate
        self.mails: list[dict[str, Any]] = []
        self.received: list[dict[str, Any]] = []
        self.login_expired = False
        self.lost_links: set[int] = set()
        self.token_requests = 0
        self.write("以前のメール", "本文")

    def write(self, subject: str, text: str, *, to: tuple[str, ...] = (_ME,), attached: bool = False) -> str:
        ident = f"mail/{len(self.mails)}="
        self.mails.append(
            {
                "id": ident,
                "subject": subject,
                "sender": _recipients(_ME)[0],
                "toRecipients": _recipients(*to),
                "ccRecipients": [],
                "bccRecipients": [],
                "hasAttachments": attached,
                "text": text,
            }
        )
        return ident

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "login.microsoftonline.com":
            return self._token(request)
        assert request.headers["Authorization"] == "Bearer access"
        path = urllib.parse.unquote(request.url.path.removeprefix("/v1.0"))
        if request.method == "POST":
            return self._send(path, json.loads(request.content)["message"])
        if path.endswith("/delta"):
            return self._delta(request.url.params)
        if path.endswith("/sentitems/messages"):
            return httpx.Response(200, json={"value": [{"id": "m", "sender": _recipients(_ME)[0]}]})
        mail = next(mail for mail in self.mails if mail["id"] == path.removeprefix("/me/messages/"))
        return httpx.Response(200, json={"uniqueBody": {"contentType": "text", "content": mail["text"]}})

    def _token(self, request: httpx.Request) -> httpx.Response:
        self.token_requests += 1
        fields = dict(urllib.parse.parse_qsl(request.content.decode()))
        signed, _, signature = fields["client_assertion"].rpartition(".")
        key = self._certificate.public_key()
        assert isinstance(key, rsa.RSAPublicKey)
        key.verify(
            base64.urlsafe_b64decode(signature + "=="),
            signed.encode(),
            padding.PSS(padding.MGF1(hashes.SHA256()), hashes.SHA256().digest_size),
            hashes.SHA256(),
        )
        if self.login_expired:
            error = {"error": "invalid_grant", "error_description": "AADSTS70008: 期限切れ\r\nTrace ID: x"}
            return httpx.Response(400, json=error)
        return httpx.Response(200, json={"access_token": "access", "refresh_token": "refresh", "expires_in": 3600})

    def _delta(self, params: httpx.QueryParams) -> httpx.Response:
        start = int(params.get("from", 0))
        if start in self.lost_links:
            return httpx.Response(410, json={"error": {"code": "SyncStateNotFound", "message": "gone"}})
        page = self.mails[start : start + 2]
        end = start + len(page)
        kind = "deltaLink" if end == len(self.mails) else "nextLink"
        shown = [{key: value for key, value in mail.items() if key != "text"} for mail in page]
        link = f"{mail_graph.GRAPH_URL}{mail_graph.SENT_MESSAGES}/delta?from={end}"
        return httpx.Response(200, json={"value": shown, f"@odata.{kind}": link})

    def _send(self, path: str, message: dict[str, Any]) -> httpx.Response:
        assert message["toRecipients"] == _recipients(_ME.casefold())
        reply_to = path.removeprefix("/me/messages/").removesuffix("/reply") if path.endswith("/reply") else None
        if reply_to is not None and all(mail["id"] != reply_to for mail in self.mails):
            return httpx.Response(404, json={"error": {"code": "ErrorItemNotFound", "message": "gone"}})
        mail = {"subject": message["subject"], "text": message["body"]["content"], "reply_to": reply_to}
        self.received.append(mail)
        self.write(mail["subject"], mail["text"])
        return httpx.Response(202)


@pytest.fixture(name="microsoft")
def _microsoft_fixture(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> FakeMicrosoft:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "atk")])
    now = datetime.datetime.now(datetime.UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(now)
        .not_valid_after(now + datetime.timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    pem = tmp_path / "mail.pem"
    pem.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
        + certificate.public_bytes(serialization.Encoding.PEM)
    )
    config.save_mutable_settings({"mail_tenant_id": "tenant", "mail_client_id": "client", "mail_certificate_file": str(pem)})
    fake = FakeMicrosoft(certificate)
    client = httpx.Client
    monkeypatch.setattr(
        mail_graph.httpx, "Client", lambda **options: client(transport=httpx.MockTransport(fake.handle), **options)
    )
    return fake


@pytest.fixture(name="notes")
def _notes_fixture(tmp_path: pathlib.Path) -> pathlib.Path:
    notes = git_repository.init_repository(tmp_path / "notes", commit_message="初期状態")
    metadata = {"target_repo": "github.com/example/repo", "type": "uwi", "state": "inbox"}
    entry_path(notes, _UWI).write_text(question_message(_QUESTION, ("A案", "B案"), frontmatter=metadata), encoding="utf-8")
    return notes


@pytest.fixture(name="sync")
def _sync_fixture(microsoft: FakeMicrosoft, notes: pathlib.Path) -> mail_sync.MailSync:
    settings = mail_graph.configured_settings()
    _url, pending = mail_graph.start_login(settings, "http://localhost/callback")
    mail_graph.finish_login(settings, pending, "code")
    assert microsoft.token_requests == 1
    return mail_sync.MailSync(wi_operations.Operations(notes), mail_sync.default_path())


def _thread(notes: pathlib.Path) -> uwi_thread.Thread:
    return uwi_thread.parse(uwi_thread.body_of(entry_path(notes, _UWI).read_text(encoding="utf-8")))


def _agent_post(notes: pathlib.Path, post: uwi_thread.Post) -> None:
    path = entry_path(notes, _UWI)
    text = path.read_text(encoding="utf-8")
    last = uwi_thread.last_user_post(text)
    path.write_text(uwi_thread.add_agent_post(text, post, read_post=last.id if last else None)[0], encoding="utf-8")


def _awis(notes: pathlib.Path) -> list[pathlib.Path]:
    return [path for path in notes.rglob("*.md") if path.name != _UWI]


def test_question_is_mailed_once_and_the_reply_is_saved_as_its_answer(
    microsoft: FakeMicrosoft, notes: pathlib.Path, sync: mail_sync.MailSync
) -> None:
    sync.run()
    sync.run()
    (question,) = microsoft.received
    assert _QUESTION in question["text"] and "2. B案" in question["text"]
    assert not _thread(notes).has_user_post()

    reply = microsoft.write(f"RE: {question['subject']}", "2\r\n\r\n急がない。\r\n\r\niPhoneから送信")
    sync.run()
    sync.run()
    (answer,) = [post for post in _thread(notes).posts if post.is_user]
    assert answer.body.strip() == "B案\n\n急がない。"
    assert len(microsoft.received) == 1

    _agent_post(notes, uwi_thread.agent_post("B案で進める。", kind=uwi_thread.KIND_REPLY))
    sync.run()
    sync.run()
    assert len(microsoft.received) == 2
    assert "B案で進める。" in microsoft.received[1]["text"] and microsoft.received[1]["reply_to"] == reply


def test_only_new_mail_to_oneself_with_the_mark_becomes_an_awi_that_confirms_its_plan(
    microsoft: FakeMicrosoft, notes: pathlib.Path, sync: mail_sync.MailSync
) -> None:
    sync.run()
    question = microsoft.received[0]["subject"]
    microsoft.write("買い物", "牛乳")
    microsoft.write("AWI: 他人にも送った依頼", "本文", to=(_ME, "other@example.com"))
    microsoft.write(f"FW: {question}", "1", to=("other@example.com",))
    microsoft.write("AWI: 一覧を速くする", "開くのが遅い。", attached=True)
    microsoft.write("awi：", "")
    sync.run()
    sync.run()
    (path,) = _awis(notes)
    text = path.read_text(encoding="utf-8")
    assert "一覧を速くする" in text and "開くのが遅い。" in text
    parsed = frontmatter.parse_frontmatter(text)
    assert parsed is not None and parsed[0]["confirm_plan"]
    assert not _thread(notes).has_user_post()
    attachment, empty = [mail["text"] for mail in microsoft.received[1:]]
    assert "添付は取り込んでいません" in attachment and "新しいメールで送ってください" in empty


def test_reply_to_a_replaced_question_is_returned_instead_of_answering_the_new_one(
    microsoft: FakeMicrosoft, notes: pathlib.Path, sync: mail_sync.MailSync
) -> None:
    sync.run()
    old = microsoft.received[0]["subject"]
    question, _more, _type = uwi_thread.question_input_from_json(
        json.dumps(
            {
                "question": "消してよいですか？",
                "choices": [{"label": "消す"}, {"label": "残す"}],
                "reason": "理由",
                "verification": "不要（選好）",
            }
        )
    )
    _agent_post(notes, uwi_thread.agent_post("", kind=uwi_thread.KIND_QUESTION, question=question))
    microsoft.write(f"RE: {old}", "1")
    sync.run()
    assert not _thread(notes).has_user_post()
    returned, asked = microsoft.received[1:]
    assert "新しい問い" in returned["text"] and returned["reply_to"]
    assert "消してよいですか？" in asked["text"]


def test_reading_again_from_the_start_does_not_repeat_what_was_taken_in(
    microsoft: FakeMicrosoft, notes: pathlib.Path, sync: mail_sync.MailSync
) -> None:
    sync.run()
    microsoft.write(f"RE: {microsoft.received[0]['subject']}", "1")
    microsoft.write("AWI: 依頼", "")
    sync.run()
    microsoft.lost_links = {len(microsoft.mails)}
    sync.run()
    assert len(_awis(notes)) == 1
    assert [post.body.strip() for post in _thread(notes).posts if post.is_user] == ["A案"]
    assert len(microsoft.received) == 1


def test_expired_login_stops_the_exchange_until_the_next_login(microsoft: FakeMicrosoft, sync: mail_sync.MailSync) -> None:
    auth = mail_graph.load_auth()
    assert auth is not None
    mail_graph.save_auth({**auth, "expires_at": time.time()})
    microsoft.login_expired = True
    sync.run()
    last = sync.last()
    assert last is not None and "AADSTS70008" in last["error"]
    assert mail_graph.usable_auth(mail_graph.configured_settings()) is None
    requests = microsoft.token_requests
    sync.run()
    assert microsoft.token_requests == requests and not microsoft.received


@pytest.mark.asyncio
async def test_login_from_the_settings_screen(microsoft: FakeMicrosoft, notes: pathlib.Path) -> None:
    del microsoft
    app = quart.Quart(__name__)
    mail_routes.register(app, wi_operations.Operations(notes))
    client = app.test_client()
    status = await (await client.get("/api/mail/status")).get_json()
    assert (status["configured"], status["connected"]) == (True, False)
    started = await (await client.post("/api/mail/oauth/start", json={})).get_json()
    query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(started["authorize_url"]).query))
    assert query["redirect_uri"] == status["redirect_uri"]
    callback = urllib.parse.urlsplit(status["redirect_uri"]).path

    refused = await client.get(f"{callback}?state={query['state']}&error=access_denied&error_description=AADSTS65001")
    assert "AADSTS65001" in await refused.get_data(as_text=True)
    replayed = await client.get(f"{callback}?state={query['state']}&code=code")
    assert "やり直してください" in await replayed.get_data(as_text=True)
    assert mail_graph.load_auth() is None

    started = await (await client.post("/api/mail/oauth/start", json={})).get_json()
    query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(started["authorize_url"]).query))
    await client.get(f"{callback}?state={query['state']}&code=code")
    status = await (await client.get("/api/mail/status")).get_json()
    assert status["connected"] and status["address"] == _ME.casefold()

    await client.post("/api/mail/oauth/disconnect")
    status = await (await client.get("/api/mail/status")).get_json()
    assert (status["connected"], status["saved"]) == (False, False)
