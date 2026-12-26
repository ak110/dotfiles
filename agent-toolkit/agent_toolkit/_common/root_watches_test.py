import pathlib
import queue

import pytest
import watchdog.events

from agent_toolkit._common import root_watches, watch_observer


@pytest.mark.real_observer
def test_a_root_made_between_the_choice_and_the_start_is_watched(tmp_path: pathlib.Path) -> None:
    root = tmp_path / "root"
    events: queue.Queue[str] = queue.Queue()

    class Handler(watchdog.events.FileSystemEventHandler):
        def on_created(self, event: watchdog.events.DirCreatedEvent | watchdog.events.FileCreatedEvent) -> None:
            events.put(pathlib.Path(str(event.src_path)).name)

    watches = root_watches.RootWatches({root: Handler()}, lambda: events.put("changed"))
    observer = watch_observer.new_observer()
    watches.attach(observer)
    assert not watches.watched()
    root.mkdir()
    observer.start()
    try:
        watches.recheck()
        assert events.get() == "changed" and watches.watched() == [root]
        (root / "added").touch()
        assert events.get() == "added"
    finally:
        assert not watches.stop()
    # 止めた後に届いた通知で、監視を付け直さない。 pyfltr: allow-comment(判断の理由)
    watches.handle(watchdog.events.DirCreatedEvent(str(root)))
    assert events.empty() and not observer.emitters


@pytest.mark.real_observer
def test_other_directories_beside_the_root_change_nothing(tmp_path: pathlib.Path) -> None:
    root = tmp_path / "root"
    changes: list[str] = []
    watches = root_watches.RootWatches({root: watchdog.events.FileSystemEventHandler()}, lambda: changes.append("changed"))
    observer = watch_observer.start_observer(watches.attach, on_fallback=lambda error: pytest.fail(str(error)))
    try:
        before = set(observer.emitters)
        watches.handle(watchdog.events.DirCreatedEvent(str(tmp_path / "beside")))
        assert observer.emitters == before and not changes
    finally:
        assert not watches.stop()
