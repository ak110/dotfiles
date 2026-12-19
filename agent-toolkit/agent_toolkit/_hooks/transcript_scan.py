"""Stop系の判定とPreToolUse・PostToolUseが共有する、transcriptのエントリの取得と走査。

判定用の記録全体は`agent_toolkit._common.transcript`が読み、本モジュールは同じhookプロセスでの解析結果の再利用、
Stop時の書き込み完了の待機、走査範囲（sidechainの扱い）とtool_use・tool_resultの取り出しを担う。

pyfltr: allow-comment
"""

import contextlib
import contextvars
import dataclasses
import functools
import json
import pathlib
lazy import collections.abc
lazy import os
lazy import time

lazy from agent_toolkit._common import transcript as _transcript
lazy from agent_toolkit._common.correction_evidence import latest_turn

# 同一hookプロセスで複数判定モジュールが同じtranscriptの解析済みエントリを再利用するためのキャッシュ。
# 1エントリー限定（`background_tasks._PENDING_ASYNC_WORK_CACHE`と同じ方式）。`transcript_path`のみをキーとし、
# フラッシュ待機（`wait_for_end_turn`）と解析（`_transcript.read_transcript_entries`）の両方を1回に集約する。
_TRANSCRIPT_ENTRIES_CACHE: dict[str, list[dict]] = {}

# 末尾到着待ちが変更の検出に読む末尾の長さ。Claude Codeは記録へ追記するため、同サイズの更新は末尾に現れる。
_TAIL_BYTES = 65536


@dataclasses.dataclass
class _StopTranscript:
    path: str

    @functools.cached_property
    def correction_turn(self) -> tuple[str, list[dict], str | None] | None:
        return latest_turn(self.path)

    @functools.cached_property
    def snapshot(self) -> _transcript.TranscriptSnapshot | None:
        return _waited_snapshot(self.path)


_STOP_TRANSCRIPT: contextvars.ContextVar[_StopTranscript | None] = contextvars.ContextVar("stop_transcript", default=None)


@contextlib.contextmanager
def stop_transcript_scope(path: object) -> collections.abc.Generator[None]:
    token = _STOP_TRANSCRIPT.set(_StopTranscript(path) if isinstance(path, str) and path else None)
    try:
        yield
    finally:
        _STOP_TRANSCRIPT.reset(token)


def read_correction_turn(path: str) -> tuple[str, list[dict], str | None] | None:
    scope = _STOP_TRANSCRIPT.get()
    if scope is not None and scope.path == path:
        return scope.correction_turn
    return latest_turn(path)


def read_stop_transcript(path: str) -> _transcript.TranscriptSnapshot | None:
    scope = _STOP_TRANSCRIPT.get()
    if scope is not None and scope.path == path:
        return scope.snapshot
    return _transcript.read_transcript_snapshot(path)


def read_stop_entries(path: str) -> list[dict]:
    snapshot = read_stop_transcript(path)
    return [] if snapshot is None else list(snapshot.entries_by_line.values())


def read_transcript_entries_cached(transcript_path: str) -> list[dict]:
    """transcriptのフラッシュ待機と解析を同一プロセス内で1回に集約して返す。  pyfltr: allow-comment

    `is_pending_async_work`と他の判定モジュール（`user_response_advisor`等）が
    同じStop入力のtranscriptを走査する際、`wait_for_end_turn`によるポーリングと
    `_transcript.read_transcript_entries`によるJSONL解析の重複実行を避ける。
    同一`transcript_path`への2回目以降の呼び出しは、直前の解析結果をそのまま返す。
    `transcript_path`が変わった場合はキャッシュを入れ替える。
    """
    scope = _STOP_TRANSCRIPT.get()
    if scope is not None and scope.path == transcript_path:
        return read_stop_entries(transcript_path)
    if transcript_path in _TRANSCRIPT_ENTRIES_CACHE:
        return _TRANSCRIPT_ENTRIES_CACHE[transcript_path]
    snapshot = _waited_snapshot(transcript_path)
    entries = [] if snapshot is None else list(snapshot.entries_by_line.values())
    _TRANSCRIPT_ENTRIES_CACHE.clear()
    _TRANSCRIPT_ENTRIES_CACHE[transcript_path] = entries
    return entries


def _waited_snapshot(path: str) -> _transcript.TranscriptSnapshot | None:
    snapshot = wait_for_end_turn(path)
    return snapshot if snapshot is not None else _transcript.read_transcript_snapshot(path)


def _signature_metadata(metadata: os.stat_result) -> tuple[int, int, int, int, int]:
    return metadata.st_dev, metadata.st_ino, metadata.st_size, metadata.st_mtime_ns, metadata.st_ctime_ns


def _transcript_signature(path: str) -> tuple[tuple[int, int, int, int, int], bytes] | None:
    expected = _signature_metadata(os.stat(path))
    try:
        with pathlib.Path(path).open("rb") as stream:
            metadata = os.fstat(stream.fileno())
            before = _signature_metadata(metadata)
            if expected != before:
                return None
            size = min(metadata.st_size, _TAIL_BYTES)
            stream.seek(metadata.st_size - size)
            tail = stream.read(size)
            if len(tail) == size and before == _signature_metadata(os.fstat(stream.fileno())) == _signature_metadata(
                os.stat(path)
            ):
                return before, tail
    except OSError, ValueError:
        return None
    return None


def wait_for_end_turn(transcript_path: str, *, timeout: float = 0.3) -> _transcript.TranscriptSnapshot | None:
    """Stop hook起動とClaude Code側transcriptフラッシュとのレース状態に対処する。

    Claude Codeはassistant最終メッセージのtranscript書き込みとStop hook起動が
    並行することがあり、hookが読んだ時点で最終assistantエントリが未到着の場合がある。
    末尾走査で最新assistantエントリ（非sidechain）の`stop_reason`が`end_turn`であれば
    フラッシュ完了とみなして即時戻る。未到着なら短時間ポーリングし、`timeout`経過で終了する。終了時に比較した最新の解析結果を返す。
    1回の呼び出しの中では記録のファイル識別、サイズ、更新時刻と末尾`_TAIL_BYTES`バイトの内容を観測し、
    前回のpollから変わっていない間は全量の読取・デコード・行分割を省いて直前の判定（未到着）を使い続ける。
    追記、置換と縮小はファイルの観測値で、更新時刻の分解能の内側で起きた同サイズの更新は末尾の内容で検出する。

    pyfltr: allow-comment
    """
    deadline = time.monotonic() + timeout
    poll = 0.05
    observed: tuple[tuple[int, int, int, int, int], bytes] | None = None
    snapshot: _transcript.TranscriptSnapshot | None = None
    while True:
        try:
            signature = _transcript_signature(transcript_path)
        except OSError, ValueError:
            return None
        if signature is None or signature != observed:
            observed = signature
            snapshot = _transcript.read_transcript_snapshot(transcript_path)
            if snapshot is None:
                return None
            if _latest_assistant_ended(snapshot.lines):
                break
        if time.monotonic() >= deadline:
            break
        time.sleep(poll)
    with contextlib.suppress(OSError, ValueError):
        final_signature = _transcript_signature(transcript_path)
        if final_signature is not None and final_signature == observed:
            return snapshot
    return None


def _latest_assistant_ended(lines: list[str]) -> bool:
    for line in reversed(lines):
        try:
            entry = json.loads(line)
        except json.JSONDecodeError, ValueError:
            continue
        if not isinstance(entry, dict) or entry.get("type") != "assistant" or entry.get("isSidechain"):
            continue
        message = entry.get("message")

        return isinstance(message, dict) and message.get("stop_reason") == "end_turn"
    return False


def entry_in_scan_scope(entry: dict, *, include_sidechain: bool) -> bool:
    return include_sidechain or entry.get("isSidechain") is not True


def iter_assistant_blocks(entries: list[dict], *, include_sidechain: bool = False) -> collections.abc.Iterator[dict]:
    for entry in entries:
        if entry.get("type") != "assistant" or not entry_in_scan_scope(entry, include_sidechain=include_sidechain):
            continue
        message = entry.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            continue
        yield from (block for block in content if isinstance(block, dict))


def last_tool_use_block(entries: list[dict]) -> dict | None:
    """最新assistantメッセージ内で最後に現れたtool_useブロックを返す。

    最初に得た（最新の）メッセージのtool_useのみ対象とし、ターン内で最後に出現したtool_useを使う。
    メッセージをまたいで探さない。tool_useが存在しない場合は`None`を返す。
    """
    for entry in reversed(entries):
        if entry.get("type") != "assistant" or entry.get("isSidechain"):
            continue
        message = entry.get("message")
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if not isinstance(content, list):
            continue
        return next(
            (block for block in reversed(content) if isinstance(block, dict) and block.get("type") == "tool_use"),
            None,
        )
    return None


def tool_result_text_blocks(content: object) -> list[str]:
    if isinstance(content, str):
        return [content]
    if not isinstance(content, list):
        return []
    return [block["text"] for block in content if isinstance(block, dict) and isinstance(block.get("text"), str)]


def extract_tool_result_id(message: dict) -> str | None:
    """userメッセージの`content`配列内の`tool_result`ブロックから`tool_use_id`を抽出する。"""
    content = message.get("content")
    if not isinstance(content, list):
        return None
    for block in content:
        if not isinstance(block, dict):
            continue
        if block.get("type") != "tool_result":
            continue
        tool_use_id = block.get("tool_use_id")
        if isinstance(tool_use_id, str):
            return tool_use_id
    return None
