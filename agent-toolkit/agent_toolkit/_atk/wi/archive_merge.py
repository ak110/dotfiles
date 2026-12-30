"""WIは「元のパスのファイル」か「台帳の1件」のどちらか一方にあり、Gitはその対応を知らない。
Gitの履歴へ移したWIの中身を台帳のblobとして読み、どちらの置き場所でも同じ3つのバージョン（基点・共有先・手元）で比べる。
手元が変えたWIは台帳から除いて元のパスへ戻し、同じWIがファイルと台帳の両方に残らないようにする。
pyfltr: allow-comment(判断の理由)
"""

import dataclasses
from collections.abc import Callable
from pathlib import Path

from agent_toolkit._common import wi_archive
from agent_toolkit._common.wi_layout import DATED_NAME
from agent_toolkit._git import command as git

type Decide = Callable[[str, str | None, str | None, str | None], bytes | str | None]


@dataclasses.dataclass(frozen=True)
class _Side:
    files: dict[str, str]
    records: dict[str, wi_archive.Record]

    def blob(self, name: str) -> str | None:
        if name in self.files:
            return self.files[name]
        return self.records[name].blob if name in self.records else None


def month_of(path: str) -> str | None:
    parts = Path(path).parts
    if len(parts) == 2 and parts[0] == "wi-archive" and parts[1].endswith(".json"):
        return parts[1].removesuffix(".json")
    if len(parts) == 3 and DATED_NAME.fullmatch(parts[2]) and parts[2][:6] == parts[0] + parts[1]:
        return parts[2][:6]
    return None


def ledger(month: str) -> str:
    return f"wi-archive/{month}.json"


def _side(notes: Path, revision: str, month: str) -> _Side:
    records = git.run(["show", f"{revision}:{ledger(month)}"], notes, capture_output=True)
    rows = git.output(["ls-tree", "-z", revision, "--", f"{month[:4]}/{month[4:]}/"], notes).split("\0")
    files = {}
    for row in rows:
        fields, _, path = row.partition("\t")
        if path and DATED_NAME.fullmatch(name := Path(path).name):
            files[name] = fields.split()[2]
    return _Side(files, {} if records.returncode else wi_archive.decode(records.stdout, month))


def merge_month(
    notes: Path, month: str, revisions: tuple[str, str, str], decide: Decide
) -> tuple[dict[str, bytes | str | None], bytes | None]:
    base, upstream, local = (_side(notes, revision, month) for revision in revisions)
    records = dict(upstream.records)
    result: dict[str, bytes | str | None] = {}
    for name in sorted({name for side in (base, upstream, local) for name in (*side.files, *side.records)}):
        path = f"{month[:4]}/{month[4:]}/{name}"
        kept = decide(path, base.blob(name), upstream.blob(name), local.blob(name))
        if kept == upstream.blob(name):
            continue
        records.pop(name, None)
        result[path] = kept
    return result, None if records == upstream.records else wi_archive.encode(records)
