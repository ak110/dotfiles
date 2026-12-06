"""WI一括取り込み（`batch`）の試験が共有する取り込み先と入力の準備。 pyfltr: allow-comment"""

import argparse
import contextlib
import datetime
import pathlib
from collections.abc import Generator

import pytest

from agent_toolkit._atk.wi import filenames as _wi_filenames
from agent_toolkit._atk.wi import sync as _wi_sync

FIXED_DT = datetime.datetime(2024, 1, 15, 10, 30, 0)
FIXED_TIMESTAMP = FIXED_DT.strftime("%Y%m%d-%H%M%S")
EXISTING_TEXT = "---\nstate: inbox\ntarget_repo: github.com/example/other\ntype: awi\n---\n\n既存\n"


def setup_notes(tmp_path: pathlib.Path, name: str = "private-notes") -> pathlib.Path:
    notes = tmp_path / name
    (notes / "2024" / "01").mkdir(parents=True)
    return notes


def patch_repo_operations(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """ロック・remote同期・commitを差し替え、commitメッセージ列を返す。"""
    messages: list[str] = []

    @contextlib.contextmanager
    def lock(*_args: object, **_kwargs: object) -> Generator[None]:
        yield

    monkeypatch.setattr(_wi_sync, "repo_lock", lock)
    monkeypatch.setattr(_wi_sync, "pull", lambda _path: None)
    monkeypatch.setattr(_wi_sync, "commit_and_push", lambda _path, message, _rel, **_kwargs: messages.append(message))
    return messages


def assume_case_insensitive(monkeypatch: pytest.MonkeyPatch) -> None:
    """取り込み先が大文字小文字を区別しないファイルシステムである状況を再現する。

    Linuxの一時ディレクトリでは実際に区別しないファイルシステムを用意できないため、
    実際の判定結果だけを差し替える。プローブ処理そのものは`filenames_test`の該当テストと
    差し替えを行わない他のテストが実際の呼び出しを通して検証する。
    """
    monkeypatch.setattr(_wi_filenames, "is_case_sensitive", lambda _directory: False)


def entry_text(name: str, *, target_repo: str = "github.com/example/foo", body: str = "本文") -> str:
    return f"### {name} [inbox]\n---\ntarget_repo: {target_repo}\ntype: awi\nstate: inbox\n---\n\n{body}\n\n"


def batch_args(tmp_path: pathlib.Path, text: str) -> argparse.Namespace:
    body_path = tmp_path / "batch.md"
    body_path.write_text(text, encoding="utf-8")
    return argparse.Namespace(body_file=[str(body_path)])
