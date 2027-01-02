from __future__ import annotations

import asyncio
import contextlib
import datetime
import hashlib
import json
import logging
import pathlib
import re
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from typing import Any, NotRequired, TypedDict

import httpx
import pydantic
import quart

from agent_toolkit._atk import mail_graph
from agent_toolkit._atk.serve import shell_routes, wi_operations
from agent_toolkit._atk.wi import add_drafts, constants, frontmatter, sync, uwi_thread, web_input
from agent_toolkit._common import json_file, state_paths
from agent_toolkit._common.atomic_file import atomic_write

_LOGGER = logging.getLogger(__name__)
SYNC_INTERVAL_SECONDS = 300.0
_LOCK_SECONDS = 30.0
_KEEP_SECONDS = 30 * 86400
_REPLAY_SECONDS = 3600
_OWN = "atkからの"
_MARKER = re.compile(r"\[atk (\d{8}-\d{6}-[\w-]+) ([0-9a-f]{12})\]")
_REQUEST = re.compile(r"\s*AWI\s*[:：]\s*(.*)", re.IGNORECASE)
_CHOICE = re.compile(r"[（(]?([0-9０-９]{1,2})[)）.．。、]?")
_SIGNATURE = re.compile(
    r"(?:Get|Sent from) .*(?:Outlook|iPhone|iPad|Android).*|.*(?:Outlook|iPhone|iPad|Android).*(?:を取得|から送信)"
)
_SUBJECT_LIMIT = 150


def default_path() -> pathlib.Path:
    return state_paths.state_dir() / "serve" / "mail.json"


def answer_text(text: str, choices: Iterable[str]) -> str:
    lines = [line.rstrip() for line in text.replace("\r\n", "\n").strip().split("\n")]
    if lines and _SIGNATURE.fullmatch(lines[-1].strip()):
        lines.pop()
    body = "\n".join(lines).strip()
    first, _, rest = body.partition("\n")
    labels = list(choices)
    if (number := _CHOICE.fullmatch(first.strip())) and 1 <= int(number[1]) <= len(labels):
        return "\n\n".join(filter(None, (labels[int(number[1]) - 1], rest.strip())))
    return body


def question_text(post: uwi_thread.Post) -> str:
    choices = [
        f"{number}. {choice.label}" + (f"\n   {choice.description}" if choice.description else "")
        for number, choice in enumerate(post.choices, 1)
    ]
    return "\n\n".join(
        filter(
            None,
            (
                f"{_OWN}確認事項です。このメールへ、番号か文章で返信してください。",
                post.question,
                "\n".join(choices),
                post.body.strip(),
                f"確かめ方: {post.verification}" if post.verification else None,
            ),
        )
    )


def repository_of(text: str, repositories: Iterable[str], short_names: Mapping[str, str]) -> str | None:
    first = text.strip().partition("\n")[0].strip().casefold()
    found = [
        name
        for name in repositories
        if first in (name.casefold(), name.rpartition("/")[2].casefold(), short_names.get(name, name).casefold())
    ]
    return found[0] if len(found) == 1 else None


def _digest(ident: str) -> str:
    return hashlib.sha256(ident.encode()).hexdigest()


class _Thread(TypedDict):
    message: str
    post: str
    at: pydantic.FiniteFloat


class _Note(TypedDict):
    subject: str
    text: str
    reply_to: str


class _Last(TypedDict):
    at: pydantic.FiniteFloat
    error: str | None


class _State(TypedDict):
    address: str
    since: pydantic.FiniteFloat
    sent: dict[str, pydantic.FiniteFloat]
    processed: dict[str, pydantic.FiniteFloat]
    threads: dict[str, _Thread]
    notes: list[_Note]
    link: NotRequired[str | None]
    last: NotRequired[_Last]


_STATE = pydantic.TypeAdapter(_State)


class _RefusedError(Exception):
    pass


class _HaltedError(Exception):
    pass


class MailSync:
    def __init__(self, operations: wi_operations.Operations, path: pathlib.Path, stopping: threading.Event) -> None:
        self._operations = operations
        self._path = path
        self._state: dict[str, Any] = {}
        self._read_failure: dict[str, Any] | None = None
        self.stopping = stopping
        self.wake: Callable[[], object] = lambda: None

    def last(self, login: float) -> dict[str, Any] | None:
        last = self._read_failure or (json_file.read_object(self._path) or {}).get("last")
        return last if isinstance(last, dict) and isinstance(last.get("at"), (int, float)) and last["at"] >= login else None

    def run(self) -> None:
        settings = mail_graph.configured_settings()
        if mail_graph.usable_auth(settings) is None:
            return
        started = time.time()
        error = None
        with httpx.Client(timeout=mail_graph.REQUEST_TIMEOUT_SECONDS) as client:
            mailbox = mail_graph.open_mailbox(settings, client)
            if mailbox is None:
                return
            try:
                self._state = self._load(mailbox)
            except (OSError, ValueError, OverflowError, RecursionError) as failure:
                message = "メール同期の状態を読めません。mail.json の内容と読み取り権限を確認してください。"
                self._read_failure = {"at": started, "error": message}
                _LOGGER.warning("%s (%s)", message, type(failure).__name__)
                return
            try:
                if not self._exchange(mailbox, started):
                    error = "一部のメールを取り込めませんでした。"
            except _HaltedError:
                return
            except mail_graph.MailError as failure:
                error = str(failure)
                _LOGGER.warning("メールを送受信できませんでした: %s", failure)
        self._state["last"] = {"at": started, "error": error}
        self._save()
        self._read_failure = None

    def _load(self, mailbox: mail_graph.Mailbox) -> dict[str, Any]:
        try:
            stored = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            pass
        else:
            state = _STATE.validate_python(stored, strict=True)
            if not state["address"]:
                raise ValueError("address")
            datetime.datetime.fromtimestamp(state["since"], datetime.UTC)
            if state["address"] == mailbox.address:
                return stored
        return {"address": mailbox.address, "since": mailbox.since, "sent": {}, "processed": {}, "threads": {}, "notes": []}

    def _exchange(self, mailbox: mail_graph.Mailbox, started: float) -> bool:
        try:
            complete = self._receive(mailbox)
        except mail_graph.SyncLostError:
            self._state["link"] = None
            complete = self._receive(mailbox)
        if complete:
            self._state["since"] = max(self._state["since"], started - _REPLAY_SECONDS)
            self._state["processed"] = {key: at for key, at in self._state["processed"].items() if started - at < _KEEP_SECONDS}
            self._save()
        self._ask(mailbox)
        self._report(mailbox)
        for note in list(self._state["notes"]):
            self._proceed(mailbox)
            mailbox.send(note["subject"], note["text"], reply_to=note["reply_to"])
            self._state["notes"].remove(note)
            self._save()
        return complete

    def _proceed(self, mailbox: mail_graph.Mailbox) -> None:
        if self.stopping.is_set() or not mailbox.logged_in():
            raise _HaltedError

    def _save(self) -> None:
        atomic_write(self._path, json.dumps(self._state, ensure_ascii=False), fsync=True)

    def _receive(self, mailbox: mail_graph.Mailbox) -> bool:
        moment = datetime.datetime.fromtimestamp(self._state["since"], datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        complete = True
        # 同じ問いへの返信を順番どおりに保存しないと、訂正する前の答えが最後の答えになる。 pyfltr: allow-comment(判断の理由)
        held: set[str] = set()
        for messages, link in mailbox.changes(self._state.get("link"), moment):
            for message in messages:
                marker = _MARKER.search(str(message.get("subject") or ""))
                if marker and marker[1] in held:
                    continue
                self._proceed(mailbox)
                try:
                    self._read(mailbox, message)
                except mail_graph.MailError, _HaltedError:
                    raise
                except Exception:  # noqa: BLE001  # 1通の失敗で、ほかのメールと確認事項の送信を止めない
                    complete = False
                    if marker:
                        held.add(marker[1])
                    _LOGGER.exception("メールの1通を取り込めませんでした。次の回でやり直します")
            if link is not None and complete:
                self._state["link"] = link
                self._save()
        return complete

    def _read(self, mailbox: mail_graph.Mailbox, message: Mapping[str, Any]) -> None:
        ident, subject = str(message.get("id")), str(message.get("subject") or "")
        marker, request = _MARKER.search(subject), _REQUEST.fullmatch(subject)
        if "@removed" in message or ident in self._state["processed"] or not (marker or request):
            return
        recipients = [message.get(key) for key in ("toRecipients", "ccRecipients", "bccRecipients")]
        shown = [item for listed in recipients if isinstance(listed, list) for item in listed]
        own = {mailbox.address} | mail_graph.addresses([message.get("sender")])
        # 他人へ転送した確認事項の文を、回答や承認として扱わない。 pyfltr: allow-comment(判断の理由)
        if not shown or not all((address := mail_graph.addresses([item])) and address <= own for item in shown):
            return
        try:
            text = mailbox.new_text(ident)
        except mail_graph.NotFoundError:
            return
        if text.lstrip().startswith(_OWN):
            if marker:
                self._state["sent"].setdefault(f"{marker[1]}#{marker[2]}", time.time())
        else:
            self._proceed(mailbox)
            try:
                note = (
                    self._answer(f"{marker[1]}.md", marker[2], ident, text)
                    if marker
                    else self._add(request[1] if request else "", ident, text)
                )
            except (web_input.WebInputError, wi_operations.WebApiInputError, _RefusedError) as error:
                reason = shell_routes.reason_without_cli_guidance(
                    error.reason if isinstance(error, web_input.WebInputError) else str(error)
                )
                note = f"{_OWN}お知らせです。このメールは取り込めませんでした。理由: {reason}"
            else:
                if note is None and message.get("hasAttachments"):
                    note = f"{_OWN}お知らせです。本文は取り込みました。添付は取り込んでいません。"
            if note is not None:
                self._state["notes"].append(
                    {"subject": subject if marker else f"RE: {subject}", "text": note, "reply_to": ident}
                )
        # 送信に失敗しても同じメールを取り込み直さないように、お知らせを送る前に控える。 pyfltr: allow-comment(判断の理由)
        self._state["processed"][ident] = time.time()
        self._save()

    def _thread(self, filename: str) -> tuple[str, uwi_thread.Thread]:
        content = self._operations.detail(constants.WI_STATE_INBOX, filename)["content"]
        thread = uwi_thread.parse_or_none(uwi_thread.body_of(content))
        if thread is None:
            raise FileNotFoundError(f"確認事項を読めません: {filename}")
        return content, thread

    def _settled_thread(self, filename: str) -> tuple[str, uwi_thread.Thread]:
        # Gitの受信はファイルを消してから書き直す。その途中を「ない」と読まない。 pyfltr: allow-comment(判断の理由)
        with sync.repo_lock(self._operations.private_notes, timeout=_LOCK_SECONDS):
            try:
                return self._thread(filename)
            except FileNotFoundError as error:
                raise _RefusedError(str(error)) from error

    def _answer(self, filename: str, post: str, ident: str, text: str) -> str | None:
        content, thread = self._settled_thread(filename)
        if self._state["threads"].get(filename, {}).get("message") == ident:
            # 前の回で保存した回答を、その後に画面で訂正したか取り消した時も、元の文で書き足さない。
            # pyfltr: allow-comment(判断の理由)
            self._operations.commit_saved(filename=filename)
            return None
        new_post = _digest(ident)[:12]
        # 保存の後に止まると、同じ返信をもう一度読む。その間に、後の投稿や新しい問いが付くことがある。 pyfltr: allow-comment(判断の理由)
        saved = next((item for item in thread.posts if item.id == new_post), None)
        if saved is None:
            index = thread.latest_question_index()
            if index is None or thread.posts[index].id != post:
                return f"{_OWN}お知らせです。この確認事項には後から新しい問いが出たため、返信を取り込みませんでした。新しい問いのメールへ返信してください。"
            answer = answer_text(text, (choice.label for choice in thread.posts[index].choices))
            last = thread.posts[-1]
            if last.is_user and last.body.strip() == answer.strip():
                saved = last
            else:
                try:
                    self._operations.answer_uwi(
                        filename, answer, expected_content=content, edit_latest=False, new_post_id=new_post
                    )
                except Exception:
                    with contextlib.suppress(FileNotFoundError):
                        if any(item.id == new_post for item in self._thread(filename)[1].posts):
                            self._remember(filename, ident, new_post)
                            self._save()
                    raise
        if saved is not None:
            self._operations.commit_saved(filename=filename)
            new_post = saved.id
        self._remember(filename, ident, new_post)
        return None

    def _remember(self, filename: str, ident: str, post: str) -> None:
        self._state["threads"][filename] = {"message": ident, "post": post, "at": time.time()}

    def _add(self, title: str, ident: str, text: str) -> str | None:
        body = "\n\n".join(filter(None, (title.strip(), text.strip())))
        if not body:
            return f"{_OWN}お知らせです。頼みたい作業を、件名の「AWI:」の後か本文に書いて、新しいメールで送ってください。"
        proposal = f"mail/{_digest(ident)}"
        metadata, content = frontmatter.parse_frontmatter(body) or ({}, f"\n{body}")
        added = self._operations.add(
            [frontmatter.serialize_frontmatter({**metadata, add_drafts.PROPOSAL_ID_KEY: proposal}, content)],
            entry_type=constants.WI_TYPE_AWI,
            target_repo=repository_of(text, *self._operations.repository_choices()) or constants.UNDECIDED_REPO,
            confirm_plan=True,
        )
        if not added:
            self._operations.commit_saved(proposal=proposal)
        return None

    def _ask(self, mailbox: mail_graph.Mailbox) -> None:
        entries, _warnings = self._operations.notification_entries()
        waiting = {
            f"{pathlib.PurePath(entry['filename']).stem}#{post}": entry["filename"]
            for entry in entries
            if entry["state"] in constants.WI_PROCESSABLE_STATES
            for post in entry.get("notify_posts") or ()
        }
        # 書きかけや保留で一時的に外れた問いを、戻った時にもう一度送らない。 pyfltr: allow-comment(判断の理由)
        self._state["sent"] = {
            key: at for key, at in self._state["sent"].items() if key in waiting or time.time() - at < _KEEP_SECONDS
        }
        for key, filename in sorted(waiting.items()):
            if key in self._state["sent"]:
                continue
            stem, _, ident = key.partition("#")
            try:
                thread = self._thread(filename)[1]
            except FileNotFoundError:
                continue
            post = next((post for post in thread.notifiable_agent_posts() if post.id == ident), None)
            if post is None:
                continue
            self._proceed(mailbox)
            # 返信（reply）では件名を替えられると公式文書にないため、目印が要る問いは新しいメールで送る。 pyfltr: allow-comment(外部制約)
            mailbox.send(f"{thread.shown_title()[:_SUBJECT_LIMIT]} [atk {stem} {ident}]", question_text(post))
            self._state["sent"][key] = time.time()
            self._save()

    def _report(self, mailbox: mail_graph.Mailbox) -> None:
        for filename, record in list(self._state["threads"].items()):
            if time.time() - record["at"] >= _KEEP_SECONDS:
                del self._state["threads"][filename]
                continue
            try:
                thread = self._thread(filename)[1]
            except FileNotFoundError:
                continue
            identifiers = [post.id for post in thread.posts]
            if record["post"] not in identifiers or (index := thread.latest_question_index()) is None:
                continue
            for post in thread.posts[identifiers.index(record["post"]) + 1 :]:
                if post.is_agent and post.kind != uwi_thread.KIND_QUESTION:
                    self._proceed(mailbox)
                    stem = pathlib.PurePath(filename).stem
                    mailbox.send(
                        f"RE: {thread.shown_title()[:_SUBJECT_LIMIT]} [atk {stem} {thread.posts[index].id}]",
                        f"{_OWN}返事です。\n\n{post.body.strip()}",
                        reply_to=record["message"],
                    )
                    record["post"] = post.id
                    self._save()


def register(app: quart.Quart, mail: MailSync) -> None:
    @app.while_serving
    async def exchange_mail():
        wanted = asyncio.Event()
        loop = asyncio.get_running_loop()
        mail.wake = lambda: loop.call_soon_threadsafe(wanted.set)

        def run_once() -> None:
            try:
                mail.run()
            except Exception:  # noqa: BLE001  # 定期の処理の境界。失敗を記録して次の回でやり直す
                _LOGGER.exception("メールの送受信に失敗しました")

        async def run() -> None:
            while not mail.stopping.is_set():
                wanted.clear()
                await asyncio.to_thread(run_once)
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(wanted.wait(), timeout=SYNC_INTERVAL_SECONDS)

        task = asyncio.create_task(run())
        yield
        mail.stopping.set()
        wanted.set()
        await task
