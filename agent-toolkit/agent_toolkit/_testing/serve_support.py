import contextlib
import json
import pathlib
import re
import socket
import subprocess
import threading
import types
import typing

import pytest
import quart
import quart.testing.app

from agent_toolkit._atk import serve_config as config
from agent_toolkit._atk.serve import app as serve_app
from agent_toolkit._atk.serve import cli as serve
from agent_toolkit._atk.serve import plans as serve_plans
from agent_toolkit._atk.serve import sessions as serve_sessions
from agent_toolkit._atk.serve import state, wi_operations
from agent_toolkit._atk.wi import sync as _wi_sync
from agent_toolkit._testing import isolation, wi_entry_files

_MODULE_IMPORT_RE = re.compile(r"^import\s*\{[^}]*\}\s*from\s*\"[^\"]+\";\n", re.MULTILINE)
_MODULE_EXPORT_RE = re.compile(r"^export (?=(?:async )?function |const |let |class )", re.MULTILINE)


def _module_body(source: str) -> str:
    body = _MODULE_IMPORT_RE.sub("", source)
    assert not re.search(r"^import ", body, re.MULTILINE), "解釈できないインポート文が残っている"
    return _MODULE_EXPORT_RE.sub("", body)


def run_node(script: str) -> dict[str, typing.Any]:
    completed = subprocess.run(
        ["node", "--input-type=commonjs"],
        input=script,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        check=False,
        env=isolation.build_host_environ(),
    )
    assert completed.returncode == 0, completed.stderr
    return json.loads(completed.stdout)


def serving(app: quart.Quart) -> contextlib.AbstractAsyncContextManager[quart.testing.app.TestApp]:
    """`app.test_app()`は起動と終了の待ちの上限が6秒で、負荷下ではファイル監視などの起動がこれを超える。
    pyfltr: allow-comment(外部制約)
    """
    served = quart.testing.app.TestApp(app, startup_timeout=_SERVING_TIMEOUT, shutdown_timeout=_SERVING_TIMEOUT)
    return typing.cast(contextlib.AbstractAsyncContextManager[quart.testing.app.TestApp], served)


_SERVING_TIMEOUT = 3600


class _FakeTimer(threading.Timer):
    def __init__(self, interval: float, function: typing.Callable[..., None], args: tuple[typing.Any, ...] = ()) -> None:
        super().__init__(interval, function, args)
        self.cancelled = False

    def start(self) -> None:
        pass

    def cancel(self) -> None:
        self.cancelled = True


UNANSWERED_UWI_TEXT = (
    "---\nstate: inbox\ntype: uwi\ntarget_repo: example/repo\n---\n\n## 質問\n\n質問？\n\n## 回答\n\n"
    "<!-- ユーザーはこの行以降に回答を追記する -->\n"
)

AWI_TEXT = "---\nstate: inbox\ntype: awi\ntarget_repo: example/repo\n---\n\n本文\n"


def make_inbox_and_processing(private_notes: pathlib.Path, *, legacy_layout: bool = False) -> tuple[pathlib.Path, pathlib.Path]:
    inbox = wi_entry_files.entry_path(private_notes, "entry.md", legacy_layout=legacy_layout).parent
    processing = wi_entry_files.entry_path(private_notes, "entry.md", state="processing", legacy_layout=legacy_layout).parent
    return inbox, processing


def _three_screen_app(tmp_path: pathlib.Path) -> typing.Any:
    return serve_app.create_app(
        tmp_path,
        config.ServeConfig("127.0.0.1", 28766),
        state.ServeState(tmp_path),
        plans_context=serve_plans.create_context(root=tmp_path / "plans", hostname="local-host"),
        sessions_context=serve_sessions.create_context(
            hostname="local-host",
            claude_home=tmp_path / "claude",
            codex_home=tmp_path / "codex",
        ),
    )


class _BlockingSync:
    def __init__(self) -> None:
        self.started = threading.Event()
        self.release = threading.Event()
        self.calls = 0

    def __call__(self, *_args: object, **_kwargs: object) -> bool:
        self.calls += 1
        self.started.set()
        self.release.wait()
        return True


def _sync_app(tmp_path: pathlib.Path, operations: wi_operations.Operations) -> typing.Any:
    return serve_app.create_app(
        tmp_path,
        config.ServeConfig("127.0.0.1", 28766),
        state.ServeState(tmp_path),
        operations=operations,
    )


def _write_detail_entry(tmp_path: pathlib.Path, text: str, *, legacy_layout: bool = False) -> None:
    path = wi_entry_files.entry_path(tmp_path, "entry.md", legacy_layout=legacy_layout)
    path.write_text(text, encoding="utf-8")


def _stub_state(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    stopped: list[str],
) -> None:
    current = state.ServeState(tmp_path)
    monkeypatch.setattr(current, "_start_observer", lambda: None)
    monkeypatch.setattr(current, "stop", lambda: stopped.append("stop"))
    monkeypatch.setattr(serve, "_atk_serve_state", types.SimpleNamespace(ServeState=lambda root: current))


def _write_repo_entry(
    root: pathlib.Path, state_name: str, filename: str, target_repo: str, *, legacy_layout: bool = False
) -> None:
    path = wi_entry_files.entry_path(root, filename, state=state_name, legacy_layout=legacy_layout)
    state_line = "" if legacy_layout else f"state: {state_name}\n"
    path.write_text(
        f"---\n{state_line}target_repo: {target_repo}\ntype: awi\n---\n\n本文\n",
        encoding="utf-8",
    )


_BATCH_TEXT = (
    "# awi\n## target_repo: github.com/example/foo\n"
    "### keep.md [inbox]\n---\nstate: inbox\ntarget_repo: github.com/example/foo\ntype: awi\n---\n\n取り込む本文\n\n"
)


def _patch_batch_repo_operations(monkeypatch: pytest.MonkeyPatch) -> None:
    @contextlib.contextmanager
    def lock(_path: pathlib.Path, **_kwargs: object) -> typing.Generator[None]:
        yield

    monkeypatch.setattr(_wi_sync, "repo_lock", lock)
    monkeypatch.setattr(_wi_sync, "pull", lambda _path: None)
    monkeypatch.setattr(_wi_sync, "commit_and_push", lambda *_args, **_kwargs: None)


def _session_review_awi(
    body: str,
    *,
    entry_type: str = "awi",
    source: str | None = "session-review",
) -> str:
    source_line = f"source: {source}\n" if source is not None else ""
    return f"---\nstate: inbox\ntype: {entry_type}\ntarget_repo: example/repo\n{source_line}---\n\n{body}"


def _disable_wi_git(monkeypatch: pytest.MonkeyPatch) -> None:
    @contextlib.contextmanager
    def lock(_path: pathlib.Path, **_kwargs: object) -> typing.Generator[None]:
        yield

    monkeypatch.setattr(_wi_sync, "repo_lock", lock)
    monkeypatch.setattr(_wi_sync, "pull", lambda _path: None)
    monkeypatch.setattr(_wi_sync, "commit_and_push", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(_wi_sync, "push_pending_commits", lambda _path: None)


def _failed_ssh(returncode: int, stderr: bytes) -> typing.Callable[..., typing.Awaitable[tuple[int, bytes, bytes]]]:

    async def run(cmd: list[str], timeout: float) -> tuple[int, bytes, bytes]:
        del cmd, timeout
        return returncode, b"", stderr

    return run


@contextlib.contextmanager
def _held_port() -> typing.Generator[tuple[socket.socket, int]]:
    """ポート0でbindしたソケットを試験の間保持し、ソケットと割り当てられたポートを返す。
    空きポートを調べて手放してからbindすると、その間に並列の他の試験が同じポートを取り、bindが失敗する。
    pyfltr: allow-comment(判断の理由)
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as held:
        held.bind(("127.0.0.1", 0))
        yield held, int(held.getsockname()[1])


def _bind_target(held: socket.socket) -> str:
    """hypercornは渡した記述子を閉じるため、起動ごとに複製を渡す。 pyfltr: allow-comment(外部制約)"""
    return f"fd://{held.dup().detach()}"
