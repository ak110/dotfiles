from __future__ import annotations

import base64
import datetime
import functools
import json
import pathlib
import threading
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
from agent_toolkit._atk.serve import entra_routes, mail_sync, wi_operations
from agent_toolkit._atk.wi import frontmatter, uwi_thread
from agent_toolkit._atk.wi import sync as wi_sync
from agent_toolkit._common import wi_archive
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
        self.refuse_sending = False
        self.deleted: set[str] = set()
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
            if self.refuse_sending:
                return httpx.Response(503, json={"error": {"code": "serviceNotAvailable", "message": "busy"}})
            return self._send(path, json.loads(request.content)["message"])
        if path.endswith("/delta"):
            return self._delta(request.url.params)
        if path.endswith("/sentitems/messages"):
            return httpx.Response(200, json={"value": [{"id": "m", "sender": _recipients(_ME)[0]}]})
        if path.removeprefix("/me/messages/") in self.deleted:
            return httpx.Response(404, json={"error": {"code": "ErrorItemNotFound", "message": "gone"}})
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
    config.save_mutable_settings({"entra_tenant_id": "tenant", "entra_client_id": "client", "entra_certificate_file": str(pem)})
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
    return mail_sync.MailSync(wi_operations.Operations(notes), mail_sync.default_path(), threading.Event())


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
            }
        )
    )
    _agent_post(notes, uwi_thread.agent_post("", kind=uwi_thread.KIND_QUESTION, question=question))
    microsoft.write(f"RE: {old}", "1")
    sync.run()
    assert not _thread(notes).has_user_post()
    asked, returned = microsoft.received[1:]
    assert "新しい問い" in returned["text"] and returned["reply_to"]
    assert "消してよいですか？" in asked["text"]
    assert asked["subject"].startswith("消してよいですか？ [atk ")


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
    last = sync.last(0)
    assert last is not None and "AADSTS70008" in last["error"]
    assert mail_graph.usable_auth(mail_graph.configured_settings()) is None
    requests = microsoft.token_requests
    sync.run()
    assert microsoft.token_requests == requests and not microsoft.received


def test_mail_is_taken_in_once_while_the_notice_about_it_cannot_be_sent(
    microsoft: FakeMicrosoft, notes: pathlib.Path, sync: mail_sync.MailSync
) -> None:
    sync.run()
    microsoft.write("AWI: 依頼", "", attached=True)
    microsoft.write(f"RE: {microsoft.received[0]['subject']}", "1", attached=True)
    microsoft.write("AWI:", "")
    microsoft.refuse_sending = True
    sync.run()
    _agent_post(notes, uwi_thread.agent_post("A案で進める。", kind=uwi_thread.KIND_REPLY))
    sync.run()
    microsoft.refuse_sending = False
    sync.run()
    sync.run()
    assert len(_awis(notes)) == 1
    assert len([post for post in _thread(notes).posts if post.is_user]) == 1
    notices = [mail["text"] for mail in microsoft.received if "お知らせ" in mail["text"]]
    assert len(notices) == 3 and "新しいメールで送ってください" in notices[2]


async def _last_error(notes: pathlib.Path, sync: mail_sync.MailSync, monkeypatch: pytest.MonkeyPatch) -> str | None:
    app = quart.Quart(__name__)
    with monkeypatch.context() as patch:
        patch.setattr(mail_sync, "MailSync", lambda *_args: sync)
        entra_routes.register(app, wi_operations.Operations(notes), threading.Event())
    status = await (await app.test_client().get("/api/entra/status")).get_json()
    return status["last"]["error"]


@pytest.mark.parametrize(
    "broken",
    [
        b"",
        b"{",
        b"[]",
        b"{}",
        b"\xff",
        {"processed": {"id": None}},
        {"sent": {"id": None}},
        {"threads": {"wi": {}}},
        {"notes": [None]},
        {"since": 1e30},
        {"last": {"at": None}},
    ],
)
@pytest.mark.asyncio
async def test_unreadable_state_stops_mail_until_repaired(
    microsoft: FakeMicrosoft,
    notes: pathlib.Path,
    sync: mail_sync.MailSync,
    monkeypatch: pytest.MonkeyPatch,
    broken: bytes | dict[str, Any],
) -> None:
    microsoft.write("AWI: 依頼", "本文")
    sync.run()
    path = mail_sync.default_path()
    saved = path.read_bytes()
    if isinstance(broken, dict):
        broken = json.dumps(json.loads(saved) | broken).encode()
    path.write_bytes(broken)
    microsoft.mails.pop()
    sync.run()
    assert path.read_bytes() == broken
    assert len(_awis(notes)) == len(microsoft.received) == 1
    assert "mail.json" in (await _last_error(notes, sync, monkeypatch) or "")
    path.write_bytes(saved)
    sync.run()
    assert await _last_error(notes, sync, monkeypatch) is None


@pytest.mark.asyncio
async def test_corrected_answer_stays_last_when_saving_the_first_reply_fails_once(
    microsoft: FakeMicrosoft, notes: pathlib.Path, sync: mail_sync.MailSync, monkeypatch: pytest.MonkeyPatch
) -> None:
    sync.run()
    subject = f"RE: {microsoft.received[0]['subject']}"
    microsoft.write(subject, "1")
    microsoft.write(subject, "2")
    microsoft.write("AWI: 別件", "本文", attached=True)
    with monkeypatch.context() as patch:
        answer = wi_operations.Operations.answer_uwi
        failures = iter([RuntimeError("別の操作と競合しました")])

        def answer_after_a_conflict(*args: Any, **options: Any) -> bool:
            if (failure := next(failures, None)) is not None:
                raise failure
            return answer(*args, **options)

        patch.setattr(wi_operations.Operations, "answer_uwi", answer_after_a_conflict)
        sync.run()
    assert "取り込" in (await _last_error(notes, sync, monkeypatch) or "")
    assert len(_awis(notes)) == 1 and len(microsoft.received) == 2
    sync.run()
    assert await _last_error(notes, sync, monkeypatch) is None
    assert [post.body.strip() for post in _thread(notes).posts if post.is_user] == ["A案", "B案"]


def test_reply_and_question_wait_while_git_rewrites_the_uwi(
    microsoft: FakeMicrosoft, notes: pathlib.Path, sync: mail_sync.MailSync
) -> None:
    sync.run()
    path = entry_path(notes, _UWI)
    text = path.read_text(encoding="utf-8")
    path.write_text("", encoding="utf-8")
    sync.run()
    path.write_text(text, encoding="utf-8")
    sync.run()
    assert len(microsoft.received) == 1

    microsoft.write(f"RE: {microsoft.received[0]['subject']}", "1")
    path.unlink()
    received = threading.Event()

    def rewrite() -> None:
        with wi_sync.repo_lock(notes):
            received.set()
            time.sleep(0.2)
            path.write_text(text, encoding="utf-8")

    writer = threading.Thread(target=rewrite)
    writer.start()
    received.wait()
    sync.run()
    writer.join()
    assert _thread(notes).has_user_post()
    assert len(microsoft.received) == 1


def _restarted(notes: pathlib.Path) -> mail_sync.MailSync:
    return mail_sync.MailSync(wi_operations.Operations(notes), mail_sync.default_path(), threading.Event())


@pytest.mark.parametrize("later", ["nothing", "reply", "question"])
def test_mail_reflected_before_an_interruption_is_not_reflected_again(
    microsoft: FakeMicrosoft, notes: pathlib.Path, sync: mail_sync.MailSync, monkeypatch: pytest.MonkeyPatch, later: str
) -> None:
    sync.run()
    sync.run()
    microsoft.write(f"RE: {microsoft.received[0]['subject']}", "1")
    microsoft.write("AWI: 依頼", "本文")

    save = mail_sync.atomic_write

    def stop(path: pathlib.Path, text: str, *, reflected: str, **options: Any) -> None:
        if reflected == "回答" or _awis(notes):
            raise KeyboardInterrupt
        save(path, text, **options)

    for reflected in ("回答", "AWI"):
        with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
            patch.setattr(mail_sync, "atomic_write", functools.partial(stop, reflected=reflected))
            _restarted(notes).run()
        assert _thread(notes).has_user_post()
        if reflected == "回答" and later != "nothing":
            _agent_post(notes, _follow_up(later))
    assert len(_awis(notes)) == 1

    resumed = _restarted(notes)
    resumed.run()
    resumed.run()
    assert len(_awis(notes)) == 1
    assert [post.body.strip() for post in _thread(notes).posts if post.is_user] == ["A案"]
    assert not [mail for mail in microsoft.received if "お知らせ" in mail["text"]]
    assert len(microsoft.received) == (1 if later == "nothing" else 2)


def _follow_up(kind: str) -> uwi_thread.Post:
    if kind == "reply":
        return uwi_thread.agent_post("A案で進める。", kind=uwi_thread.KIND_REPLY)
    question, _more, _type = uwi_thread.question_input_from_json(
        json.dumps({"question": "いつ始めますか？", "choices": [{"label": "今日"}, {"label": "明日"}]})
    )
    return uwi_thread.agent_post("", kind=uwi_thread.KIND_QUESTION, question=question)


@pytest.mark.parametrize("broken", ["identity", "sharing"])
@pytest.mark.asyncio
async def test_mail_waits_until_the_repository_is_repaired(
    microsoft: FakeMicrosoft, notes: pathlib.Path, sync: mail_sync.MailSync, monkeypatch: pytest.MonkeyPatch, broken: str
) -> None:
    sync.run()
    git_repository.commit_all(notes, "UWI")
    branch = git_repository.git_output(notes, "branch", "--show-current")
    if broken == "sharing":
        git_repository.run_git(notes, "remote", "add", "origin", str(notes / "missing"))
    microsoft.write(f"RE: {microsoft.received[0]['subject']}", "1")
    microsoft.write("AWI: 依頼", "本文")
    with monkeypatch.context() as patch:
        if broken == "identity":
            patch.setenv("GIT_AUTHOR_NAME", "")
        else:
            git_repository.run_git(notes, "checkout", "--detach")
        for _ in range(2):
            sync.run()
            assert "取り込" in (await _last_error(notes, sync, monkeypatch) or "")
            assert len(microsoft.received) == 1
    if broken == "sharing":
        git_repository.run_git(notes, "checkout", branch)
    sync.run()
    assert await _last_error(notes, sync, monkeypatch) is None
    (awi,) = _awis(notes)
    assert "依頼" in awi.read_text(encoding="utf-8")
    assert [post.body.strip() for post in _thread(notes).posts if post.is_user] == ["A案"]
    assert len(microsoft.received) == 1
    assert git_repository.git_output(notes, "status", "--porcelain") == ""


@pytest.mark.parametrize("failed", ["interrupted", "commit"])
def test_resumed_mail_commits_only_its_own_item(
    microsoft: FakeMicrosoft, notes: pathlib.Path, sync: mail_sync.MailSync, monkeypatch: pytest.MonkeyPatch, failed: str
) -> None:
    sync.run()
    git_repository.commit_all(notes, "UWI")
    microsoft.write(f"RE: {microsoft.received[0]['subject']}", "1")
    microsoft.write("AWI: 依頼", "本文")
    save = mail_sync.atomic_write

    def stop(path: pathlib.Path, text: str, **options: Any) -> None:
        if _thread(notes).has_user_post():
            raise KeyboardInterrupt
        save(path, text, **options)

    with monkeypatch.context() as patch:
        if failed == "commit":
            patch.setenv("GIT_AUTHOR_NAME", "")
            sync.run()
        else:
            patch.setattr(mail_sync, "atomic_write", stop)
            with pytest.raises(KeyboardInterrupt):
                sync.run()
    assert _thread(notes).has_user_post()
    (notes / "memo.txt").write_text("書きかけ", encoding="utf-8")
    git_repository.run_git(notes, "add", "memo.txt")
    _restarted(notes).run()
    assert len(_awis(notes)) == 1
    assert git_repository.git_output(notes, "status", "--porcelain") == "A  memo.txt"


@pytest.mark.parametrize("corrected", ["B案", ""])
def test_answer_corrected_on_the_screen_is_not_followed_by_the_mailed_one(
    microsoft: FakeMicrosoft, notes: pathlib.Path, sync: mail_sync.MailSync, monkeypatch: pytest.MonkeyPatch, corrected: str
) -> None:
    sync.run()
    git_repository.commit_all(notes, "UWI")
    microsoft.write(f"RE: {microsoft.received[0]['subject']}", "1")
    with monkeypatch.context() as patch:
        patch.setenv("GIT_AUTHOR_NAME", "")
        sync.run()
    assert _thread(notes).has_user_post()
    wi_operations.Operations(notes).answer_uwi(_UWI, corrected)
    _restarted(notes).run()
    assert [post.body.strip() for post in _thread(notes).posts if post.is_user] == [corrected] * bool(corrected)
    assert len(microsoft.received) == 1
    assert git_repository.git_output(notes, "status", "--porcelain") == ""


def test_resumed_reply_to_an_archived_item_commits_the_ledger_too(
    microsoft: FakeMicrosoft, notes: pathlib.Path, sync: mail_sync.MailSync, monkeypatch: pytest.MonkeyPatch
) -> None:
    sync.run()
    path = entry_path(notes, _UWI)
    closed = path.read_text(encoding="utf-8").replace("state: inbox", "state: rejected")
    path.write_text(closed, encoding="utf-8")
    git_repository.commit_all(notes, "閉じたUWI")
    relative = path.relative_to(notes).as_posix()
    commit, blob = (git_repository.git_output(notes, "rev-parse", name) for name in ("HEAD", f"HEAD:{relative}"))
    metadata = {"type": "uwi", "state": "rejected", "target_repo": "github.com/example/repo"}
    ledger = wi_archive.ledger_path(notes, _UWI[:6])
    ledger.parent.mkdir()
    ledger.write_bytes(wi_archive.encode({_UWI: wi_archive.Record(relative, commit, blob, metadata, False, None, "")}))
    path.unlink()
    git_repository.commit_all(notes, "退避")
    microsoft.write(f"RE: {microsoft.received[0]['subject']}", "1")
    with monkeypatch.context() as patch:
        patch.setenv("GIT_AUTHOR_NAME", "")
        sync.run()
    _restarted(notes).run()
    assert [post.body.strip() for post in _thread(notes).posts if post.is_user] == ["A案"]
    assert not wi_archive.records(notes)
    assert git_repository.git_output(notes, "status", "--porcelain") == ""


def test_resumed_approval_commits_only_the_item_made_from_the_same_report(notes: pathlib.Path) -> None:
    names = [_UWI, "20261227-090000-002.md", "20261227-090000-003.md"]
    for name, source in zip(names, ("issues/1", "issues/1", "issues/2"), strict=True):
        text = frontmatter.serialize_frontmatter({"type": "awi", "state": "inbox", "github_source": source}, "本文")
        entry_path(notes, name).write_text(text, encoding="utf-8")
    git_repository.run_git(notes, "add", "-A")
    wi_operations.Operations(notes).commit_saved(filename=_UWI)
    left = entry_path(notes, names[2]).relative_to(notes).as_posix()
    assert git_repository.git_output(notes, "status", "--porcelain") == f"A  {left}"


def test_mail_deleted_after_it_was_listed_does_not_stop_the_exchange(
    microsoft: FakeMicrosoft, notes: pathlib.Path, sync: mail_sync.MailSync
) -> None:
    microsoft.deleted.add(microsoft.write("AWI: 消した依頼", "本文"))
    microsoft.write("AWI: 残した依頼", "本文")
    sync.run()
    assert len(_awis(notes)) == 1
    assert len(microsoft.received) == 1


@pytest.mark.parametrize("ending", ["logout", "stop"])
def test_exchange_ends_before_the_next_change_after_logout_or_stop(
    microsoft: FakeMicrosoft, notes: pathlib.Path, monkeypatch: pytest.MonkeyPatch, sync: mail_sync.MailSync, ending: str
) -> None:
    microsoft.write("AWI: 依頼", "本文")
    read = mail_graph.Mailbox.new_text

    def end_while_reading(mailbox: mail_graph.Mailbox, message: str) -> str:
        text = read(mailbox, message)
        if ending == "logout":
            mail_graph.clear_auth()
        else:
            sync.stopping.set()
        return text

    monkeypatch.setattr(mail_graph.Mailbox, "new_text", end_while_reading)
    sync.run()
    assert not _awis(notes) and not microsoft.received
    assert (mail_graph.load_auth() is None) == (ending == "logout")


def test_request_sent_while_the_login_was_expired_is_taken_in_after_the_next_login(
    microsoft: FakeMicrosoft, notes: pathlib.Path, sync: mail_sync.MailSync, monkeypatch: pytest.MonkeyPatch
) -> None:
    sync.run()
    before = json.loads(mail_sync.default_path().read_text(encoding="utf-8"))["since"]
    auth = mail_graph.load_auth()
    assert auth is not None
    mail_graph.save_auth({**auth, "expired": True})
    microsoft.write("AWI: 依頼", "本文")
    settings = mail_graph.configured_settings()
    clock = time.time
    monkeypatch.setattr(time, "time", lambda: clock() + 86400)
    _url, pending = mail_graph.start_login(settings, "http://localhost/callback")
    mail_graph.finish_login(settings, pending, "code")
    login = mail_graph.load_auth()
    assert login is not None
    assert sync.last(login["since"]) is None

    microsoft.lost_links = {len(microsoft.mails) - 1}
    starts: list[str] = []
    changes = mail_graph.Mailbox.changes
    monkeypatch.setattr(
        mail_graph.Mailbox, "changes", lambda self, link, since: starts.append(since) or changes(self, link, since)
    )
    sync.run()
    assert datetime.datetime.fromisoformat(starts[-1]).timestamp() <= before
    assert len(_awis(notes)) == 1


@pytest.mark.asyncio
async def test_login_from_the_settings_screen(microsoft: FakeMicrosoft, notes: pathlib.Path) -> None:
    del microsoft
    app = quart.Quart(__name__)
    entra_routes.register(app, wi_operations.Operations(notes), threading.Event())
    client = app.test_client()
    status = await (await client.get("/api/entra/status")).get_json()
    assert (status["configured"], status["connected"]) == (True, False)
    started = await (await client.post("/api/entra/oauth/start", json={})).get_json()
    query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(started["authorize_url"]).query))
    assert query["redirect_uri"] == status["redirect_uri"]
    callback = urllib.parse.urlsplit(status["redirect_uri"]).path

    refused = await client.get(f"{callback}?state={query['state']}&error=access_denied&error_description=AADSTS65001")
    assert "AADSTS65001" in await refused.get_data(as_text=True)
    replayed = await client.get(f"{callback}?state={query['state']}&code=code")
    assert "やり直してください" in await replayed.get_data(as_text=True)
    assert mail_graph.load_auth() is None

    started = await (await client.post("/api/entra/oauth/start", json={})).get_json()
    query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(started["authorize_url"]).query))
    await client.get(f"{callback}?state={query['state']}&code=code")
    status = await (await client.get("/api/entra/status")).get_json()
    assert status["connected"] and status["address"] == _ME.casefold()

    mail_graph.auth_file_path().rename(mail_graph.auth_file_path().with_name("mail-auth.json"))
    status = await (await client.get("/api/entra/status")).get_json()
    assert status["connected"], "改名の前に保存したログインを使えない"

    await client.post("/api/entra/oauth/disconnect")
    status = await (await client.get("/api/entra/status")).get_json()
    assert (status["connected"], status["saved"]) == (False, False)
