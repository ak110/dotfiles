from __future__ import annotations

import fnmatch
import io
import os
import pathlib
import re
import subprocess
from collections.abc import Iterator

from agent_toolkit._atk.wi.constants import WI_STATES, normalized_wi_type
from agent_toolkit._atk.wi.entries import EntryRecord
from agent_toolkit._atk.wi.entry_text import EntryText
from agent_toolkit._atk.wi.formatters import parse_target_repo
from agent_toolkit._atk.wi.layout import entry_state_from_metadata
from agent_toolkit._common.wi_layout import DATED_NAME
from agent_toolkit._git import command as git


def _run(notes: pathlib.Path, args: list[str], *, request: bytes | None = None) -> bytes:
    return git.run(
        ["--no-replace-objects", *args],
        cwd=notes,
        capture_output=True,
        input=request,
        check=True,
        env={**os.environ, "GIT_NO_LAZY_FETCH": "1"},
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


def _read_entries(notes: pathlib.Path, revision: str) -> Iterator[EntryRecord]:
    objects = tuple(_entry_objects(notes, revision))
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


def matches_processing_claim(notes: pathlib.Path, path: pathlib.Path, text: str, revision: str, expected: str) -> bool:
    frontmatter, boundary, _ = text.removeprefix("---\n").partition("\n---\n")
    if not text.startswith("---\n") or not boundary:
        return False
    lines = [number for number, line in enumerate(frontmatter.split("\n"), 2) if line.rstrip() == "state: processing"]
    if len(lines) != 1:
        return False
    number = lines[0]
    try:
        # 本文だけの編集を除き、現在のprocessingを成立させたcommitを解決済みのコミットからたどる。  # pyfltr: allow-comment
        blamed = _run(
            notes,
            [
                "blame",
                "--first-parent",
                "--ignore-revs-file",
                "",
                "--line-porcelain",
                "-L",
                f"{number},{number}",
                revision,
                "--",
                path.relative_to(notes).as_posix(),
            ],
        )
        origin = blamed.partition(b" ")[0]
        if not re.fullmatch(rb"[0-9a-f]{40}(?:[0-9a-f]{24})?", origin):
            return False
        claim = (
            _run(notes, ["show", "-s", "--format=%(trailers:key=WI-Claim,valueonly)", origin.decode("ascii"), "--"])
            .decode("ascii")
            .strip()
        )
    except OSError, ValueError, subprocess.SubprocessError:
        return False
    return claim == expected
