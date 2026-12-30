import datetime
import io
import itertools
from pathlib import Path

from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.wi_archive import Record
from agent_toolkit._git import command

UNSHALLOW_NEXT_ACTION = "private-notesでgit fetch（浅い複製ではgit fetch --unshallow）を行い、履歴と台帳を確認する"


def is_shallow(notes: Path) -> bool:
    result = command.run(["rev-parse", "--is-shallow-repository"], cwd=notes, capture_output=True, text=True)
    return not result.returncode and result.stdout.strip() == "true"


def unshallow(notes: Path) -> bool:
    return is_shallow(notes) and not command.run(["fetch", "--unshallow"], cwd=notes, capture_output=True).returncode


def in_range(item: Record, since: datetime.datetime | None, until: datetime.datetime | None) -> bool:
    if since is None and until is None:
        return True
    if item.closed_at is None:
        return False
    stamp = datetime.datetime.fromisoformat(item.closed_at)
    return (since is None or since <= stamp) and (until is None or stamp < until)


def bodies(notes: Path, items: dict[str, Record], *, local_only: bool = False) -> dict[str, str]:
    result = {}
    for batch in itertools.batched(items.items(), 256, strict=False):
        result.update(_read_batch(notes, dict(batch), local_only=local_only))
    return result


def _try_read_batch(notes: Path, items: dict[str, Record], queries: bytes) -> tuple[dict[str, str], tuple[str, Record] | None]:
    completed = command.run(["cat-file", "--batch"], cwd=notes, capture_output=True, input=queries)
    stream = io.BytesIO(completed.stdout)
    result: dict[str, str] = {}
    for name, item in items.items():
        header = stream.readline().split()
        if not completed.returncode and len(header) == 3 and header[:2] == [item.blob.encode(), b"blob"]:
            size = int(header[2])
            raw = stream.read(size)
            if len(raw) == size and stream.read(1) == b"\n":
                result[name] = raw.decode().replace("\r\n", "\n")
                continue
        return result, (name, item)
    return result, None


def _read_batch(notes: Path, items: dict[str, Record], *, local_only: bool) -> dict[str, str]:
    queries = "".join(f"{item.blob}\n" for item in items.values()).encode()
    result, missing = _try_read_batch(notes, items, queries)
    if missing is not None and not local_only and unshallow(notes):
        result, missing = _try_read_batch(notes, items, queries)
    if missing is not None:
        name, item = missing
        raise ActionableError(
            f"Gitの履歴へ移したWIを読み取れません: {name}（{item.commit}:{item.path}）",
            next_action=UNSHALLOW_NEXT_ACTION,
        )
    return result
