import pathlib
import threading
from collections.abc import Iterable

from agent_toolkit._atk import session_record_format
from agent_toolkit._atk.serve import session_watch


def agent_ids(roots: list[dict]) -> set[str]:
    return {record_id(row) for root in roots for row in (root, *root["children"])}


def record_id(row: dict) -> str:
    """記録を探すIDを返す。runnerで動く担当だけは、担当のIDと会話のIDが違う。  pyfltr: allow-comment"""
    return row.get("record_id") or row["id"]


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


def single_record(row: dict, records: dict[str, list[dict[str, str]]]) -> dict[str, str] | None:
    """行の識別子とエンジンに合う記録が1件に定まれば返す。  pyfltr: allow-comment"""
    engine = row.get("engine")
    candidates = [record for record in records.get(record_id(row), []) if not engine or engine == record["engine"]]
    return candidates[0] if len(candidates) == 1 else None


class TitleCache:
    """根の行へ、会話の最初の発話を題名として付ける。  pyfltr: allow-comment

    根の行は委譲先と違いラベルを持たず、エンジン名だけではどの会話か区別できない。
    serveのホストの根はserveが、他のホストの根はそのホストの補助プロセスが、同じ規則で付ける。
    最初の発話は変わらないため、読めた題名を記録のパスごとに保ち、一覧から消えた根の分は捨てる。
    読めなかった題名は保たず、記録が書き足された後の取得で読み直す。
    一覧の取得は別々のスレッドで重なるため、保持する題名の読み書きはロックの中で行う。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._titles: dict[str, str] = {}

    def attach(self, roots: list[dict], records: dict[str, list[dict[str, str]]] | None = None) -> None:
        """`record`を持つ根はそれを、持たない根は`records`から1件に定まる記録を読む。  pyfltr: allow-comment"""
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
                title = session_watch.first_user_message(pathlib.Path(path), record["engine"])
                if title:
                    with self._lock:
                        self._titles[path] = title
            if title:
                row["title"] = title
