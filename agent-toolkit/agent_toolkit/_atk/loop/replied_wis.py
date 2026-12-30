"""返事を担当が始めたことは、UWIの`発話の元`の行だけで、ほかのホストに伝わる。
pyfltr: allow-comment(判断の理由)
"""

import pathlib
import subprocess
from collections.abc import Iterable

from agent_toolkit._atk.wi.constants import WI_STATE_PROCESSING, WI_TYPE_UWI
from agent_toolkit._atk.wi.entries import EntryRecord
from agent_toolkit._atk.wi.entry_text import parse_frontmatter
from agent_toolkit._git import command as git

ORIGIN = "発話の元: WI "


def find(notes: pathlib.Path, wis: Iterable[pathlib.Path]) -> frozenset[str]:
    """今と同じ本文への返事を、担当が始めたか終えたWI。
    確かめられない時は、答えのない発話を残さないよう、返事がないものとして扱う。 pyfltr: allow-comment(判断の理由)
    """
    paths = {f"{ORIGIN}{path.name}": path for path in wis}
    if not paths:
        return frozenset()
    try:
        listed = _git(notes, "grep", "-lzF", "-e", ORIGIN, "--", ":(glob)[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md")
        found = set()
        for relative in filter(None, listed.split("\0")):
            parsed = parse_frontmatter((notes / relative).read_text(encoding="utf-8"))
            if parsed is None or parsed[0].get("type") != WI_TYPE_UWI:
                continue
            for line in paths.keys() & set(parsed[1].splitlines()):
                if _same_body(notes, relative, paths[line]):
                    found.add(paths[line].name)
        return frozenset(found)
    except OSError, ValueError, subprocess.SubprocessError:
        return frozenset()


def replying(entries: Iterable[EntryRecord]) -> dict[str, tuple[str, ...]]:
    found: dict[str, set[str]] = {}
    for path, _repo, text, state, kind in entries:
        if kind == WI_TYPE_UWI and state == WI_STATE_PROCESSING:
            for line in text.splitlines():
                if line.startswith(ORIGIN):
                    found.setdefault(line.removeprefix(ORIGIN).strip(), set()).add(path.name)
    return {name: tuple(sorted(reports)) for name, reports in found.items()}


def _same_body(notes: pathlib.Path, report: str, wi: pathlib.Path) -> bool:
    started = _git(notes, "log", f"-S{ORIGIN}{wi.name}", "-1", "--format=%H", "HEAD", "--", report).strip()
    if not started:
        return True
    answered = parse_frontmatter(_git(notes, "show", f"{started}:{wi.relative_to(notes).as_posix()}"))
    current = parse_frontmatter(wi.read_text(encoding="utf-8"))
    return answered is not None and current is not None and answered[1] == current[1]


def _git(notes: pathlib.Path, *arguments: str) -> str:
    result = git.run(
        arguments, cwd=notes, capture_output=True, text=True, env=git.repository_environment(GIT_NO_LAZY_FETCH="1")
    )
    if result.returncode and not (arguments[0] == "grep" and result.returncode == 1):
        raise subprocess.CalledProcessError(result.returncode, result.args, stderr=result.stderr)
    return result.stdout
