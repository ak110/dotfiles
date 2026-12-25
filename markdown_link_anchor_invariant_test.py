from __future__ import annotations

import dataclasses
import pathlib
import re
import unicodedata
import urllib.parse
from collections.abc import Sequence

import pytest
from agent_toolkit import atk
from markdown_it import MarkdownIt

from scripts.verification_scan_rules import scan_files

_FENCE_PATTERN = re.compile(r"^ {0,3}(?P<fence>`{3,}|~{3,})")
_HEADING_PATTERN = re.compile(r"^ {0,3}#{1,6}(?:[ \t]+(?P<text>.*?))?(?:[ \t]+#+)?[ \t]*$")
_INLINE_CODE_PATTERN = re.compile(r"(?P<ticks>`+)(?P<code>.+?)(?P=ticks)")
_INLINE_LINK_PATTERN = re.compile(r"!?\[(?P<text>[^\]\n]*)\]\((?P<destination>[^)\n]*)\)")
_LINK_TITLE_PATTERN = re.compile(r"^(?P<url>\S+)\s+(?:\"[^\"]*\"|'[^']*')$")
_SCHEME_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
_NAMED_SECTION_PATTERN = re.compile(
    r"`(?P<plugin>agent-toolkit|agent-basics):(?P<path>/?[A-Za-z0-9_./-]+\.md)`「(?P<section>[^」]+)」"
)
_MARKDOWN = MarkdownIt("commonmark").enable("strikethrough")


@dataclasses.dataclass(frozen=True)
class _UnresolvedAnchor:
    source: pathlib.Path
    line: int
    fragment: str
    target: pathlib.Path
    reason: str

    def __str__(self) -> str:
        return f"{self.source.as_posix()}:{self.line}: #{self.fragment} -> {self.target.as_posix()}: {self.reason}"


def _tracked_markdown_paths(root: pathlib.Path) -> list[pathlib.Path]:
    return [path.relative_to(root) for path in scan_files(__file__, repository=root)]


def _lines_outside_fences(content: str) -> list[tuple[int, str]]:
    lines: list[tuple[int, str]] = []
    open_fence: str | None = None
    for number, line in enumerate(content.splitlines(), start=1):
        match = _FENCE_PATTERN.match(line)
        if open_fence is None:
            if match:
                open_fence = match.group("fence")
                continue
            lines.append((number, line))
        elif (
            match
            and match.group("fence")[0] == open_fence[0]
            and len(match.group("fence")) >= len(open_fence)
            and not line.strip().strip(open_fence[0])
        ):
            open_fence = None
    return lines


def _rendered_heading_text(text: str) -> str:
    children = [child for token in _MARKDOWN.parseInline(text) for child in token.children or []]
    parts: list[str] = []
    for token in children:
        if token.type in {"text", "code_inline", "image"}:
            parts.append(token.content)
        elif token.type in {"softbreak", "hardbreak"}:
            parts.append(" ")
    return "".join(parts)


def _heading_slug(text: str) -> str:
    text = _rendered_heading_text(text)
    kept = (
        character
        for character in text.strip().lower()
        if character in {" ", "-"}
        or unicodedata.category(character)[0] in {"L", "M", "N"}
        or unicodedata.category(character) == "Pc"
    )
    return "".join(kept).replace(" ", "-")


def _heading_ids(content: str) -> set[str]:
    ids: set[str] = set()
    counts: dict[str, int] = {}
    for _, line in _lines_outside_fences(content):
        match = _HEADING_PATTERN.match(line)
        if match is None:
            continue
        slug = _heading_slug(match.group("text") or "")
        result = slug
        while result in ids:
            counts[slug] = counts.get(slug, 0) + 1
            result = f"{slug}-{counts[slug]}"
        ids.add(result)
    return ids


def _anchor_links(content: str, source: pathlib.Path) -> list[tuple[int, pathlib.Path, str]]:
    links: list[tuple[int, pathlib.Path, str]] = []
    for number, line in _lines_outside_fences(content):
        code_starts = {span.start() for span in _INLINE_CODE_PATTERN.finditer(line)} if "`「" in line else set()
        for match in _NAMED_SECTION_PATTERN.finditer(line):
            if match.start() not in code_starts:
                continue
            plugin_path = pathlib.Path(match["plugin"])
            resource = match["path"]
            target = plugin_path / resource[1:] if resource.startswith("/") else plugin_path / "skills" / resource
            links.append((number, target, _heading_slug(match["section"])))
        line = _INLINE_CODE_PATTERN.sub("", line)
        for match in _INLINE_LINK_PATTERN.finditer(line):
            destination = match.group("destination").strip()
            titled = _LINK_TITLE_PATTERN.match(destination)
            if titled:
                destination = titled.group("url")
            destination = destination.removeprefix("<").removesuffix(">")
            if "#" not in destination or _SCHEME_PATTERN.match(destination):
                continue
            path, fragment = destination.split("#", 1)
            if path and not path.endswith(".md"):
                continue
            target = pathlib.Path(source.parent, urllib.parse.unquote(path)) if path else source
            links.append((number, target, urllib.parse.unquote(fragment)))
    return links


def _unresolved_anchors(root: pathlib.Path, sources: list[pathlib.Path]) -> list[_UnresolvedAnchor]:
    ids_cache: dict[pathlib.Path, set[str]] = {}
    unresolved: list[_UnresolvedAnchor] = []
    for source in sources:
        content = (root / source).read_text(encoding="utf-8")
        for line, target, fragment in _anchor_links(content, source):
            resolved = (root / target).resolve()
            if not resolved.is_file():
                unresolved.append(_UnresolvedAnchor(source, line, fragment, target, "参照先が存在しない。現行のパスを指定する"))
                continue
            if resolved not in ids_cache:
                ids_cache[resolved] = _heading_ids(resolved.read_text(encoding="utf-8"))
            if fragment not in ids_cache[resolved]:
                unresolved.append(_UnresolvedAnchor(source, line, fragment, target, "節が存在しない。実在する見出しを指定する"))
    return unresolved


@pytest.mark.cpu_limit(
    1.5,
    reason=(
        "追跡中の全Markdownのリンクを走査する不変条件。小さい入力の"
        + "slug判定は通常区分へ残す。同群Linux CI所有CPU最大0."
        + "497秒。"
    ),
)
def test_markdown_link_anchors_resolve() -> None:
    root = pathlib.Path(__file__).resolve().parent
    sources = _tracked_markdown_paths(root)
    assert pathlib.Path("README.md") in sources
    unresolved = _unresolved_anchors(root, sources)
    assert not unresolved, "見出しへ解決しない参照（ファイル:行: #見出しID -> 参照先）:\n" + "\n".join(map(str, unresolved))


_REPOSITORY_URL_PATTERN = re.compile(r"https://github\.com/ak110/dotfiles/blob/master/(?P<path>[^\s#]+)#(?P<fragment>\S+)")

_DOCUMENT_URL_PATTERN = re.compile(
    r"\]\(https://github\.com/ak110/dotfiles/blob/master/(?P<path>[^)\s#]+)(?:#(?P<fragment>[^)\s]+))?\)"
)


def _broken_repository_links(root: pathlib.Path, links: Sequence[tuple[str, str | None]]) -> list[str]:
    broken = []
    for path, fragment in links:
        target = root / urllib.parse.unquote(path)
        if not target.is_file():
            broken.append(f"{path}: ファイルが無い")
        elif (
            fragment
            and target.suffix == ".md"
            and urllib.parse.unquote(fragment) not in _heading_ids(target.read_text(encoding="utf-8"))
        ):
            broken.append(f"{path}#{fragment}: 見出しが無い")
    return broken


@pytest.mark.parametrize("arguments", [["config", "--help"], ["config", "set", "--help"]])
def test_cli_help_repository_urls_resolve_to_guide_headings(arguments: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    root = pathlib.Path(__file__).resolve().parent
    with pytest.raises(SystemExit) as exited:
        atk.main(arguments)
    assert exited.value.code == 0
    links = [(match["path"], match["fragment"]) for match in _REPOSITORY_URL_PATTERN.finditer(capsys.readouterr().out)]
    assert links, "接続の使い分けを案内するURLがヘルプに無い"
    assert not _broken_repository_links(root, links)


def test_published_documents_and_settings_screen_link_to_existing_headings() -> None:
    root = pathlib.Path(__file__).resolve().parent
    screen = (root / "agent-toolkit/agent_toolkit/_atk/serve/static/settings_view.js").read_text(encoding="utf-8")
    links = [(f"docs/guide/{path}", fragment) for path, fragment in re.findall(r'"([a-z-]+\.md)#([^"]+)"', screen)]
    assert links, "設定画面にガイドへのリンクが無い"
    for source in _tracked_markdown_paths(root):
        text = "\n".join(line for _, line in _lines_outside_fences((root / source).read_text(encoding="utf-8")))
        links += [(match["path"], match["fragment"]) for match in _DOCUMENT_URL_PATTERN.finditer(text)]
    assert not _broken_repository_links(root, links)


_TARGET_DOCUMENT = """# 索引の対象

## データ破壊・喪失

## WIキューの運用

## Claude CodeとCodexの規範配置

## 重複する節

## 重複する節

## [リンク付きの節](other.md)と`atk wi`の節

## *強調*した節

## _装飾_

## snake_caseと\\_記号\\_の節

## 衝突

## 衝突-1

## 衝突

```markdown
## コードブロック内の節
```
"""


@pytest.mark.parametrize(
    ("link", "resolves"),
    [
        ("[a](target.md#データ破壊喪失)", True),
        ("[a](target.md#データ破壊・喪失)", False),
        ("[a](target.md#wiキューの運用)", True),
        ("[a](target.md#WIキューの運用)", False),
        ("[a](target.md#claude-codeとcodexの規範配置)", True),
        ("[a](target.md#Claude CodeとCodexの規範配置)", False),
        ("[a](target.md#重複する節)", True),
        ("[a](target.md#重複する節-1)", True),
        ("[a](target.md#重複する節-2)", False),
        ("[a](target.md#リンク付きの節とatk-wiの節)", True),
        ("[a](target.md#強調した節)", True),
        ("[a](target.md#装飾)", True),
        ("[a](target.md#_装飾_)", False),
        ("[a](target.md#snake_caseと_記号_の節)", True),
        ("[a](target.md#衝突)", True),
        ("[a](target.md#衝突-1)", True),
        ("[a](target.md#衝突-2)", True),
        ("[a](target.md#衝突-3)", False),
        ("[a](target.md#コードブロック内の節)", False),
        ("[a](target.md#%E9%87%8D%E8%A4%87%E3%81%99%E3%82%8B%E7%AF%80)", True),
        ("[a](#ソースの節)", True),
        ("[a](#存在しない節)", False),
        ("[a](missing.md#データ破壊喪失)", False),
        ("[a](https://example.com/target.md#存在しない節)", True),
        ("[a](script.py#存在しない節)", True),
        ("```text\n[a](target.md#存在しない節)\n```", True),
        ("`[a](target.md#存在しない節)`", True),
    ],
)
def test_unresolved_anchor_detection(tmp_path: pathlib.Path, link: str, resolves: bool) -> None:
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "target.md").write_text(_TARGET_DOCUMENT, encoding="utf-8")
    source = pathlib.Path("docs/source.md")
    (tmp_path / source).write_text(f"# ソース\n\n## ソースの節\n\n{link}\n", encoding="utf-8")

    unresolved = _unresolved_anchors(tmp_path, [source])

    if resolves:
        assert not unresolved
    else:
        assert [(entry.source, entry.line) for entry in unresolved] == [(source, 5)]


def test_unresolved_anchor_report_lists_every_link(tmp_path: pathlib.Path) -> None:
    (tmp_path / "target.md").write_text("# 対象\n\n## 確認・合意の運用\n", encoding="utf-8")
    source = pathlib.Path("index.md")
    (tmp_path / source).write_text(
        "# 索引\n\n[a](target.md#確認・合意の運用)\n[b](target.md#確認合意の運用)\n[c](sub/../target.md#消えた節)\n",
        encoding="utf-8",
    )

    assert list(map(str, _unresolved_anchors(tmp_path, [source]))) == [
        "index.md:3: #確認・合意の運用 -> target.md: 節が存在しない。実在する見出しを指定する",
        "index.md:5: #消えた節 -> sub/../target.md: 節が存在しない。実在する見出しを指定する",
    ]


def test_qualified_reading_table_sections_distinguish_path_and_heading(tmp_path: pathlib.Path) -> None:
    plugin = "-".join(("agent", "toolkit"))
    target = pathlib.Path(plugin, "skills/sample/references/target.md")
    (tmp_path / target.parent).mkdir(parents=True)
    (tmp_path / target).write_text("# 対象\n\n## 実行の条件\n", encoding="utf-8")
    source = pathlib.Path("index.md")
    (tmp_path / source).write_text(
        f"| 現行 | `{plugin}:sample/references/target.md`「実行の条件」 |\n"
        f"| 旧節 | `{plugin}:/skills/sample/references/target.md`「移設前の節」 |\n"
        f"| 旧先 | `{plugin}:sample/references/missing.md`「実行の条件」 |\n"
        f"| 記法の例 | `` `{plugin}:sample/references/missing.md`「節の名前」 `` |\n",
        encoding="utf-8",
    )
    unresolved = _unresolved_anchors(tmp_path, [source])
    assert [(entry.line, entry.reason) for entry in unresolved] == [
        (2, "節が存在しない。実在する見出しを指定する"),
        (3, "参照先が存在しない。現行のパスを指定する"),
    ]
