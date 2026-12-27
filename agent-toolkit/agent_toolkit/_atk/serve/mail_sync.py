from __future__ import annotations

import asyncio
import contextlib
import datetime
import json
import logging
import pathlib
import re
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from typing import Any

import httpx
import quart

from agent_toolkit._atk import mail_graph
from agent_toolkit._atk.serve import shell_routes, wi_operations
from agent_toolkit._atk.wi import constants, uwi_thread
from agent_toolkit._common import json_file, next_action, state_paths
from agent_toolkit._common.atomic_file import atomic_write

_LOGGER = logging.getLogger(__name__)
SYNC_INTERVAL_SECONDS = 300.0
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


class MailSync:
    def __init__(self, operations: wi_operations.Operations, path: pathlib.Path) -> None:
        self._operations = operations
        self._path = path
        self._state: dict[str, Any] = {}
        self.stopping = threading.Event()
        self.wake: Callable[[], object] = lambda: None

    def last(self) -> dict[str, Any] | None:
        return (json_file.read_object(self._path) or {}).get("last")

    def run(self) -> None:
        settings = mail_graph.configured_settings()
        if mail_graph.usable_auth(settings) is None:
            return
        error = None
        with httpx.Client(timeout=mail_graph.REQUEST_TIMEOUT_SECONDS) as client:
            mailbox = mail_graph.open_mailbox(settings, client)
            if mailbox is None:
                return
            stored = json_file.read_object(self._path) or {}
            self._state = stored if stored.get("address") == mailbox.address else {"address": mailbox.address}
            for key, empty in (("sent", []), ("processed", {}), ("threads", {})):
                self._state.setdefault(key, empty)
            try:
                self._exchange(mailbox)
            except mail_graph.MailError as failure:
                error = str(failure)
                _LOGGER.warning("メールを送受信できませんでした: %s", failure)
        self._state["last"] = {"at": time.time(), "error": error}
        self._save()

    def _exchange(self, mailbox: mail_graph.Mailbox) -> None:
        started = time.time()
        try:
            self._receive(mailbox)
        except mail_graph.SyncLostError:
            self._state["link"] = None
            self._receive(mailbox)
        self._state["received"] = started
        self._state["processed"] = {key: at for key, at in self._state["processed"].items() if started - at < _KEEP_SECONDS}
        self._save()
        self._ask(mailbox)
        self._report(mailbox)

    def _save(self) -> None:
        atomic_write(self._path, json.dumps(self._state, ensure_ascii=False), fsync=True)

    def _receive(self, mailbox: mail_graph.Mailbox) -> None:
        since = max(mailbox.since, self._state.get("received", 0) - _REPLAY_SECONDS)
        moment = datetime.datetime.fromtimestamp(since, datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        failed = False
        for messages, link in mailbox.changes(self._state.get("link"), moment):
            for message in messages:
                if self.stopping.is_set():
                    return
                try:
                    self._read(mailbox, message)
                except mail_graph.MailError:
                    raise
                except Exception:  # noqa: BLE001  # 1通の失敗で、ほかのメールと確認事項の送信を止めない
                    failed = True
                    _LOGGER.exception("メールの1通を取り込めませんでした。次の回でやり直します")
            if link is not None and not failed:
                self._state["link"] = link
                self._save()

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
        text = mailbox.new_text(ident)
        if text.lstrip().startswith(_OWN):
            if marker:
                self._state["sent"] = sorted({*self._state["sent"], f"{marker[1]}#{marker[2]}"})
        else:
            try:
                note = (
                    self._answer(f"{marker[1]}.md", marker[2], ident, text)
                    if marker
                    else self._add(request[1] if request else "", text)
                )
            except (next_action.ActionableError, wi_operations.WebApiInputError, FileNotFoundError) as error:
                reason = shell_routes.reason_without_cli_guidance(
                    error.reason if isinstance(error, next_action.ActionableError) else str(error)
                )
                note = f"{_OWN}お知らせです。このメールは取り込めませんでした。理由: {reason}"
            else:
                if note is None and message.get("hasAttachments"):
                    note = f"{_OWN}お知らせです。本文は取り込みました。添付は取り込んでいません。"
            if note is not None:
                mailbox.send(subject if marker else f"RE: {subject}", note, reply_to=ident)
        self._state["processed"][ident] = time.time()
        self._save()

    def _thread(self, filename: str) -> tuple[str, uwi_thread.Thread]:
        content = self._operations.detail(constants.WI_STATE_INBOX, filename)["content"]
        thread = uwi_thread.parse_or_none(uwi_thread.body_of(content))
        if thread is None:
            raise FileNotFoundError(f"確認事項を読めません: {filename}")
        return content, thread

    def _answer(self, filename: str, post: str, ident: str, text: str) -> str | None:
        content, thread = self._thread(filename)
        index = thread.latest_question_index()
        if index is None or thread.posts[index].id != post:
            return f"{_OWN}お知らせです。この確認事項には後から新しい問いが出たため、返信を取り込みませんでした。新しい問いのメールへ返信してください。"
        answer = answer_text(text, (choice.label for choice in thread.posts[index].choices))
        last = thread.posts[-1]
        # 保存の後に止まると、同じ返信をもう一度読む。 pyfltr: allow-comment(判断の理由)
        if not last.is_user or last.body.strip() != answer.strip():
            self._operations.answer_uwi(filename, answer, expected_content=content, edit_latest=False)
            last = self._thread(filename)[1].posts[-1]
        self._state["threads"][filename] = {"message": ident, "post": last.id, "at": time.time()}
        return None

    def _add(self, title: str, text: str) -> str | None:
        body = "\n\n".join(filter(None, (title.strip(), text.strip())))
        if not body:
            return f"{_OWN}お知らせです。頼みたい作業を、件名の「AWI:」の後か本文に書いて、新しいメールで送ってください。"
        self._operations.add(
            [body],
            entry_type=constants.WI_TYPE_AWI,
            target_repo=repository_of(text, *self._operations.repository_choices()) or constants.UNDECIDED_REPO,
            confirm_plan=True,
        )
        return None

    def _ask(self, mailbox: mail_graph.Mailbox) -> None:
        entries, _warnings = self._operations.notification_entries()
        waiting = {
            f"{pathlib.PurePath(entry['filename']).stem}#{post}": entry["filename"]
            for entry in entries
            if entry["state"] in constants.WI_PROCESSABLE_STATES
            for post in entry.get("notify_posts") or ()
        }
        self._state["sent"] = [key for key in self._state["sent"] if key in waiting]
        for key, filename in sorted(waiting.items()):
            if key in self._state["sent"]:
                continue
            if self.stopping.is_set():
                return
            thread = self._thread(filename)[1]
            posts = thread.notifiable_agent_posts()
            if not posts:
                continue
            stem, _, _post = key.partition("#")
            # 返信（reply）では件名を替えられると公式文書にないため、目印が要る問いは新しいメールで送る。 pyfltr: allow-comment(外部制約)
            mailbox.send(f"{thread.title[:_SUBJECT_LIMIT]} [atk {stem} {posts[0].id}]", question_text(posts[0]))
            self._state["sent"].append(key)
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
                if self.stopping.is_set():
                    return
                if post.is_agent and post.kind != uwi_thread.KIND_QUESTION:
                    stem = pathlib.PurePath(filename).stem
                    mailbox.send(
                        f"RE: {thread.title[:_SUBJECT_LIMIT]} [atk {stem} {thread.posts[index].id}]",
                        f"{_OWN}返事です。\n\n{post.body.strip()}",
                        reply_to=record["message"],
                    )
                    record["post"] = post.id
                    self._save()


def register(app: quart.Quart, sync: MailSync) -> None:
    @app.while_serving
    async def exchange_mail():
        wanted = asyncio.Event()
        loop = asyncio.get_running_loop()
        sync.wake = lambda: loop.call_soon_threadsafe(wanted.set)

        def run_once() -> None:
            try:
                sync.run()
            except Exception:  # noqa: BLE001  # 定期の処理の境界。失敗を記録して次の回でやり直す
                _LOGGER.exception("メールの送受信に失敗しました")

        async def run() -> None:
            while not sync.stopping.is_set():
                wanted.clear()
                await asyncio.to_thread(run_once)
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(wanted.wait(), timeout=SYNC_INTERVAL_SECONDS)

        task = asyncio.create_task(run())
        yield
        sync.stopping.set()
        wanted.set()
        await task
