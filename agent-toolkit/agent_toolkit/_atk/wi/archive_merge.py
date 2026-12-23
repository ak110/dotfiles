"""退避・再開と重なって競合したWIと月の台帳を、WIごとに合成する。

WIは「元のパスのファイル」か「台帳の1件」のどちらか一方にあり、Gitはその対応を知らない。
退避済みのWIの中身を台帳のblobとして読み、どちらの置き場所でも同じ3つの版（基点・上流・手元）で比べる。
判断の要るWIは台帳から除き、両方の内容を競合の印とともに元のパスへ書いて、そのWIだけを競合のまま残す。
競合を直した人は台帳を触らずに済み、同じWIがファイルと台帳の両方に残らない。  pyfltr: allow-comment
"""

import dataclasses
import difflib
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


@dataclasses.dataclass(frozen=True)
class _Undecided:
    """両方の内容を見て決める必要があるWI。  pyfltr: allow-comment"""

    stages: dict[int, str]
    upstream: str
    local: str


def resolve(notes: Path, conflicts: list[str]) -> set[str]:
    """`conflicts`のうち台帳のある月の競合を合成し、判断の要る競合として残るパスを返す。  pyfltr: allow-comment"""
    rest = set(conflicts)
    stages = _stages(notes)
    # 3つの版がそろう競合は、Gitか前回の本処理が用意し終えており、人が直している途中のことがある。  # pyfltr: allow-comment
    months = {
        "".join(filter(None, match.groups()))
        for path in conflicts
        if (match := _MONTH.fullmatch(path)) and (path.endswith(".json") or len(stages.get(path, {})) < 3)
    }
    for month in sorted(months):
        try:
            merged = _merge_month(notes, month, rest)
        except ActionableError, UnicodeDecodeError, ValueError, TypeError, subprocess.CalledProcessError:
            continue
        if merged is None:
            continue
        for path, content in merged.items():
            if isinstance(content, _Undecided):
                _leave_conflict(notes, path, content, stages.get(path, {}))
                rest.add(path)
                continue
            if content is None:
                git.run(["rm", "--force", "--quiet", "--ignore-unmatch", "--", path], notes, check=True, capture_output=True)
                (notes / path).unlink(missing_ok=True)
            else:
                atomic_write(notes / path, content)
                git.run(["add", "--", path], notes, check=True, capture_output=True)
            rest.discard(path)
    return rest


def _stages(notes: Path) -> dict[str, dict[int, str]]:
    result: dict[str, dict[int, str]] = {}
    listed = git.run(["ls-files", "--unmerged", "-z"], notes, check=True, capture_output=True, text=True).stdout
    for row in listed.split("\0"):
        fields, _, path = row.partition("\t")
        if path:
            _, blob, stage = fields.split()
            result.setdefault(path, {})[int(stage)] = blob
    return result


def _leave_conflict(notes: Path, path: str, item: _Undecided, stages: dict[int, str]) -> None:
    """退避していないWIの競合と同じ形（3つの版のindexと、競合の印を付けたファイル）で残す。  pyfltr: allow-comment"""
    if stages == item.stages:
        return
    file = notes / path
    # 人が直した内容は上書きしない。  # pyfltr: allow-comment
    if not file.exists() or frontmatter.decode_entry_text(file.read_bytes()) in (item.upstream, item.local):
        label = git.output(["log", "-1", "--format=%h (%s)", "REBASE_HEAD"], notes)
        atomic_write(file, _marked(item.upstream, item.local, label))
    rows = [
        f"0 {'0' * len(item.stages[2])}\t{path}",
        *(f"100644 {blob} {stage}\t{path}" for stage, blob in item.stages.items()),
    ]
    git.run(["update-index", "--index-info"], notes, input="\n".join(rows) + "\n", check=True, capture_output=True, text=True)


def _marked(upstream: str, local: str, label: str) -> str:
    current, new = (text.removesuffix("\n").split("\n") for text in (upstream, local))
    blocks = difflib.SequenceMatcher(None, current, new, autojunk=False).get_matching_blocks()
    lines: list[str] = []
    start = first = 0
    for end, last, size in blocks:
        same = current[end : end + size]
        # 空行だけの一致で区切ると、投稿の見出しと本文が別々の競合に分かれる。  # pyfltr: allow-comment
        if size and not any(same):
            continue
        if (start, first) != (end, last):
            lines += ["<<<<<<< HEAD", *current[start:end], "=======", *new[first:last], f">>>>>>> {label}"]
        lines += same
        start, first = end + size, last + size
    return "\n".join(lines) + "\n"


def _side(notes: Path, revision: str, month: str) -> _Side:
    ledger = git.run(["show", f"{revision}:wi-archive/{month}.json"], notes, capture_output=True)
    rows = git.output(["ls-tree", revision, "--", f"{month[:4]}/{month[4:]}/"], notes).splitlines()
    files = {}
    for row in rows:
        fields, _, path = row.partition("\t")
        if DATED_NAME.fullmatch(name := Path(path).name):
            files[name] = fields.split()[2]
    return _Side(files, {} if ledger.returncode else wi_archive.decode(ledger.stdout, month))


def _merge_month(notes: Path, month: str, conflicts: set[str]) -> dict[str, str | bytes | _Undecided | None] | None:
    """月の中で手元のcommitが変えたWIの、書くべき内容（消すなら`None`）を返す。台帳のない月は`None`を返す。

    rebase中は、載せ直すcommitの親が基点、HEADが上流、載せ直すcommitが手元である。
    片方が消し、もう片方が変えたファイルは結果に含めず、Gitが残した競合のままにする。
    pyfltr: allow-comment
    """
    base, upstream, local = (_side(notes, revision, month) for revision in ("REBASE_HEAD^", "HEAD", "REBASE_HEAD"))
    if not (base.records or upstream.records or local.records):
        return None
    records = dict(upstream.records)
    result: dict[str, str | bytes | _Undecided | None] = {}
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
        elif theirs is None or ours is None:
            continue
        else:
            before, current, new = (side.text(notes, name) for side in (base, upstream, local))
            assert current is not None and new is not None
            text = entry_merge.merge(path, before, current, new)
            if text is None:
                stages = {stage: blob for stage, blob in enumerate((old, ours, theirs), 1) if blob is not None}
                records.pop(name, None)
                result[path] = _Undecided(stages, current, new)
                continue
        records.pop(name, None)
        result[path] = text
    result[f"wi-archive/{month}.json"] = wi_archive.encode(records)
    return result
