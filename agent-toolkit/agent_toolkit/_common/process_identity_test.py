import dataclasses
import json
import os
import pathlib
import subprocess
import sys
import types
import typing

import psutil
import pytest

from agent_toolkit._common import process_identity


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linuxのprocfs境界")
def test_clock_correction_and_legacy_records(monkeypatch):
    process = psutil.Process(os.getpid())
    saved = process_identity.ProcessIdentity.capture(process)
    legacy_payload = json.loads(json.dumps(saved.payload(legacy=True)))
    stable_payload = json.loads(json.dumps(saved.payload()))
    restored = process_identity.ProcessIdentity.from_payload(legacy_payload, stable=stable_payload)
    assert not process_identity.ProcessIdentity.from_payload(
        {**legacy_payload, "create_time": saved.create_time - 1}, stable=stable_payload
    ).matches(process)
    created = process.create_time()

    def shifted_create_time(self, **kwargs):
        del self, kwargs
        return created + 9

    monkeypatch.setattr(psutil.Process, "create_time", shifted_create_time)
    assert restored.exists()
    assert restored.matches(psutil.Process(process.pid))
    assert restored == process_identity.ProcessIdentity.capture(psutil.Process(process.pid))
    legacy = process_identity.ProcessIdentity(saved.pid, saved.create_time)
    assert legacy.exists()
    assert not legacy.matches(psutil.Process(process.pid))
    assert legacy.compatible_with(saved)
    assert not legacy.compatible_with(process_identity.ProcessIdentity.capture(psutil.Process(process.pid)))


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linuxのprocfs境界")
def test_ancestor_traversal_ignores_wall_clock_changes(monkeypatch):
    process = psutil.Process(os.getpid())
    expected = [item.pid for item in process_identity.parents(process)]
    assert expected and expected[0] == process.ppid()
    original = psutil.Process.create_time

    def corrected(self, **kwargs):
        del kwargs
        return original(self) + (0 if self.pid == process.pid else 10**12)

    monkeypatch.setattr(psutil.Process, "create_time", corrected)
    assert [item.pid for item in process_identity.parents(psutil.Process(process.pid))] == expected


@pytest.mark.parametrize("changed", ["boot", "start"])
@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linuxのprocfs境界")
def test_reused_pid_or_reboot_is_not_same_process(tmp_path, monkeypatch, changed):
    process = psutil.Process(os.getpid())
    saved = process_identity.ProcessIdentity.capture(process)
    assert saved.start_id is not None
    boot = tmp_path / "sys/kernel/random/boot_id"
    boot.parent.mkdir(parents=True)
    boot.write_text("another-boot" if changed == "boot" else saved.start_id.split(":")[1], encoding="ascii")
    stat = tmp_path / str(process.pid) / "stat"
    stat.parent.mkdir()
    value = pathlib.Path(f"/proc/{process.pid}/stat").read_text(encoding="utf-8")
    comm, fields = value.rsplit(")", 1)
    parts = fields.split()
    if changed == "start":
        parts[19] = str(int(parts[19]) + 1)
    stat.write_text(comm + ") " + " ".join(parts), encoding="utf-8")
    monkeypatch.setattr(process_identity, "_PROC_ROOT", tmp_path)
    assert not saved.exists()
    assert not saved.matches(psutil.Process(process.pid))


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linuxのprocfs境界")
def test_process_reaped_while_reading_stat_is_missing(monkeypatch):
    with subprocess.Popen([sys.executable, "-c", "pass"]) as child:

        class ReapedBeforeRead(pathlib.PosixPath):
            def read_bytes(self) -> bytes:
                with open(self, "rb") as stream:
                    child.wait()
                    return stream.read()

        monkeypatch.setattr(process_identity, "_PROC_ROOT", ReapedBeforeRead("/proc"))
        assert process_identity.ProcessIdentity.of(child.pid) is None


def test_current_process_and_missing_pid():
    saved = process_identity.ProcessIdentity.of(os.getpid())
    assert saved is not None and saved.exists()
    assert not dataclasses.replace(saved, pid=2147483647).exists()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linuxのprocfs境界")
@pytest.mark.parametrize(
    ("status", "expected"),
    [(b"S", True), (b"Z", False), (b"X", False), (b"x", False)],
)
def test_exists_reads_generation_and_liveness_from_one_linux_stat(monkeypatch, status, expected):
    process = psutil.Process(os.getpid())
    saved = process_identity.ProcessIdentity.capture(process)
    stat = pathlib.Path(f"/proc/{process.pid}/stat")
    fields = stat.read_bytes().rsplit(b")", 1)[1].split()
    fields[0] = status
    reads = []

    def observe(path):
        assert path == stat
        reads.append(path)
        return str(process.pid).encode("ascii") + b" (task)\nwith parens)) " + b" ".join(fields)

    def unexpected_psutil(*_args, **_kwargs):
        pytest.fail("同じLinuxプロセスの状態を別の観測でもう一度読んだ")

    monkeypatch.setattr(pathlib.Path, "read_bytes", observe)
    monkeypatch.setattr(psutil, "Process", unexpected_psutil)
    assert saved.exists() is expected
    assert reads == [stat]


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linuxのprocfs境界")
@pytest.mark.parametrize(
    ("error", "expected"), [(FileNotFoundError, False), (ProcessLookupError, False), (PermissionError, True)]
)
def test_exists_distinguishes_missing_from_unreadable_linux_stat(monkeypatch, error, expected):
    saved = process_identity.ProcessIdentity.capture(psutil.Process(os.getpid()))

    def fail(_path):
        raise error

    monkeypatch.setattr(pathlib.Path, "read_bytes", fail)
    assert saved.exists() is expected


def test_macos_capture_rejects_generation_lost_during_observation(monkeypatch):
    state = {"alive": True}

    def changed_generation(**_kwargs):
        state["alive"] = False
        return 12.0

    process = types.SimpleNamespace(
        pid=123,
        is_running=lambda: state["alive"],
        _proc=types.SimpleNamespace(create_time=changed_generation),
        create_time=lambda: 100.0,
    )
    monkeypatch.setattr(process_identity, "sys", types.SimpleNamespace(platform="darwin"))
    with pytest.raises(psutil.NoSuchProcess):
        process_identity.ProcessIdentity.capture(typing.cast(psutil.Process, process))


@pytest.mark.parametrize("platform", ["linux", "win32"])
@pytest.mark.parametrize("state", [psutil.STATUS_RUNNING, psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD])
def test_terminated_queries_status_only_on_posix(monkeypatch: pytest.MonkeyPatch, platform: str, state: str) -> None:
    calls: list[str] = []

    class Process:
        def status(self) -> str:
            calls.append("status")
            return state

    monkeypatch.setattr(sys, "platform", platform)
    result = process_identity.terminated(typing.cast(psutil.Process, Process()))
    if platform == "win32":
        assert result is False
        assert not calls
    else:
        assert result is (state != psutil.STATUS_RUNNING)
        assert calls == ["status"]


@pytest.mark.skipif(sys.platform != "linux", reason="Linuxの/procだけで探す経路を、psutilの結果と比べる")
def test_nearest_linux_ancestor_matches_psutil() -> None:
    ancestors = process_identity.parents(psutil.Process())
    assert ancestors
    seen: list[set[str]] = []

    for depth, expected in enumerate(ancestors):
        try:
            os.readlink(f"/proc/{expected.pid}/exe")
        except PermissionError:
            assert process_identity.nearest_linux_ancestor(lambda _names: None) is None
            break
        # `/proc`の名前は15バイトで切れるが、psutilはコマンドラインから補う。 pyfltr: allow-comment(外部制約)
        name = os.fsdecode(os.fsencode(expected.name())[:15])
        names = {name, pathlib.Path(expected.exe()).name, pathlib.Path(expected.cmdline()[0]).name}
        seen.clear()

        def match(candidate: set[str], limit: int = depth) -> str | None:
            seen.append(candidate)
            return "found" if len(seen) > limit else None

        assert process_identity.nearest_linux_ancestor(match) == ("found", process_identity.ProcessIdentity.capture(expected))
        assert seen[-1] == {found.lower() for found in names}
