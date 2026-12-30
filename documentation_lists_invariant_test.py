import json
import pathlib
import re

from pytools._internal import antigravity_plugin

_ROOT = pathlib.Path(__file__).resolve().parent
_HOOK_HOSTS = _ROOT / "docs/development/design-hooks-hosts.md"


def _rows(path: pathlib.Path, first_cell: str) -> list[list[str]]:
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        cells = [cell.strip() for cell in re.split(r"(?<!\\)\|", line)[1:-1]]
        if cells and re.match(first_cell, cells[0]):
            rows.append(cells)
    return rows


def _events(name: str) -> set[str]:
    return set(json.loads((_ROOT / "agent-toolkit/hooks" / name).read_text(encoding="utf-8"))["hooks"])


def test_hook_host_table_lists_every_plugin_hook_event() -> None:
    supported: dict[str, set[str]] = {"claude": set(), "codex": set(), "antigravity": set()}
    for identifier, _summary, claude, codex, antigravity in _rows(_HOOK_HOSTS, r"plugin `"):
        event = identifier.removeprefix("plugin `").split("/", maxsplit=1)[0]
        for host, status in (("claude", claude), ("codex", codex), ("antigravity", antigravity)):
            if status.startswith(("対応", "部分対応")):
                supported[host].add(event)
            else:
                assert status.startswith(("非対応", "該当なし")), identifier
    assert supported == {
        "claude": _events("hooks.json"),
        "codex": _events("hooks.codex.json"),
        "antigravity": set(antigravity_plugin.EVENTS),
    }


def test_basics_readme_lists_the_distributed_skills() -> None:
    basics = _ROOT / "agent-basics"
    names = set(re.findall(r"agent-basics:([\w-]+)", (basics / "README.md").read_text(encoding="utf-8")))
    assert names == {path.parent.name for path in (basics / "skills").glob("*/SKILL.md")}
