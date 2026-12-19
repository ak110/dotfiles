import pathlib
import queue
import sys

import pytest
import watchdog.events

from agent_toolkit._common import watch_observer


class _Recorder(watchdog.events.FileSystemEventHandler):
    def __init__(self) -> None:
        self.events: queue.Queue[watchdog.events.FileSystemEvent] = queue.Queue()

    def on_any_event(self, event: watchdog.events.FileSystemEvent) -> None:
        self.events.put(event)


@pytest.mark.real_observer
@pytest.mark.skipif(sys.platform != "linux", reason="読み取りの通知はinotifyだけが届ける")
def test_reading_a_watched_file_notifies_nobody(tmp_path: pathlib.Path) -> None:
    target = tmp_path / "item.md"
    target.write_text("before", encoding="utf-8")
    recorder = _Recorder()
    observer = watch_observer.start_observer(
        lambda observer: observer.schedule(recorder, str(tmp_path), recursive=True),
        on_fallback=lambda error: pytest.fail(str(error)),
    )
    try:
        for _ in range(20):
            target.read_text(encoding="utf-8")
        (tmp_path / "added.md").write_text("after", encoding="utf-8")
        first = recorder.events.get()
    finally:
        observer.stop()
        observer.join()
    assert (first.event_type, pathlib.Path(str(first.src_path)).name) == ("created", "added.md"), "読み取りの通知が先に届かない"
