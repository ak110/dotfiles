from __future__ import annotations

import os
import sys
import threading
import time
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from agent_toolkit._agents_server import load_breakdown, retained_results, shared_roots, status_file
from agent_toolkit._common import service_load as schema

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
    monkeypatch.setattr(status_file, "_DESCENDANT_RESCAN_SECONDS", 0.0)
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
        clock["monotonic"] += status_file._DESCENDANT_RESCAN_SECONDS + 0.05
        clock["wall"] += int((status_file._DESCENDANT_RESCAN_SECONDS + 0.05) * 1_000_000_000)


def test_deferred_session_is_listed_again(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """回収中で見送った会話があれば、ディレクトリが変わらなくても間隔の後に列挙し直す。  pyfltr: allow-comment"""
    writer, _directory = _writer(tmp_path)
    results = iter([True, False])
    calls: list[Any] = []

    def deferred(*_args: Any, **kwargs: Any) -> bool:
        calls.append(kwargs.get("sessions"))
        return next(results)

    monkeypatch.setattr(retained_results, "expose_legacy_slots", deferred)
    monkeypatch.setattr(status_file, "_DESCENDANT_RESCAN_SECONDS", 0.0)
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
