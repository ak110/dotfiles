"""常駐スケジューラーの状態ディレクトリ（`process-loop/`）の読み書き。  pyfltr: allow-comment

正は追記だけの`events.jsonl`で、`state.json`はそれを畳み込んだ写しである。書き手はスケジューラーの1プロセスだけで、
serveは`inbox/`へ1件1ファイルで書き、スケジューラーが記録へ取り込んだら`requests/`へ移す。
受付箱のファイルは出所を持たず、取り込む時に受付箱の経路から`origin`と`channel`を決める。
`inbox/`はserveの受付、`inbox/cli/`は`atk wi process-loop`の`abort`・`abort-cancel`・`run --comment`である。
エージェントが受付箱へ直接書く操作と、serveの受付へのHTTP送信は、PreToolUseのhookが拒否する。
serveは`inbox/`（未受付）、`requests/`（受付済み）、`responses/`（処置）から要求ごとの状況を組む。

保持: `events.jsonl`が8MBを超えたら、その時点の状態と冪等キーを`base.json`へ書いてから`events-<seq>.jsonl`へ退避する。
冪等キーは退避をまたいで引き継ぎ、処置（`responses/`）と同じ30日を過ぎたものだけを退避の時に消す。
退避した記録、報告、処置は30日、終わった判断のディレクトリは7日で消す。回収は周期ごとに`prune`が行う。
"""

from __future__ import annotations

import contextlib
import json
import os
import pathlib
import shutil
import time
from collections.abc import Iterator
from typing import Any, Literal

import pydantic

from agent_toolkit._atk.loop import machine
from agent_toolkit._atk.loop import model as m
from agent_toolkit._common import state_paths
from agent_toolkit._common.atomic_file import atomic_write

ROTATE_BYTES = 8 * 1024 * 1024
KEEP_SECONDS = 30 * 86400
JUDGMENT_KEEP_SECONDS = 7 * 86400
_EVENT = pydantic.TypeAdapter(m.Event)


class _Base(pydantic.BaseModel):
    state: m.LoopState
    keys: dict[str, float]


def root() -> pathlib.Path:
    return state_paths.state_dir() / "process-loop"


class Store:
    def __init__(self, directory: pathlib.Path, *, writer: bool = True) -> None:
        self.directory = directory
        self.events_path = directory / "events.jsonl"
        self.state_path = directory / "state.json"
        self.base_path = directory / "base.json"
        self.inbox = directory / "inbox"
        self.accepted = directory / "requests"
        self.responses = directory / "responses"
        self.reports = directory / "reports"
        self.judgments = directory / "judgments"
        if writer:
            for path in (self.inbox, self.accepted, self.responses, self.reports, self.judgments):
                path.mkdir(parents=True, exist_ok=True)
            self._drop_torn_tail()
        self.state, self.keys = self._load()

    def _base(self) -> tuple[m.LoopState, dict[str, float]]:
        try:
            base = _Base.model_validate_json(self.base_path.read_bytes())
        except FileNotFoundError:
            return m.LoopState(), {}
        return base.state, dict(base.keys)

    def events(self, after: int = 0) -> Iterator[m.Event]:
        try:
            stream = self.events_path.open("rb")
        except FileNotFoundError:
            return
        with stream:
            for line in stream:
                if not line.endswith(b"\n"):
                    return
                event = _EVENT.validate_json(line)
                if event.seq > after:
                    yield event

    def replay(self) -> tuple[m.LoopState, dict[str, float]]:
        state, keys = self._base()
        for event in self.events(state.last_seq):
            if event.seq != state.last_seq + 1:
                raise ValueError(f"events.jsonlの連番が途切れた: {state.last_seq}の次が{event.seq}")
            keys[event.key] = event.at
            state = machine.step(state, event).state
        return state, keys

    def _load(self) -> tuple[m.LoopState, dict[str, float]]:
        _, keys = self._base()
        try:
            state = m.LoopState.model_validate_json(self.state_path.read_bytes())
        except FileNotFoundError, pydantic.ValidationError:
            return self.replay()
        for event in self.events():
            keys[event.key] = event.at
            if event.seq > state.last_seq:
                if event.seq != state.last_seq + 1:
                    return self.replay()
                state = machine.step(state, event).state
        return state, keys

    def _drop_torn_tail(self) -> None:
        with contextlib.suppress(FileNotFoundError), self.events_path.open("rb+") as stream:
            data = stream.read()
            end = data.rfind(b"\n") + 1
            if end != len(data):
                stream.truncate(end)

    def record(self, key: str, body: Any, *, at: float | None = None) -> machine.Transition | None:
        if key in self.keys:
            return None
        event = m.Event(seq=self.state.last_seq + 1, at=time.time() if at is None else at, key=key, body=body)
        with self.events_path.open("ab") as stream:
            stream.write(event.model_dump_json().encode() + b"\n")
            stream.flush()
            os.fsync(stream.fileno())
        self.keys[key] = event.at
        transition = machine.step(self.state, event)
        self.state = transition.state
        return transition

    def snapshot(self) -> None:
        atomic_write(self.state_path, self.state.model_dump_json(indent=1))

    def _inbox_files(self) -> list[tuple[pathlib.Path, Literal["serve", "cli"]]]:
        sources: list[tuple[pathlib.Path, Literal["serve", "cli"]]] = [(path, "serve") for path in self.inbox.glob("*.json")]
        return sources + [(path, "cli") for path in (self.inbox / "cli").glob("*.json")]

    def has_requests(self) -> bool:
        return bool(self._inbox_files())

    def take_requests(self) -> list[tuple[pathlib.Path, m.Request]]:
        taken = []
        for path, channel in self._inbox_files():
            try:
                item = m.InboxRequest.model_validate_json(path.read_bytes())
            except (OSError, pydantic.ValidationError) as error:
                with contextlib.suppress(OSError):
                    path.rename(path.with_suffix(".invalid"))
                    path.with_suffix(".error").write_text(str(error), encoding="utf-8")
                continue
            if item.request_id != path.stem:
                with contextlib.suppress(OSError):
                    path.rename(path.with_suffix(".invalid"))
                continue
            taken.append((path, m.Request(**item.model_dump(), origin="user", channel=channel)))
        return sorted(taken, key=lambda pair: (pair[1].at, pair[1].request_id))

    def write_response(self, response: m.Response) -> pathlib.Path:
        path = self.responses / f"{response.request_id}.json"
        atomic_write(path, response.model_dump_json(indent=1))
        return path

    def write_report(self, report: m.Report) -> pathlib.Path:
        path = self.reports / f"{report.report_id}.json"
        atomic_write(path, report.model_dump_json(indent=1))
        return path

    def read_reports(self, limit: int = 20) -> list[m.Report]:
        paths = sorted(self.reports.glob("*.json"), reverse=True)
        reports = []
        for path in paths[:limit]:
            with contextlib.suppress(OSError, pydantic.ValidationError):
                reports.append(m.Report.model_validate_json(path.read_bytes()))
        return reports

    def rotate(self, now: float) -> bool:
        try:
            size = self.events_path.stat().st_size
        except FileNotFoundError:
            return False
        if size < ROTATE_BYTES:
            return False
        kept = {key: at for key, at in self.keys.items() if at >= now - KEEP_SECONDS}
        atomic_write(self.base_path, _Base(state=self.state, keys=kept).model_dump_json(), fsync=True)
        self.events_path.rename(self.directory / f"events-{self.state.last_seq}.jsonl")
        self.keys = kept
        return True

    def prune(self, now: float) -> int:
        removed = 0
        stale = now - KEEP_SECONDS
        for pattern, directory in (
            ("events-*.jsonl", self.directory),
            ("*.json", self.reports),
            ("*.json", self.accepted),
            ("*.json", self.responses),
        ):
            for path in directory.glob(pattern):
                with contextlib.suppress(OSError):
                    if path.stat().st_mtime < stale:
                        path.unlink()
                        removed += 1
        active = set(self.state.judgments)
        for path in self.judgments.iterdir():
            with contextlib.suppress(OSError):
                if path.name not in active and path.stat().st_mtime < now - JUDGMENT_KEEP_SECONDS:
                    shutil.rmtree(path)
                    removed += 1
        return removed


def submit_request(directory: pathlib.Path, request: m.InboxRequest, *, channel: Literal["serve", "cli"] = "serve") -> bool:
    inbox = directory / "inbox" if channel == "serve" else directory / "inbox" / "cli"
    inbox.mkdir(parents=True, exist_ok=True)
    staging = inbox / f".{request.request_id}-{os.getpid()}-{time.monotonic_ns()}.tmp"
    staging.write_text(request.model_dump_json(), encoding="utf-8")
    try:
        os.link(staging, inbox / f"{request.request_id}.json")
    except FileExistsError:
        return False
    finally:
        staging.unlink()
    return True


def find_request(directory: pathlib.Path, request_id: str) -> m.InboxRequest | None:
    for folder in ("inbox", "requests"):
        with contextlib.suppress(OSError, ValueError):
            return m.InboxRequest.model_validate_json((directory / folder / f"{request_id}.json").read_bytes())
    return None


def read_heartbeat(directory: pathlib.Path) -> dict[str, Any] | None:
    try:
        value = json.loads((directory / "runner.json").read_text(encoding="utf-8"))
    except OSError, ValueError:
        return None
    return value if isinstance(value, dict) else None


def write_heartbeat(directory: pathlib.Path, **fields: Any) -> None:
    atomic_write(directory / "runner.json", json.dumps(fields, ensure_ascii=False))
