import concurrent.futures
import pathlib
import sys
import threading
import time
import typing

import pytest

from agent_toolkit._atk.serve import agent_records, session_watch


def _roots(paths: list[str]) -> list[dict[str, typing.Any]]:
    return [{"id": path, "record": {"engine": "claude", "path": path}, "children": []} for path in paths]


def test_concurrent_title_lookups_do_not_fail_and_retry_unread_titles(monkeypatch: pytest.MonkeyPatch) -> None:
    """一覧の取得が重なっても題名の付与は失敗せず、読めなかった題名は次の取得で読み直す。  pyfltr: allow-comment

    根の集合が違うリクエスト（終了済みを含むかどうか）が重なると、片方が捨てた題名を他方が読む。
    """
    readable = threading.Event()

    def first_message(path: pathlib.Path, _engine: str) -> str | None:
        time.sleep(0)
        return f"題名 {path.name}" if readable.is_set() or path.name != "late" else None

    monkeypatch.setattr(session_watch, "first_user_message", first_message)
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
