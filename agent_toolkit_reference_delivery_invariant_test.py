from __future__ import annotations

import pathlib
import re

from _test_helpers import _PLUGIN_PREFIX, _tracked_source_paths


def test_ui_review_startup_points_to_project_browser_and_user_guides() -> None:
    root = pathlib.Path(__file__).resolve().parent
    instructions = (root / "AGENTS.md").read_text(encoding="utf-8")
    guides = {
        ".claude/skills/develop-dotfiles/references/browser.md",
        "docs/development/concepts-user-entrypoints.md",
    }
    rows = [line.split("|") for line in instructions.splitlines() if line.startswith("|")]
    assert any("`ui-ux-review`" in row[1] and guides <= set(re.findall(r"`([^`]+)`", row[2])) for row in rows)
    for guide in guides:
        assert (root / guide).is_file()


def _plugin_documents(root: pathlib.Path) -> list[pathlib.Path]:
    return [
        root / path
        for path in _tracked_source_paths(root, frozenset({".md"}))
        if path.as_posix().startswith((f"{_PLUGIN_PREFIX}/", "agent-basics/"))
    ]


_RELATIVE_REFERENCE = re.compile(r"`(\.\./[^`\s]+)`|\]\((\.\./[^)\s]+)\)")
_FENCE = re.compile(r"^\s*(`{3,}|~{3,})")


def _escaping_relative_references(source: pathlib.Path) -> list[str]:
    owner = next((parent for parent in source.parents if (parent / ".claude-plugin/plugin.json").is_file()), None)
    if owner is None:
        return []
    found = []
    fence = ""
    for number, line in enumerate(source.read_text(encoding="utf-8").splitlines(), 1):
        if marker := _FENCE.match(line):
            if not fence:
                fence = marker[1]
            elif marker[1][0] == fence[0] and len(marker[1]) >= len(fence):
                fence = ""
            continue
        if fence:
            continue
        for match in _RELATIVE_REFERENCE.finditer(line):
            value = (match[1] or match[2]).split("#", 1)[0]
            if not (source.parent / value).resolve().is_relative_to(owner.resolve()):
                found.append(f"{source}:{number}: {value}")
    return found


def test_plugin_relative_references_stay_inside_owner_plugin() -> None:
    root = pathlib.Path(__file__).resolve().parent
    documents = _plugin_documents(root)
    assert any(path.is_relative_to(root / "agent-basics") for path in documents)
    found = [item for source in documents for item in _escaping_relative_references(source)]
    assert not found, "\n".join(found)


def test_escaping_relative_reference_is_reported(tmp_path: pathlib.Path) -> None:
    plugin = tmp_path / _PLUGIN_PREFIX
    (plugin / ".claude-plugin").mkdir(parents=True)
    (plugin / ".claude-plugin/plugin.json").write_text("{}", encoding="utf-8")
    source = plugin / "skills/sample/SKILL.md"
    source.parent.mkdir(parents=True)
    source.write_text(
        "`../other/SKILL.md`\n[外](../../../agent-basics/skills/x/SKILL.md)\n```text\n`../../../outside.md`\n```\n",
        encoding="utf-8",
    )
    assert _escaping_relative_references(source) == [f"{source}:2: ../../../agent-basics/skills/x/SKILL.md"]
