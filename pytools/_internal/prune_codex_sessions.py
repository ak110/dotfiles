"""記録ファイルを直接消すとCodexのスレッド索引と一致しなくなるため、公式のコマンドで削除する。
1件の削除に10秒以上かかり（0.172.0の実測で12〜47秒）、件数が多いと更新を長く止めるため、更新の終了を待たない独立プロ
セスで実行し、更新ロックも取らない。 pyfltr: allow-comment(判断の理由)
"""

import dataclasses
import datetime
import enum
import json
import logging
import re
import time
from pathlib import Path

import filelock
import platformdirs

from pytools._internal import codex_runtime, common, post_apply_cache, post_apply_outcome, prune_installation, update_log

logger = logging.getLogger(__name__)

RETENTION_DAYS = 60

INTERNAL_OPTION = "--internal-codex-session-prune"

_TAG = "codex sessions"
_DELETE_TIMEOUT_SECONDS = 300
_BUDGET_SECONDS = 3600
_ROLLOUT_NAME = re.compile(
    r"^rollout-\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}-([0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12})\.jsonl$"
)


class Result(enum.StrEnum):
    COMPLETED = "completed"
    DEFERRED = "deferred"
    FAILED = "failed"


@dataclasses.dataclass(frozen=True)
class _Record:
    result: Result
    finished_at: str
    deleted: int
    detail: str


def _state_directory() -> Path:
    return Path(platformdirs.user_state_dir("agent-toolkit", appauthor=False))


def record_path() -> Path:
    return _state_directory() / "codex-session-prune.json"


def _lock_path() -> Path:
    return _state_directory() / "locks" / "codex-session-prune.lock"


def _modified_before(path: Path, cutoff: float) -> bool:
    try:
        return path.stat().st_mtime < cutoff
    except FileNotFoundError:
        return False


def expired_sessions(now: float | None = None) -> list[tuple[str, Path]]:
    home = codex_runtime.codex_home()
    cutoff = (time.time() if now is None else now) - RETENTION_DAYS * 86_400
    expired: list[tuple[str, Path]] = []
    for root in (home / "sessions", home / "archived_sessions"):
        if not root.is_dir():
            continue
        for path in root.rglob("rollout-*.jsonl"):
            match = _ROLLOUT_NAME.match(path.name)
            if match is None:
                continue
            if _modified_before(path, cutoff):
                expired.append((match.group(1), path))
    return sorted(expired, key=lambda item: item[1].name)


def delete_expired(*, budget_seconds: float = _BUDGET_SECONDS) -> tuple[Result, int, str]:
    codex = codex_runtime.find_runtime_launcher()
    if codex is None:
        logger.info("%s: codexは未導入のため対象なし", _TAG)
        return Result.COMPLETED, 0, ""
    candidates = expired_sessions()
    started = time.monotonic()
    deleted = 0
    failures: list[str] = []
    remaining = 0
    for index, (session_id, path) in enumerate(candidates):
        if time.monotonic() - started + _DELETE_TIMEOUT_SECONDS > budget_seconds:
            remaining = len(candidates) - index
            logger.info("%s: 時間の上限に達したため残り%d件は次回の更新で削除する", _TAG, remaining)
            break
        if not _modified_before(path, time.time() - RETENTION_DAYS * 86_400):
            continue
        result = common.run_subprocess(
            [str(codex), "delete", "--force", session_id], timeout=_DELETE_TIMEOUT_SECONDS, cwd=Path.home(), tag=_TAG
        )
        if result is not None and result.returncode == 0:
            deleted += 1
            logger.info("%s: 削除: %s", _TAG, path.name)
        else:
            failures.append(f"{path}: {common.format_cli_error(result)}")
    details: list[str] = []
    if failures:
        logger.error("%s: %d件の削除に失敗: %s", _TAG, len(failures), " / ".join(failures))
        details.append(f"{len(failures)}件の削除に失敗: " + " / ".join(failures[:3]))
    if remaining:
        details.append(f"残り{remaining}件は次回の更新で削除する")
    if failures:
        return Result.FAILED, deleted, "。".join(details)
    if remaining:
        return Result.DEFERRED, deleted, "。".join(details)
    logger.info("%s: 期限切れのセッション%d件を削除した", _TAG, deleted)
    return Result.COMPLETED, deleted, ""


def maintain() -> None:
    lock_path = _lock_path()
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with filelock.FileLock(str(lock_path), timeout=0, preserve_lock_file=True):
            try:
                result, deleted, detail = delete_expired()
            except Exception as error:  # noqa: BLE001 -- 無端末の子プロセスの診断を次の更新へ届ける。
                logger.exception("%s: 想定外の例外が発生した", _TAG)
                result, deleted, detail = Result.FAILED, 0, f"想定外の例外: {error!r}"
            _write_record(result, deleted, detail)
    except filelock.Timeout:
        logger.info("%s: 前回の削除が実行中のため、その完了を待たずに終了する", _TAG)
    except OSError as error:
        logger.exception("%s: 排他に失敗した", _TAG)
        _write_record(Result.FAILED, 0, str(error))


def _write_record(result: Result, deleted: int, detail: str) -> None:
    now = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    record = _Record(result, now, deleted, detail)
    if not common.atomic_write_json(record_path(), dataclasses.asdict(record), tag=_TAG):
        logger.error("%s: 結果を記録できません: %s", _TAG, record_path())


def _read_record() -> _Record | None:
    try:
        data = json.loads(record_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if not isinstance(data, dict) or set(data) != {field.name for field in dataclasses.fields(_Record)}:
        raise ValueError("記録の項目が想定と異なります")
    deleted = data["deleted"]
    if not isinstance(deleted, int) or isinstance(deleted, bool) or deleted < 0:
        raise ValueError("記録の削除件数が0以上の整数ではありません")
    if not isinstance(data["finished_at"], str) or not isinstance(data["detail"], str):
        raise ValueError("記録の完了時刻か詳細が文字列ではありません")
    return _Record(Result(data["result"]), data["finished_at"], deleted, data["detail"])


def run() -> post_apply_outcome.PostApplyOutcome:
    notices: list[post_apply_outcome.PostApplyNotice] = []
    try:
        record = _read_record()
    except (OSError, ValueError) as error:
        record = None
        notices.append(
            post_apply_outcome.PostApplyNotice(f"{_TAG}: 前回の削除の結果を読めません: {error}。", log=record_path())
        )
    if record is not None and record.result is not Result.FAILED:
        detail = f"、{record.detail}" if record.detail else ""
        logger.info(
            "%s: 前回の削除の結果: %s（%s）、%d件削除%s", _TAG, record.result, record.finished_at, record.deleted, detail
        )
    if record is not None and record.result is Result.FAILED:
        notices.append(
            post_apply_outcome.PostApplyNotice(
                f"{_TAG}: 前回の古いセッションの削除で失敗があった（{record.finished_at}）: {record.detail}。"
                "次回の更新で再試行します。続く場合は表示されたセッションをcodex deleteで削除してください。",
                log=update_log.LOG_PATH,
            )
        )
    if record is not None and record.result is Result.COMPLETED and post_apply_cache.recent_automatic_prune(record.finished_at):
        return post_apply_outcome.PostApplyOutcome()
    if codex_runtime.find_runtime_launcher() is None:
        return post_apply_outcome.PostApplyOutcome(notices=tuple(notices))
    try:
        prune_installation.start_detached_post_apply(INTERNAL_OPTION)
    except OSError as error:
        return post_apply_outcome.PostApplyOutcome(
            notices=tuple(notices),
            failure=f"{_TAG}: 古いセッションを削除する独立プロセスを起動できません: {error}",
            next_action="診断を確認し、update-dotfilesを再実行してください。",
        )
    logger.info("%s: 古いセッションの削除を独立プロセスで開始した", _TAG)
    return post_apply_outcome.PostApplyOutcome(notices=tuple(notices))
