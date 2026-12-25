"""Claude Code agent-toolkit: hook間で共有するセッション状態ファイルのアクセスヘルパー。

並列ツール呼び出しで複数のhookプロセスが同一の状態ファイルへ同時書き込みする
仕様に対応するため、状態は排他ロック付き`update_state`経由で書き込む。
`read_state` → 操作 → 直接 `write_state` する従来パターンは廃止する
（先発プロセスの追加キーが後発プロセスの書き込みで消失する事象を防ぐ）。

ロック取得・解放は`file_lock.py`（POSIX: `fcntl.flock`、Windows: `msvcrt.locking`）へ委譲する。
状態ディレクトリの固定1個のロックで、短いJSONの更新と回収を直列化する。
ロックは削除せず、書き込みは同一ディレクトリの一時ファイル経由`os.replace`で反映する。
ロックと状態を一時ディレクトリでなく状態ディレクトリへ置くのは、TMPDIRが異なるプロセスも同じ排他を使い、
再起動で保存先が変わって起動済みの委譲先への追送を拒否しないためである。
キーはsnake_caseで新設し、既存のキー名は配布をまたいで動く会話が読む契約として改名しない（改名する時は旧キーの引き継ぎを持たせる）。

状態の共有・置き場所・回収の設計理由は`docs/development/design-hooks.md`「セッション状態の共有」にある。
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import pathlib
import sys
import tempfile
import time
from collections.abc import Callable, Generator
lazy import argparse

from agent_toolkit._common import record_rows, state_paths
from agent_toolkit._common import transcript as _transcript
from agent_toolkit._common.agy_records import is_agy_entry
from agent_toolkit._common.atomic_file import atomic_write as _atomic_write
from agent_toolkit._common.file_lock import acquire_lock as _acquire_lock
from agent_toolkit._common.file_lock import release_lock as _release_lock
from agent_toolkit._common.json_lines import split_lines
from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._common import agents_db, registry_index, session_activity, session_registry

_FILENAME_PREFIX = "claude-agent-toolkit-"
_FILENAME_SUFFIX = ".json"
_LOCK_SUFFIX = ".lock"
_INHERITED_FROM_SESSION_KEY = "inherited_from_session_id"
_TRANSCRIPT_SESSION_ID_KEYS = ("sessionId", "session_id")
_SCAN_CURSOR_SUFFIX = ".inherit-scan.json"
_SCAN_ANCHOR_BYTES = 128

AUTOMATED_SESSION_KEY = "automated_session"
AUTOMATED_STATE_MAX_AGE_SECONDS = 24 * 60 * 60

STALE_STATE_MAX_AGE_SECONDS = 14 * 24 * 60 * 60
"""セッションは終了イベントの後も`--continue`・`--resume`・`/resume`で同じ`session_id`へ戻れるため、終了イベントを契機に
削除すると再開後の記録が失われる。 pyfltr: allow-comment(判断の理由)
"""


def state_path(session_id: str, *, state_root: pathlib.Path | None = None) -> pathlib.Path:
    root = state_paths.state_dir() if state_root is None else state_root
    return root / "hook-sessions" / f"{_FILENAME_PREFIX}{session_id}{_FILENAME_SUFFIX}"


def _lock_path(path: pathlib.Path) -> pathlib.Path:
    return path.parent / ".state.lock"


@contextlib.contextmanager
def _locked_state(path: pathlib.Path) -> Generator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with _lock_path(path).open("a+", encoding="utf-8") as lock_file:
        _acquire_lock(lock_file)
        try:
            yield
        finally:
            _release_lock(lock_file)


def _read_optional_json_dict(path: pathlib.Path) -> dict | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if not isinstance(value, dict):
        raise ValueError(f"状態記録がJSON objectではない: {path}")
    return value


def automated_session_records(state_root: pathlib.Path | None = None) -> tuple[set[str] | None, set[str]]:
    root = state_paths.state_dir() if state_root is None else state_root
    protected: set[str] = set()
    completed_run_skill: set[str] = set()
    try:
        supervisor = _read_optional_json_dict(root / "process-loop" / "supervisor" / "state.json")
        if supervisor is not None:
            for key in ("orchestrator", "supervisor_id"):
                if isinstance(value := supervisor.get(key), str) and value:
                    protected |= agents_db.with_conversations([value], root)
        runs_dir = root / "run-skill" / "runs"
        if runs_dir.is_dir():
            for run_path in runs_dir.glob("*.json"):
                run = _read_optional_json_dict(run_path)
                if run is not None and isinstance(sid := run.get("session_id"), str) and sid:
                    if run.get("status") == "completed":
                        completed_run_skill.add(sid)
                    else:
                        protected.add(sid)
    except OSError, ValueError:
        return None, set()
    return protected, completed_run_skill - protected


def session_id_from_state_filename(name: str) -> str | None:
    if not name.startswith(_FILENAME_PREFIX):
        return None
    if name.endswith(_SCAN_CURSOR_SUFFIX):
        return name.removesuffix(_SCAN_CURSOR_SUFFIX).removeprefix(_FILENAME_PREFIX) or None
    if name.endswith(_FILENAME_SUFFIX):
        return name.removesuffix(_FILENAME_SUFFIX).removeprefix(_FILENAME_PREFIX) or None
    return None


def listed_state_session_ids(state_root: pathlib.Path | None = None) -> set[str]:
    directory = state_path("unused", state_root=state_root).parent
    if not directory.is_dir():
        return set()
    try:
        return {
            sid
            for entry in os.scandir(directory)
            if not entry.name.endswith(_SCAN_CURSOR_SUFFIX) and (sid := session_id_from_state_filename(entry.name)) is not None
        }
    except OSError:
        return set()


def _automated_expired_states(
    candidates: list[pathlib.Path], *, state_root: pathlib.Path, protected_sessions: Callable[[], set[str]] | None
) -> list[tuple[pathlib.Path, str]]:
    protected_ids, completed_run_skill = automated_session_records(state_root)
    if protected_ids is None:
        return []
    try:
        entries = registry_index.conversation_entries(state_root)
        pending_ids = registry_index.pending_conversations(state_root)
        if protected_sessions is not None:
            protected_ids |= protected_sessions()
    except OSError, ValueError:
        return []
    finished = session_registry.END_PHASES | session_registry.RELEASED_PHASES
    expired: list[tuple[pathlib.Path, str]] = []
    for path in candidates:
        sid = session_id_from_state_filename(path.name)
        if sid is None or sid in protected_ids or sid in pending_ids:
            continue
        in_registry = sid in entries
        is_automated = (
            in_registry
            or sid in completed_run_skill
            or read_state(sid, state_root=state_root).get(AUTOMATED_SESSION_KEY) is True
        )
        if not is_automated:
            continue
        if in_registry and session_registry.resolve_conversation(sid, state_root=state_root).phase not in finished:
            continue
        expired.append((path, sid))
    return expired


def sweep_stale_states(
    *,
    keep_session_id: str | None = None,
    now: float | None = None,
    max_age_seconds: float = STALE_STATE_MAX_AGE_SECONDS,
    automated_max_age_seconds: float = AUTOMATED_STATE_MAX_AGE_SECONDS,
    protected_sessions: Callable[[], set[str]] | None = None,
) -> int:
    """`keep_session_id`を渡すと、指定したセッションの状態を期限にかかわらず回収対象から除く。
    セッション終了イベントを契機に呼ぶ場合、そのセッションは`--continue`・`--resume`・`/resume`で戻れる一方、更新時刻
    は最後の記録時点のままとなり、長く記録がないだけで削除されうるため。 pyfltr: allow-comment(判断の理由)
    """
    directory = state_path("unused").parent
    reference_now = time.time() if now is None else now
    threshold = reference_now - max_age_seconds
    automated_threshold = reference_now - min(max_age_seconds, automated_max_age_seconds)
    kept_names: set[str] = set()
    if keep_session_id:
        kept_target = state_path(keep_session_id)
        kept_names = {kept_target.name, _scan_cursor_path(kept_target).name}
    stale: list[pathlib.Path] = []
    early_candidates: list[pathlib.Path] = []
    for path in directory.glob(f"{_FILENAME_PREFIX}*{_FILENAME_SUFFIX}"):
        if path.name in kept_names:
            continue
        if _is_stale(path, threshold):
            stale.append(path)
        elif automated_threshold > threshold and _is_stale(path, automated_threshold):
            early_candidates.append(path)
    automated_stale = (
        _automated_expired_states(early_candidates, state_root=directory.parent, protected_sessions=protected_sessions)
        if early_candidates
        else []
    )
    if not stale and not automated_stale:
        return 0
    living = session_activity.living_root_session_ids()
    consultations = {
        state_path(session_id).name for session_id in living if read_state(session_id).get("add_awi_skill_invoked") is True
    }
    removed = 0
    for path in stale:
        if path.name not in consultations and _collect_stale_state(path, threshold):
            removed += 1
    for path, session_id in automated_stale:
        if session_id not in living and path.name not in consultations and _collect_stale_state(path, automated_threshold):
            removed += 1
    return removed


def _collect_stale_state(path: pathlib.Path, threshold: float) -> bool:
    try:
        with _locked_state(path):
            if not _is_stale(path, threshold):
                return False
            return _unlink_quietly(path)
    except OSError:
        return False


def _is_stale(path: pathlib.Path, threshold: float) -> bool:
    try:
        return path.stat().st_mtime < threshold
    except OSError:
        return False


def _unlink_quietly(path: pathlib.Path) -> bool:
    try:
        path.unlink()
    except OSError:
        return False
    return True


def read_state(session_id: str, *, state_root: pathlib.Path | None = None) -> dict:
    if not isinstance(session_id, str) or not session_id:
        return {}
    path = state_path(session_id, state_root=state_root)
    try:
        if state_root is None and not path.exists() and (pathlib.Path(tempfile.gettempdir()) / path.name).exists():
            with _locked_state(path):
                _migrate_legacy_state(path)
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError, json.JSONDecodeError, ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def inherit_state_from_transcript(session_id: str, transcript_path: str) -> bool:
    """現行の状態がない時に、transcriptから一意に決まる前身の状態を継承する。

    時間のかかるtranscriptの走査と継承候補の準備はロックの外で行い、ロックを短く保つ。
    保存は同じロックの下で現行の状態がまだないことを確かめ直してからにし、並行したhookによる二重の継承を防ぐ。
    pyfltr: allow-comment(判断の理由)
    """
    if not isinstance(session_id, str) or not session_id or not isinstance(transcript_path, str) or not transcript_path:
        return False
    target = state_path(session_id)
    try:
        target.stat()
        return False
    except FileNotFoundError:
        pass
    except OSError:
        return False

    try:
        if (pathlib.Path(tempfile.gettempdir()) / target.name).exists():
            read_state(session_id)
            if target.exists():
                return False
        candidates: dict[str, dict] = {}
        for predecessor in _transcript_predecessors(session_id, transcript_path, target):
            predecessor_path = state_path(predecessor)
            if predecessor_path.parent != target.parent:
                continue
            try:
                inherited = json.loads(predecessor_path.read_text(encoding="utf-8"))
            except OSError, json.JSONDecodeError, ValueError:
                continue
            if isinstance(inherited, dict):
                candidates[predecessor] = inherited
        if len(candidates) != 1:
            return False
        with _locked_state(target):
            _migrate_legacy_state(target)
            if target.exists():
                return False
            predecessor, inherited = next(iter(candidates.items()))
            updated = {**inherited, _INHERITED_FROM_SESSION_KEY: predecessor}
            _atomic_write(target, json.dumps(updated, ensure_ascii=False))
            return True
    except OSError:
        return False


def _scan_cursor_path(target: pathlib.Path) -> pathlib.Path:
    """継承元の探索で読んだ位置の保存先。

    名前が状態ファイルと同じ形のため、期限切れの回収の対象に含まれる。 pyfltr: allow-comment(判断の理由)
    """
    return target.with_name(f"{target.name.removesuffix(_FILENAME_SUFFIX)}{_SCAN_CURSOR_SUFFIX}")


def _transcript_predecessors(session_id: str, transcript_path: str, target: pathlib.Path) -> list[str]:
    """Antigravityの記録を変換した行は会話IDの鍵を持たないため、変換前の行は継承元の候補から外す。
    pyfltr: allow-comment(判断の理由)
    """
    try:
        stat = os.stat(transcript_path)
    except OSError, ValueError:
        return []
    identity = [transcript_path, stat.st_dev, stat.st_ino]
    cursor_path = _scan_cursor_path(target)
    try:
        cursor = json.loads(cursor_path.read_text(encoding="utf-8"))
    except OSError, ValueError:
        cursor = {}
    if not isinstance(cursor, dict):
        cursor = {}
    offset, seen = cursor.get("offset"), cursor.get("predecessors")
    if (
        cursor.get("identity") != identity
        or not isinstance(offset, int)
        or not 0 <= offset <= stat.st_size
        or not isinstance(seen, list)
        or not all(isinstance(value, str) for value in seen)
    ):
        offset, seen = 0, []
    anchor = max(0, offset - _SCAN_ANCHOR_BYTES)
    data = _transcript.read_transcript_bytes(transcript_path, offset=anchor)
    if data is None:
        return []
    if offset and hashlib.sha256(data[: offset - anchor]).hexdigest() != cursor.get("anchor"):
        data = _transcript.read_transcript_bytes(transcript_path)
        if data is None:
            return []
        anchor, offset, seen = 0, 0, []
    body = data[offset - anchor :]
    complete = offset + body.rfind(b"\n") + 1
    seen = _add_predecessors(list(seen), split_lines(body[: complete - offset]), session_id)
    predecessors = _add_predecessors(list(seen), split_lines(body[complete - offset :]), session_id)
    state = {
        "identity": identity,
        "offset": complete,
        "anchor": hashlib.sha256(data[max(0, complete - anchor - _SCAN_ANCHOR_BYTES) : complete - anchor]).hexdigest(),
        "predecessors": seen,
    }
    if state != cursor:
        with contextlib.suppress(OSError):
            _atomic_write(cursor_path, json.dumps(state, ensure_ascii=False))
    return predecessors


def _add_predecessors(predecessors: list[str], lines: list[bytes], session_id: str) -> list[str]:
    for raw in lines:
        entry = record_rows.decode_row(raw)
        if entry is None or is_agy_entry(entry) and "_agy_original" not in entry:
            continue
        predecessor = next(
            (
                value
                for key in _TRANSCRIPT_SESSION_ID_KEYS
                if isinstance((value := entry.get(key)), str) and value and value != session_id
            ),
            None,
        )
        if predecessor is not None and predecessor not in predecessors:
            predecessors.append(predecessor)
    return predecessors


def update_state(session_id: str, mutator: Callable[[dict], dict | None], *, state_root: pathlib.Path | None = None) -> bool:
    if not isinstance(session_id, str) or not session_id:
        return False
    path = state_path(session_id, state_root=state_root)
    try:
        with _locked_state(path):
            current = _read_locked(path)
            updated = mutator(current)
            if updated is None:
                return False
            _atomic_write(path, json.dumps(updated, ensure_ascii=False))
            return True
    except OSError:
        return False


PROCESS_WI_STATE_KEY = "process_wi_skill_invoked"

COMPLETION_DIALOGUE_KEY = "completion_dialogue"
"""最後に入力された作業が、終わったら報告して終える対話か。入力がなければキーがない。 pyfltr: allow-comment(判断の理由)"""

PROCESS_WI_STARTED_AT_KEY = "process_wi_started_at"


def set_automated_session(state: dict) -> dict | None:
    if state.get(AUTOMATED_SESSION_KEY) is True:
        return None
    state[AUTOMATED_SESSION_KEY] = True
    return state


def ends_with_report(state: dict) -> bool:
    found = state.get(COMPLETION_DIALOGUE_KEY)
    return found if isinstance(found, bool) else not state.get(PROCESS_WI_STATE_KEY)


def set_process_wi_invoked(state: dict) -> dict | None:
    if state.get(PROCESS_WI_STATE_KEY, False):
        return None
    state[PROCESS_WI_STATE_KEY] = True
    state[PROCESS_WI_STARTED_AT_KEY] = time.time()
    return state


def delete_state(session_id: str) -> bool:
    if not isinstance(session_id, str) or not session_id:
        return False
    path = state_path(session_id)
    return _delete_state_paths((path, pathlib.Path(tempfile.gettempdir()) / path.name))


def clear_session_state(session_id: str) -> bool:
    if not isinstance(session_id, str) or not session_id:
        return False
    return delete_state(session_id)


def _delete_state_paths(paths: tuple[pathlib.Path, ...]) -> bool:
    succeeded = True
    try:
        with _locked_state(paths[0]):
            for path in paths:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    succeeded = False
    except OSError:
        succeeded = False
    return succeeded


def _read_locked(path: pathlib.Path) -> dict:
    _migrate_legacy_state(path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError, json.JSONDecodeError, ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _migrate_legacy_state(path: pathlib.Path) -> None:
    if path.exists():
        return
    legacy = pathlib.Path(tempfile.gettempdir()) / path.name
    if not legacy.exists():
        return
    with legacy.with_name(legacy.name + _LOCK_SUFFIX).open("a+", encoding="utf-8") as legacy_lock:
        _acquire_lock(legacy_lock)
        try:
            try:
                content = legacy.read_text(encoding="utf-8")
                value = json.loads(content)
            except FileNotFoundError, json.JSONDecodeError, ValueError:
                return
            if isinstance(value, dict):
                _atomic_write(path, content)
                legacy.unlink(missing_ok=True)
        finally:
            _release_lock(legacy_lock)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--session-id", required=True)
    fields = parser.add_mutually_exclusive_group()
    fields.add_argument("--kind", choices=("process-wi", "single-lane"))
    fields.add_argument("--title")
    args = parser.parse_args(argv)
    if not args.session_id or any(
        char not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-" for char in args.session_id
    ):
        parser.error(Check.MISTAKE.explain("session-idは英数字・アンダースコア・ハイフンで指定する"))
    if args.kind is not None or args.title is not None:
        key = "session_title_kind" if args.kind is not None else "last_hook_session_title"
        value = args.kind if args.kind is not None else args.title
        if not value or not update_state(args.session_id, lambda state: {**state, key: value}):
            print("セッション名の状態を保存できない", file=sys.stderr)
            return 1
    state = read_state(args.session_id)
    print(
        json.dumps(
            {key: state.get(key) for key in ("session_title_kind", "last_hook_session_title")},
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
