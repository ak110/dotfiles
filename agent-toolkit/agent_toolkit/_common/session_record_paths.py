from __future__ import annotations

import dataclasses
import datetime
import glob
import os
import pathlib
import re
import tempfile
import uuid
from collections.abc import Callable, Iterable

from agent_toolkit._common import agents_db, host_homes, storage_locations
from agent_toolkit._common import session_layout as shared_layout

RECORD_SUFFIX = ".jsonl"
CODEX_ROLLOUT_PREFIX = "rollout-"


def stop_log_path(session_id: str) -> pathlib.Path:
    return pathlib.Path(tempfile.gettempdir()) / f"claude-agent-toolkit-stop-{session_id}.log"


def codex_record_roots(codex_home: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    return codex_home / "sessions", codex_home / "archived_sessions"


def record_files(directory: pathlib.Path, prefix: str = "") -> list[pathlib.Path]:
    """記録は数万件になり、1件ずつ種類を調べるとそのたびにGILを手放す。`atk serve`の起動の直後は、取り戻す待ちだけで10秒を
    超えたため、ディレクトリの列挙が返す種類を使う。 pyfltr: allow-comment(判断の理由)
    """
    try:
        with os.scandir(directory) as entries:
            return [
                directory / entry.name
                for entry in entries
                if entry.name.startswith(prefix) and entry.name.endswith(RECORD_SUFFIX) and entry.is_file()
            ]
    except OSError:
        return []


def codex_rollouts(codex_home: pathlib.Path) -> Iterable[pathlib.Path]:
    sessions, archive = codex_record_roots(codex_home)
    return (
        path
        for directories in (sessions.glob("*/*/*"), (archive,))
        for directory in directories
        for path in record_files(directory, CODEX_ROLLOUT_PREFIX)
    )


SUBAGENT_DIRECTORY = "subagents"


def is_subagent_record(path: pathlib.Path) -> bool:
    return path.parent.name == SUBAGENT_DIRECTORY


def payg_record_paths(
    engine: str, *, claude_home: pathlib.Path | None = None, codex_home: pathlib.Path | None = None
) -> Iterable[tuple[str, pathlib.Path]]:
    if engine == "claude":
        projects = (claude_home if claude_home is not None else host_homes.claude_config_dir()) / "projects"
        # 登録簿にあるのは親の会話だけなので、サブエージェントの記録は親の会話IDで返す。
        # pyfltr: allow-comment(判断の理由)
        patterns = ("*/*.jsonl", f"*/*/{SUBAGENT_DIRECTORY}/*.jsonl")
        return (
            (path.parent.parent.name if is_subagent_record(path) else path.stem, path)
            for pattern in patterns
            for path in projects.glob(pattern)
        )
    if engine == "codex":
        paths = codex_rollouts(codex_home if codex_home is not None else host_homes.codex_home())
        return ((codex_session_id(path), path) for path in paths)
    if engine == "gemini":
        return ((agy_session_id(path), path) for path in agy_session_records(storage_locations.process_home() / ".gemini"))
    return ()


RECORD_ENGINES: frozenset[str] = frozenset({"claude", "codex", "agy", "opencode"})

_SESSION_ID_PATTERN = re.compile(r"[A-Za-z0-9_-]+")


@dataclasses.dataclass(frozen=True)
class SessionRecord:
    engine: str
    paths: tuple[pathlib.Path, ...]


def find_session_record(
    session_id: str,
    *,
    codex_home: pathlib.Path | None = None,
    claude_home: pathlib.Path | None = None,
    state_root: pathlib.Path | None = None,
) -> SessionRecord | None:
    if _SESSION_ID_PATTERN.fullmatch(session_id) is None:
        return None
    claude_paths = find_claude_records(session_id, claude_home=claude_home)
    if claude_paths:
        return SessionRecord("claude", claude_paths)
    codex_paths = find_codex_records(session_id, codex_home=codex_home)
    if codex_paths:
        return SessionRecord("codex", codex_paths)
    return _find_agy_or_opencode_record(session_id, state_root)


def find_claude_records(session_id: str, *, claude_home: pathlib.Path | None = None) -> tuple[pathlib.Path, ...]:
    if _SESSION_ID_PATTERN.fullmatch(session_id) is None:
        return ()
    claude_projects = (claude_home if claude_home is not None else host_homes.claude_config_dir()) / "projects"
    if not claude_projects.is_dir():
        return ()
    claude_paths = tuple(
        path
        for project in sorted(claude_projects.iterdir())
        if project.is_dir() and (path := project / f"{session_id}{RECORD_SUFFIX}").is_file()
    )
    if claude_paths or not re.fullmatch(r"agent-[0-9a-fA-F]+", session_id):
        return claude_paths
    return tuple(path for path in sorted(claude_projects.glob(f"*/*/subagents/{session_id}{RECORD_SUFFIX}")) if path.is_file())


def antigravity_record(session_id: str) -> pathlib.Path | None:
    logs = (
        storage_locations.process_home() / ".gemini" / "antigravity-cli" / "brain" / session_id / ".system_generated" / "logs"
    )
    paths = (logs / name for name in ("transcript_full.jsonl", "transcript.jsonl"))
    return next((path for path in paths if path.is_file()), None)


def _find_agy_or_opencode_record(session_id: str, state_root: pathlib.Path | None) -> SessionRecord | None:
    if (record := antigravity_record(session_id)) is not None:
        return SessionRecord("agy", (record,))
    for engine in ("agy", "opencode"):
        paths = shared_layout.session_log_paths(session_id, state_root, engine=engine)
        event_log = agents_db.event_log_path(session_id, engine, state_root)
        if event_log.is_file():
            paths = (*paths, event_log)
        if paths:
            return SessionRecord(engine, paths)
    return None


class RecordLocator:
    """1件ごとにClaude Codeの全projectとCodexの全ロールアウトを列挙すると、解決だけで数秒かかる。
    pyfltr: allow-comment(判断の理由)
    """

    def __init__(
        self,
        *,
        codex_home: pathlib.Path | None = None,
        claude_home: pathlib.Path | None = None,
        state_root: pathlib.Path | None = None,
    ) -> None:
        self._codex_home = codex_home
        self._claude_home = claude_home
        self._state_root = state_root
        self._claude: dict[str, list[pathlib.Path]] | None = None
        self._subagents: dict[str, list[pathlib.Path]] | None = None
        self._bulk_codex = False
        self._codex: dict[str, list[pathlib.Path]] | None = None

    def find(self, session_id: str, *, refresh_missing: bool = True) -> SessionRecord | None:
        if _SESSION_ID_PATTERN.fullmatch(session_id) is None:
            return None
        if self._claude is None:
            self._claude = self._claude_records()
        if paths := self._claude.get(session_id):
            return SessionRecord("claude", tuple(paths))
        if not refresh_missing and re.fullmatch(r"agent-[0-9a-fA-F]+", session_id):
            if self._subagents is None:
                self._subagents = {}
                home = self._claude_home if self._claude_home is not None else host_homes.claude_config_dir()
                for path in sorted((home / "projects").glob(f"*/*/subagents/agent-*{RECORD_SUFFIX}")):
                    if path.is_file():
                        self._subagents.setdefault(path.stem, []).append(path)
            if native := self._subagents.get(session_id):
                return SessionRecord("claude", tuple(native))
        if paths := self._codex_paths(session_id):
            return SessionRecord("codex", paths)
        if (other := _find_agy_or_opencode_record(session_id, self._state_root)) is not None:
            return other
        if not refresh_missing:
            return None
        return find_session_record(
            session_id, codex_home=self._codex_home, claude_home=self._claude_home, state_root=self._state_root
        )

    def _claude_records(self) -> dict[str, list[pathlib.Path]]:
        projects = (self._claude_home if self._claude_home is not None else host_homes.claude_config_dir()) / "projects"
        found: dict[str, list[pathlib.Path]] = {}
        if not projects.is_dir():
            return found

        for project in sorted(projects.iterdir()):
            if not project.is_dir():
                continue
            for entry in os.scandir(project):
                if entry.name.endswith(RECORD_SUFFIX) and entry.is_file():
                    found.setdefault(entry.name[: -len(RECORD_SUFFIX)], []).append(project / entry.name)
        return found

    def index_codex(self) -> set[str]:
        home = self._codex_home if self._codex_home is not None else host_homes.codex_home()
        self._codex = self._codex_records(home)
        self._bulk_codex = True
        return set(self._codex)

    def _codex_paths(self, session_id: str) -> tuple[pathlib.Path, ...]:
        home = self._codex_home if self._codex_home is not None else host_homes.codex_home()
        sessions, archive = codex_record_roots(home)
        if not self._bulk_codex and (directories := codex_thread_directories(sessions, session_id)) is not None:
            name = _codex_rollout_name(session_id)
            if paths := _codex_matches(session_id, directories, name) or _codex_matches(session_id, (archive,), name):
                return paths
        if self._codex is None:
            self._codex = self._codex_records(home)
        candidates = self._codex.get(session_id, [])
        if len(candidates) > 1:
            return find_codex_records(session_id, codex_home=home)
        return tuple(candidates)

    @staticmethod
    def _codex_records(codex_home: pathlib.Path) -> dict[str, list[pathlib.Path]]:
        found: dict[str, list[pathlib.Path]] = {}
        for path in sorted(codex_rollouts(codex_home)):
            session_id = codex_session_id(path)
            if path.name.endswith(f"-{session_id}{RECORD_SUFFIX}") and path.is_file():
                found.setdefault(session_id, []).append(path)
        return found


def agy_session_id(path: pathlib.Path) -> str:
    return path.parents[2].name if path.name in {"transcript.jsonl", "transcript_full.jsonl"} else path.stem


def agy_session_records(gemini_home: pathlib.Path) -> tuple[pathlib.Path, ...]:
    brain = gemini_home / "antigravity-cli" / "brain"
    if not brain.is_dir():
        return ()
    paths = []
    for conversation in sorted(brain.iterdir()):
        logs = conversation / ".system_generated" / "logs"
        for name in ("transcript_full.jsonl", "transcript.jsonl"):
            path = logs / name
            if path.is_file():
                paths.append(path)
                break
    return tuple(paths)


def find_codex_records(session_id: str, *, codex_home: pathlib.Path | None = None) -> tuple[pathlib.Path, ...]:
    if _SESSION_ID_PATTERN.fullmatch(session_id) is None:
        return ()
    sessions, archive = codex_record_roots(codex_home if codex_home is not None else host_homes.codex_home())
    name = _codex_rollout_name(session_id)
    nearby = _codex_matches(session_id, codex_thread_directories(sessions, session_id) or (), name)

    return nearby or _codex_matches(session_id, (archive,), name) or _codex_matches(session_id, (sessions,), f"*/*/*/{name}")


def has_archived_codex_record(session_id: str) -> bool:
    if _SESSION_ID_PATTERN.fullmatch(session_id) is None:
        return False
    _, archive = codex_record_roots(host_homes.codex_home())
    return bool(_codex_matches(session_id, (archive,), _codex_rollout_name(session_id)))


def find_codex_rollout_copies(session_id: str, name: str, *, codex_home: pathlib.Path) -> tuple[pathlib.Path, ...]:
    if (
        _SESSION_ID_PATTERN.fullmatch(session_id) is None
        or pathlib.Path(name).name != name
        or not name.startswith(CODEX_ROLLOUT_PREFIX)
        or not name.endswith(f"-{session_id}{RECORD_SUFFIX}")
    ):
        return ()
    sessions, archive = codex_record_roots(codex_home)
    literal = glob.escape(name)
    return (*_codex_matches(session_id, (sessions,), f"*/*/*/{literal}"), *_codex_matches(session_id, (archive,), literal))


def moved_codex_record(path: pathlib.Path, codex_home: pathlib.Path) -> pathlib.Path | None:
    """Codexはスレッドのアーカイブと解除で記録をファイル名を保ったまま両方の保存先の間で移す。
    pyfltr: allow-comment(外部制約)
    """
    found = find_codex_rollout_copies(codex_session_id(path), path.name, codex_home=codex_home)
    return found[0] if len(found) == 1 else None


_MOVED_RECORD_ATTEMPTS = 3


def read_codex_record[T](
    path: pathlib.Path, codex_home: pathlib.Path, read: Callable[[pathlib.Path], T]
) -> tuple[pathlib.Path, T]:
    """アーカイブと解除は記録を保存先の間で移し、移動先を探す間にも戻り得る。 pyfltr: allow-comment(外部制約)"""
    for _ in range(_MOVED_RECORD_ATTEMPTS):
        try:
            return path, read(path)
        except FileNotFoundError:
            pass
        moved = moved_codex_record(path, codex_home)
        if moved is not None and moved != path:
            try:
                return moved, read(moved)
            except FileNotFoundError:
                pass
    raise FileNotFoundError(path)


def _codex_rollout_name(session_id: str) -> str:
    return f"{CODEX_ROLLOUT_PREFIX}*-{session_id}{RECORD_SUFFIX}"


def codex_thread_directories(sessions: pathlib.Path, session_id: str) -> tuple[pathlib.Path, ...] | None:
    """Codexは記録をスレッド作成時のローカル日付のディレクトリ（`sessions/YYYY/MM/DD`）へ置き、resumeでも同じファ
    イルへ追記する。
    ローカル日付はUTC日付の前後1日に収まるため、3日分ですべてのタイムゾーンを含む。
    pyfltr: allow-comment(外部制約)
    """
    try:
        value = uuid.UUID(session_id)
        if value.version != 7:
            return None
        created = datetime.datetime.fromtimestamp((value.int >> 80) / 1000, datetime.UTC).date()
        days = [created + datetime.timedelta(days=offset) for offset in (-1, 0, 1)]
    except ValueError, OverflowError, OSError:
        return None
    return tuple(sessions / f"{day.year:04d}" / f"{day.month:02d}" / f"{day.day:02d}" for day in days)


def _codex_matches(session_id: str, directories: Iterable[pathlib.Path], pattern: str) -> tuple[pathlib.Path, ...]:
    return tuple(
        path
        for path in sorted(path for directory in directories for path in directory.glob(pattern))
        if path.is_file() and codex_session_id(path) == session_id
    )


def codex_session_id(path: pathlib.Path) -> str:
    stem = path.name[len(CODEX_ROLLOUT_PREFIX) : -len(RECORD_SUFFIX)]
    parts = stem.split("-")
    return "-".join(parts[-5:]) if len(parts) >= 5 else stem
