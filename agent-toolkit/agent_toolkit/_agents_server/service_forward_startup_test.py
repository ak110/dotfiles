"""管理サービスの起動、readyの待機と読み取り、前回の記録が残る再起動を確かめる。  pyfltr: allow-comment"""

import contextlib
import errno
import json
import math
import os
import pathlib
import sys
import time
from types import SimpleNamespace
from typing import Any

import pytest

from agent_toolkit._agents_server import service_forward, service_rpc, service_transport, service_types
from agent_toolkit._agents_server.service_generations import GenerationRegistry
from agent_toolkit._common import plugin_environment, runtime_environment, windows_job
from agent_toolkit._testing import service_ready
from agent_toolkit._testing.service_stand_in import write_service_stand_in

# 中継の監視と受信の内部状態を、公開のstdio経路を起動せずに確かめる。


@pytest.fixture(autouse=True)
def _outside_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(service_forward.loop_cgroup, "in_service", lambda pid: False)


def test_service_launch_inherits_job_when_breakaway_is_denied(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    detached = windows_job.HIDDEN_DETACHED_CREATIONFLAGS | windows_job.CREATE_SUSPENDED
    calls: list[int] = []

    service: Any = object()

    def spawn(_command: list[str], **kwargs: Any) -> Any:
        calls.append(kwargs["creationflags"])
        if kwargs["creationflags"] & windows_job.CREATE_BREAKAWAY_FROM_JOB:
            raise PermissionError(5, "アクセスが拒否されました。")
        return service

    monkeypatch.setattr(service_forward.subprocess, "Popen", spawn)
    attempts: list[service_forward._LaunchOptions] = [
        {"creationflags": detached | windows_job.CREATE_BREAKAWAY_FROM_JOB},
        {"creationflags": detached},
    ]
    with (tmp_path / "stderr.log").open("wb") as stderr:
        assert service_forward._launch_service(["python"], attempts, stderr=stderr, cwd=tmp_path, env={}) is service
    assert calls == [detached | windows_job.CREATE_BREAKAWAY_FROM_JOB, detached]
    assert "離脱を許可していません" in (tmp_path / "stderr.log").read_text(encoding="utf-8")


_DETACHED = windows_job.HIDDEN_DETACHED_CREATIONFLAGS | windows_job.CREATE_SUSPENDED


_WINDOWS_ATTEMPTS: list[service_forward._LaunchOptions] = [
    {"creationflags": _DETACHED | windows_job.CREATE_BREAKAWAY_FROM_JOB},
    {"creationflags": _DETACHED},
]


@pytest.mark.parametrize("attempts", [_WINDOWS_ATTEMPTS, [{"start_new_session": True}]], ids=["windows", "posix"])
def test_service_launch_failure_carries_launch_diagnostic(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, attempts: list[service_forward._LaunchOptions]
) -> None:
    """起動の失敗には、どの試行で失敗しても実行ファイル・作業ディレクトリ・指定を診断として添える。"""

    def spawn(_command: list[str], **_kwargs: Any) -> Any:
        raise FileNotFoundError(2, "指定されたファイルが見つかりません。")

    monkeypatch.setattr(service_forward.subprocess, "Popen", spawn)
    with (tmp_path / "stderr.log").open("wb") as stderr, pytest.raises(FileNotFoundError) as caught:
        service_forward._launch_service(["python"], attempts, stderr=stderr, cwd=tmp_path, env={})
    assert any(note.startswith("管理サービス起動: executable=python") for note in getattr(caught.value, "__notes__", ()))


def test_service_launch_denied_without_breakaway_is_not_reported_as_job_denial(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """離脱の指定によらず拒否される起動（実行ファイルへの権限不足など）を、Jobによる離脱の拒否と案内しない。"""

    def spawn(_command: list[str], **_kwargs: Any) -> Any:
        raise PermissionError(5, "アクセスが拒否されました。")

    monkeypatch.setattr(service_forward.subprocess, "Popen", spawn)
    with (tmp_path / "stderr.log").open("wb") as stderr, pytest.raises(PermissionError) as caught:
        service_forward._launch_service(["python"], _WINDOWS_ATTEMPTS, stderr=stderr, cwd=tmp_path, env={})
    assert "離脱を許可していません" not in (tmp_path / "stderr.log").read_text(encoding="utf-8")
    assert any(note.startswith("管理サービス起動: executable=python") for note in getattr(caught.value, "__notes__", ()))


def _service_directory(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    directory = tmp_path / "services" / "agents-server"
    monkeypatch.setattr(service_transport, "namespace", lambda _caller: directory)
    monkeypatch.setattr(service_forward, "code_identity", lambda _root, _directory: ("G1", "1.0.0"))
    GenerationRegistry(directory).reserve("G1", tmp_path, "1.0.0")
    return directory


def _launched_service(
    directory: pathlib.Path, monkeypatch: pytest.MonkeyPatch, *, slow_first_ping: bool
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    record = {"generation": "G1", "endpoint": "G1", "process": service_transport.process_identity(os.getpid())}
    service = SimpleNamespace(pid=0, returncode=None, poll=lambda: None, wait=lambda timeout=None: 0)

    def launch(*_args: Any, **_kwargs: Any) -> Any:
        (directory / "G1.json").write_text(json.dumps(record), encoding="utf-8")
        return service

    pings: list[dict[str, Any]] = []

    @contextlib.contextmanager
    def connect(_address: str, _expected: str):
        yield SimpleNamespace(poll=lambda _timeout: not (slow_first_ping and len(pings) == 1))

    monkeypatch.setattr(service_forward, "_launch_service", launch)
    monkeypatch.setattr(plugin_environment, "prepared_python", lambda *_args: pathlib.Path(sys.executable))
    monkeypatch.setattr(service_transport, "connect", connect)
    monkeypatch.setattr(service_transport, "send", lambda _peer, payload: pings.append(payload))
    monkeypatch.setattr(service_transport, "receive", lambda _peer: {"result": {"generation": "G1"}})
    # 起動の失敗時の回収が、代用したプロセスのPIDで実在のプロセスグループへ届かないようにする。
    monkeypatch.setattr(service_forward.os, "killpg", lambda *_args: None)
    return record, pings


@pytest.mark.skipif(os.name == "nt", reason="POSIXの起動処理を代用する")
def test_relaunch_appends_to_generation_stderr(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    directory = _service_directory(tmp_path, monkeypatch)
    record, _pings = _launched_service(directory, monkeypatch, slow_first_ping=False)
    log = directory / "G1.stderr.log"
    log.write_bytes(b"first launch\n")
    initial_launch = service_forward._launch_service

    def launch(*args: Any, **kwargs: Any) -> Any:
        kwargs["stderr"].write(b"next launch\n")
        return initial_launch(*args, **kwargs)

    monkeypatch.setattr(service_forward, "_launch_service", launch)
    caller = runtime_environment.CallerContext({service_forward.DEFER_PUBLISH_ENV: "1"}, tmp_path)
    assert service_forward.ensure_service(caller, tmp_path) == record
    first, second, event = log.read_text(encoding="utf-8").splitlines()
    assert (first, second) == ("first launch", "next launch")
    assert "reason=deferred_startup:missing_ready" in event
    assert f"launcher={os.getpid()}:" in event and " child=" in event and " netns=" in event


@pytest.mark.skipif(os.name == "nt", reason="POSIXの起動処理を代用する")
@pytest.mark.parametrize("unbounded", [True, False], ids=["unbounded", "bounded"])
def test_ready_wait_deadline_is_skipped_only_when_unbounded(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, unbounded: bool
) -> None:
    directory = _service_directory(tmp_path, monkeypatch)
    record, _pings = _launched_service(directory, monkeypatch, slow_first_ping=False)
    service = SimpleNamespace(pid=0, returncode=None, poll=lambda: None, wait=lambda timeout=None: 0)
    monkeypatch.setattr(service_forward, "_launch_service", lambda *_args, **_kwargs: service)
    clock = [0.0]

    def sleep(_seconds: float) -> None:
        if clock[0]:
            (directory / "G1.json").write_text(json.dumps(record), encoding="utf-8")
        clock[0] += 31.0

    monkeypatch.setattr(service_forward, "time", SimpleNamespace(monotonic=lambda: clock[0], sleep=sleep, time=time.time))
    environment = {service_forward.DEFER_PUBLISH_ENV: "1"}
    if unbounded:
        environment[service_forward.READY_UNBOUNDED_ENV] = "1"
    caller = runtime_environment.CallerContext(environment, tmp_path)
    if unbounded:
        assert service_forward.ensure_service(caller, tmp_path) == record
    else:
        with pytest.raises(TimeoutError, match="readyを確認できません"):
            service_forward.ensure_service(caller, tmp_path)


def _deny_ready(monkeypatch: pytest.MonkeyPatch, directory: pathlib.Path, times: float) -> list[str]:
    """readyが置かれた後の読み取りを`times`回拒否する。拒否した世代を返す。  pyfltr: allow-comment"""
    original = GenerationRegistry.read_ready
    denied: list[str] = []

    def read_ready(registry: GenerationRegistry, generation: str) -> service_types.GenerationTarget | None:
        path = directory / f"{generation}.json"
        if path.exists() and len(denied) < times:
            denied.append(generation)
            raise PermissionError(13, "Permission denied", str(path))
        return original(registry, generation)

    monkeypatch.setattr(GenerationRegistry, "read_ready", read_ready)
    return denied


@pytest.mark.skipif(os.name == "nt", reason="POSIXの起動処理を代用する")
def test_ready_read_denial_after_launch_is_retried_until_readable(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """起動後にreadyを一時的に読めなくても、起動の失敗とせず同じ起動のまま読み直して世代を確かめる。  pyfltr: allow-comment

    2026-12-13、Windowsの更新試験で、再起動したサービスのreadyの読み取りがPermissionErrorとなり、
    起動確認が1回で終わって起動した子を回収した（CI run 49096940440、job 151026526028）。
    """
    directory = _service_directory(tmp_path, monkeypatch)
    record, pings = _launched_service(directory, monkeypatch, slow_first_ping=False)
    launches: list[Any] = []
    initial_launch = service_forward._launch_service
    monkeypatch.setattr(
        service_forward, "_launch_service", lambda *args, **kwargs: launches.append(1) or initial_launch(*args, **kwargs)
    )
    denied = _deny_ready(monkeypatch, directory, 2)
    caller = runtime_environment.CallerContext({service_forward.DEFER_PUBLISH_ENV: "1"}, tmp_path)
    assert service_forward.ensure_service(caller, tmp_path) == record
    assert denied == ["G1", "G1"]
    assert len(launches) == 1
    assert len(pings) == 1


@pytest.mark.skipif(os.name == "nt", reason="POSIXの起動処理を代用する")
def test_persistent_ready_denial_reports_the_denial_and_reaps_only_the_launched_child(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """readyを読めないまま期限を過ぎたら、拒否の診断で失敗する。  pyfltr: allow-comment

    成功や終了済みとみなさず、自分で起動した子だけを回収する。
    """
    directory = _service_directory(tmp_path, monkeypatch)
    _launched_service(directory, monkeypatch, slow_first_ping=False)
    killed: list[int] = []
    service = SimpleNamespace(pid=4321, returncode=None, poll=lambda: None, wait=lambda timeout=None: 0)

    def launch(*_args: Any, **_kwargs: Any) -> Any:
        (directory / "G1.json").write_text(
            json.dumps({"generation": "G1", "endpoint": "G1", "process": "1:1"}), encoding="utf-8"
        )
        return service

    monkeypatch.setattr(service_forward, "_launch_service", launch)
    monkeypatch.setattr(service_forward.os, "killpg", lambda pid, _signal: killed.append(pid))
    _deny_ready(monkeypatch, directory, math.inf)
    clock = [0.0]

    def sleep(_seconds: float) -> None:
        clock[0] += 1.0

    monkeypatch.setattr(service_forward, "time", SimpleNamespace(monotonic=lambda: clock[0], sleep=sleep, time=time.time))
    caller = runtime_environment.CallerContext({service_forward.DEFER_PUBLISH_ENV: "1"}, tmp_path)
    with pytest.raises(TimeoutError, match="readyを確認できません。readyの読み取りが[0-9]+回拒否されました") as caught:
        service_forward.ensure_service(caller, tmp_path)
    assert "errno=13" in str(caught.value)
    assert str(directory / "G1.json") in str(caught.value)
    assert killed == [4321]
    assert (directory / "G1.json").exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIXの起動処理を代用する")
def test_unreadable_running_record_is_not_taken_as_absent_before_launch(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """起動前に稼働中の記録を読めない間は、記録が無いとみなして別の管理サービスを起動しない。  pyfltr: allow-comment"""
    directory = _service_directory(tmp_path, monkeypatch)
    record, _pings = _launched_service(directory, monkeypatch, slow_first_ping=False)
    (directory / "G1.json").write_text(json.dumps(record), encoding="utf-8")
    launches: list[Any] = []
    monkeypatch.setattr(service_forward, "_launch_service", lambda *_args, **_kwargs: launches.append(1))
    _deny_ready(monkeypatch, directory, math.inf)
    clock = [0.0]

    def sleep(_seconds: float) -> None:
        clock[0] += 1.0

    monkeypatch.setattr(service_forward, "time", SimpleNamespace(monotonic=lambda: clock[0], sleep=sleep, time=time.time))
    caller = runtime_environment.CallerContext({service_forward.DEFER_PUBLISH_ENV: "1"}, tmp_path)
    with pytest.raises(TimeoutError, match="稼働中の管理サービスの記録を確かめられません。readyの読み取りが"):
        service_forward.ensure_service(caller, tmp_path)
    assert not launches


@pytest.mark.skipif(os.name == "nt", reason="POSIXの起動処理を代用する")
@pytest.mark.parametrize("running", [True, False], ids=["running", "launched"])
@pytest.mark.parametrize("defer", [True, False], ids=["deferred", "published"])
def test_ensure_service_publishes_only_without_deferral(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, running: bool, defer: bool
) -> None:
    directory = _service_directory(tmp_path, monkeypatch)
    record, _pings = _launched_service(directory, monkeypatch, slow_first_ping=False)
    if running:
        (directory / "G1.json").write_text(json.dumps(record), encoding="utf-8")
    published: list[str] = []

    def request_sync(target: dict[str, Any], operation: str, _arguments: dict, **_kwargs: Any) -> dict[str, Any]:
        published.append(operation)
        return dict(target, published=True)

    monkeypatch.setattr(service_rpc, "request_sync", request_sync)
    environment = {service_forward.DEFER_PUBLISH_ENV: "1"} if defer else {}
    returned = service_forward.ensure_service(runtime_environment.CallerContext(environment, tmp_path), tmp_path)
    assert published == ([] if defer else ["publish"])
    assert returned == (record if defer else dict(record, published=True))


@pytest.mark.skipif(os.name == "nt", reason="POSIXの起動処理を代用する")
def test_ensure_service_waits_past_slow_first_ping_until_ready_deadline(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """受付を始めた直後の管理サービスが最初のpingへ1秒以内に応答しなくても、起動の失敗とせずreadyの期限まで確かめ直す。"""
    directory = _service_directory(tmp_path, monkeypatch)
    record, pings = _launched_service(directory, monkeypatch, slow_first_ping=True)
    environment = {service_forward.DEFER_PUBLISH_ENV: "1"}
    assert service_forward.ensure_service(runtime_environment.CallerContext(environment, tmp_path), tmp_path) == record
    assert len(pings) == 2


@pytest.mark.windows
@pytest.mark.parametrize("copy_missing", [False, True])
def test_restart_does_not_mistake_exited_generation_record_for_new_service(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, copy_missing: bool
) -> None:
    """同じ世代の前回の記録が残る間に受付を始めた新しいサービスへ、前回の起動単位を期待して接続しない。

    2026-11-18、更新後処理の起動確認が、新しいサービスの受付へ終了した前回のサービスの起動単位を期待して接続し、
    「接続相手の起動世代が一致しません」で失敗して起動中のサービスを止めた（CI run 44400715958、2026-11-17のstheno）。
    """
    directory = tmp_path / "services" / "agents-server"
    root = tmp_path / "root"
    signals = tmp_path / "signals"
    signals.mkdir()
    write_service_stand_in(root, signals)
    monkeypatch.setattr(service_transport, "namespace", lambda _caller: directory)
    monkeypatch.setattr(service_forward, "code_identity", lambda _root, _directory: ("G1", "1.0.0"))
    monkeypatch.setattr(service_forward.plugin_environment, "prepared_python", lambda *_args: None)
    previous_root = tmp_path / "missing-copy" if copy_missing else root
    GenerationRegistry(directory).reserve("G1", previous_root, "1.0.0")
    exited = "999999999:1"
    endpoint = service_transport.endpoint(directory, "G1")
    (directory / "G1.json").write_text(
        json.dumps({"generation": "G1", "endpoint": endpoint, "process": exited}), encoding="utf-8"
    )
    polls = 0

    def paced(seconds: float) -> None:

        nonlocal polls
        if (signals / "listening").exists():
            polls += 1
            if polls >= 3:
                (signals / "go").touch()
        time.sleep(seconds)

    monkeypatch.setattr(service_forward, "time", SimpleNamespace(monotonic=time.monotonic, sleep=paced, time=time.time))
    caller = runtime_environment.CallerContext(dict(os.environ), tmp_path)
    published = service_forward.ensure_service(caller, root, python=pathlib.Path(sys.executable))
    assert published["process"] != exited
    assert published == service_ready.read(directory, "G1")


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="Windowsの共有違反を実際に起こす")
def test_restart_waits_while_previous_record_is_held_without_sharing(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, record_property: Any
) -> None:
    """前回の記録を共有なしで開いた読者がいる間も、前回の終了とみなさずに待つ。  pyfltr: allow-comment

    読者が閉じた後に、正しい世代で起動確認を終える。
    Pythonの`open`はCランタイム経由で開くため、共有違反は`errno.EACCES`になり`winerror`を持たない。
    """
    import _winapi

    native: Any = _winapi
    directory = tmp_path / "services" / "agents-server"
    root = tmp_path / "root"
    signals = tmp_path / "signals"
    signals.mkdir()
    write_service_stand_in(root, signals)
    monkeypatch.setattr(service_transport, "namespace", lambda _caller: directory)
    monkeypatch.setattr(service_forward, "code_identity", lambda _root, _directory: ("G1", "1.0.0"))
    monkeypatch.setattr(service_forward.plugin_environment, "prepared_python", lambda *_args: None)
    GenerationRegistry(directory).reserve("G1", root, "1.0.0")
    exited = "999999999:1"
    endpoint = service_transport.endpoint(directory, "G1")
    (directory / "G1.json").write_text(
        json.dumps({"generation": "G1", "endpoint": endpoint, "process": exited}), encoding="utf-8"
    )
    holder = [native.CreateFile(str(directory / "G1.json"), native.GENERIC_READ, 0, 0, native.OPEN_EXISTING, 0, 0)]
    denials: list[int | None] = []
    original = GenerationRegistry.read_ready

    def read_ready(registry: GenerationRegistry, generation: str) -> service_types.GenerationTarget | None:
        try:
            return original(registry, generation)
        except PermissionError as error:
            denials.append(error.errno)
            if len(denials) >= 3 and holder:
                native.CloseHandle(holder.pop())
            raise

    def paced(seconds: float) -> None:
        if (signals / "listening").exists():
            (signals / "go").touch()
        time.sleep(seconds)

    monkeypatch.setattr(GenerationRegistry, "read_ready", read_ready)
    monkeypatch.setattr(service_forward, "time", SimpleNamespace(monotonic=time.monotonic, sleep=paced, time=time.time))
    caller = runtime_environment.CallerContext(dict(os.environ), tmp_path)
    try:
        published = service_forward.ensure_service(caller, root, python=pathlib.Path(sys.executable))
    finally:
        while holder:
            native.CloseHandle(holder.pop())
    record_property("ready_denial_errnos", ",".join(map(str, denials)))
    assert len(denials) >= 3
    assert set(denials) == {errno.EACCES}
    assert published["process"] != exited
    assert published == service_ready.read(directory, "G1")


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="Windowsのファイル共有の規則を観測する")
def test_ready_replace_and_remove_while_a_plain_reader_is_open(tmp_path: pathlib.Path, record_property: Any) -> None:
    """読者がreadyを開いている間の置換と削除が、どちらへ失敗を返すかを記録する。  pyfltr: allow-comment

    readyの読み取りが拒否された原因（置換・削除との重なりか、別の拒否か）を、記録の値で切り分けるための観測。
    """
    path = tmp_path / "G1.json"
    path.write_text("{}", encoding="utf-8")
    outcomes: dict[str, str] = {}

    def attempt(name: str, action: Any) -> None:
        try:
            action()
        except OSError as error:
            outcomes[name] = f"{type(error).__name__}:winerror={getattr(error, 'winerror', None)}"
        else:
            outcomes[name] = "ok"

    with path.open(encoding="utf-8"):
        attempt("replace", lambda: service_forward.atomic_write(path, "{}"))
        attempt("read_after_replace", lambda: path.read_text(encoding="utf-8"))
        attempt("remove", path.unlink)
        attempt("read_after_remove", lambda: path.read_text(encoding="utf-8"))
    for name, outcome in outcomes.items():
        record_property(name, outcome)
    allowed = {"ok", "PermissionError:winerror=5", "PermissionError:winerror=32", "FileNotFoundError:winerror=2"}
    assert set(outcomes.values()) <= allowed, outcomes


@pytest.mark.skipif(os.name == "nt", reason="POSIXのプロセス群終了を代用する")
@pytest.mark.parametrize("accepted", [False, True])
@pytest.mark.parametrize("failure", [KeyboardInterrupt, ConnectionResetError])
def test_ensure_service_does_not_kill_candidate_when_publication_is_uncertain(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    accepted: bool,
    failure: type[BaseException],
) -> None:
    directory = _service_directory(tmp_path, monkeypatch)
    _launched_service(directory, monkeypatch, slow_first_ping=False)
    registry = GenerationRegistry(directory)
    killed: list[int] = []
    monkeypatch.setattr(service_forward.os, "killpg", lambda pid, _signal: killed.append(pid))

    def publish(target: dict[str, Any], operation: str, _arguments: dict, **_kwargs: Any) -> Any:
        assert operation == "publish"
        if accepted:
            registry.publish("G1", endpoint=target["endpoint"], process=target["process"])
        raise failure("公開応答を取得できない")

    monkeypatch.setattr(service_rpc, "request_sync", publish)
    caller = runtime_environment.CallerContext({}, tmp_path)
    with pytest.raises(failure, match="公開応答を取得できない"):
        service_forward.ensure_service(caller, tmp_path)
    assert not killed
    assert (registry.current() is not None) == accepted


def test_scope_required_only_in_loop_service(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    marker = tmp_path / "failure"
    command = ["python", "launch.py"]
    monkeypatch.setattr(service_forward.loop_cgroup, "in_service", lambda pid: False)
    with (tmp_path / "stderr").open("wb") as stream:
        assert service_forward._scope_command(command, marker, stream) == command
        monkeypatch.setattr(service_forward.loop_cgroup, "in_service", lambda pid: True)

        def failed(*args: Any, **kwargs: Any) -> None:
            raise FileNotFoundError

        monkeypatch.setattr(service_forward.subprocess, "run", failed)
        with pytest.raises(RuntimeError, match="分離できない"):
            service_forward._scope_command(command, marker, stream)
        assert "分離できない" in marker.read_text(encoding="utf-8")
        monkeypatch.setattr(service_forward.subprocess, "run", lambda *args, **kwargs: None)
        scoped = service_forward._scope_command(command, marker, stream)
        assert scoped[:4] == ["systemd-run", "--user", "--scope", "--collect"]
        assert scoped[-2:] == command and not marker.exists()


_REMOVAL_ORDERS = ("current-removed-recreated", "removed-while-waiting-for-startup-lock", "windows-reserved-after-release")


@pytest.mark.skipif(os.name == "nt", reason="POSIXの起動処理を代用し、Windowsの順序はロックを閉じてから移す分岐で再現する")
@pytest.mark.parametrize("order", _REMOVAL_ORDERS)
def test_startup_after_area_removal_publishes_a_valid_reservation(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, order: str
) -> None:
    """予約か受付の読み取りの後に隔離領域が消されても、起動ロックを取った領域の予約で起動・公開する。  pyfltr: allow-comment

    - current-removed-recreated: 受付を読んだ後、起動ロックを開く前に領域が消され、別の処理が作り直す。
      起動ロックは作り直した領域で取れるが予約が無いため、予約からやり直す。
    - removed-while-waiting-for-startup-lock: 起動ロックを開いて待つ間に領域が消される。
    - windows-reserved-after-release: Windowsの削除がロックを閉じてから領域を移すまでの間に予約が書かれる。
    """
    from agent_toolkit._agents_server import service_prune
    from agent_toolkit._common import file_lock

    directory = tmp_path / "services" / "agents-server"
    monkeypatch.setattr(service_transport, "namespace", lambda _caller: directory)
    monkeypatch.setattr(service_forward, "code_identity", lambda _root, _directory: ("G1", "1.0.0"))
    # pyfltr: allow-comment 削除の条件のうち、索引が最近書かれたことだけを外し、ロックと稼働の判定は実際の処理で行う。
    monkeypatch.setattr(service_prune, "_ISOLATED_QUIET_SECONDS", -1.0)
    record, _pings = _launched_service(directory, monkeypatch, slow_first_ping=False)
    removed: list[str | None] = []
    unavailable = None

    if order == "current-removed-recreated":
        unavailable = "999999999:1"
        registry = GenerationRegistry(directory)
        registry.reserve("G1", tmp_path, "1.0.0")
        (directory / "G1.json").write_text(json.dumps({**record, "process": unavailable}), encoding="utf-8")
        registry.publish("G1", endpoint="G1", process=unavailable)
        (directory / "G1.json").unlink()
        original_current = GenerationRegistry.current

        def current(self: GenerationRegistry) -> Any:
            value = original_current(self)
            if not removed:
                removed.append(service_prune.remove_unused(directory, []))
                GenerationRegistry(directory).generations()
            return value

        monkeypatch.setattr(GenerationRegistry, "current", current)
    elif order == "removed-while-waiting-for-startup-lock":
        original_acquire = file_lock.acquire_lock

        def acquire(handle: Any, **kwargs: Any) -> None:
            if not removed and pathlib.Path(handle.name).name == "startup.lock" and kwargs.get("blocking", True):
                removed.append(service_prune.remove_unused(directory, []))
            original_acquire(handle, **kwargs)

        monkeypatch.setattr(file_lock, "acquire_lock", acquire)
    else:
        monkeypatch.setattr(service_prune, "_MOVE_WHILE_LOCKED", False)
        GenerationRegistry(directory).generations()
        original_reserve = GenerationRegistry.reserve
        original_rename = pathlib.Path.rename

        def reserve(self: GenerationRegistry, *args: Any, **kwargs: Any) -> Any:
            if removed:
                return original_reserve(self, *args, **kwargs)
            reserved: list[Any] = []

            def rename(path: pathlib.Path, destination: Any) -> Any:
                if path == directory and not reserved:
                    reserved.append(original_reserve(self, *args, **kwargs))
                return original_rename(path, destination)

            monkeypatch.setattr(pathlib.Path, "rename", rename)
            removed.append(service_prune.remove_unused(directory, []))
            monkeypatch.setattr(pathlib.Path, "rename", original_rename)
            return reserved[0]

        monkeypatch.setattr(GenerationRegistry, "reserve", reserve)

    def request_sync(target: dict[str, Any], operation: str, _arguments: dict, **_kwargs: Any) -> dict[str, Any]:
        assert operation == "publish"
        # pyfltr: allow-comment 管理サービスの公開と同じく、起動した世代の予約（entries[generation]）を必要とする。
        return dict(GenerationRegistry(directory).publish(target["generation"], endpoint="G1", process=target["process"]))

    monkeypatch.setattr(service_rpc, "request_sync", request_sync)
    caller = runtime_environment.CallerContext({}, tmp_path)

    published = service_forward.ensure_service(caller, tmp_path, unavailable_process=unavailable)

    assert removed == [None]
    assert published["generation"] == "G1" and published["process"] == record["process"]
    accepted = GenerationRegistry(directory).current()
    assert accepted is not None and accepted["process"] == record["process"]
