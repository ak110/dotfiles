"""`agent-toolkit/`配下のPythonのコメントとdocstringが挙げるファイル名が、追跡中のファイルとして実在することを確かめる。

ファイルの移動・分割・改名の後にコメントとdocstringへ旧名が残ると、読み手は存在しないファイルを探す。
対象は`<名前>.py`の形の語とし、`*`を含むglobの語と、`<照会モード>_test.py`のように`>`の直後から始まる名前の型の語は対象から外す。
"""

import ast
import functools
import io
import pathlib
import re
import string
import tokenize
from collections.abc import Iterator

import pytest
from agent_toolkit._testing.git_repository import commit_all, init_repository

from scripts.verification_scan_rules import scan_files

_PLUGIN_ROOT = pathlib.Path(__file__).resolve().parent
_FILE_NAME_PATTERN = re.compile(r"[A-Za-z0-9_.*/\\-]*?([A-Za-z0-9_*-]+\.py)(?![A-Za-z0-9_])")
# 解釈後の文字列に`.py`を生じうるエスケープ。  # pyfltr: allow-comment
_ESCAPE_PATTERN = re.compile(r"\\[xuUN0-7]")
_SHARDS = 4


@functools.cache
def _tracked_names(repository: pathlib.Path) -> frozenset[str]:
    return frozenset(path.name for path in scan_files(__file__, "names", repository=repository))


@functools.cache
def _plugin_python_files(repository: pathlib.Path) -> tuple[pathlib.Path, ...]:
    return tuple(scan_files(__file__, repository=repository))


def _shard(paths: tuple[pathlib.Path, ...], shard: int) -> tuple[pathlib.Path, ...]:
    return paths[shard::_SHARDS]


def _statements(body: list[ast.stmt]) -> Iterator[ast.stmt]:
    """入れ子の文を全て返す。docstringを持つ定義は文にしか現れないため、式の部分木は辿らない。  pyfltr: allow-comment"""
    for node in body:
        yield node
        for field in ("body", "orelse", "finalbody"):
            yield from _statements(getattr(node, field, []))
        for clause in (*getattr(node, "handlers", []), *getattr(node, "cases", [])):
            yield from _statements(clause.body)


_EXTENSION_PATTERN = re.compile(r"\.py(?![A-Za-z0-9_])")
_NAME_CHARACTERS = frozenset(string.ascii_letters + string.digits + "_-*")


def _may_reference_missing_file(source: str, tracked: frozenset[str]) -> bool:
    """本文全体に、追跡中でないファイル名か、解釈後に別の名前へ変わりうるエスケープがあるかを返す。

    コメントとdocstringは本文の一部なので、本文の全ての名前が追跡中なら構文解析をせずに合格とできる。
    docstringは行継続をつないだ本文でも確かめる。
    pyfltr: allow-comment
    """
    if _ESCAPE_PATTERN.search(source) is not None:
        return True
    texts = [source, source.replace("\\\n", "")] if "\\\n" in source else [source]
    for text in texts:
        for extension in _EXTENSION_PATTERN.finditer(text):
            start = extension.start()
            while start and text[start - 1] in _NAME_CHARACTERS:
                start -= 1
            if text[start : extension.end()] not in tracked or text[start - 1 : start] == "\\":
                return True
    return False


def _docstring_and_comment_lines(source: str) -> list[tuple[int, str]]:
    lines: list[tuple[int, str]] = []
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        if token.type == tokenize.COMMENT:
            lines.append((token.start[0], token.string))
    tree = ast.parse(source)
    for node in (tree, *_statements(tree.body)):
        if not isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) or not node.body:
            continue
        first = node.body[0]
        if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
            lines.extend((first.lineno + offset, text) for offset, text in enumerate(first.value.value.splitlines()))
    return lines


def _missing_references(shard: int | None = None) -> list[str]:
    repository = _PLUGIN_ROOT.parent
    tracked = _tracked_names(repository)
    paths = _plugin_python_files(repository)
    problems: list[str] = []
    for path in paths if shard is None else _shard(paths, shard):
        source = path.read_text(encoding="utf-8")
        if not _may_reference_missing_file(source, tracked):
            continue
        for line_number, text in _docstring_and_comment_lines(source):
            for match in _FILE_NAME_PATTERN.finditer(text):
                name = match.group(1)
                placeholder = match.start(1) > 0 and text[match.start(1) - 1] == ">"
                if "*" in match.group(0) or placeholder or name in tracked:
                    continue
                relative = path.relative_to(repository).as_posix()
                problems.append(f"{relative}:{line_number}: {name}: {text.strip()}")
    return problems


@pytest.mark.cpu_limit(
    2.0,
    reason=(
        "追跡Pythonの1/4をtokenize/AST解析し、コメントとdocstringの参照先を実Gitの全追跡名へ照合する全量検査の1片"
        "（分割前の全体でLinux CI CPU合計最大8.586秒）。"
    ),
)
@pytest.mark.parametrize("shard", range(_SHARDS))
def test_comment_and_docstring_file_names_exist(shard: int) -> None:
    """追跡Pythonを分けた1片を検査する。判定はファイルごとに閉じ、全追跡名の集合だけを共有する。  pyfltr: allow-comment

    全量を1つの試験で解析すると単独で約7.5秒かかり、負荷下で時間上限に近づいた。
    """
    problems = _missing_references(shard)
    assert not problems, (
        "コメント・docstringが追跡中のファイルに無いファイル名を挙げている:\n"
        + "\n".join(problems)
        + "\n次の操作: 現在のファイル名へ改める。移設の経緯だけを書いている場合はファイル名を含まない表現へ改める"
    )


def test_shards_cover_every_plugin_python_file() -> None:
    paths = _plugin_python_files(_PLUGIN_ROOT.parent)
    assigned = [path for shard in range(_SHARDS) for path in _shard(paths, shard)]
    assert sorted(assigned) == sorted(paths), "分割のどのケースにも入らないか、複数のケースに入るファイルがある"


def test_deleted_sources_are_omitted_but_references_to_deleted_or_untracked_files_fail(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """削除済みの走査元を読まず、削除済み・未追跡の参照先は存在として数えない。"""
    repository = init_repository(
        tmp_path / "repo",
        files={
            "agent-toolkit/current.py": '"""retired.pyとuntracked.py、existing.pyとoutside.pyを参照する。"""\n',
            "agent-toolkit/existing.py": '"""plugin内の追跡中の参照先。"""\n',
            "scripts/outside.py": '"""plugin外の追跡中の参照先。"""\n',
            "agent-toolkit/retired.py": '"""撤去予定の走査元。"""\n',
        },
    )
    commit_all(repository, "追跡中の検査対象")
    plugin = repository / "agent-toolkit"
    (plugin / "retired.py").unlink()
    (plugin / "untracked.py").write_text("# 未追跡の参照先\n", encoding="utf-8")
    monkeypatch.setattr(f"{__name__}._PLUGIN_ROOT", plugin)

    problems = _missing_references()

    assert len(problems) == 2
    assert any(": retired.py:" in problem for problem in problems)
    assert any(": untracked.py:" in problem for problem in problems)
