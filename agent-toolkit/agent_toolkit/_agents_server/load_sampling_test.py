from __future__ import annotations

import asyncio
import os
import sys
import threading
import time
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from agent_toolkit._agents_server import load_breakdown, retained_results, shared_roots, state, status_descendants, status_file
from agent_toolkit._common import service_load as schema
from agent_toolkit._testing.agents_server_support import _complete

if TYPE_CHECKING:
    import pathlib

# pylint: disable=protected-access

_SAMPLING = pytest.mark.skipif(not hasattr(time, "pthread_getcpuclockid"), reason="スレッドのCPU時計を読めない環境")


def test_thread_kind_merges_numbered_threads() -> None:
    """番号だけが違うスレッドは同じ種類にまとめ、主スレッドは`main`とする。  pyfltr: allow-comment"""
    assert [load_breakdown.thread_kind(name) for name in ("MainThread", "asyncio_3", "Thread-12", "atk-load-sampler")] == [
        "main",
        "asyncio",
        "Thread",
        "atk-load-sampler",
    ]


def _burn_in_package(stop: threading.Event) -> None:
    while not stop.is_set():
        sum(range(2000))


@_SAMPLING
def test_sampler_assigns_thread_cpu_to_the_running_function() -> None:
    """CPUを使ったスレッドの増分を、その種類と、その時点の`agent_toolkit`の関数へ寄せる。  pyfltr: allow-comment"""
    totals = load_breakdown.Totals()
    sampler = load_breakdown.ThreadSampler(totals)
    stop = threading.Event()
    # 試験の関数を`agent_toolkit`のモジュールの関数として扱わせる。  pyfltr: allow-comment
    burner = type(_burn_in_package)(_burn_in_package.__code__, {**globals(), "__name__": "agent_toolkit.probe"})
    worker = threading.Thread(target=burner, args=(stop,), name="asyncio_9")
    worker.start()
    try:
        sampler.sample_once()
        time.sleep(0.3)
        sampler.sample_once()
    finally:
        stop.set()
        worker.join()
    values = totals.rotate()
    assert values.thread_cpu_ns.get("asyncio", 0) > 50_000_000
    assert values.site_cpu_ns.get("probe:_burn_in_package", 0) > 50_000_000
    assert "atk-load-sampler" not in values.thread_cpu_ns


def test_rotate_keeps_only_the_heaviest_sites() -> None:
    """関数別は上位だけを残し、残りを`other`へまとめて区間記録の大きさを抑える。  pyfltr: allow-comment"""
    totals = load_breakdown.Totals()
    for index in range(load_breakdown.SITE_LIMIT + 3):
        totals.sample("asyncio", f"site{index}", (index + 1) * 10)
    values = totals.rotate()
    assert len(values.site_cpu_ns) == load_breakdown.SITE_LIMIT
    assert values.site_cpu_ns["other"] == sum((index + 1) * 10 for index in range(4))
    assert "site0" not in values.site_cpu_ns and values.site_cpu_ns[f"site{load_breakdown.SITE_LIMIT + 2}"] == 110
    assert values.thread_cpu_ns == {"asyncio": sum((index + 1) * 10 for index in range(load_breakdown.SITE_LIMIT + 3))}


def test_breakdown_without_sampling_fields_is_read() -> None:
    """標本の欄を持たない旧形式の区間記録も読める。  pyfltr: allow-comment"""
    old = schema.Breakdown.model_validate_json('{"main_cpu_ns": 1, "calls": {"full": 1}}')
    assert old.thread_cpu_ns == {} and old.site_cpu_ns == {}


@_SAMPLING
def test_sampling_cost_stays_small_with_many_threads() -> None:
    """担当10人相当のスレッド数でも、1回の標本は区間CPUに比べて十分に小さい。  pyfltr: allow-comment"""
    stop = threading.Event()
    idle = [threading.Thread(target=stop.wait, name=f"asyncio_{index}") for index in range(40)]
    for thread in idle:
        thread.start()
    try:
        sampler = load_breakdown.ThreadSampler(load_breakdown.Totals())
        started = time.thread_time()
        for _ in range(100):
            sampler.sample_once()
        per_sample = (time.thread_time() - started) / 100
    finally:
        stop.set()
        for thread in idle:
            thread.join()
    print(f"1回の標本のCPU: {per_sample * 1000:.3f}ms（スレッド{len(idle) + 1}本）", file=sys.stderr)
    # 1秒ごとに300回で、300秒の区間に対して1%（3秒）を十分に下回る。  pyfltr: allow-comment
    assert per_sample * 300 < 3 * 0.1


def _writer(tmp_path: pathlib.Path) -> tuple[status_file.StatusFileWriter, pathlib.Path]:
    writer = status_file.StatusFileWriter({}, shared_roots.StatusFileIdentity("root", "root.json", None), state_root=tmp_path)
    directory = status_file.results_directory("root", tmp_path)
    directory.mkdir(parents=True)
    _settle(directory)
    return writer, directory


def _settle(directory: pathlib.Path) -> None:
    """更新時刻を過去へ移し、直前に変わったディレクトリとして扱われないようにする。  pyfltr: allow-comment"""
    past = time.time_ns() - 10 * retained_results.STAMP_SETTLE_NS
    os.utime(directory, ns=(past, past))


def test_unchanged_results_directory_is_not_listed_again(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """結果のディレクトリが変わらず、見送った会話もなければ、旧名を補う全件の列挙を繰り返さない。  pyfltr: allow-comment"""
    writer, directory = _writer(tmp_path)
    calls: list[Any] = []
    original = retained_results.expose_legacy_slots

    def counted(*args: Any, **kwargs: Any) -> bool:
        calls.append(kwargs.get("sessions"))
        return original(*args, **kwargs)

    monkeypatch.setattr(retained_results, "expose_legacy_slots", counted)
    monkeypatch.setattr(status_descendants, "_DESCENDANT_RESCAN_SECONDS", 0.0)
    writer._expose_legacy_slots({"a"})
    writer._expose_legacy_slots({"a"})
    writer._expose_legacy_slots()
    writer._expose_legacy_slots({"a", "b"})
    assert calls == [{"a"}, None]
    (directory / "a.1-x.json").write_text("{}", encoding="utf-8")
    writer._expose_legacy_slots({"a"})
    assert calls == [{"a"}, None, {"a"}]
    # 直前に変わったディレクトリは、同じ時刻の後続の変更を見分けられないため間隔ごとに走査し直す。  pyfltr: allow-comment
    writer._expose_legacy_slots({"a"})
    assert calls == [{"a"}, None, {"a"}, {"a"}]
    _settle(directory)
    writer._expose_legacy_slots({"a"})
    writer._expose_legacy_slots({"a"})
    assert calls == [{"a"}, None, {"a"}, {"a"}, {"a"}]
    writer._expose_legacy_slots({"a", "b"})
    assert calls == [{"a"}, None, {"a"}, {"a"}, {"a"}, {"a", "b"}]


def test_directory_changed_just_before_scan_is_listed_again_after_interval(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """走査の直前に変わった一覧は、既定の間隔の後に変わっていなくても1回走査し直し、その後は省く。

    更新時刻の粒度では、走査の後に同じ時刻で加わった旧名の結果を一覧の変化として見分けられない。  pyfltr: allow-comment
    """
    writer, directory = _writer(tmp_path)
    (directory / "a.1-x.json").write_text("{}", encoding="utf-8")
    changed = directory.stat().st_mtime_ns
    calls: list[Any] = []
    monkeypatch.setattr(retained_results, "expose_legacy_slots", lambda *_args, **kwargs: calls.append(kwargs) or False)
    clock = {"monotonic": 100.0, "wall": changed + retained_results.STAMP_SETTLE_NS // 10}
    monkeypatch.setattr(
        retained_results,
        "time",
        SimpleNamespace(monotonic=lambda: clock["monotonic"], time_ns=lambda: clock["wall"]),
    )
    for step in range(3):
        writer._expose_legacy_slots({"a"})
        assert len(calls) == min(step + 1, 2), step
        clock["monotonic"] += status_descendants._DESCENDANT_RESCAN_SECONDS + 0.05
        clock["wall"] += int((status_descendants._DESCENDANT_RESCAN_SECONDS + 0.05) * 1_000_000_000)


def test_deferred_session_is_listed_again(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """回収中で見送った会話があれば、ディレクトリが変わらなくても間隔の後に列挙し直す。  pyfltr: allow-comment"""
    writer, _directory = _writer(tmp_path)
    results = iter([True, False])
    calls: list[Any] = []

    def deferred(*_args: Any, **kwargs: Any) -> bool:
        calls.append(kwargs.get("sessions"))
        return next(results)

    monkeypatch.setattr(retained_results, "expose_legacy_slots", deferred)
    monkeypatch.setattr(status_descendants, "_DESCENDANT_RESCAN_SECONDS", 0.0)
    writer._expose_legacy_slots()
    writer._expose_legacy_slots()
    writer._expose_legacy_slots()
    assert calls == [None, None]


def test_expose_reports_sessions_left_for_the_next_save(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """回収中で旧名を補えなかった会話があれば真を返し、次の機会に補えるようにする。  pyfltr: allow-comment"""
    (tmp_path / f"session-a.1-{'0' * 64}.json").write_text("{}", encoding="utf-8")
    original = retained_results._locked

    def busy(path: pathlib.Path, **kwargs: Any) -> Any:
        if path.name.endswith(".claim.lock"):
            raise BlockingIOError
        return original(path, **kwargs)

    monkeypatch.setattr(retained_results, "_locked", busy)
    assert retained_results.expose_legacy_slots(tmp_path, "root.json") is True
    monkeypatch.setattr(retained_results, "_locked", original)
    assert retained_results.expose_legacy_slots(tmp_path, "root.json") is False


def _read_and_burn(path: pathlib.Path) -> int:
    sum(range(200_000))
    return len(path.read_bytes())


@pytest.mark.skipif(not os.path.exists("/proc/thread-self/io"), reason="スレッドの読み取りを数えられない環境")
def test_per_connection_threads_count_cpu_and_reads_after_they_end(tmp_path: pathlib.Path) -> None:
    """接続ごとのスレッドは終了しても、呼出しごとに数えたCPUと読み取りが区間に残る。  pyfltr: allow-comment"""
    data = tmp_path / "data.bin"
    data.write_bytes(b"x" * 1_000_000)
    totals = load_breakdown.Totals()
    kind = load_breakdown.PER_CALL_THREAD_PREFIX
    worker = threading.Thread(target=load_breakdown.counted_call, args=(totals, kind, _read_and_burn, data), name=f"{kind}_0")
    worker.start()
    worker.join()
    values = totals.rotate()
    assert values.thread_cpu_ns[kind] > 0
    assert values.site_cpu_ns[f"{__name__.removeprefix('agent_toolkit.')}:_read_and_burn"] == values.thread_cpu_ns[kind]
    assert values.thread_read_bytes[kind] >= 1_000_000
    assert values.thread_read_count[kind] >= 1


@_SAMPLING
def test_sampler_leaves_per_connection_threads_to_the_call_count() -> None:
    """接続ごとのスレッドは呼出しごとに数えるため、標本では数えず二重に足さない。  pyfltr: allow-comment"""
    totals = load_breakdown.Totals()
    sampler = load_breakdown.ThreadSampler(totals)
    stop = threading.Event()
    worker = threading.Thread(target=_burn_in_package, args=(stop,), name=f"{load_breakdown.PER_CALL_THREAD_PREFIX}_1")
    worker.start()
    try:
        sampler.sample_once()
        time.sleep(0.2)
        sampler.sample_once()
    finally:
        stop.set()
        worker.join()
    assert load_breakdown.PER_CALL_THREAD_PREFIX not in totals.rotate().thread_cpu_ns


def test_origins_count_connections_and_keep_only_the_most_frequent() -> None:
    """接続元と要求の種類ごとに接続を数え、多いものだけを残して区間記録の大きさを抑える。  pyfltr: allow-comment"""
    totals = load_breakdown.Totals()
    token = load_breakdown.CURRENT.set(totals)
    try:
        for index in range(load_breakdown.SITE_LIMIT + 2):
            for _ in range(index + 1):
                load_breakdown.origin(f"python3:operation{index}")
    finally:
        load_breakdown.CURRENT.reset(token)
    load_breakdown.origin("ignored:outside")
    values = totals.rotate()
    assert len(values.origins) == load_breakdown.SITE_LIMIT
    assert values.origins[f"python3:operation{load_breakdown.SITE_LIMIT + 1}"] == load_breakdown.SITE_LIMIT + 2
    assert values.origins["other"] == 1 + 2 + 3
    assert "ignored:outside" not in values.origins


@pytest.mark.asyncio
async def test_async_peer_counts_its_calls_in_the_current_window() -> None:
    """管理サービスの区間の中では、接続の送受信を接続ごとのスレッドの分として区間に数える。  pyfltr: allow-comment"""
    from multiprocessing import Pipe

    from agent_toolkit._agents_server import service_transport

    left, right = Pipe()
    totals = load_breakdown.Totals()
    token = load_breakdown.CURRENT.set(totals)
    try:
        async with service_transport.AsyncPeer(left, load_breakdown.per_call_counter()) as owned:
            right.send({"value": 1})
            assert await owned.call(lambda peer: peer.recv()) == {"value": 1}
    finally:
        load_breakdown.CURRENT.reset(token)
        right.close()
    values = totals.rotate()
    assert load_breakdown.PER_CALL_THREAD_PREFIX in values.thread_cpu_ns


@_SAMPLING
def test_sampler_records_site_read_bytes_and_count(tmp_path: pathlib.Path) -> None:
    """標本採取がCPUを使ったスレッドの読み込み量と回数も関数別・スレッド別に記録する。  pyfltr: allow-comment"""
    data = tmp_path / "payload.bin"
    data.write_bytes(b"x" * 200_000)
    totals = load_breakdown.Totals()
    sampler = load_breakdown.ThreadSampler(totals)
    stop = threading.Event()
    started = threading.Event()

    def reader_loop() -> None:
        started.set()
        while not stop.is_set():
            _ = len(data.read_bytes()) + sum(range(1000))

    worker = threading.Thread(target=reader_loop, name="asyncio_7")
    worker.start()
    try:
        assert started.wait()
        sampler.sample_once()
        time.sleep(0.3)
        sampler.sample_once()
    finally:
        stop.set()
        worker.join()
    values = totals.rotate()
    assert values.thread_read_bytes.get("asyncio", 0) >= 200_000
    assert values.thread_read_count.get("asyncio", 0) >= 1
    assert sum(values.site_read_bytes.values()) >= 200_000
    assert sum(values.site_read_count.values()) >= 1


def test_result_state_caches_unchanged_file_and_invalidates_on_unlink(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """不変の結果ファイルは2回目以降のresult_stateで読み直さず、削除後は即座にconsumedを返す。  pyfltr: allow-comment"""
    path = tmp_path / "session-a.json"
    end = (2, "2026-12-17T00:00:00+09:00")
    retained_results.publish_result(
        path,
        {"status": "completed", "turn_seq": end[0], "finalized_at": end[1], "owner_status_file": "root.json"},
    )
    reads = 0
    original_read = retained_results._read

    def counting_read(target: pathlib.Path, *, allow_missing_status: bool = False) -> dict[str, Any] | None:
        nonlocal reads
        reads += 1
        return original_read(target, allow_missing_status=allow_missing_status)

    monkeypatch.setattr(retained_results, "_read", counting_read)
    assert retained_results.result_state(path, end) == "published"
    assert reads == 1
    assert retained_results.result_state(path, end) == "published"
    assert reads == 1
    path.unlink()
    assert retained_results.result_state(path, end) == "consumed"


@pytest.mark.asyncio
async def test_save_hands_file_checks_to_a_worker_once_regardless_of_finished_sessions(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """終了した担当が増えても、状態の保存1回でworkerへ渡す回数は変わらない。  pyfltr: allow-comment"""
    handed = 0
    to_thread = asyncio.to_thread

    async def counted(*args: Any, **kwargs: Any) -> Any:
        nonlocal handed
        handed += 1
        return await to_thread(*args, **kwargs)

    counts = {}
    for size in (2, 12):
        writer, _directory = _writer(tmp_path / str(size))
        writer.activate()
        for index in range(size):
            session = state.SessionState(f"s-{index}", str(tmp_path), announced=True)
            _complete(session, message="結果")
            writer.sessions[session.session_id] = session
        await writer.flush_async()
        for session in tuple(writer.sessions.values())[::2]:
            session.result_delivered = True
        await writer.flush_async()
        monkeypatch.setattr(asyncio, "to_thread", counted)
        handed = 0
        await writer.flush_async()
        monkeypatch.setattr(asyncio, "to_thread", to_thread)
        counts[size] = handed
        assert {key: await writer.result_state_async(key) for key in writer.sessions} == {
            f"s-{index}": "consumed" if index % 2 == 0 else "published" for index in range(size)
        }
        await writer.deactivate_async()
    assert counts[2] == counts[12]


@pytest.mark.asyncio
async def test_move_failure_sets_backoff_and_suppresses_immediate_retry(tmp_path: pathlib.Path) -> None:
    """移譲タスクが失敗したセッションは直後のtickで毎秒再試行せず、バックオフ期間を置く。  pyfltr: allow-comment"""
    import asyncio
    from unittest.mock import MagicMock

    from agent_toolkit._agents_server import service_coordinator

    coord: Any = object.__new__(service_coordinator.ServiceCoordinator)
    coord._move_backoff = {}
    coord._moving = {}
    coord._ended = {}
    coord._ended_sdk_clients = {}
    coord._received = {}
    coord._incoming = {}
    coord._contexts = set()
    coord._pending_adoptions = {}
    coord._pending_restores = {}
    coord._uncertain = {}
    coord._updates = {}
    coord._runtime = None
    coord._reaper = None
    coord.generation = "old-gen"
    coord.target = {"generation": "old-gen", "process": "1:1"}
    session = SimpleNamespace(session_id="sess-loop", engine="codex", turn_seq=1, turn_id=None)
    conversation = SimpleNamespace(manager=SimpleNamespace(sessions={"sess-loop": session}, _backends={}), active=True)
    coord.managers = SimpleNamespace(conversations={"parent": conversation})
    coord.registry = MagicMock()
    coord._current = lambda: {"generation": "new-gen", "process": "2:2"}
    coord._retry_adoptions = MagicMock(side_effect=lambda: asyncio.sleep(0))
    coord._reclaim_from_older = MagicMock(side_effect=lambda _c: asyncio.sleep(0, result=False))
    coord._conversation = lambda _sid: ("parent", conversation)
    coord._ended_turn = lambda _s: True
    coord._client = lambda _b, _sid: None
    coord.gate = SimpleNamespace(observe_current=MagicMock(side_effect=lambda _c: asyncio.sleep(0)))
    boundary_calls: list[str] = []
    coord.boundary = lambda s, _c: boundary_calls.append(s.session_id)

    async def fail_move() -> dict[str, Any]:
        raise RuntimeError("登録簿の所有が移譲元と一致しません")

    task = asyncio.create_task(fail_move())
    with pytest.raises(RuntimeError):
        await task
    coord._moving["sess-loop"] = task
    orig_restore = service_coordinator.restore_generation
    service_coordinator.restore_generation = MagicMock(side_effect=lambda _r: asyncio.sleep(0))
    try:
        await coord.tick()
    finally:
        service_coordinator.restore_generation = orig_restore

    assert "sess-loop" in coord._move_backoff
    assert coord._move_backoff["sess-loop"][0] == 1
    assert boundary_calls == []
