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
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from typing import Any, Literal, NotRequired, TypedDict

# SSH先のヘルパーは集計だけを使い、quartを持たない。  pyfltr: allow-comment
lazy import quart

from agent_toolkit._atk import config, launch_admission_port
from agent_toolkit._atk.loop import drain, orchestrator_status, runner, state_file
from agent_toolkit._atk.loop import judgment as loop_judgment
from agent_toolkit._atk.serve import process_loop_remote, read_thread, wi_operations
from agent_toolkit._atk.wi import filters as wi_filters
from agent_toolkit._atk.wi import frontmatter as wi_frontmatter
from agent_toolkit._atk.wi import observation_record
from agent_toolkit._atk.wi import readiness as wi_readiness
from agent_toolkit._atk.wi.constants import OBSERVATION_ONLY_RESUME_LINE, WI_PROCESSABLE_STATES
from agent_toolkit._common import claude_quota_guard, display_time
from agent_toolkit._common.wi_layout import DATED_NAME, entry_path
from agent_toolkit._git import command as git
lazy from agent_toolkit._atk.serve import loop_observations
lazy from agent_toolkit._atk.serve.sessions_models import SessionsContext
lazy from agent_toolkit._atk.serve.shell_routes import json_no_store

logger = logging.getLogger(__name__)

INTERVAL = 1800
WINDOW = 10800
# 処理量の目標（マージ用AWIを除いた直近3時間の採用件数）。`status`と`snapshot`が同じ値を示す。 pyfltr: allow-comment
TARGET_REGULAR_3H = 60
clock = time.time


def _git_read(notes: pathlib.Path, args: list[str], *, request: bytes | None = None) -> bytes | None:
    try:
        result = git.run(
            args,
            cwd=notes,
            capture_output=True,
            input=request,
            timeout=5,
            env={**os.environ, "GIT_NO_LAZY_FETCH": "1"},
            recover_stale_lock=False,
        )
    except OSError, subprocess.SubprocessError:
        return None
    return result.stdout if not result.returncode else None


type History = tuple[dict[str, int], dict[str, int], frozenset[str]]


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
    waiting = set()
    for oid, text in blobs.items():
        lines = observation_record.latest_lines(text) or ()
        if next((line.rstrip() for line in lines if line.strip()), "") == OBSERVATION_ONLY_RESUME_LINE:
            waiting.add(oid)
    result: dict[str, int] = {}
    for name, stamp, before, after in events:
        if after in waiting and before not in waiting:
            result[name] = max(stamp, result.get(name, 0))
    return result


def _history(
    notes: pathlib.Path, now: float, *, revision: str = "HEAD", observations: bool = False, touched: bool = False
) -> History | None:
    """直近3時間のWIの新規と採用の時刻、採用時点でマージ用だったAWIの名前を返す。

    `observations`は観測待ちへ移った時刻、`touched`は採用に限らず変更された最後の時刻を2つ目に返す。  pyfltr: allow-comment
    """
    args = ["log", f"--since=@{int(now - WINDOW)}", "--max-count=257", "--no-renames", "--diff-filter=AM"]
    if observations:
        args += ["-G", OBSERVATION_ONLY_RESUME_LINE, "--format=%x1e%ct", "--raw", "--no-abbrev", "-z"]
    else:
        args += ["--format=%x1e%ct%x00%s", "--raw", "--no-abbrev", "-z"]
    raw = _git_read(notes, [*args, revision, "--"])
    if raw is None or len(raw) > 512 * 1024 or raw.count(b"\x1e") > 256:
        return None
    if observations:
        waiting = _observation_transitions(notes, raw, now)
        return None if waiting is None else ({}, waiting, frozenset())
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
            if touched:
                changed[path.name] = max(stamp, changed.get(path.name, stamp))
            elif title.startswith(b"chore: process ") and title.endswith(b" (adopted)") and stamp > changed.get(path.name, -1):
                changed[path.name] = stamp
                candidates[path.name] = parts[3]
    merges: set[str] = set()
    if candidates:
        blobs = _history_blobs(notes, set(candidates.values()))
        if blobs is None:
            return None
        for name, oid in candidates.items():
            parsed = wi_frontmatter.parse_frontmatter(blobs[oid])
            if parsed is None:
                return None
            metadata = parsed[0]
            if metadata.get("type") != "awi" or metadata.get("state") != "adopted":
                del changed[name]
            elif wi_filters.merge_branch("awi", metadata) is not None:
                merges.add(name)
    return added, changed, frozenset(merges)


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
    decision = claude_quota_guard.evaluate(prediction, window=window)
    if decision.reason == "reached":
        return "週の利用枠の保護（理由 上限到達）"
    estimate = claude_quota_guard.format_release_estimate(
        claude_quota_guard.released_at(window, now=now), explain=explain_release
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


def _count(times: Sequence[float] | None, now: float, window: int) -> int | None:
    return None if times is None else sum(now - window < stamp <= now for stamp in times)


class ThroughputWindow(TypedDict):
    adopted: int | None
    adopted_regular: int | None


type Verdict = Literal["達成", "供給分を処理済み", "未達"]


class Throughput(TypedDict):
    windows: list[ThroughputWindow]
    backlog_regular: NotRequired[int | None]
    verdict_regular: NotRequired[Verdict | None]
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


class Status(TypedDict):
    at: float
    repositories: list[Repository] | None
    windows: list[_RecentWindow]
    orchestrator_status: str | None
    actions: _Actions
    drain: dict[str, Any] | None
    """終了待ちの間だけ、残りの担当の数と待っている理由（`drain.view`）。  pyfltr: allow-comment"""
    publishes: list[str]
    """この場所が公開を担当するリポジトリ。止める前に、成果が取り込まれなくなることを示す。  pyfltr: allow-comment"""


class _HostStatus(Status):
    host: str | None


def repositories(operations: wi_operations.Operations, now: float) -> list[Repository] | None:
    """対象ごとの区分とレーン数。`atk status`・`atk wi process-loop status`・`snapshot`と同じ`snapshot.scan_queue`の結果を出す。

    pyfltr: allow-comment
    """
    return _repositories(operations, now)[0]


def _repositories(operations: wi_operations.Operations, now: float) -> tuple[list[Repository] | None, float | None]:
    """区分とレーン数と、時刻だけで区分が次に変わりうる時刻（未来の冷却期限の最も早いもの。なければNone）。

    pyfltr: allow-comment
    """
    from agent_toolkit._atk.loop import lane_presence  # noqa: PLC0415
    from agent_toolkit._atk.loop import snapshot as loop_snapshot  # noqa: PLC0415

    try:
        entries, warnings = operations.scan_entries()
        queue = loop_snapshot.scan_queue(
            operations.private_notes,
            now,
            None if warnings else entries,
            include_backlog=False,
            lane_rows=lane_presence.resources()[0],
        )
    except OSError, ValueError, KeyError, TypeError:
        # 区分を求められない時も、画面のほかの部分（稼働・採用件数）は出す。  pyfltr: allow-comment
        logger.warning("process_loop_repositories_unavailable", exc_info=True)
        return None, None
    if queue is None or queue["repositories"] is None:
        return None, None
    rows: list[Repository] = [{"name": row["name"], "summary": row["summary"]} for row in queue["repositories"]]
    return rows, _next_cooldown(entries, now)


def _next_cooldown(entries: Iterable[Any], now: float) -> float | None:
    """未着手と処理中のAWIの冷却期限のうち、`now`より後で最も早いもの。期限を過ぎると区分（未割当など）が変わる。

    pyfltr: allow-comment
    """
    times = []
    for entry in entries:
        metadata = entry.metadata
        if entry.state not in WI_PROCESSABLE_STATES or "cooldown_until" not in metadata:
            continue
        until = wi_readiness.applicable_cooldown_until(metadata.get("type"), metadata["cooldown_until"])
        if until is not None and until.timestamp() > now:
            times.append(until.timestamp())
    return min(times, default=None)


_SUMMARY_SECONDS = 120
"""入力が変わらない時に区分とレーン数を求め直す間隔。  pyfltr: allow-comment

入力の変化で求め直す分が増えるため、60秒から延ばして1日の計算の回数を前と同じ程度に保つ。
2026-12-22のeuryaleで、1回の計算は約5.5秒（負荷の高い時）、private-notesのcommitは24時間で715件（367分に分布）だった。
時刻で変わる冷却期限と、担当の稼働の変化は、期限を待たずに求め直す（`_Cached`）。
この間隔は、旧形式の依存の再確認の時刻など、それ以外の時刻による変化を拾う上限である。
"""


def _inputs(notes: pathlib.Path) -> tuple[object, ...]:
    """区分とレーン数の入力が変わったかを見分ける値。WIの更新（private-notesのcommit・index）とレーンの登録の更新で変わる。

    ファイルの状態（stat）だけを読み、WIの本文やレーンの登録は読まない。  pyfltr: allow-comment
    """
    from agent_toolkit._atk import lane_records  # noqa: PLC0415

    def stamp(path: pathlib.Path) -> tuple[int, int] | None:
        try:
            status = path.stat()
        except OSError:
            return None
        return status.st_mtime_ns, status.st_size

    lanes: list[tuple[str, tuple[int, int] | None]] = []
    for directory, names, files in os.walk(lane_records.lanes_root()):
        names.sort()
        base = pathlib.Path(directory)
        lanes.append((directory, stamp(base)))
        lanes.extend((str(base / name), stamp(base / name)) for name in sorted(files))
    git_dir = notes / ".git"
    return stamp(git_dir / "index"), stamp(git_dir / "logs" / "HEAD"), stamp(notes), tuple(lanes), _lane_states()


def _lane_states() -> tuple[object, ...]:
    """各レーンの担当の状態（`lane_presence.state`）。担当の終了・再開で使用中の内訳が変わる。

    レーンの要約は、3レーンで約0.17秒（2026-12-22、euryale）で、区分の計算より十分に軽い。  pyfltr: allow-comment
    """
    from agent_toolkit._atk.loop import lane_presence  # noqa: PLC0415

    rows, unknown = lane_presence.resources()
    return unknown, tuple(sorted((str(row.get("record_path")), lane_presence.state(row)) for row in rows))


class _Cached:
    """区分とレーン数を、入力（`inputs`）が変わった時と`seconds`ごとに求め直す。  pyfltr: allow-comment

    求めるにはWIとレーンの登録を全部読むため、画面の取得ごとには求めない。
    割当・回収の直後も同じ場所のCLIと一致させるため、入力が変われば期限の前でも求め直す。
    冷却期限を過ぎると区分が変わるため、`compute`が返す次の冷却期限を過ぎた値は使わない。
    担当の稼働の変化は`inputs`に含める（`_lane_states`）。
    """

    def __init__(
        self,
        compute: Callable[[float], tuple[list[Repository] | None, float | None]],
        seconds: float,
        inputs: Callable[[], object],
    ) -> None:
        self._compute = compute
        self._seconds = seconds
        self._inputs = inputs
        self._lock = threading.Lock()
        self._at: float | None = None
        self._key: object = None
        self._value: list[Repository] | None = None
        self._changes_at: float | None = None

    def get(self, now: float) -> list[Repository] | None:
        with self._lock:
            key = self._inputs()
            expired = self._at is None or not 0 <= now - self._at < self._seconds
            if expired or key != self._key or (self._changes_at is not None and now >= self._changes_at):
                self._value, self._changes_at = self._compute(now)
                self._at = now
                self._key = key
            return self._value


def _queue(operations: wi_operations.Operations) -> list[wi_operations.QueueRow] | None:
    try:
        rows, warnings = operations.process_loop_queue()
    except OSError, ValueError:
        return None
    return None if warnings or any(row["kind"] == "unknown" for row in rows) else rows


def _throughput(history: History | None, now: float) -> Throughput:
    regular = None if history is None else [t for name, t in history[1].items() if name not in history[2]]
    every = None if history is None else list(history[1].values())
    return {
        "windows": [
            {"adopted": _count(every, now, window), "adopted_regular": _count(regular, now, window)}
            for window in (INTERVAL, WINDOW)
        ],
    }


def _window_start_states(notes: pathlib.Path, now: float, names: Collection[str]) -> dict[str, str | None] | None:
    """直近3時間の窓の開始時点の各WIの状態を、その時点のcommitから読む。その時点に無かったWIはNoneにする。

    読めない時は全体をNoneにする。  pyfltr: allow-comment
    """
    if not names:
        return {}
    raw = _git_read(notes, ["rev-list", "-1", f"--before=@{int(now - WINDOW)}", "HEAD", "--"])
    if raw is None:
        return None
    commit = raw.strip().decode("ascii", errors="replace")
    if not commit:
        return dict.fromkeys(names)
    paths = {name: entry_path(notes, name).relative_to(notes).as_posix() for name in names}
    out = _git_read(notes, ["cat-file", "--batch"], request="".join(f"{commit}:{path}\n" for path in paths.values()).encode())
    if out is None or len(out) > 8 * 1024 * 1024:
        return None
    stream = io.BytesIO(out)
    states: dict[str, str | None] = {}
    for name in paths:
        header = stream.readline().split()
        if len(header) == 2 and header[1] == b"missing":
            states[name] = None
            continue
        if len(header) != 3 or header[1] != b"blob" or not header[2].isdigit():
            return None
        blob = stream.read(int(header[2]))
        stream.read(1)
        parsed = wi_frontmatter.parse_frontmatter(blob.decode("utf-8", errors="replace"))
        state = None if parsed is None else parsed[0].get("state")
        states[name] = state if isinstance(state, str) else None
    return states


def backlog(
    rows: Iterable[Mapping[str, object]] | None,
    lane_wis: Collection[str] | None,
    changes: tuple[dict[str, int], dict[str, int]] | None,
    start_states: Mapping[str, str | None] | None,
    now: float,
) -> int | None:
    """3時間より前から処理できる状態のまま採用されていない、マージ用でないAWIの件数（積み残し）を数える。

    数えるのは、今も選定候補（inboxで着手可能）で窓の開始時点もinboxだったものと、
    process-loopのレーンに割り当てて処理中で窓の開始時点にinboxか処理中だったものである。
    レーンは全部の場所の分を数える（別の場所のprocess-loopが処理中の行は`elsewhere`が真）。
    窓の開始時点の状態で、窓の中の保留の解除と押さえの解放を除き、本文への追記やコメントでは除かない。
    窓の中で投入されたもの、依存先が窓の中で変わったもの（回答・採用など）、冷却期限が窓の中で明けたものも除く。
    `changes`は`_history(touched=True)`、`start_states`は`_window_start_states`の結果を受け取る。
    読めない入力は0件と区別してNoneにする。  pyfltr: allow-comment
    """
    if rows is None or lane_wis is None or changes is None or start_states is None:
        return None
    added, touched = changes
    start = now - WINDOW
    count = 0
    for row in rows:
        name = str(row["filename"])
        if row["kind"] != "awi" or row.get("merge_branch") or name in added:
            continue
        initial = start_states.get(name)
        waiting = row["state"] == "inbox" and row["ready"] is True and initial == "inbox"
        in_lane = (
            row["state"] == "processing"
            and (name in lane_wis or row.get("elsewhere") is True)
            and initial in {"inbox", "processing"}
        )
        if not (waiting or in_lane):
            continue
        dependencies = row.get("depends_on")
        if isinstance(dependencies, list) and any(str(dependency) in touched for dependency in dependencies):
            continue
        cooldown = wi_readiness.applicable_cooldown_until("awi", row.get("cooldown_until"))
        if cooldown is not None and cooldown.timestamp() > start:
            continue
        count += 1
    return count


def backlog_of(
    notes: pathlib.Path, rows: Iterable[Mapping[str, object]] | None, lane_wis: Collection[str] | None, now: float
) -> int | None:
    """private-notesの履歴を読んで積み残しを数える。`status`と`snapshot`が同じ読み方を使うため1か所に置く。

    private-notesがGitの作業ツリーでなければ、親のリポジトリを読まないよう未確認とする。  pyfltr: allow-comment
    """
    if rows is None or lane_wis is None or not (notes / ".git").exists():
        return None
    listed = list(rows)
    names = [str(row["filename"]) for row in listed if row["kind"] == "awi" and not row.get("merge_branch")]
    changes = _history(notes, now, touched=True)
    return backlog(listed, lane_wis, None if changes is None else changes[:2], _window_start_states(notes, now, names), now)


def verdict(adopted: int | None, waiting: int | None) -> Verdict | None:
    """処理量の判定。採用が上限の`TARGET_REGULAR_3H`に届くか、積み残しが無ければ未達にしない。

    供給が少ない時は採用が上限に届かなくても、古い仕事を残していなければ、ループは投入された仕事を処理しきっている。
    判定できない時はNoneを返す。  pyfltr: allow-comment
    """
    if adopted is None:
        return None
    if adopted >= TARGET_REGULAR_3H:
        return "達成"
    if waiting is None:
        return None
    return "供給分を処理済み" if waiting == 0 else "未達"


def target_text(adopted: int | None, waiting: int | None, *, draining: bool = False) -> str:
    """`status`・`snapshot`・キューの再判定の伝言が同じ書き方で目標と判定を示すための文言。

    終了待ち（`draining`）の場所は新しい仕事を始めないため、目標と比べない。  pyfltr: allow-comment
    """
    if draining:
        return "目標とは比べない（終了待ち）"
    backlog_text = "未確認" if waiting is None else f"{waiting}件"
    return f"目標{TARGET_REGULAR_3H}件、積み残し{backlog_text}（{verdict(adopted, waiting) or '判定できない'}）"


def lane_wi_names() -> frozenset[str] | None:
    lanes = loop_judgment.lane_wis()
    return None if lanes is None else frozenset(name for names in lanes.values() for name in names)


def throughput(operations: wi_operations.Operations, now: float, *, judged: bool = False) -> Throughput:
    """直近30分と3時間の採用件数（全体とマージ用AWIを除く値）を数える。

    WIの件数は区分（`RepositorySnapshot.divisions`）だけで数え、ここでは数えない。

    process-loop画面と、オーケストレーター・監査役が読む`atk wi process-loop status`が同じ定義で数えるため1か所に置く。
    処理量の目標はマージ用AWIを除いた採用件数で比べる。`judged`では積み残しと判定（`verdict`）も返す。
    読めない値は0件と区別してNoneにする。  pyfltr: allow-comment
    """
    counts = _throughput(_history(operations.private_notes, now), now)
    if judged:
        waiting = backlog_of(operations.private_notes, _queue(operations), lane_wi_names(), now)
        counts["backlog_regular"] = waiting
        counts["verdict_regular"] = verdict(counts["windows"][1]["adopted_regular"], waiting)
    return counts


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
        "repositories": repositories(operations, now),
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
                self._rows[bucket] = {**row, "boundary_ready": row.get("ready") if at_boundary else None}
                self._rows = {key: value for key, value in self._rows.items() if bucket - 2 <= key <= bucket}
            return self._rows[bucket]


def register(app: quart.Quart, operations: wi_operations.Operations, context: SessionsContext) -> None:
    """スーパーバイザーが動く場所ごとに集計し、選ばれた場所の値と、動く場所の一覧を返す。

    別のホストの値には、`host`にそのホストを添える。  pyfltr: allow-comment
    """
    store = loop_observations.register(app, context, runner.root)
    local = Samples(lambda now, _previous: throughput(operations, now))
    summaries = _Cached(lambda now: _repositories(operations, now), _SUMMARY_SECONDS, lambda: _inputs(operations.private_notes))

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
                "repositories": row.get("repositories"),
                "windows": [{"adopted_regular": recent.get("adopted_regular")}],
                "orchestrator_status": row.get("orchestrator_status"),
                "actions": {"スーパーバイザーの停止": actions.get("スーパーバイザーの停止")},
                "drain": row.get("drain"),
                "publishes": row.get("publishes", []),
            }
        counts = await read_thread.run(local.get, now)
        state = await read_thread.run(state_file.read, runner.root())
        running = await read_thread.run(state_file.is_running, runner.root())
        rows = await read_thread.run(summaries.get, now)
        return {
            "host": None,
            "at": int(now) // INTERVAL * INTERVAL,
            "repositories": rows,
            "windows": [{"adopted_regular": counts["windows"][0]["adopted_regular"]}],
            "orchestrator_status": await read_thread.run(orchestrator_display, state, running),
            "actions": {"スーパーバイザーの停止": not running},
            "drain": await read_thread.run(drain.view, runner.root(), state),
            "publishes": await read_thread.run(drain.published_here),
        }

    store.register("loop-status", sample, 10, lambda: store.loop_hosts)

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
