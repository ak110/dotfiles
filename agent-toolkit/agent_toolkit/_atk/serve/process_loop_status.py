"""process-loop画面の最新の機械集計。会話の起動・配送は行わない。  pyfltr: allow-comment"""

from __future__ import annotations

import dataclasses
import io
import logging
import os
import pathlib
import subprocess
import threading
import time
from collections.abc import Callable, Mapping
from typing import Any, NamedTuple, NotRequired, TypedDict

# SSH先のヘルパーは集計だけを使い、quartを持たない。  pyfltr: allow-comment
lazy import quart

from agent_toolkit._atk import config, launch_admission_port
from agent_toolkit._atk.loop import drain, orchestrator_status, runner, state_file
from agent_toolkit._atk.serve import process_loop_remote, read_thread, wi_operations
from agent_toolkit._atk.wi import branches as wi_branches
from agent_toolkit._atk.wi import bundle_origins, observation_record
from agent_toolkit._atk.wi import filters as wi_filters
from agent_toolkit._atk.wi import frontmatter as wi_frontmatter
from agent_toolkit._common import claude_quota_guard, display_time
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.wi_layout import DATED_NAME
from agent_toolkit._git import command as git
lazy from agent_toolkit._atk.serve import loop_observations
lazy from agent_toolkit._atk.serve.sessions_models import SessionsContext
lazy from agent_toolkit._atk.serve.shell_routes import json_no_store

logger = logging.getLogger(__name__)

INTERVAL = 1800
REPOSITORIES_INTERVAL = 60
WINDOW = 10800
clock = time.time


def _git_read(notes: pathlib.Path, args: list[str], *, request: bytes | None = None) -> bytes | None:
    try:
        result = git.run(
            args,
            cwd=notes,
            capture_output=True,
            input=request,
            timeout=5,
            env=git.repository_environment(GIT_NO_LAZY_FETCH="1"),
            recover_stale_lock=False,
        )
    except OSError, subprocess.SubprocessError:
        return None
    return result.stdout if not result.returncode else None


class History(NamedTuple):
    added: dict[str, int]
    adopted: dict[str, int]
    uncounted: frozenset[str] = frozenset()
    """採用したAWIのうち、`frontmatter.counted_adoptions`が1件と数えないもの。  pyfltr: allow-comment"""
    kinds: dict[str, str | None] = {}
    """採用したAWIの`kind`。書かれていなければNone。  pyfltr: allow-comment"""


def _history_blobs(notes: pathlib.Path, oids: set[bytes]) -> dict[bytes, str] | None:
    if not oids:
        return {}
    raw = _git_read(notes, ["cat-file", "--batch"], request=b"\n".join(sorted(oids)) + b"\n")
    if raw is None or len(raw) > 4 * 1024 * 1024:
        return None
    stream = io.BytesIO(raw)
    matched = {}
    for _ in oids:
        header = stream.readline().split()
        if len(header) != 3 or header[0] not in oids or header[1] != b"blob" or not header[2].isdigit():
            return None
        blob = stream.read(int(header[2]))
        if stream.read(1) != b"\n":
            return None
        try:
            text = blob.decode("utf-8")
        except UnicodeError:
            return None
        matched[header[0]] = text
    return matched if matched.keys() == oids else None


def _observation_transitions(notes: pathlib.Path, raw: bytes, now: float) -> dict[str, int] | None:
    events: list[tuple[str, int, bytes | None, bytes]] = []
    for block in raw.split(b"\x1e")[1:]:
        stamp, _, changes = block.partition(b"\0")
        fields = changes.strip(b"\n\0").split(b"\0") if changes.strip(b"\n\0") else []
        if not stamp.isdigit() or len(fields) % 2:
            return None
        if int(stamp) > now:
            continue
        for metadata, path in zip(fields[::2], fields[1::2], strict=True):
            name = pathlib.PurePosixPath(os.fsdecode(path)).name
            if not DATED_NAME.fullmatch(name):
                continue
            parts = metadata.split()
            if len(parts) != 5 or parts[4] not in {b"A", b"M"}:
                return None
            events.append((name, int(stamp), parts[2] if parts[4] == b"M" else None, parts[3]))

    oids = {oid for _, _, before, after in events for oid in (before, after) if oid is not None}
    blobs = _history_blobs(notes, oids)
    if blobs is None:
        return None
    values = {oid: value for oid, text in blobs.items() if (value := observation_record.read(text)) and value.observing}
    result: dict[str, int] = {}
    for name, stamp, before, after in events:
        # 旧形式の本文から変換した値は記録の時刻を持たず、観測待ちへ移った出来事ではない。  pyfltr: allow-comment
        if after in values and before not in values and values[after].recorded_at is not None:
            result[name] = max(stamp, result.get(name, 0))
    return result


def _history(notes: pathlib.Path, now: float, *, revision: str = "HEAD", observations: bool = False) -> History | None:
    """直近3時間のWIの新規と採用の時刻を返す。`observations`は、採用の代わりに観測待ちへ移った時刻を返す。

    pyfltr: allow-comment
    """
    args = ["log", f"--since=@{int(now - WINDOW)}", "--max-count=257", "--no-renames", "--diff-filter=AM"]
    if observations:
        args += ["-G", f"^  resume: {observation_record.RESUME_OBSERVE}$", "--format=%x1e%ct", "--raw", "--no-abbrev", "-z"]
    else:
        args += ["--format=%x1e%ct%x00%s", "--raw", "--no-abbrev", "-z"]
    raw = _git_read(notes, [*args, revision, "--"])
    if raw is None or len(raw) > 512 * 1024 or raw.count(b"\x1e") > 256:
        return None
    if observations:
        waiting = _observation_transitions(notes, raw, now)
        return None if waiting is None else History({}, waiting)
    added: dict[str, int] = {}
    changed: dict[str, int] = {}
    candidates: dict[str, bytes] = {}
    for block in raw.split(b"\x1e")[1:]:
        raw_stamp, _, rest = block.partition(b"\0")
        title, _, paths = rest.partition(b"\0")
        fields = paths.strip(b"\n\0").split(b"\0") if paths.strip(b"\n\0") else []
        if not raw_stamp.isdigit() or len(fields) % 2:
            return None
        stamp = int(raw_stamp)
        if stamp > now:
            continue
        for change, raw in zip(fields[::2], fields[1::2], strict=True):
            path = pathlib.PurePosixPath(raw.decode("utf-8", errors="surrogateescape"))
            if not DATED_NAME.fullmatch(path.name):
                continue
            parts = change.split()
            if len(parts) != 5 or parts[4] not in {b"A", b"M"}:
                return None
            if parts[4] == b"A":
                added[path.name] = min(stamp, added.get(path.name, stamp))
            if title.startswith(b"chore: process ") and title.endswith(b" (adopted)") and stamp > changed.get(path.name, -1):
                changed[path.name] = stamp
                candidates[path.name] = parts[3]
    uncounted: frozenset[str] = frozenset()
    kinds: dict[str, str | None] = {}
    if candidates:
        blobs = _history_blobs(notes, set(candidates.values()))
        if blobs is None:
            return None
        adoptions: dict[str, dict[str, Any]] = {}
        for name, oid in candidates.items():
            parsed = wi_frontmatter.parse_frontmatter(blobs[oid])
            if parsed is None:
                return None
            metadata = parsed[0]
            if metadata.get("type") != "awi" or metadata.get("state") != "adopted":
                del changed[name]
                continue
            kinds[name] = kind if isinstance(kind := metadata.get("kind"), str) else None
            adoptions[name] = metadata
        try:
            origins = bundle_origins.read(notes, adoptions)
        except OSError, subprocess.SubprocessError, ValueError, ActionableError:
            return None
        uncounted = frozenset(adoptions.keys() - wi_frontmatter.counted_adoptions(adoptions, origins))
    return History(added, changed, uncounted, kinds)


def claude_guard_state(now: float, *, explain_release: bool = False) -> str | bool | None:
    """Claudeの週次枠の保護の状態。  pyfltr: allow-comment

    process-loopの新しい作業を止めていれば理由と解除見込みの文、いなければ偽、観測が古ければNoneを返す。

    止めるかは起動の判定（`launch_admission.claude_new_work_block`）の結果をそのまま使う。
    `explain_release`は、解除見込みの前提と、オーケストレーターが仕上げの起動を続ける方法を文へ加える。
    """
    launch_admission = launch_admission_port.admissions()

    if not config.claude_weekly_guard_enabled():
        return False
    window, prediction = claude_quota_guard.observed(now=now)
    if window is None or claude_quota_guard.stale(window, now=now):
        return None
    blocked = launch_admission.claude_new_work_block()
    if blocked is None:
        return None if prediction.kind in {"missing", "expired"} else False
    if blocked.cause == "reached":
        return "週の利用枠の保護（理由 上限到達）"
    estimate = claude_quota_guard.format_release_estimate(
        None if blocked.review_at is None else blocked.review_at.timestamp(), explain=explain_release
    )
    until = f"、{estimate}" if estimate else ""
    finishing = (
        "。レーンの担当などが起動する担当は仕上げとして止めない。オーケストレーターが着手済みの作業を仕上げる起動は"
        "`claude_quota_override`を付けて起動できる"
        if explain_release
        else ""
    )
    return (
        "週の利用枠の保護（理由 使用率が前回のリセットからの経過の割合を超えている。"
        f"従量課金の週予算がないため、process-loopの新しい作業をClaudeで始めない{until}）{finishing}"
    )


def claude_quota_pressed(now: float) -> bool:
    """Claudeの週次枠が、新規の起動を止めているか、リセット前に尽きる見込みか。  pyfltr: allow-comment

    見込みは、保護の設定を外している間と、保護が働かない週の終わりにも見る。
    観測が古い時と読めない時は偽とする。
    """
    try:
        if isinstance(claude_guard_state(now), str):
            return True
        window, prediction = claude_quota_guard.observed(now=now)
        if window is None or claude_quota_guard.stale(window, now=now):
            return False
        return prediction.kind in {"reached", "exhausted"}
    except OSError, ValueError:
        return False


def orchestrator_display(state: dict[str, Any] | None, running: bool | None) -> str | None:
    if state is None or running is None:
        return None
    if not running:
        return "停止"
    waits = orchestrator_status.launch_waits(state)
    status: str | None = None
    usage_waiting = False
    usage_resets: str | None = None
    if not waits:
        status, entry = orchestrator_status.session_state(state)
        if entry is not None:
            usage_waiting, usage_resets = orchestrator_status.usage_wait_resets(entry)
    label = orchestrator_status.classify(waits, status, usage_waiting=usage_waiting)
    if label == "解除待ち":
        return f"{label} {usage_resets}" if usage_resets else label
    if waits:
        for key in ("failure_pause_until", "launch_wait_until", "usage_limit_until"):
            if isinstance(until := state.get(key), (int, float)):
                return f"{label} {display_time.format_display_time(until)}"
    return label


class ThroughputWindow(TypedDict):
    adopted: int | None
    adopted_regular: int | None
    """`adopted`のうち、1件の仕事と数える件数。項目名は、版の違うホストとも読み合うため変えない。  pyfltr: allow-comment"""
    kinds: dict[str, int] | None
    """`adopted_regular`の、要望・不具合・種別なしごとの件数。  pyfltr: allow-comment"""


class Throughput(TypedDict):
    windows: list[ThroughputWindow]
    ready: NotRequired[int]


class _CachedThroughput(Throughput):
    boundary_ready: int | None


class _RecentWindow(TypedDict):
    adopted_regular: int | None


class _Actions(TypedDict):
    スーパーバイザーの停止: bool | None


class Repository(TypedDict):
    name: str
    summary: str
    repo: str
    branch: str | None
    short_name: str | None
    counts: dict[str, int]
    """`atk serve`のWI一覧と同じ`wi_operations.state_counts`の件数。  pyfltr: allow-comment"""
    lanes: dict[str, Any] | None
    """`lane_presence.Usage.as_json`。  pyfltr: allow-comment"""


class Status(TypedDict):
    at: float
    windows: list[_RecentWindow]
    orchestrator_status: str | None
    actions: _Actions
    drain: dict[str, Any] | None
    """終了待ちの間だけ、残りの担当の数と待っている理由（`drain.view`）。  pyfltr: allow-comment"""
    publishes: list[str]
    """この場所が公開を担当するリポジトリ。止める前に、成果が取り込まれなくなることを示す。  pyfltr: allow-comment"""


class _HostStatus(Status):
    host: str | None


class _Repositories(TypedDict):
    repositories: list[Repository]


def repositories(operations: wi_operations.Operations, now: float) -> list[Repository] | None:
    """対象ごとの区分・レーン数と、WI一覧と同じ件数。

    区分とレーン数は、`atk status`・`atk wi process-loop status`・`snapshot`と同じ`snapshot.scan_queue`の結果を出す。
    pyfltr: allow-comment
    """
    from agent_toolkit._atk import config_settings  # noqa: PLC0415
    from agent_toolkit._atk.loop import lane_presence  # noqa: PLC0415
    from agent_toolkit._atk.loop import snapshot as loop_snapshot  # noqa: PLC0415

    try:
        entries, warnings = operations.scan_entries()
        queue = loop_snapshot.scan_queue(
            operations.private_notes,
            now,
            None if warnings else entries,
            lane_rows=lane_presence.resources()[0],
        )
        if queue is None or queue["repositories"] is None:
            return None
        targets = {item.key: item for item in config_settings.resolve_configured_repositories()}
        names = operations.repository_short_names()
        listed, _ = operations.entries_with_warnings({"view": "normal", "type": "all", "status": "active"})
        return [
            {
                "name": row["name"],
                "summary": row["summary"],
                "repo": (target := targets[row["target"]]).repo_id,
                "branch": target.branch,
                "short_name": names.get(target.repo_id),
                "counts": _state_counts(listed, target.repo_id, target.branch),
                "lanes": row["lanes"],
            }
            for row in queue["repositories"]
        ]
    except OSError, ValueError, KeyError, TypeError:
        # 区分を求められない時も、ほかの値（稼働・採用件数）は出す。  pyfltr: allow-comment
        logger.warning("process_loop_repositories_unavailable", exc_info=True)
        return None


def _state_counts(rows: list[wi_operations.ListEntry], repo: str, branch: str | None) -> dict[str, int]:
    """対象（リポジトリと系統）の行だけを、WI一覧の件数と同じ`state_counts`で数える。  pyfltr: allow-comment"""
    matcher = wi_filters.TargetRepoMatcher(repo)
    return wi_operations.state_counts(
        [row for row in rows if matcher.matches(row["target_repo"]) and (branch is None or row.get(wi_branches.KEY) == branch)]
    )


KIND_LABELS = {"feature": "要望", "bug": "不具合"}
UNKNOWN_KIND = "種別なし"


def _throughput(history: History | None, now: float) -> Throughput:
    if history is None:
        return {"windows": [{"adopted": None, "adopted_regular": None, "kinds": None} for _ in (INTERVAL, WINDOW)]}
    windows: list[ThroughputWindow] = []
    for window in (INTERVAL, WINDOW):
        names = [name for name, stamp in history.adopted.items() if now - window < stamp <= now]
        regular = [name for name in names if name not in history.uncounted]
        labels = [KIND_LABELS.get(history.kinds.get(name) or "", UNKNOWN_KIND) for name in regular]
        kinds = {label: labels.count(label) for label in (*KIND_LABELS.values(), UNKNOWN_KIND)}
        windows.append({"adopted": len(names), "adopted_regular": len(regular), "kinds": kinds})
    return {"windows": windows}


def kinds_text(kinds: Mapping[str, int] | None) -> str:
    return "内訳は未確認" if kinds is None else "・".join(f"{label}{count}" for label, count in kinds.items())


def throughput(operations: wi_operations.Operations, now: float) -> Throughput:
    """直近30分と3時間の採用件数（1件の仕事と数える値とその内訳、採用の全部）を数える。

    WIの件数は区分（`RepositorySnapshot.divisions`）だけで数え、ここでは数えない。

    process-loop画面と、オーケストレーター・監査役が読む`atk wi process-loop status`が同じ定義で数えるため1か所に置く。
    件数は参考値で、進み具合の判定には使わない（`loop/neglect.py`が放置で判定する）。
    読めない値は0件と区別してNoneにする。  pyfltr: allow-comment
    """
    return _throughput(_history(operations.private_notes, now), now)


def collect(operations: wi_operations.Operations, directory: pathlib.Path, now: float, previous: int | None) -> Status:
    """別ホストのatk serve（`register`の`sample`）が読む項目だけを集計する。

    `previous`は呼び出しの互換のために受け取り、使わない。  pyfltr: allow-comment
    """
    del previous
    state = state_file.read(directory)
    counts = _throughput(_history(operations.private_notes, now), now)
    heartbeat = directory / "runner.json"
    running = None if heartbeat.exists() and state_file.read_heartbeat(directory) is None else state_file.is_running(directory)
    return {
        "at": now,
        "windows": [{"adopted_regular": counts["windows"][0]["adopted_regular"]}],
        "orchestrator_status": orchestrator_display(state, running),
        "actions": {"スーパーバイザーの停止": None if running is None else not running},
        "drain": drain.view(directory, state),
        "publishes": drain.published_here(),
    }


class Samples:
    def __init__(self, sample: Callable[[float, int | None], Throughput]) -> None:
        self._sample = sample
        self._lock = threading.Lock()
        self._rows: dict[int, _CachedThroughput] = {}

    def get(self, now: float) -> _CachedThroughput:
        bucket = int(now) // INTERVAL
        with self._lock:
            if bucket not in self._rows:
                at_boundary = int(now) == bucket * INTERVAL
                previous = self._rows.get(bucket - 2, {}).get("boundary_ready") if at_boundary else None
                row = self._sample(bucket * INTERVAL, previous)
                cached: _CachedThroughput = {**row, "boundary_ready": row.get("ready") if at_boundary else None}
                # 読めなかった値を次の区切りまで（最長30分）示し続けず、次の取得で読み直す。  pyfltr: allow-comment
                if any(window["adopted_regular"] is None for window in row["windows"]):
                    return cached
                self._rows[bucket] = cached
                self._rows = {key: value for key, value in self._rows.items() if bucket - 2 <= key <= bucket}
            return self._rows[bucket]


def register(app: quart.Quart, operations: wi_operations.Operations, context: SessionsContext) -> None:
    """スーパーバイザーが動く場所ごとに集計し、選ばれた場所の値と、動く場所の一覧を返す。

    別のホストの値には、`host`にそのホストを添える。  pyfltr: allow-comment
    """
    store = loop_observations.register(app, context, runner.root)
    local = Samples(lambda now, _previous: throughput(operations, now))

    async def sample(host: str) -> _HostStatus:
        now = clock()
        if host:
            at = int(now) // INTERVAL * INTERVAL
            remote = await process_loop_remote.read(context, host, process_loop_remote.STATUS, {"at": at, "previous": None})
            row = remote["status"]
            actions = row.get("actions", {})
            recent = row.get("windows", [{}])[0]
            return {
                "host": host,
                "at": row["at"],
                "windows": [{"adopted_regular": recent.get("adopted_regular")}],
                "orchestrator_status": row.get("orchestrator_status"),
                "actions": {"スーパーバイザーの停止": actions.get("スーパーバイザーの停止")},
                "drain": row.get("drain"),
                "publishes": row.get("publishes", []),
            }
        counts = await read_thread.run(local.get, now)
        state = await read_thread.run(state_file.read, runner.root())
        running = await read_thread.run(state_file.is_running, runner.root())
        return {
            "host": None,
            "at": int(now) // INTERVAL * INTERVAL,
            "windows": [{"adopted_regular": counts["windows"][0]["adopted_regular"]}],
            "orchestrator_status": await read_thread.run(orchestrator_display, state, running),
            "actions": {"スーパーバイザーの停止": not running},
            "drain": await read_thread.run(drain.view, runner.root(), state),
            "publishes": await read_thread.run(drain.published_here),
        }

    async def count(host: str) -> _Repositories:
        try:
            rows = (
                (await process_loop_remote.read(context, host, process_loop_remote.REPOSITORIES, {}))["repositories"]
                if host
                else await read_thread.run(repositories, operations, clock())
            )
            # 件数を返さない版の場所と、接続できない場所を、0件と区別する。  pyfltr: allow-comment
            if rows is None or any("counts" not in row for row in rows):
                raise ValueError("件数を読めない")
        except Exception:
            if store.get("loop-repositories", host).error is None:
                logger.warning("process_loop_repositories_unavailable host=%s", host, exc_info=True)
            raise
        return {"repositories": rows}

    store.register("loop-status", sample, 10, lambda: store.loop_hosts)
    # 全部のWIとレーンの登録を読んで重いため、画面を開いている間だけ、ほかより長い間隔で集計する。  pyfltr: allow-comment
    store.register("loop-repositories", count, REPOSITORIES_INTERVAL, lambda: store.loop_hosts, watched_only=True)

    @app.get("/api/process-loop/repositories")
    async def process_loop_repositories() -> quart.Response:
        host = process_loop_remote.select(loop_observations.places(store), quart.request.args.get("place"))
        entry = store.get("loop-repositories", host or "")
        if entry.error is not None:
            return json_no_store({"host": host, "state": "unavailable"})
        if entry.value is None:
            return json_no_store({"host": host, "state": "reading"})
        return json_no_store({"host": host, "state": "ok", **entry.value})

    @app.get("/api/process-loop/status")
    async def process_loop_status() -> quart.Response:
        places = loop_observations.places(store)
        host = process_loop_remote.select(places, quart.request.args.get("place")) or ""
        entry = store.get("loop-status", host)
        if entry.value is None:
            response = json_no_store({"error": "稼働状況を取得中です"})
            response.status_code = 503
            return response
        lost = any(item.host == host and not item.answered for item in places)
        return json_no_store(
            {
                **entry.value,
                "stale": lost or entry.error is not None or store.get("loop-host").error is not None,
                "places": [dataclasses.asdict(item) for item in places],
            }
        )
