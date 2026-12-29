from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import functools
import json
import logging
import re
import subprocess
import traceback
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any

import quart

from agent_toolkit._atk.serve import read_thread
from agent_toolkit._atk.serve.sessions_models import BACKOFF_INITIAL_SEC, BACKOFF_MAX_SEC, SHOWN_FAILURES
from agent_toolkit._atk.ssh import config_access, remote
from agent_toolkit._common import network_retry
from agent_toolkit._common.diagnostic_redaction import diagnostic_excerpt
from agent_toolkit._common.next_action import ActionableError
lazy from agent_toolkit._atk.serve import plans, sessions

logger = logging.getLogger(__name__)

Reader = Callable[[str], Awaitable[Mapping[str, Any]]]
_WATCH_CHECK_SECONDS = 1.0

_FOREMOST = "local-agents"
"""起動の直後に、このホストのほかの値より先に読む種類。並べて読むと、ファイルを数千回調べるこの読み取りが、計算の多い
読み取りにGILを渡すたびに待ち、単独で1秒ほどの所要が10〜20秒に延びた。 pyfltr: allow-comment(判断の理由)
"""
_FOREMOST_LIMIT_SECONDS = 10.0

_FAILURES_NOT_SHOWN = frozenset({"rate"})
"""取得の失敗を画面に出さない種類。知らせると、表示の変わらない読み直しだけが増える。 pyfltr: allow-comment(判断の理由)"""


class PartialValue(dict[str, Any]):
    def __init__(self, value: Mapping[str, Any], failures: Sequence[Exception | str]) -> None:
        super().__init__(value)
        self.failures = failures


@dataclasses.dataclass
class Sample:
    value: Mapping[str, Any] | None = None
    error: Exception | None = None
    wake: asyncio.Event = dataclasses.field(default_factory=asyncio.Event)
    task: asyncio.Task[None] | None = None
    ready: asyncio.Event = dataclasses.field(default_factory=asyncio.Event)
    finished: asyncio.Event = dataclasses.field(default_factory=asyncio.Event)
    revision: int = 0
    failures: int = 0
    refreshed_at: float | None = None
    reading: bool = False
    logged: set[tuple[int, str]] = dataclasses.field(default_factory=set)

    @property
    def shown_error(self) -> Exception | None:
        return self.error if self.value is None or self.failures >= SHOWN_FAILURES else None


def _forget(tasks: list[asyncio.Task[None]], done: asyncio.Task[None]) -> None:
    if done in tasks:
        tasks.remove(done)


class Observations:
    def __init__(self, app: quart.Quart) -> None:
        self.app = app
        self.sources: dict[str, tuple[Reader, float | None, Callable[[], tuple[str, ...]]]] = {}
        self.samples: dict[tuple[str, str], Sample] = {}
        self.watched_only: set[str] = set()
        self.started = False
        self._foremost_read = asyncio.Event()
        self.loop_hosts: tuple[str, ...] = ("",)
        self._hosts_lock = asyncio.Lock()
        self._applying: set[asyncio.Task[None]] = set()
        app.before_serving(self.start)
        app.after_serving(self.stop)

    def register(
        self,
        kind: str,
        read: Reader,
        interval: float | None,
        hosts: Callable[[], tuple[str, ...]] = lambda: ("",),
        *,
        watched_only: bool = False,
    ) -> None:
        self.sources[kind] = read, interval, hosts
        if watched_only:
            self.watched_only.add(kind)
        else:
            self.watched_only.discard(kind)

    async def start(self) -> None:
        self.started = True
        if _FOREMOST not in self.sources:
            self._foremost_read.set()
        await self.configure()

    async def stop(self) -> None:
        self.started = False
        await self._remove(set(self.samples))

    async def _remove(self, keys: set[tuple[str, str]]) -> None:
        tasks = []
        for key in keys:
            sample = self.samples.pop(key)
            sample.finished.set()
            if (task := sample.task) is not None:
                task.cancel()
                tasks.append(task)
        await asyncio.gather(*tasks, return_exceptions=True)

    async def configure(self) -> None:
        if not self.started:
            return
        # 対象を読んでから入れ替えるまで待たない。待つと、その間に始まった別の入れ替えを古い対象で戻す。
        # pyfltr: allow-comment(判断の理由)
        keys = {(kind, host) for kind, (_, _, hosts) in self.sources.items() for host in hosts()}
        removed = self.samples.keys() - keys
        for kind, host in sorted(keys - self.samples.keys()):
            sample = self.samples[kind, host] = Sample()
            sample.task = asyncio.create_task(self._observe(kind, host, sample))
        await self._remove(removed)

    async def follow_hosts(self, kind: str) -> tuple[str, ...]:
        """`atk config`で変えた接続先は、サーバーに知らせが来ない。 pyfltr: allow-comment(判断の理由)"""
        # 読んだ順に入れ替える。排他の外で読むと、先に読んだ古い集合が、後の変更を戻す。 pyfltr: allow-comment(判断の理由)
        async with self._hosts_lock:
            hosts = await read_thread.run(config_access.remote_hosts)
            removed = self._replace_hosts(hosts)
        if removed is not None:
            # 要求が切断されて途中で終わると、次からは変更なしと判定し、開いている画面へ二度と知らせない。
            # pyfltr: allow-comment(判断の理由)
            task = asyncio.create_task(self._apply_hosts(removed))
            self._applying.add(task)
            task.add_done_callback(self._applying.discard)
            await asyncio.shield(task)
        elif {host for source, host in self.samples if source == kind} != set(hosts):
            await self.configure()
        return hosts

    async def _apply_hosts(self, removed: set[str]) -> None:
        await self.configure()
        await self._announce_hosts(removed)

    def _replace_hosts(self, hosts: tuple[str, ...]) -> set[str] | None:
        records = self.app.config.get("SESSIONS_CONTEXT")
        documents = self.app.config.get("PLANS_CONTEXT")
        # 自ホストを含む設定は次の起動で断られる。ここで失敗にすると、直すための設定画面も開けない。
        # pyfltr: allow-comment(判断の理由)
        if records is None or documents is None or records.remote_hosts == hosts or records.hostname in hosts:
            return None
        removed = set(records.remote_hosts) - set(hosts)
        for tasks in (records.state.tasks, documents.state.remote_tasks):
            for task in tasks:
                if task.get_name() in removed:
                    # 切断を待つと画面の応答が遅れる。終わるまで一覧に残し、停止処理に終わりを待たせる。
                    # pyfltr: allow-comment(判断の理由)
                    task.add_done_callback(functools.partial(_forget, tasks))
                    task.cancel()
        for host in removed:
            for kept in (
                records.state.clients,
                records.state.host_status,
                records.state.remote_lists,
                documents.state.remote_watchers,
                documents.state.host_status,
                documents.state.remote_files,
                documents.state.root_info,
                documents.state.root_status,
                documents.state.host_info,
            ):
                kept.pop(host, None)
        records.remote_hosts = hosts
        documents.remote_hosts[:] = hosts
        documents.allowed_remote_hosts.clear()
        documents.allowed_remote_hosts.update(hosts)
        if self.started and not records.state.stop_requested.is_set():
            sessions.start_remote_clients(records)
            plans.start_remote_watchers(documents)
        return removed

    async def _announce_hosts(self, removed: set[str]) -> None:
        self.request("loop-host")
        documents = self.app.config["PLANS_CONTEXT"]
        for host in sorted(removed - documents.allowed_remote_hosts):
            await plans.deliver_host_removed(documents.state, host)
        await plans.deliver_refresh(documents.state)
        await sessions.deliver_refresh(self.app.config["SESSIONS_CONTEXT"].state)
        await self.publish("hosts", "")

    def get(self, kind: str, host: str = "") -> Sample:
        sample = self.samples.get((kind, host)) or Sample()
        if quart.has_request_context() and not self._hidden_screen() and not sample.ready.is_set() and not sample.reading:
            sample.wake.set()
        return sample

    async def local(self, kind: str) -> Mapping[str, Any]:
        sample = self.samples.get((kind, ""))
        if sample is None or quart.request.headers.get("X-Atk-Preload") != "1":
            return await self.sources[kind][0]("")
        if self._stale(kind, sample):
            sample.ready.clear()
            if not sample.reading:
                sample.wake.set()
        self.get(kind)
        while not sample.ready.is_set():
            await sample.ready.wait()
        if sample.error is not None:
            raise sample.error
        assert sample.value is not None
        return sample.value

    def request(self, kind: str, host: str | None = None, *, invalidate: bool = False) -> None:
        for (source, name), sample in self.samples.items():
            if source == kind and (host is None or host == name):
                if invalidate:
                    sample.revision += 1
                    sample.value = None
                    sample.ready.clear()
                sample.wake.set()

    @staticmethod
    def _hidden_screen() -> bool:
        return quart.request.headers.get("X-Atk-Hidden-Screen") == "1"

    async def hold_hidden_screen(self) -> None:
        if self.started and self._hidden_screen():
            await self.after_foremost()

    async def after_foremost(self) -> None:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._foremost_read.wait(), _FOREMOST_LIMIT_SECONDS)

    def _finish_foremost(self) -> None:
        if not self._foremost_read.is_set():
            self._foremost_read.set()
            for (kind, host), sample in self.samples.items():
                if kind != _FOREMOST and not host and not sample.reading and not sample.ready.is_set():
                    sample.wake.set()

    async def reread(self, kind: str, host: str) -> None:
        # 既に始まっている取得の結果は求めた時より古いことがあるため、次に始まる取得を待つ。
        # pyfltr: allow-comment(判断の理由)
        if (sample := self.samples.get((kind, host))) is None:
            return
        finished = sample.finished
        self.request(kind, host)
        await finished.wait()

    async def _observe(self, kind: str, host: str, sample: Sample) -> None:
        backoff = BACKOFF_INITIAL_SEC
        if self.started and kind != _FOREMOST and not host and not self._foremost_read.is_set():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(sample.wake.wait(), _FOREMOST_LIMIT_SECONDS)
        while True:
            sample.wake.clear()
            finished, sample.finished = sample.finished, asyncio.Event()
            try:
                await self.refresh(kind, host, sample)
            finally:
                finished.set()
            if kind == _FOREMOST:
                self._finish_foremost()
            if sample.error is None:
                delay = self.sources[kind][1]
                backoff = BACKOFF_INITIAL_SEC
            else:
                delay = backoff
                backoff = min(BACKOFF_MAX_SEC, backoff * 2)
            if kind in self.watched_only:
                await self._pause_while_unwatched(sample, delay)
                continue
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(sample.wake.wait(), delay)

    def _watched(self) -> bool:
        context = self.app.config.get("SESSIONS_CONTEXT")
        return context is None or bool(context.state.subscribers)

    def _stale(self, kind: str, sample: Sample) -> bool:
        interval = self.sources[kind][1]
        if kind not in self.watched_only or interval is None or sample.refreshed_at is None:
            return False
        return asyncio.get_running_loop().time() - sample.refreshed_at > interval * 2

    async def _pause_while_unwatched(self, sample: Sample, delay: float | None) -> None:
        loop = asyncio.get_running_loop()
        end = None if delay is None else loop.time() + delay
        unwatched = False
        while not sample.wake.is_set():
            if not self._watched():
                unwatched = True
            elif unwatched or (end is not None and loop.time() >= end):
                return
            step = _WATCH_CHECK_SECONDS if end is None or unwatched else min(_WATCH_CHECK_SECONDS, end - loop.time())
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(sample.wake.wait(), max(0.0, step))

    async def refresh(self, kind: str, host: str, sample: Sample) -> None:
        read = self.sources[kind][0]
        revision = sample.revision
        previous = sample.value, str(sample.error)
        sample.reading = True
        try:
            with network_retry.background_reads():
                value = await read(host)
        except Exception as error:  # noqa: BLE001  # 1台の失敗で他の値の観測を止めない
            if revision != sample.revision:
                return
            sample.error = error
            sample.failures += 1
            level = logging.WARNING if sample.shown_error is not None else logging.INFO
            _log_failure(kind, host, sample, error, level)
        else:
            if revision != sample.revision:
                return
            sample.value = value
            sample.error = None
            sample.failures = 0
            failures = value.failures if isinstance(value, PartialValue) else ()
            for failure in failures:
                _log_failure(kind, host, sample, failure, logging.WARNING)
            if sample.logged and not failures:
                sample.logged.clear()
                logger.info("画面の値の取得が回復しました kind=%s host=%s", kind, host or _THIS_HOST)
            sample.refreshed_at = asyncio.get_running_loop().time()
        finally:
            sample.reading = False
        sample.ready.set()
        failure_changed = sample.failures in {SHOWN_FAILURES, 3} or previous[1] != str(sample.error)
        if (
            kind in {"local-usage", "antigravity"}
            or previous[0] != sample.value
            or (failure_changed and kind not in _FAILURES_NOT_SHOWN)
        ):
            await self.publish(kind, host)

    async def publish(self, kind: str, host: str) -> None:
        context = self.app.config.get("SESSIONS_CONTEXT")
        if context is None:
            return
        message = json.dumps({"type": "observation", "kind": kind, "host": host})
        async with context.state.lock:
            for queue in context.state.subscribers:
                queue.notify(f"observation:{kind}:{host}", message)


_THIS_HOST = "このホスト"
_REASON_CHARS = 1000
_SHOWN_FRAMES = 3


def _message(error: BaseException) -> str:
    if isinstance(error, subprocess.TimeoutExpired):
        # 時間切れと終了コードの例外の文は、起動したコマンドの全文を含む。 pyfltr: allow-comment(外部制約)
        return f"{error.timeout:.1f}秒で時間切れ"
    if isinstance(error, subprocess.CalledProcessError):
        stderr = error.stderr.decode("utf-8", errors="replace") if isinstance(error.stderr, bytes) else error.stderr
        return f"終了コード{error.returncode}: {stderr or '標準エラー出力はありません'}"
    return str(error)


def _reason(error: Exception | str) -> str:
    def excerpt(text: str) -> str:
        return diagnostic_excerpt(text, collapse_whitespace=True, tail_chars=_REASON_CHARS)

    if isinstance(error, str):
        return excerpt(error)
    if remote.is_remote_defect(error):
        return remote.read_failure_diagnostic(error)
    reasons = []
    current: BaseException | None = error
    while current is not None:
        text = "。".join([_message(current), *getattr(current, "__notes__", ())])
        reasons.append(f"{type(current).__name__}: {excerpt(text)}")
        current = current.__cause__
    return " ← ".join(reasons)


def _log_failure(kind: str, host: str, sample: Sample, error: Exception | str, level: int) -> None:
    """失敗が続く間は、水準か理由が変わった時だけ書く。所要の秒数だけが違う理由は、同じ理由とみなす。
    pyfltr: allow-comment(判断の理由)
    """
    reason = _reason(error)
    key = level, re.sub(r"\d+", "0", reason)
    if key in sample.logged:
        return
    sample.logged.add(key)
    if (
        isinstance(error, Exception)
        and not isinstance(error, (OSError, subprocess.SubprocessError, ActionableError, remote.RemoteHelperError))
        and not remote.is_remote_defect(error)
    ):
        frames = traceback.extract_tb(error.__traceback__)[-_SHOWN_FRAMES:]
        reason += f"（発生箇所: {' > '.join(f'{frame.filename}:{frame.lineno} {frame.name}' for frame in frames)}）"
    logger.log(level, "画面の値を取得できません kind=%s host=%s: %s", kind, host or _THIS_HOST, reason)


def for_app(app: quart.Quart) -> Observations:
    if "observations" not in app.extensions:
        app.extensions["observations"] = Observations(app)
    return app.extensions["observations"]
