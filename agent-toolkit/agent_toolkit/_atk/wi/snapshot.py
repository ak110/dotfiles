import contextlib
import hashlib
import json
import os
import pathlib
import time
import uuid
from collections.abc import Callable, Generator, Iterable

from agent_toolkit._atk import managed_temp
from agent_toolkit._atk.wi import uwi_scan
from agent_toolkit._atk.wi.constants import WI_TYPE_UWI
from agent_toolkit._atk.wi.entries import EntryRecord, canonical_repo
from agent_toolkit._common import (
    delegated_session,
    file_lock,
    next_action,
    private_directory,
    process_loop_session,
    session_state,
)
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._git.remote import normalize_remote_url

type Identifier = tuple[str, str]
type ConfiguredStart = Callable[[], tuple[list[tuple[str, str | None]], frozenset[Identifier]]]


def identifiers(entries: Iterable[EntryRecord]) -> frozenset[Identifier]:
    cache: dict[str, str | None] = {}
    return frozenset((canonical_repo(repo, cache) or "", path.name) for path, repo, *_ in entries)


def save(path: pathlib.Path, entries: Iterable[EntryRecord]) -> str:
    encoded = _encode(identifiers(entries))
    _write_snapshot(path, encoded)
    return hashlib.sha256(encoded).hexdigest()


def _encode(values: Iterable[Identifier]) -> bytes:
    payload = [{"target_repo": repo, "filename": name} for repo, name in sorted(values)]
    return (json.dumps(payload, ensure_ascii=False) + "\n").encode()


def _write_snapshot(path: pathlib.Path, encoded: bytes) -> None:
    try:
        atomic_write(path, encoded)
    except OSError as error:
        raise ActionableError(
            f"開始時集合を保存できない: {path}: {error}",
            next_action="--snapshot-outputの保存先と書込権限を確認し、初回取得を再実行する",
        ) from error


def read(path: pathlib.Path, *, expected_digest: str | None = None) -> frozenset[Identifier]:
    """保存した集合を検証して読み、不正・読取不能は基準を変更せず失敗させる。"""
    try:
        encoded = path.read_bytes()
        if expected_digest is not None and hashlib.sha256(encoded).hexdigest() != expected_digest:
            raise ValueError("開始時の保存後に内容が変化した")
        payload = json.loads(encoded.decode("utf-8-sig"))
        if not isinstance(payload, list):
            raise ValueError("JSON配列が必要")
        result: set[Identifier] = set()
        for item in payload:
            if not isinstance(item, dict) or set(item) != {"target_repo", "filename"}:
                raise ValueError("target_repoとfilenameだけを持つオブジェクトが必要")
            repo, name = item["target_repo"], item["filename"]
            if not isinstance(repo, str) or not isinstance(name, str):
                raise ValueError("target_repoとfilenameには文字列が必要")
            if not name.endswith(".md") or "/" in name or "\\" in name or name == ".md":
                raise ValueError("filenameにはWIのファイル名が必要")

            if repo and normalize_remote_url(repo) != repo:
                raise ValueError("target_repoには正規化済みの識別子が必要")
            result.add((repo, name))
        return frozenset(result)
    except (OSError, UnicodeError, ValueError) as error:
        raise ActionableError(
            f"開始時集合を読み込めない: {path}: {error}",
            next_action="同じ実行の開始時に保存したJSONと読取権限を確認し、--new-sinceへ指定し直す。基準は更新しない",
        ) from error


def new_entries(entries: Iterable[EntryRecord], baseline: frozenset[Identifier]) -> list[EntryRecord]:
    cache: dict[str, str | None] = {}
    return [entry for entry in entries if (canonical_repo(entry[1], cache) or "", entry[0].name) not in baseline]


_PROCESSING_STARTED = "process_loop_processing_started"


def _progress_session_id(*, include_delegate: bool = False) -> str | None:
    if os.environ.get("AGENT_TOOLKIT_PROCESS_LOOP_SESSION") != "1":
        return None
    conversation = delegated_session.current_conversation_session_id(os.environ)
    expected = process_loop_session._expected_session_id(os.environ)  # noqa: SLF001  # pylint: disable=protected-access
    if delegated_session.is_delegated(os.environ):
        owner = delegated_session.owner_session_id(os.environ)
        return expected if include_delegate and owner == expected else None
    return expected if conversation is None or conversation == expected else None


def processing_started(session_id: str, private_notes: pathlib.Path) -> dict[str, str]:
    roots = session_state.read_state(session_id).get(_PROCESSING_STARTED)
    entries = roots.get(str(private_notes.resolve())) if isinstance(roots, dict) else None
    return (
        {name: lease for name, lease in entries.items() if isinstance(name, str) and isinstance(lease, str) and lease}
        if isinstance(entries, dict)
        else {}
    )


def remember_processing_started(private_notes: pathlib.Path, filenames: Iterable[str], lease_id: str) -> None:
    session_id = _progress_session_id(include_delegate=True)
    started = dict.fromkeys(filenames, lease_id)
    if not session_id or not started:
        return
    location = str(private_notes.resolve())

    def remember(state: dict) -> dict:
        previous = state.get(_PROCESSING_STARTED)
        roots = previous if isinstance(previous, dict) else {}
        entries = roots.get(location)
        known = entries if isinstance(entries, dict) else {}
        return {**state, _PROCESSING_STARTED: {**roots, location: {**known, **started}}}

    session_state.update_state(session_id, remember)


_LEGACY_START = "process_loop_progress_snapshots"
_START_DIRECTORY = "wi-circuit-start"
_START_UNAVAILABLE = "process_loop_start_directory_unavailable"
_START_LOCATION = "process_loop_start_directory"


def _registered_directory(state: dict) -> pathlib.Path | None:
    value = state.get(_START_LOCATION)
    return pathlib.Path(value) if isinstance(value, str) and pathlib.Path(value).is_absolute() else None


def _read_start(directory: pathlib.Path) -> dict | None:
    try:
        return json.loads((directory / "source.json").read_bytes())
    except FileNotFoundError:
        return None


@contextlib.contextmanager
def _start_lock(root: pathlib.Path, session_id: str) -> Generator[None]:
    with contextlib.ExitStack() as stack:
        try:
            lock_file = stack.enter_context((root / f"{_START_DIRECTORY}.lock").open("a+b"))
            file_lock.acquire_lock(lock_file)
        except OSError as error:

            def mark_before_claim(state: dict) -> dict:
                if _LEGACY_START in state or _registered_directory(state) is not None or (root / _START_DIRECTORY).is_dir():
                    return state
                return {**state, _START_UNAVAILABLE: True}

            _record_unavailable(session_id, error, mark_before_claim)
            raise
        stack.callback(file_lock.release_lock, lock_file)
        yield


def _record_unavailable(session_id: str, error: Exception, mark: Callable[[dict], dict] | None = None) -> None:
    if not session_state.update_state(session_id, mark or (lambda state: {**state, _START_UNAVAILABLE: True})):
        raise ActionableError(
            "処理の開始時集合と失敗の記録を保存できない",
            next_action="保存先の障害を解消して初回取得の原本を回復する。現在の一覧を開始時集合の代わりに使わない",
        ) from error


def _claim_or_record_failure(directory: pathlib.Path, session_id: str) -> bool:
    try:
        return _claim_start(directory)
    except OSError as error:
        _record_unavailable(session_id, error)
        raise


def _save_start(
    directory: pathlib.Path,
    private_notes: pathlib.Path,
    entries: tuple[EntryRecord, ...],
    configured_start: ConfiguredStart,
    ready_by_target: dict[str, list[str]] | None,
) -> None:
    digest = save(directory / "baseline.json", entries)
    unanswered = identifiers(
        entry for entry in entries if entry[4] == WI_TYPE_UWI and uwi_scan.answer_label(entry[2]) == "unanswered"
    )
    targets, configured_ids = configured_start()
    source = {
        "targets": targets,
        "configured": sorted(configured_ids),
        "notes": str(private_notes.resolve()),
        "digest": digest,
        "unanswered": sorted(unanswered),
        **({"ready": ready_by_target, "ready_checked_at": time.time()} if ready_by_target is not None else {}),
    }
    atomic_write(directory / "source.json", json.dumps(source, ensure_ascii=False).encode())


def record_list_start(
    private_notes: pathlib.Path,
    entries: tuple[EntryRecord, ...],
    *,
    configured_start: ConfiguredStart,
    candidate_list: bool,
    output: pathlib.Path | None,
    configured_output: bool,
    ready_by_target: dict[str, list[str]] | None = None,
) -> bool:
    if not candidate_list and output is None:
        return False
    session_id = _progress_session_id()
    direct = session_id is None
    if session_id is None:
        if delegated_session.is_delegated(os.environ):
            return False
        session_id = delegated_session.current_conversation_session_id(os.environ)
        if not session_id or not session_state.read_state(session_id).get(session_state.PROCESS_WI_STATE_KEY):
            return False
    try:
        root = managed_temp.resolve_session_temp(session_id)
    except (OSError, managed_temp.ManagedTempError) as error:
        _record_unavailable(session_id, error)
        _unavailable(f"処理の開始時集合を保存できない: {error}", output)
        return True

    directory = None
    try:
        with _start_lock(root, session_id):
            state = session_state.read_state(session_id)
            if _LEGACY_START not in state:
                registered = _registered_directory(state)
                name = f"{_START_DIRECTORY}-{uuid.uuid4().hex}" if direct else _START_DIRECTORY
                directory = registered or root / name
                if state.get(_START_UNAVAILABLE) and _read_start(directory) is None:
                    raise OSError("初回取得で保存できなかった")
                if registered is None and direct:
                    location = str(directory.resolve())
                    if not session_state.update_state(session_id, lambda current: {**current, _START_LOCATION: location}):
                        raise OSError("初回取得の保存先を記録できなかった")
                # ディレクトリが残っていれば、保存したプロセスが終了しても現在の一覧で作り直さない。  # pyfltr: allow-comment
                if registered is None and _claim_or_record_failure(directory, session_id):
                    _save_start(directory, private_notes, entries, configured_start, ready_by_target)
                    if not direct:
                        location = str(directory.resolve())
                        session_state.update_state(session_id, lambda current: {**current, _START_LOCATION: location})
    except (OSError, ActionableError) as error:
        _unavailable(f"処理の開始時集合を保存できない: {error}", output)
        return True
    if directory is None:
        if output is not None:
            scope = configured_start()[0] if configured_output else None
            _export_legacy(state[_LEGACY_START], private_notes, scope, output)
        return True
    if output is not None:
        path = directory / "baseline.json"
        source = _read_start(directory)
        if source is None or source["notes"] != str(private_notes.resolve()):
            _unavailable("処理の開始時集合を参照できない", output)
        else:
            values = read(path, expected_digest=source["digest"])
            if configured_output:
                values &= frozenset(tuple(value) for value in source["configured"])
            _export(output, values, (path, directory / "source.json"))
    return True


def clear_direct_start(state: dict) -> None:
    state.pop(_START_LOCATION, None)
    state.pop(_START_UNAVAILABLE, None)


def _claim_start(directory: pathlib.Path) -> bool:
    try:
        directory.mkdir(mode=private_directory.MODE)
    except FileExistsError:
        return False
    return True


def _unavailable(reason: str, output: pathlib.Path | None) -> None:
    action = "初回取得の診断を確認し、原本を回復するまで現在の一覧を開始時集合の代わりに使わない"
    if output is not None:
        raise ActionableError(reason, next_action=action)
    next_action.report(reason, next_action=action)


def _export_legacy(rows: object, notes: pathlib.Path, scope: list[tuple[str, str | None]] | None, output: pathlib.Path) -> None:
    if not isinstance(rows, dict) or not rows:
        _unavailable("旧形式の開始時集合を参照できない", output)
        return
    values_by_source = set()
    paths = []
    if scope is not None and any(branch is not None for _, branch in scope):
        _unavailable("旧形式の開始時集合から登録系統別の識別子を区別できない", output)
        return
    for row in rows.values():
        if not isinstance(row, dict) or row.get("notes") != str(notes.resolve()):
            _unavailable("旧形式の開始時集合の保存先が一致しない", output)
            return
        if not isinstance(row.get("digest"), str) or not isinstance(row.get("path"), str):
            _unavailable("旧形式の開始時集合の参照が不正", output)
            return
        path = pathlib.Path(row["path"])
        values_by_source.add(read(path, expected_digest=row["digest"]))
        paths.append(path)
    if len(values_by_source) != 1:
        _unavailable("旧形式の開始時集合が複数あり、共通の受け渡し元を確定できない", output)
        return
    values = next(iter(values_by_source))
    if scope is not None:
        repos = {repo for repo, _ in scope}
        values = frozenset(value for value in values if value[0] in repos or (repos and not value[0]))
    _export(output, values, paths)


def _export(output: pathlib.Path, values: Iterable[Identifier], protected: Iterable[pathlib.Path]) -> None:
    encoded = _encode(values)
    if output.resolve() in {path.resolve() for path in protected}:
        if output.read_bytes() != encoded:
            _unavailable("明示出力の指定先が巡回の開始時記録と同じ", output)
        return
    _write_snapshot(output, encoded)


def progress_sources(session_id: str) -> dict:
    state = session_state.read_state(session_id)
    if _LEGACY_START in state:
        legacy = state[_LEGACY_START]
        return legacy if isinstance(legacy, dict) else {}
    directory = _registered_directory(state)
    if directory is None:
        root = managed_temp.find_session_temp(session_id)
        if root is None:
            return {}
        directory = root / _START_DIRECTORY
    source = _read_start(directory)
    if source is None:
        return {}
    if not isinstance(source, dict):
        raise ValueError("開始時集合の登録にJSONオブジェクトが必要")
    ready = source.get("ready")
    return {
        json.dumps([repo, branch]): {
            "repo": repo,
            "branch": branch,
            "path": str(directory / "baseline.json"),
            "notes": source["notes"],
            "digest": source["digest"],
            "unanswered": source["unanswered"],
            "ready_checked_at": source.get("ready_checked_at"),
            "ready": ready.get(json.dumps([repo, branch])) if isinstance(ready, dict) else None,
        }
        for repo, branch in source["targets"]
    }
