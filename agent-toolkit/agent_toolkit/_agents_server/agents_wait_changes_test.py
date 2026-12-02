import json
import pathlib
from collections.abc import Generator
from contextlib import contextmanager

import pytest
from watchdog import events

from agent_toolkit._agents_server import agents_wait, agents_wait_changes, shared_layout
from agent_toolkit._common.atomic_file import atomic_write


def _accept_all(_path: pathlib.Path) -> bool:
    return True


@pytest.mark.real_observer
def test_wait_observer_sees_atomic_result_replacement(tmp_path: pathlib.Path) -> None:
    results = tmp_path / "results"
    results.mkdir()
    result = results / "child.json"
    atomic_write(result, '{"status":"running"}')
    with agents_wait_changes.observe({results}, set(), accepts=_accept_all) as wakeup:
        assert wakeup is not None
        atomic_write(result, '{"status":"completed"}')
        assert wakeup.wait(4)
        assert result.read_text(encoding="utf-8") == '{"status":"completed"}'


def test_wait_observer_filters_reads_and_other_registry_files(tmp_path: pathlib.Path) -> None:
    result = tmp_path / "child.json"
    registry = tmp_path / "registry"
    own_record = registry / "child.json"
    handler = agents_wait_changes._WakeOnChange({tmp_path}, {own_record}, _accept_all)  # pylint: disable=protected-access
    handler.on_any_event(events.FileOpenedEvent(str(result)))
    handler.on_any_event(events.FileClosedNoWriteEvent(str(result)))
    handler.on_any_event(events.FileModifiedEvent(str(registry / "unrelated.json")))
    assert not handler.event.is_set()
    handler.on_any_event(events.FileMovedEvent(str(registry / "temporary"), str(own_record)))
    assert handler.event.is_set()


def test_polling_backend_keeps_timed_wait_instead_of_starting_second_poll(
    tmp_path: pathlib.Path,
) -> None:
    with agents_wait_changes.observe({tmp_path}, set(), accepts=_accept_all) as wakeup:
        assert wakeup is None


@pytest.mark.parametrize("directory_name", ["results", "notices", "wait-targets"])
@pytest.mark.real_observer
def test_wait_observer_subscribes_to_new_directory_generations(tmp_path: pathlib.Path, directory_name: str) -> None:
    directory = tmp_path / directory_name
    with agents_wait_changes.observe({directory}, set(), accepts=_accept_all) as wakeup:
        assert wakeup is not None
        for generation in range(2):
            if generation:
                directory.rename(tmp_path / "retired")
            directory.mkdir()
            assert wakeup.wait(2)
            wakeup.clear()
            atomic_write(directory / "child.json", "{}")
            assert wakeup.wait(2)
            wakeup.clear()


@pytest.mark.parametrize("drop", [False, True])
@pytest.mark.real_observer
def test_wait_collects_result_after_notification_or_recovery(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], drop: bool
) -> None:
    root = "root-session"
    results = shared_layout.results_directory(root, tmp_path)
    results.mkdir(parents=True)
    atomic_write(results.parent / "root.json", '{"sessions":[{"session_id":"child"}]}')
    observed: list[bool] = []
    observe = agents_wait_changes.observe

    @contextmanager
    def observe_during_wait(directories, files, *, accepts) -> Generator[agents_wait_changes.Changes | None]:
        with observe(directories, files, accepts=accepts) as wakeup:
            assert wakeup is not None
            wait = wakeup.wait

            def publish_then_wait(timeout: float | None = None) -> bool:
                assert timeout is not None and 0 < timeout <= 5
                atomic_write(results / "child.json", '{"status":"completed"}')
                signalled = False if drop else wait(timeout)
                observed.append(signalled)
                return signalled

            monkeypatch.setattr(wakeup, "wait", publish_then_wait)
            yield wakeup

    monkeypatch.setattr(agents_wait_changes, "observe", observe_during_wait)
    monkeypatch.setattr(agents_wait, "get_cli_wait_timeout", lambda _: 12)
    assert (
        agents_wait.wait_for_result(environment={"CLAUDE_CODE_SESSION_ID": root}, root_session_id=root, state_root=tmp_path)
        == 0
    )
    assert observed == [not drop]
    assert json.loads(capsys.readouterr().out)["session_id"] == "child"
    assert not (results / "child.json").exists()


@pytest.mark.real_observer
def test_wait_observer_ignores_other_results_and_notifications(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = "root-session"
    results = shared_layout.results_directory(root, tmp_path)
    notices = shared_layout.notices_directory(root, tmp_path)
    results.mkdir(parents=True)
    notices.mkdir()
    atomic_write(results.parent / "root.json", '{"sessions":[{"session_id":"child"}]}')
    observe = agents_wait_changes.observe

    @contextmanager
    def observe_during_wait(directories, files, *, accepts) -> Generator[agents_wait_changes.Changes | None]:
        with observe(directories, files, accepts=accepts) as wakeup:
            assert wakeup is not None
            wait = wakeup.wait

            def publish_then_wait(timeout: float | None = None) -> bool:
                for index in range(4):
                    atomic_write(results / f"other-{index}.json", '{"owner_status_file":"other.json"}')
                    atomic_write(notices / f"other-{index}.timestamp.identifier.json", "{}")
                assert not wait(0.3)
                atomic_write(results / "child.json", '{"status":"completed"}')
                return wait(timeout)

            monkeypatch.setattr(wakeup, "wait", publish_then_wait)
            yield wakeup

    monkeypatch.setattr(agents_wait_changes, "observe", observe_during_wait)
    monkeypatch.setattr(agents_wait, "get_cli_wait_timeout", lambda _: 12)
    assert (
        agents_wait.wait_for_result(environment={"CLAUDE_CODE_SESSION_ID": root}, root_session_id=root, state_root=tmp_path)
        == 0
    )
    assert json.loads(capsys.readouterr().out)["session_id"] == "child"
