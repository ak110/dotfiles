"""ロックを待ち切れなかった時などの、ロックの外で終わる更新は、`write_finish`がほかの更新の実行中の記録を残すことで、動
いている側の結果を消さない。
`libexec/update_dotfiles.py`はPEP 723スクリプトとして`--no-project`で起動され、リポジトリ直下を`sys.path`へ加えて
`pytools._internal`から本モジュールを読み込む。
そのスクリプトの依存（`filelock`・`platformdirs`・`psutil`）だけで動くよう、本モジュールでは標準ライブラリ、
`platformdirs`、標準ライブラリだけで動くリポジトリ内の診断抜粋を使う。 pyfltr: allow-comment(判断の理由)
"""

import contextlib
import datetime
import json
import pathlib
from typing import Literal, TypedDict

import platformdirs
from agent_toolkit._common import json_file
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.diagnostic_redaction import diagnostic_excerpt

SCHEMA = 1
REPORT_PATH = pathlib.Path(platformdirs.user_state_dir("agent-toolkit", appauthor=False)) / "sync-report.json"
STDERR_TAIL_MAX_LINES = 20
STDERR_TAIL_MAX_CHARS = 2000

SyncStatus = Literal["running", "succeeded", "failed"]


class FailedStep(TypedDict):
    name: str
    reason: str | None
    detail: str | None


class PostApplyReport(TypedDict):
    updated: int
    skipped: int
    failed: int
    failed_steps: list[FailedStep]
    notices: list[str]


def now_text() -> str:
    return datetime.datetime.now().astimezone().isoformat()


def truncate_tail(text: str) -> str | None:
    return diagnostic_excerpt(text, tail_lines=STDERR_TAIL_MAX_LINES, tail_chars=STDERR_TAIL_MAX_CHARS) or None


def read() -> dict[str, object]:
    return json_file.read_object(REPORT_PATH) or {}


def _write(payload: dict[str, object]) -> None:
    with contextlib.suppress(OSError):
        atomic_write(REPORT_PATH, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def write_start(run_id: str, started_at: str) -> None:
    _write(
        {
            "schema": SCHEMA,
            "run_id": run_id,
            "started_at": started_at,
            "finished_at": None,
            "status": "running",
            "exit_code": None,
            "failed_stage": None,
            "stderr_tail": None,
            "post_apply": None,
        }
    )


def write_finish(
    run_id: str,
    *,
    status: SyncStatus,
    exit_code: int,
    failed_stage: str | None,
    stderr_tail: str | None,
    finished_at: str,
    warnings: list[str] | None = None,
) -> None:
    current = read()
    if current.get("run_id") != run_id and current.get("status") == "running":
        return
    payload = current if current.get("run_id") == run_id else {"schema": SCHEMA, "run_id": run_id, "post_apply": None}
    payload.update(
        {
            "status": status,
            "exit_code": exit_code,
            "failed_stage": failed_stage,
            "stderr_tail": truncate_tail(stderr_tail) if stderr_tail else None,
            "finished_at": finished_at,
        }
    )
    if warnings:
        payload["warnings"] = warnings
    else:
        payload.pop("warnings", None)
    payload.setdefault("started_at", finished_at)
    _write(payload)


def write_post_apply(run_id: str, post_apply: PostApplyReport) -> None:
    current = read()
    payload = current if current.get("run_id") == run_id else {"schema": SCHEMA, "run_id": run_id}
    payload["post_apply"] = post_apply
    _write(payload)
