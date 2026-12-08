import pathlib
import threading
from collections.abc import Iterable

from agent_toolkit._atk import session_record_format
from agent_toolkit._atk.serve import session_watch


def agent_ids(roots: list[dict]) -> set[str]:
    return {row["id"] for root in roots for row in (root, *root["children"])}


def locate_agent_records(
    claude_home: pathlib.Path,
    codex_home: pathlib.Path,
    requested: Iterable[str],
) -> dict[str, list[dict[str, str]]]:
    wanted = set(requested)
    if not wanted:
        return {}
    return _select(_all_records(claude_home, codex_home), wanted)


def _all_records(claude_home: pathlib.Path, codex_home: pathlib.Path) -> dict[str, list[dict[str, str]]]:
    records: dict[str, list[dict[str, str]]] = {}

    def add(engine: str, session_id: str, path: pathlib.Path) -> None:
        records.setdefault(session_id, []).append({"engine": engine, "path": str(path)})

    for path in session_record_format.claude_session_records(claude_home):
        add("claude", path.stem, path)
        for child_id, child_path, _ in session_record_format.claude_subagent_records(path):
            add("claude", child_id, child_path)
    for path in session_record_format.codex_session_records(codex_home):
        add("codex", session_record_format.codex_session_id(path), path)
    return records


def _select(records: dict[str, list[dict[str, str]]], wanted: set[str]) -> dict[str, list[dict[str, str]]]:
    return {session_id: [dict(item) for item in records[session_id]] for session_id in wanted if session_id in records}


class AgentRecordIndex:
    """識別子から記録パスへの対応を、変更監視が記録の集合の変化を観測するまで再利用する。  pyfltr: allow-comment

    エージェント画面は一覧を数秒ごとに取得し直し、全記録の列挙は記録の総数に比例するためである。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cached: tuple[session_watch.RecordChangeTracker, int, dict[str, list[dict[str, str]]]] | None = None

    def locate(
        self,
        claude_home: pathlib.Path,
        codex_home: pathlib.Path,
        requested: Iterable[str],
        tracker: session_watch.RecordChangeTracker | None,
    ) -> dict[str, list[dict[str, str]]]:
        wanted = set(requested)
        if not wanted:
            return {}
        if tracker is None:
            return locate_agent_records(claude_home, codex_home, wanted)
        with self._lock:
            # 列挙の前に世代を読み、列挙の途中の変化は次の要求で列挙し直させる。  pyfltr: allow-comment
            generation = tracker.paths_generation()
            cached = self._cached
            if cached is None or cached[0] is not tracker or cached[1] != generation:
                self._cached = cached = (tracker, generation, _all_records(claude_home, codex_home))
            return _select(cached[2], wanted)
