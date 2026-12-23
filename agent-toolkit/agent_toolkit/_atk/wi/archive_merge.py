"""退避・再開と重なって競合したWIと月の台帳を、WIごとに合成する。

WIは「元のパスのファイル」か「台帳の1件」のどちらか一方にあり、Gitはその対応を知らない。
退避済みのWIの中身を台帳のblobとして読み、どちらの置き場所でも同じ3つの版（基点・上流・手元）で比べる。
1つの月の中に判断の要るWIが残る時は、ファイルと台帳を食い違わせないよう、その月には何も書かない。  pyfltr: allow-comment
"""

import dataclasses
import re
import subprocess
from pathlib import Path

from agent_toolkit._atk.wi import archive, entry_merge, frontmatter
from agent_toolkit._common import wi_archive
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.wi_archive import Record
from agent_toolkit._common.wi_layout import DATED_NAME
from agent_toolkit._git import command as git

_MONTH = re.compile(r"(?:(\d{4})/(\d{2})/[^/]+\.md|wi-archive/(\d{6})\.json)")


@dataclasses.dataclass(frozen=True)
class _Side:
    files: dict[str, str]
    records: dict[str, Record]

    def blob(self, name: str) -> str | None:
        if name in self.files:
            return self.files[name]
        return self.records[name].blob if name in self.records else None

    def text(self, notes: Path, name: str) -> str | None:
        if name in self.files:
            blob = git.run(["cat-file", "blob", self.files[name]], notes, check=True, capture_output=True).stdout
            return frontmatter.decode_entry_text(blob)
        return archive.bodies(notes, {name: self.records[name]})[name] if name in self.records else None


def resolve(notes: Path, conflicts: list[str]) -> set[str]:
    """`conflicts`のうち、台帳のある月の競合を合成して解消し、解消したパスを返す。  pyfltr: allow-comment"""
    months = {"".join(filter(None, match.groups())) for path in conflicts if (match := _MONTH.fullmatch(path))}
    resolved: set[str] = set()
    for month in sorted(months):
        try:
            merged = _merge_month(notes, month, set(conflicts))
        except ActionableError, UnicodeDecodeError, ValueError, TypeError, subprocess.CalledProcessError:
            continue
        if merged is None:
            continue
        for path, content in merged.items():
            if content is None:
                git.run(["rm", "--force", "--quiet", "--ignore-unmatch", "--", path], notes, check=True, capture_output=True)
                (notes / path).unlink(missing_ok=True)
            else:
                atomic_write(notes / path, content)
                git.run(["add", "--", path], notes, check=True, capture_output=True)
        resolved.update(path for path in conflicts if path in merged)
    return resolved


def _side(notes: Path, revision: str, month: str) -> _Side:
    ledger = git.run(["show", f"{revision}:wi-archive/{month}.json"], notes, capture_output=True)
    rows = git.output(["ls-tree", revision, "--", f"{month[:4]}/{month[4:]}/"], notes).splitlines()
    files = {}
    for row in rows:
        fields, _, path = row.partition("\t")
        if DATED_NAME.fullmatch(name := Path(path).name):
            files[name] = fields.split()[2]
    return _Side(files, {} if ledger.returncode else wi_archive.decode(ledger.stdout, month))


def _merge_month(notes: Path, month: str, conflicts: set[str]) -> dict[str, str | bytes | None] | None:
    """月の中で手元のcommitが変えたWIの、書くべき内容（消すなら`None`）を返す。判断が要れば全体を`None`とする。

    rebase中は、載せ直すcommitの親が基点、HEADが上流、載せ直すcommitが手元である。
    合成しない月は、元の競合の処理に任せる。
    pyfltr: allow-comment
    """
    base, upstream, local = (_side(notes, revision, month) for revision in ("REBASE_HEAD^", "HEAD", "REBASE_HEAD"))
    if not (base.records or upstream.records or local.records):
        return None
    records = dict(upstream.records)
    result: dict[str, str | bytes | None] = {}
    names = base.files.keys() | base.records.keys() | local.files.keys() | local.records.keys()
    for name in sorted(names):
        old, theirs, ours = base.blob(name), local.blob(name), upstream.blob(name)
        path = f"{month[:4]}/{month[4:]}/{name}"
        if theirs in (old, ours):
            if path in conflicts:
                result[path] = upstream.text(notes, name) if name in upstream.files else None
            continue
        if ours == old or ours is None and name not in base.files:
            text = local.text(notes, name)
        elif theirs is None and name not in base.files:
            continue
        else:
            before, current, new = (side.text(notes, name) for side in (base, upstream, local))
            text = None if current is None or new is None else entry_merge.merge(path, before, current, new)
            if text is None:
                return None
        records.pop(name, None)
        result[path] = text
    result[f"wi-archive/{month}.json"] = wi_archive.encode(records)
    return result
