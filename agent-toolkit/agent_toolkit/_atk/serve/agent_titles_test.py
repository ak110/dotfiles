import concurrent.futures
import pathlib
import sys
import threading
import time
import typing

import pytest

from agent_toolkit._atk import session_scan
from agent_toolkit._atk.serve import agent_records


def _roots(paths: list[str]) -> list[dict[str, typing.Any]]:
    return [{"id": path, "record": {"engine": "claude", "path": path}, "children": []} for path in paths]


def test_concurrent_title_lookups_do_not_fail_and_retry_unread_titles(monkeypatch: pytest.MonkeyPatch) -> None:
    readable = threading.Event()

    def first_message(path: pathlib.Path, _engine: str) -> str | None:
        time.sleep(0)
        return f"題名 {path.name}" if readable.is_set() or path.name != "late" else None

    monkeypatch.setattr(session_scan, "first_user_message", first_message)
    previous = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    cache = agent_records.TitleCache()
    sets = [[f"/r/{index}" for index in range(start, start + 40)] for start in (0, 20)]
    try:
        with concurrent.futures.ThreadPoolExecutor(8) as pool:
            for future in [pool.submit(cache.attach, _roots(sets[index % 2])) for index in range(400)]:
                future.result()
    finally:
        sys.setswitchinterval(previous)

    roots = _roots(["/r/late"])
    cache.attach(roots)
    assert "title" not in roots[0]
    readable.set()
    cache.attach(roots)
    assert roots[0]["title"] == "題名 late"
