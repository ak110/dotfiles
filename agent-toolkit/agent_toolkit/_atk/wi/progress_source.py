from __future__ import annotations

import contextlib
import fnmatch
import io
import itertools
import json
import os
import pathlib
import subprocess
import typing
from collections.abc import Iterator, Sequence

from agent_toolkit._atk.wi.constants import (
    WI_PROCESSABLE_STATES,
    WI_STATE_ADOPTED,
    WI_STATE_REJECTED,
    WI_STATES,
    normalized_wi_type,
)
from agent_toolkit._atk.wi.entries import EntryRecord
from agent_toolkit._atk.wi.entry_text import EntryText, parse_frontmatter
from agent_toolkit._atk.wi.formatters import parse_target_repo
from agent_toolkit._atk.wi.layout import entry_state_from_metadata
from agent_toolkit._atk.wi.readiness import active_dependency_names
from agent_toolkit._common import state_paths
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.wi_layout import DATED_NAME
from agent_toolkit._git import command as git


def _run(notes: pathlib.Path, args: list[str], *, request: bytes | None = None) -> bytes:
    return git.run(
        ["--no-replace-objects", *args],
        cwd=notes,
        capture_output=True,
        input=request,
        check=True,
        env=git.repository_environment(GIT_NO_LAZY_FETCH="1"),
        recover_stale_lock=False,
    ).stdout


def _entry_objects(notes: pathlib.Path, revision: str) -> Iterator[tuple[pathlib.Path, bytes]]:
    seen: set[str] = set()
    records = _run(notes, ["ls-tree", "-r", "-z", revision]).split(b"\0")
    for record in records[:-1]:
        header, _, raw_name = record.partition(b"\t")
        # WIの配置に関係しないパスまでUTF-8と仮定しない。  # pyfltr: allow-comment
        filename = raw_name.decode("utf-8", errors="surrogateescape")
        path = pathlib.PurePosixPath(filename)
        if path.suffix != ".md":
            continue
        dated = len(path.parts) == 3 and fnmatch.fnmatchcase(filename, "[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md")
        if not dated and not (len(path.parts) == 2 and path.parent.name in WI_STATES):
            continue
        if path.name in seen or (
            dated and DATED_NAME.fullmatch(path.name) and filename[:7] != f"{path.name[:4]}/{path.name[4:6]}"
        ):
            raise ValueError(f"WIの配置が重複または不正: {path.name}")
        seen.add(path.name)
        mode, kind, oid = header.split()
        if mode not in {b"100644", b"100755"} or kind != b"blob":
            raise ValueError(f"WIが通常のファイルではない: {path.name}")
        yield notes / filename, oid


type _ClosedHeader = tuple[str, dict[str, typing.Any], str, str]
"""終了済みWIの、frontmatterの原文・解析結果・状態・種別。  pyfltr: allow-comment"""

_CLOSED_VERSION = 1
"""保存する形か、frontmatter・種別・状態の解析が変わったら上げる。  pyfltr: allow-comment"""

_READ_BATCH = 1000
_SAVE_THRESHOLD = 200
"""保存していない終了済みWIがこの件数に達したら書き直す。  pyfltr: allow-comment

終了のたびに全件を書き直さず、読み直す件数もこの値未満に収める。
"""


def _closed_headers_path() -> pathlib.Path:
    return state_paths.state_dir() / "wi-closed-headers.json"


def _load_closed_headers() -> dict[bytes, _ClosedHeader]:
    try:
        payload = json.loads(_closed_headers_path().read_text(encoding="utf-8"))
        if payload["version"] != _CLOSED_VERSION:
            return {}
        return {
            oid.encode("ascii"): (header, metadata, state, kind)
            for oid, (header, metadata, state, kind) in payload["headers"].items()
        }
    except OSError, ValueError, KeyError, TypeError, AttributeError:
        return {}


def _save_closed_headers(headers: dict[bytes, _ClosedHeader]) -> None:
    payload = {"version": _CLOSED_VERSION, "headers": {oid.decode("ascii"): header for oid, header in headers.items()}}
    # 保存できなくても、次の点検が読み直すだけで結果は変わらない。  # pyfltr: allow-comment
    with contextlib.suppress(OSError):
        atomic_write(_closed_headers_path(), json.dumps(payload, ensure_ascii=False, separators=(",", ":")))


def _closed_header(record: EntryRecord) -> _ClosedHeader | None:
    _, _, text, _, kind = record
    parsed = parse_frontmatter(text)
    if parsed is None or kind is None:
        return None
    metadata, body = parsed
    state = metadata.get("state")
    # 状態をディレクトリで表す旧配置は、同じ本文でもパスで状態が変わるため保存しない。  # pyfltr: allow-comment
    if state not in (WI_STATE_ADOPTED, WI_STATE_REJECTED):
        return None
    try:
        if json.loads(json.dumps(metadata, ensure_ascii=False)) != metadata:
            return None
    except TypeError, ValueError:
        return None
    return text[: len(text) - len(body)], metadata, state, kind


def _read_blobs(notes: pathlib.Path, objects: Sequence[tuple[pathlib.Path, bytes]]) -> Iterator[EntryRecord]:
    if not objects:
        return
    stream = io.BytesIO(_run(notes, ["cat-file", "--batch"], request=b"".join(oid + b"\n" for _, oid in objects)))
    for path, oid in objects:
        header = stream.readline().split()
        if len(header) != 3 or header[:2] != [oid, b"blob"]:
            raise ValueError(f"WIの本文を取得できない: {path.name}")
        size = int(header[2])
        raw = stream.read(size)
        if len(raw) != size or stream.read(1) != b"\n":
            raise ValueError(f"WIの本文が完全ではない: {path.name}")
        text = EntryText(raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n"))
        if text.parsed is None:
            yield path, parse_target_repo(text), text, "inbox", None
            continue
        metadata, _ = text.parsed
        kind = normalized_wi_type(metadata.get("type"))
        if kind is None:
            raise ValueError(f"WIの種別が不正: {path.name}")
        yield path, parse_target_repo(text), text, entry_state_from_metadata(path, metadata), kind


def _read_entries(notes: pathlib.Path, revision: str) -> Iterator[EntryRecord]:
    """全件を返す。本文を読むのは、未終了のWI・その依存先・まだ保存していない終了済みWIだけにする。  pyfltr: allow-comment

    それ以外の終了済みWIの本文は空で、frontmatterだけを持つ。
    終了済みWIは累積し続けるため、毎回全件を読むと、いつか時間の上限を超える。
    内容のOIDごとに保存するため、WIが書き換わっても古い値は使われない。
    """
    objects = tuple(_entry_objects(notes, revision))
    present = {oid for _, oid in objects}
    closed = {oid: header for oid, header in _load_closed_headers().items() if oid in present}
    unread = [item for item in objects if item[1] not in closed]
    records: dict[pathlib.Path, EntryRecord] = {}
    added: dict[bytes, _ClosedHeader] = {}
    try:
        for batch in itertools.batched(unread, _READ_BATCH, strict=False):
            for (path, oid), record in zip(batch, _read_blobs(notes, batch), strict=True):
                records[path] = record
                if (header := _closed_header(record)) is not None:
                    added[oid] = header
    finally:
        # 途中で時間切れになっても、読めた分を残して次の点検を先へ進める。  # pyfltr: allow-comment
        if len(added) >= _SAVE_THRESHOLD:
            _save_closed_headers(closed | added)
    dependencies = active_dependency_names(
        parsed[0]
        for _, _, text, state, _ in records.values()
        if state in WI_PROCESSABLE_STATES and (parsed := parse_frontmatter(text)) is not None
    )
    needed = [item for item in objects if item[1] in closed and item[0].name in dependencies]
    records.update((record[0], record) for record in _read_blobs(notes, needed))
    for path, oid in objects:
        if (record := records.get(path)) is not None:
            yield record
            continue
        text, metadata, state, kind = closed[oid]
        header = EntryText.from_parsed(text, (metadata, ""))
        yield path, parse_target_repo(header), header, state, kind


def _saved_branch(notes: pathlib.Path) -> str:
    try:
        return _run(notes, ["symbolic-ref", "--quiet", "HEAD"]).decode("utf-8").strip()
    except subprocess.CalledProcessError as error:
        if error.returncode != 1:
            raise
    # rebaseの途中のHEADは使わない。完了まで元のブランチがrebase直前のコミットを指す。  # pyfltr: allow-comment
    paths = _run(
        notes,
        ["rev-parse", "--path-format=absolute", "--git-path", "rebase-merge/head-name", "--git-path", "rebase-apply/head-name"],
    )
    for raw in paths.splitlines():
        try:
            branch = pathlib.Path(os.fsdecode(raw)).read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            continue
        if branch.startswith("refs/heads/"):
            return branch
    return _run(notes, ["symbolic-ref", "--quiet", "HEAD"]).decode("utf-8").strip()


def committed_entries(notes: pathlib.Path) -> tuple[str, tuple[EntryRecord, ...]]:
    with git.timeout_scope(5.0):
        root = pathlib.Path(os.fsdecode(_run(notes, ["rev-parse", "--show-toplevel"]).rstrip(b"\r\n")))
        if root.resolve() != notes.resolve():
            raise ValueError("private-notes自体がGit作業ツリーではない")
        # 同期で作業ツリーのHEADが動いても、先に特定したコミットを読む。  # pyfltr: allow-comment
        branch = _saved_branch(notes)
        revision = _run(notes, ["rev-parse", "--verify", f"{branch}^{{commit}}"]).decode("ascii").strip()
        return revision, tuple(_read_entries(notes, revision))
