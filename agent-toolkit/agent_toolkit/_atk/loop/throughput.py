from __future__ import annotations

import io
import pathlib
import subprocess
from collections.abc import Mapping
from typing import Any, NamedTuple, NotRequired, TypedDict

from agent_toolkit._atk.wi import bundle_origins
from agent_toolkit._atk.wi import frontmatter as wi_frontmatter
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.wi_layout import DATED_NAME
from agent_toolkit._git import command as git

INTERVAL = 1800
WINDOW = 10800


class ThroughputWindow(TypedDict):
    adopted: int | None
    adopted_regular: int | None
    """`adopted`のうち、1件の仕事と数える件数。項目名は、バージョンの違うホストとも読み合うため変えない。
    pyfltr: allow-comment(判断の理由)
    """
    kinds: dict[str, int] | None


class Throughput(TypedDict):
    windows: list[ThroughputWindow]
    ready: NotRequired[int]


def _git_read(notes: pathlib.Path, args: list[str], *, request: bytes | None = None) -> bytes | None:
    try:
        result = git.run(
            args,
            cwd=notes,
            capture_output=True,
            input=request,
            timeout=5,
            env=git.repository_environment(GIT_NO_LAZY_FETCH="1"),
            recover_stale_lock=False,
        )
    except OSError, subprocess.SubprocessError:
        return None
    return result.stdout if not result.returncode else None


class History(NamedTuple):
    added: dict[str, int]
    adopted: dict[str, int]
    uncounted: frozenset[str] = frozenset()
    kinds: dict[str, str | None] = {}


def _history_blobs(notes: pathlib.Path, oids: set[bytes]) -> dict[bytes, str] | None:
    if not oids:
        return {}
    raw = _git_read(notes, ["cat-file", "--batch"], request=b"\n".join(sorted(oids)) + b"\n")
    if raw is None or len(raw) > 4 * 1024 * 1024:
        return None
    stream = io.BytesIO(raw)
    matched = {}
    for _ in oids:
        header = stream.readline().split()
        if len(header) != 3 or header[0] not in oids or header[1] != b"blob" or not header[2].isdigit():
            return None
        blob = stream.read(int(header[2]))
        if stream.read(1) != b"\n":
            return None
        try:
            text = blob.decode("utf-8")
        except UnicodeError:
            return None
        matched[header[0]] = text
    return matched if matched.keys() == oids else None


def read_history(notes: pathlib.Path, now: float, *, revision: str = "HEAD") -> History | None:
    args = ["log", f"--since=@{int(now - WINDOW)}", "--max-count=257", "--no-renames", "--diff-filter=AM"]
    args += ["--format=%x1e%ct%x00%s", "--raw", "--no-abbrev", "-z"]
    raw = _git_read(notes, [*args, revision, "--"])
    if raw is None or len(raw) > 512 * 1024 or raw.count(b"\x1e") > 256:
        return None
    added: dict[str, int] = {}
    changed: dict[str, int] = {}
    candidates: dict[str, bytes] = {}
    for block in raw.split(b"\x1e")[1:]:
        raw_stamp, _, rest = block.partition(b"\0")
        title, _, paths = rest.partition(b"\0")
        fields = paths.strip(b"\n\0").split(b"\0") if paths.strip(b"\n\0") else []
        if not raw_stamp.isdigit() or len(fields) % 2:
            return None
        stamp = int(raw_stamp)
        if stamp > now:
            continue
        for change, raw in zip(fields[::2], fields[1::2], strict=True):
            path = pathlib.PurePosixPath(raw.decode("utf-8", errors="surrogateescape"))
            if not DATED_NAME.fullmatch(path.name):
                continue
            parts = change.split()
            if len(parts) != 5 or parts[4] not in {b"A", b"M"}:
                return None
            if parts[4] == b"A":
                added[path.name] = min(stamp, added.get(path.name, stamp))
            if title.startswith(b"chore: process ") and title.endswith(b" (adopted)") and stamp > changed.get(path.name, -1):
                changed[path.name] = stamp
                candidates[path.name] = parts[3]
    uncounted: frozenset[str] = frozenset()
    kinds: dict[str, str | None] = {}
    if candidates:
        blobs = _history_blobs(notes, set(candidates.values()))
        if blobs is None:
            return None
        adoptions: dict[str, dict[str, Any]] = {}
        for name, oid in candidates.items():
            parsed = wi_frontmatter.parse_frontmatter(blobs[oid])
            if parsed is None:
                return None
            metadata = parsed[0]
            if metadata.get("type") != "awi" or metadata.get("state") != "adopted":
                del changed[name]
                continue
            kinds[name] = kind if isinstance(kind := metadata.get("kind"), str) else None
            adoptions[name] = metadata
        try:
            origins = bundle_origins.read(notes, adoptions)
        except OSError, subprocess.SubprocessError, ValueError, ActionableError:
            return None
        uncounted = frozenset(adoptions.keys() - wi_frontmatter.counted_adoptions(adoptions, origins))
    return History(added, changed, uncounted, kinds)


KIND_LABELS = {"feature": "要望", "bug": "不具合"}
UNKNOWN_KIND = "種別なし"


def measure(history: History | None, now: float) -> Throughput:
    if history is None:
        return {"windows": [{"adopted": None, "adopted_regular": None, "kinds": None} for _ in (INTERVAL, WINDOW)]}
    windows: list[ThroughputWindow] = []
    for window in (INTERVAL, WINDOW):
        names = [name for name, stamp in history.adopted.items() if now - window < stamp <= now]
        regular = [name for name in names if name not in history.uncounted]
        labels = [KIND_LABELS.get(history.kinds.get(name) or "", UNKNOWN_KIND) for name in regular]
        kinds = {label: labels.count(label) for label in (*KIND_LABELS.values(), UNKNOWN_KIND)}
        windows.append({"adopted": len(names), "adopted_regular": len(regular), "kinds": kinds})
    return {"windows": windows}


def kinds_text(kinds: Mapping[str, int] | None) -> str:
    return "内訳は未確認" if kinds is None else "・".join(f"{label}{count}" for label, count in kinds.items())


def throughput(notes: pathlib.Path, now: float) -> Throughput:
    return measure(read_history(notes, now), now)
