import datetime
import io
import itertools
from pathlib import Path

from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.wi_archive import Record
from agent_toolkit._git import command


def in_range(item: Record, since: datetime.datetime | None, until: datetime.datetime | None) -> bool:
    if since is None and until is None:
        return True
    if item.closed_at is None:
        return False
    stamp = datetime.datetime.fromisoformat(item.closed_at)
    return (since is None or since <= stamp) and (until is None or stamp < until)


def bodies(notes: Path, items: dict[str, Record]) -> dict[str, str]:
    result = {}
    for batch in itertools.batched(items.items(), 256, strict=False):
        result.update(_read_batch(notes, dict(batch)))
    return result


def _read_batch(notes: Path, items: dict[str, Record]) -> dict[str, str]:
    queries = "".join(f"{item.commit}:{item.path}\n" for item in items.values())
    completed = command.run(["cat-file", "--batch"], cwd=notes, capture_output=True, input=queries.encode())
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
        raise ActionableError(
            f"退避済みのWIを復元できません: {name}（{item.commit}:{item.path}）",
            next_action="private-notesでgit fetch（浅い複製ではgit fetch --unshallow）を行い、履歴と台帳を確認する",
        )
    return result
