"""利用上限の再開要求と従来の保存先に残る圧縮の判定記録がFunction hooksの既存保持期限に従うことを確認する。"""

import os
import pathlib
import time

import pytest

from agent_toolkit._atk import agents_exit_session
from agent_toolkit._common import function_hook_requests


@pytest.mark.parametrize(
    "kind",
    [
        "rate-limit",
        "server-error",
        "rate-limit.scoped",
        "server-error.scoped",
        "compaction",
        "restart",
        "ui-request",
        "ui-response",
    ],
)
def test_rate_limit_requests_keep_clear_and_expire(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, kind: function_hook_requests.RequestKind
) -> None:
    """通常終了で現行会話を保持し、clearと期限経過で対象だけを回収する。"""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    directory = tmp_path / "agent-toolkit-function-hooks"
    directory.mkdir()
    prefix, _, scope = kind.partition(".")
    suffix = ".prompt.txt" if scope else ".txt"
    current, expired, fresh = (
        tuple(function_hook_requests.request_path(name, kind, "0" * 32) for name in ("current", "expired", "fresh"))
        if kind.startswith("ui-")
        else tuple(directory / f"{prefix}-{name}{suffix}" for name in ("current", "expired", "fresh"))
    )
    for path in (current, expired, fresh):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("requested", encoding="utf-8")
    stamp = time.time() - 15 * 24 * 60 * 60
    for path in (current, expired):
        os.utime(path, (stamp, stamp))
    agents_exit_session.sweep_function_hook_files(keep_session_id="current")
    assert current.exists()
    assert fresh.exists()
    assert not expired.exists()
    agents_exit_session.sweep_function_hook_files(keep_session_id="current", clear=True)
    assert not current.exists()
    assert fresh.exists()


@pytest.mark.parametrize("clear", [False, True])
def test_sweep_continues_past_file_that_cannot_be_removed(monkeypatch: pytest.MonkeyPatch, clear: bool) -> None:
    # Windowsでは、別のプロセスが開いているファイルの削除が`PermissionError`になる。 pyfltr: allow-comment
    paths = [function_hook_requests.request_path("ended", "ui-request", digit * 32) for digit in "01"]
    paths[0].parent.mkdir(parents=True, exist_ok=True)
    stamp = time.time() - 15 * 24 * 60 * 60
    for path in paths:
        path.write_text("{}", encoding="utf-8")
        os.utime(path, (stamp, stamp))
    held = next(paths[0].parent.glob("ui-request-*.txt"))
    unlink = pathlib.Path.unlink

    def deny(path: pathlib.Path, missing_ok: bool = False) -> None:
        if path == held:
            raise PermissionError(13, "別のプロセスが使用中", str(path))
        unlink(path, missing_ok=missing_ok)

    with monkeypatch.context() as patch:
        patch.setattr(pathlib.Path, "unlink", deny)
        agents_exit_session.sweep_function_hook_files(keep_session_id="ended" if clear else "current", clear=clear)
    assert [path for path in paths if path.exists()] == [held]
    agents_exit_session.sweep_function_hook_files(keep_session_id="current")
    assert not held.exists()
