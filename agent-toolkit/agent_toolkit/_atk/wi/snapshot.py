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
    session_state,
)
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.rejection import Check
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
            raise ValueError(Check.DATA.explain("開始時の保存後に内容が変化した"))
        payload = json.loads(encoded.decode("utf-8-sig"))
        if not isinstance(payload, list):
            raise ValueError(Check.MISTAKE.explain("JSON配列が必要"))
        result: set[Identifier] = set()
        for item in payload:
            if not isinstance(item, dict) or set(item) != {"target_repo", "filename"}:
                raise ValueError(Check.MISTAKE.explain("target_repoとfilenameだけを持つオブジェクトが必要"))
            repo, name = item["target_repo"], item["filename"]
            if not isinstance(repo, str) or not isinstance(name, str):
                raise ValueError(Check.MISTAKE.explain("target_repoとfilenameには文字列が必要"))
            if not name.endswith(".md") or "/" in name or "\\" in name or name == ".md":
                raise ValueError(Check.MISTAKE.explain("filenameにはWIのファイル名が必要"))

            if repo and normalize_remote_url(repo) != repo:
                raise ValueError(Check.MISTAKE.explain("target_repoには正規化済みの識別子が必要"))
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
                if _registered_directory(state) is not None:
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
            next_action="保存先の障害を解消して初回に取得した一覧の保存ファイルを回復する。現在の一覧を開始時集合の代わりに使わない",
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
    # スレッド形式は、開始時に未処理のユーザー投稿がある項目だけを処理待ちの基準に残し、  pyfltr: allow-comment
    # その投稿を届け済みとして控える。  pyfltr: allow-comment
    # 後の投稿（聞き直しへの回答、閉じた後の返信）は控えにない鍵として1回ずつ届く。  pyfltr: allow-comment
    pending_at_start = sorted(
        token
        for entry in entries
        if entry[4] == WI_TYPE_UWI
        and uwi_scan.is_thread_text(entry[2])
        and (token := uwi_scan.pending_delivery_key(entry[0].name, entry[2])) is not None
    )
    unanswered = identifiers(
        entry
        for entry in entries
        if entry[4] == WI_TYPE_UWI
        and (
            uwi_scan.answer_label(entry[2]) == "unanswered"
            if not uwi_scan.is_thread_text(entry[2])
            else uwi_scan.pending_delivery_key(entry[0].name, entry[2]) is None
        )
    )
    targets, configured_ids = configured_start()
    source = {
        "targets": targets,
        "configured": sorted(configured_ids),
        "notes": str(private_notes.resolve()),
        "digest": digest,
        "unanswered": sorted(unanswered),
        "pending_at_start": pending_at_start,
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

    try:
        with _start_lock(root, session_id):
            state = session_state.read_state(session_id)
            registered = _registered_directory(state)
            directory = registered or root / f"{_START_DIRECTORY}-{uuid.uuid4().hex}"
            if state.get(_START_UNAVAILABLE) and _read_start(directory) is None:
                raise OSError("初回取得で保存できなかった")
            if registered is None:
                location = str(directory.resolve())
                if not session_state.update_state(session_id, lambda current: {**current, _START_LOCATION: location}):
                    raise OSError("初回取得の保存先を記録できなかった")
            # ディレクトリが残っていれば、保存したプロセスが終了しても現在の一覧で作り直さない。  # pyfltr: allow-comment
            if registered is None and _claim_or_record_failure(directory, session_id):
                _save_start(directory, private_notes, entries, configured_start, ready_by_target)
    except (OSError, ActionableError) as error:
        _unavailable(f"処理の開始時集合を保存できない: {error}", output)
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
    action = "初回取得の診断を確認し、初回に取得した一覧の保存ファイルを回復するまで現在の一覧を開始時集合の代わりに使わない"
    if output is not None:
        raise ActionableError(reason, next_action=action)
    next_action.report(reason, next_action=action)


def _export(output: pathlib.Path, values: Iterable[Identifier], protected: Iterable[pathlib.Path]) -> None:
    encoded = _encode(values)
    if output.resolve() in {path.resolve() for path in protected}:
        if output.read_bytes() != encoded:
            _unavailable("明示出力の指定先が巡回の開始時記録と同じ", output)
        return
    _write_snapshot(output, encoded)


def progress_sources(session_id: str) -> dict:
    directory = _registered_directory(session_state.read_state(session_id))
    if directory is None:
        return {}
    source = _read_start(directory)
    if source is None:
        return {}
    if not isinstance(source, dict):
        raise ValueError(Check.MISTAKE.explain("開始時集合の登録にJSONオブジェクトが必要"))
    ready = source.get("ready")
    return {
        json.dumps([repo, branch]): {
            "repo": repo,
            "branch": branch,
            "path": str(directory / "baseline.json"),
            "notes": source["notes"],
            "digest": source["digest"],
            "unanswered": source["unanswered"],
            "pending_at_start": source.get("pending_at_start", []),
            "ready_checked_at": source.get("ready_checked_at"),
            "ready": ready.get(json.dumps([repo, branch])) if isinstance(ready, dict) else None,
        }
        for repo, branch in source["targets"]
    }
