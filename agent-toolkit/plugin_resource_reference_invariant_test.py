"""plugin rootから参照する資源が実在することを確かめる。

確認する対象はエージェントが実行時に読む資源とし、テストコード（`*_test.py`と`conftest.py`）を走査から除く。
テスト入力は実行時に読まれず、架空の参照を書いても配布物は成立するためである。
パスの不在は配布物を成立させないためerrorとして扱う。
外側のuvが`--cache-dir`で起動時に作る専用キャッシュ（`.launch-uv-cache`）は配布物に含めないため、不在を許す。
pyfltr: allow-comment
"""

import os
import pathlib
import re

import pytest

_PREFIX = "${CLAUDE_PLUGIN_ROOT}/"
_REFERENCE_PATTERN = re.compile(r"\$\{CLAUDE_PLUGIN_ROOT\}/[A-Za-z0-9_./-]*[A-Za-z0-9_/]")
_RUNTIME_CREATED = frozenset({".launch-uv-cache"})
_IGNORED_DIRS = frozenset({".git", ".launch-uv-cache", ".venv", "__pycache__", "node_modules"})


def _collect_references(root: pathlib.Path) -> list[tuple[str, pathlib.Path]]:
    references: list[tuple[str, pathlib.Path]] = []
    paths: list[pathlib.Path] = []
    for current, dirnames, filenames in os.walk(root):
        dirnames[:] = [name for name in dirnames if name not in _IGNORED_DIRS]
        base = pathlib.Path(current)
        for filename in filenames:
            path = base / filename
            if path.suffix in {".md", ".json", ".py"} and not _is_test_code(path):
                paths.append(path)
    for path in sorted(paths):
        try:
            content = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        references.extend(
            (match.group().removeprefix(_PREFIX), path.relative_to(root)) for match in _REFERENCE_PATTERN.finditer(content)
        )
    return references


def _is_test_code(path: pathlib.Path) -> bool:
    return path.name.endswith("_test.py") or path.name == "conftest.py"


def _unresolved_references(root: pathlib.Path) -> list[tuple[str, pathlib.Path]]:
    root = root.resolve()
    return [
        (relative, source)
        for relative, source in _collect_references(root)
        if relative not in _RUNTIME_CREATED and _resource_problem(root, relative)
    ]


def _resource_problem(root: pathlib.Path, relative: str) -> str:
    target = (root / relative).resolve()
    if not target.is_relative_to(root):
        return "配布rootの外を指す。配布物に含まれるパスへ置き換える"
    if not target.exists():
        return "参照先が存在しない。配布物の現行パスへ置き換える"
    return ""


def _format_unresolved(root: pathlib.Path, entries: list[tuple[str, pathlib.Path]]) -> str:
    return "\n".join(f"{source}: {_PREFIX}{relative}: {_resource_problem(root, relative)}" for relative, source in entries)


@pytest.mark.cpu_limit(
    4.25,
    reason=("配布資源全体のmd/json/pyを2回走査し、実際の全参照と欠落を照合する（Linux CI CPU合計最大1.973秒）。"),
)
def test_plugin_root_references_resolve() -> None:
    root = pathlib.Path(__file__).resolve().parent
    assert _collect_references(root)
    unresolved = _unresolved_references(root)
    assert not unresolved, _format_unresolved(root, unresolved)


def test_unresolved_reference_is_reported(tmp_path: pathlib.Path) -> None:
    present = tmp_path / "skills/sample/references/present.md"
    present.parent.mkdir(parents=True)
    present.write_text("存在する\n", encoding="utf-8")
    source = tmp_path / "references.md"
    source.write_text(
        f"{_PREFIX}skills/sample/references/present.md\n{_PREFIX}skills/sample/references/missing.md\n",
        encoding="utf-8",
    )

    assert _collect_references(tmp_path) == [
        ("skills/sample/references/present.md", pathlib.Path("references.md")),
        ("skills/sample/references/missing.md", pathlib.Path("references.md")),
    ]
    unresolved = _unresolved_references(tmp_path)
    assert unresolved == [("skills/sample/references/missing.md", pathlib.Path("references.md"))]
    formatted = _format_unresolved(tmp_path, unresolved)
    assert "skills/sample/references/missing.md" in formatted
    assert "references.md" in formatted
    assert "参照先が存在しない" in formatted


def test_existing_resource_outside_plugin_is_rejected(tmp_path: pathlib.Path) -> None:
    root = tmp_path / "plugin"
    root.mkdir()
    (root / "present.md").write_text("# 入口\n", encoding="utf-8")
    (tmp_path / "outside.md").write_text("# 外部\n", encoding="utf-8")
    (root / "references.md").write_text(f"`{_PREFIX}present.md`と`{_PREFIX}../outside.md`を読む。\n", encoding="utf-8")
    unresolved = _unresolved_references(root)
    assert unresolved == [("../outside.md", pathlib.Path("references.md"))]
    assert "配布rootの外を指す" in _format_unresolved(root, unresolved)


def test_test_files_are_excluded_from_references(tmp_path: pathlib.Path) -> None:
    missing = f"{_PREFIX}skills/sample/references/missing.md\n"
    (tmp_path / "hooks").mkdir()
    (tmp_path / "hooks" / "entry_test.py").write_text(f'PROMPT = "{missing.strip()}"\n', encoding="utf-8")
    (tmp_path / "conftest.py").write_text(f'PROMPT = "{missing.strip()}"\n', encoding="utf-8")
    (tmp_path / "hooks" / "entry.py").write_text(f'PROMPT = "{missing.strip()}"\n', encoding="utf-8")
    (tmp_path / "skill.md").write_text(missing, encoding="utf-8")

    assert _collect_references(tmp_path) == [
        ("skills/sample/references/missing.md", pathlib.Path("hooks/entry.py")),
        ("skills/sample/references/missing.md", pathlib.Path("skill.md")),
    ]
