"""`update-dotfiles`の同期結果を構造化したJSONとして記録する。

`update-dotfiles`の失敗内容を、次に起動するコーディングエージェントが読んで
続行と中断を判定できる形で残す。書き手は`libexec/update_dotfiles.py`と
`pytools/post_apply.py`の2つであり、後者は`chezmoi apply`段の内側で動く。
両者は`libexec/update_dotfiles.py`が取得するプロセス間排他ロックの内側で
直列に動作するため、同時書き込みは起きない。

`libexec/update_dotfiles.py`はPEP 723スクリプトとして`--no-project`で起動され、
リポジトリ直下を`sys.path`へ加えて`pytools._internal`から本モジュールを読み込む。
そのスクリプトの依存（`filelock`・`platformdirs`・`psutil`）だけで動くよう、本モジュールでは標準ライブラリ、`platformdirs`、標準ライブラリだけで動くリポジトリ内の診断抜粋を使う。
"""

import contextlib
import datetime
import json
import os
import pathlib
import tempfile
from typing import Literal, TypedDict

import platformdirs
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
    """保存済みの記録を読む。旧形式や壊れた記録も読むため、外部の入力として項目を固定しない。  pyfltr: allow-comment"""
    try:
        loaded = json.loads(REPORT_PATH.read_text(encoding="utf-8"))
    except OSError, ValueError:
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _write(payload: dict[str, object]) -> None:
    """記録を置き換える。書き込めない環境でも呼び出し元の処理は継続させる。

    読み手が途中状態のJSONを受け取らないよう、同じディレクトリへ書いてから置き換える。
    """
    temporary_path: pathlib.Path | None = None
    try:
        REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=REPORT_PATH.parent,
            prefix=f"{REPORT_PATH.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            temporary_path = pathlib.Path(handle.name)
        os.replace(temporary_path, REPORT_PATH)
    except OSError:
        if temporary_path is not None:
            with contextlib.suppress(OSError):
                temporary_path.unlink(missing_ok=True)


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
    """post-apply段の結果を記録する。

    `chezmoi apply`を単独で実行した場合は`update-dotfiles`の記録がないため、
    post-apply段の結果だけを持つ記録を新規に書く。書式のバージョンと実行識別子は、
    消費側が記録の形式と出所を判定するために併せて書く。
    """
    current = read()
    payload = current if current.get("run_id") == run_id else {"schema": SCHEMA, "run_id": run_id}
    payload["post_apply"] = post_apply
    _write(payload)
