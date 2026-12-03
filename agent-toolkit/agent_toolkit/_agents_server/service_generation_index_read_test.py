import os
import pathlib
import sys
from collections import OrderedDict

import pytest

from agent_toolkit._agents_server.service_generations import GenerationRegistry
from agent_toolkit._common import agents_generation_index
from agent_toolkit._common.atomic_file import atomic_write


@pytest.mark.skipif(sys.platform != "linux", reason="Linuxのファイル同一性による再利用を検証する")
def test_current_reuses_the_same_index_but_observes_a_same_size_replacement(tmp_path, monkeypatch):
    readers = [GenerationRegistry(tmp_path) for _ in range(2)]
    writer = GenerationRegistry(tmp_path)
    for generation in ("a", "b"):
        writer.reserve(generation, tmp_path, "1.0.0")
        writer.publish(generation, endpoint="unix:service", process=f"100:{generation}")
    source = tmp_path / "generations.json"
    initial = source.read_bytes()
    stable_ns = source.stat().st_ctime_ns + 2_000_000_000
    monkeypatch.setattr(agents_generation_index, "time_ns", lambda: stable_ns)
    reads = []
    original = pathlib.Path.read_bytes

    def read(path):
        data = original(path)
        if path == source:
            reads.append(len(data))
        return data

    monkeypatch.setattr(pathlib.Path, "read_bytes", read)
    first = readers[0].current()
    assert first is not None and first["generation"] == "b"
    first["handover_source"].clear()
    for _ in range(300):
        observed = readers[1].current()
        assert observed is not None and observed["handover_source"] == ["a", "100:a"]
    assert reads == [len(initial)]

    stat = source.stat()
    substitute = initial.replace(b'"current": "b"', b'"current": "a"', 1)
    assert len(substitute) == len(initial) and substitute != initial
    atomic_write(source, substitute)
    os.utime(source, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    observed = readers[0].current()
    assert observed is not None and observed["generation"] == "a"
    assert reads == [len(initial), len(initial)]
    writers_copy = writer.generations()
    assert set(writers_copy) == {"a", "b"}
    assert reads == [len(initial)] * 3

    source.unlink()
    assert readers[1].current() is None
    atomic_write(source, b"{}")
    with pytest.raises(ValueError, match="世代索引が不正"):
        readers[0].current()


def test_current_reads_fresh_when_timestamp_is_coarse(tmp_path, monkeypatch):
    registry = GenerationRegistry(tmp_path)
    registry.reserve("a", tmp_path, "1.0.0")
    registry.publish("a", endpoint="unix:service", process="100:123")
    path = tmp_path / "generations.json"
    os.utime(path, ns=(1_000_000_000, 1_000_000_000))
    instant = path.stat().st_ctime_ns
    monkeypatch.setattr(agents_generation_index, "time_ns", lambda: instant)
    original = pathlib.Path.read_bytes
    observed = []

    def read(file):
        data = original(file)
        if file == path:
            observed.append(data)
        return data

    monkeypatch.setattr(pathlib.Path, "read_bytes", read)
    assert registry.current() == registry.current()
    assert len(observed) == 2
    if sys.platform == "linux":
        instant += 2_000_000_000
        assert registry.current() == registry.current()
        assert len(observed) == 3


@pytest.mark.skipif(sys.platform != "linux", reason="Linux側の再利用と同じ条件で読取中の置換を検証する")
def test_current_does_not_keep_a_snapshot_if_the_file_changes_during_read(tmp_path, monkeypatch):
    registry = GenerationRegistry(tmp_path)
    registry.reserve("a", tmp_path, "1.0.0")
    registry.publish("a", endpoint="unix:original", process="100:123")
    path = tmp_path / "generations.json"
    stable_ns = path.stat().st_ctime_ns + 2_000_000_000
    monkeypatch.setattr(agents_generation_index, "time_ns", lambda: stable_ns)
    read = pathlib.Path.read_bytes

    def read_and_replace(file):
        data = read(file)
        if file == path and b"original" in data:
            atomic_write(file, data.replace(b"original", b"replaced"))
        return data

    monkeypatch.setattr(pathlib.Path, "read_bytes", read_and_replace)
    observed = registry.current()
    assert observed is not None and observed["endpoint"] == "unix:replaced"
    assert registry.current() == observed


@pytest.fixture
def index_cache(monkeypatch):
    cache = OrderedDict()
    monkeypatch.setattr(agents_generation_index, "_index_cache", cache)
    yield cache
    for fd, _, _ in cache.values():
        os.close(fd)


@pytest.mark.skipif(sys.platform != "linux", reason="Linuxの索引のinodeの保持を検証する")
@pytest.mark.parametrize("read_between_replacements", [False, True])
def test_current_remains_fresh_after_clock_step_and_replacements(tmp_path, monkeypatch, index_cache, read_between_replacements):
    registry = GenerationRegistry(tmp_path)
    for generation in ("a", "b"):
        registry.reserve(generation, tmp_path, "1.0.0")
        registry.publish(generation, endpoint="unix:service", process=f"100:{generation}")
    path = tmp_path / "generations.json"
    original = path.read_bytes()
    stat = path.stat()
    second = stat.st_ctime_ns // 1_000_000_000 * 1_000_000_000
    instant = second + 2_000_000_000
    monkeypatch.setattr(agents_generation_index, "time_ns", lambda: instant)
    observed = registry.current()
    assert observed is not None and observed["generation"] == "b"
    fd, _, _ = index_cache[path]
    instant = second
    substitute = original.replace(b'"current": "b"', b'"current": "a"', 1)
    for _ in range(4):
        atomic_write(path, substitute)
        os.utime(path, ns=(second, second))
        assert path.stat().st_ino != stat.st_ino
    assert os.fstat(fd).st_ino == stat.st_ino
    assert os.fstat(fd).st_nlink == 0
    if read_between_replacements:
        observed = registry.current()
        assert observed is not None and observed["generation"] == "a"
    instant = second + 2_000_000_000
    with agents_generation_index.locked_index(tmp_path, write=False) as data:
        current = data["current"]
    observed = registry.current()
    assert observed is not None and observed["generation"] == current == "a"
    assert index_cache[path][0] != fd or os.fstat(fd).st_ino != stat.st_ino


@pytest.mark.skipif(sys.platform != "linux", reason="Linuxの索引キャッシュのFD回収を検証する")
def test_current_closes_the_evicted_index(tmp_path, monkeypatch, index_cache):
    monkeypatch.setattr(agents_generation_index, "_INDEX_CACHE_LIMIT", 1)
    registries = [GenerationRegistry(tmp_path / name) for name in ("first", "second")]
    paths = [registry.directory / "generations.json" for registry in registries]
    for registry in registries:
        registry.reserve("a", registry.directory, "1.0.0")
        registry.publish("a", endpoint="unix:service", process="100:123")
    instant = max(path.stat().st_ctime_ns for path in paths) + 2_000_000_000
    monkeypatch.setattr(agents_generation_index, "time_ns", lambda: instant)
    observed = registries[0].current()
    assert observed is not None and observed["generation"] == "a"
    first_fd, _, _ = index_cache[paths[0]]
    observed = registries[1].current()
    assert observed is not None and observed["generation"] == "a"
    assert list(index_cache) == paths[1:]
    with pytest.raises(OSError):
        os.fstat(first_fd)
