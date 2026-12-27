import pathlib
import threading
import typing
from collections.abc import Iterable

from agent_toolkit._atk import session_record_format, session_scan
from agent_toolkit._atk.serve import session_watch
from agent_toolkit._atk.serve.sessions_models import LOCAL_LIST_REUSE_SEC


def agent_ids(roots: list[dict]) -> set[str]:
    return {record_id(row) for root in roots for row in (root, *root["children"])}


def record_id(row: dict) -> str:
    return row.get("record_id") or row["id"]


class _AgentRecord(typing.NamedTuple):
    engine: str
    session_id: str
    path: str


def _claude_records(path: pathlib.Path) -> list[_AgentRecord]:
    children = session_record_format.claude_subagent_records(path)
    return [
        _AgentRecord("claude", path.stem, str(path)),
        *(_AgentRecord("claude", child_id, str(child_path)) for child_id, child_path, _ in children),
    ]


def _codex_record(path: pathlib.Path) -> _AgentRecord:
    return _AgentRecord("codex", session_record_format.codex_session_id(path), str(path))


def locate_agent_records(
    claude_home: pathlib.Path,
    codex_home: pathlib.Path,
    requested: Iterable[str],
) -> dict[str, list[dict[str, str]]]:
    return AgentRecordIndex().locate(claude_home, codex_home, requested, None)


class AgentRecordIndex:
    """エージェント画面は一覧を数秒ごとに取得し直し、全記録の列挙は記録の総数に比例するため、変わった会話だけを読み直す。
    pyfltr: allow-comment(判断の理由)
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._groups = session_watch.RecordGroups(_claude_records, _codex_record)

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
        found: dict[str, list[dict[str, str]]] = {}
        with self._lock:
            self._groups.refresh(claude_home, codex_home, tracker, full_every=LOCAL_LIST_REUSE_SEC)
            for record in self._groups.records():
                if record.session_id in wanted:
                    found.setdefault(record.session_id, []).append({"engine": record.engine, "path": record.path})
        return found


def single_record(row: dict, records: dict[str, list[dict[str, str]]]) -> dict[str, str] | None:
    engine = row.get("engine")
    candidates = [record for record in records.get(record_id(row), []) if not engine or engine == record["engine"]]
    return candidates[0] if len(candidates) == 1 else None


class TitleCache:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._titles: dict[str, str] = {}

    def attach(self, roots: list[dict], records: dict[str, list[dict[str, str]]] | None = None) -> None:
        located = {id(row): row.get("record") or single_record(row, records or {}) for row in roots}
        current = {record["path"] for record in located.values() if record is not None}
        with self._lock:
            for path in [path for path in self._titles if path not in current]:
                del self._titles[path]
            known = dict(self._titles)
        for row in roots:
            record = located[id(row)]
            if record is None or row.get("title"):
                continue
            path = record["path"]
            title = known.get(path)
            if title is None:
                title = session_scan.first_user_message(pathlib.Path(path), record["engine"])
                if title:
                    with self._lock:
                        self._titles[path] = title
            if title:
                row["title"] = title
