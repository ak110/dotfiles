import argparse
import ast
import dataclasses
import gc
import pathlib
import re
import subprocess
import sys
import tokenize
from collections.abc import Iterable, Iterator

from agent_toolkit._git import command as git_command
from check_rejection import Check
from pyfltr.comment_check.check import SUFFIXES, Comment, candidates

LINKED = "連動先"
DECISION = "ユーザーの決定"
KINDS = {
    LINKED: "一緒に直す実在のパスか名前をバッククォートで囲んで書く",
    "外部制約": "OS・外部ツール・プロトコルなど、このリポジトリで変えられない制約",
    "実行時に参照": "ヘルプやツールの説明として実行時に読む",
    "公開API": "配布するライブラリの公開APIの説明",
    "判断の理由": "採らなかった案や、値を決めた実測。1〜2文",
    DECISION: "ユーザーが自分の言葉で求めた・断ったか、推奨以外を選んだ動作。決めた内容とWIのファイル名だけを1行で書く",
}
MARK = "pyfltr: allow-comment"
_HIDDEN_MARK = MARK.upper()
_MARKED = re.compile(re.escape(_HIDDEN_MARK) + r"(?:[(（]([^)）\n]*)[)）])?")
_DIRECTIVE = re.compile(r"PYTHON_ARGCOMPLETE_OK|agent-doc-tone: test-data|MIT License")
_QUOTED = re.compile(r"`([^`\n]+)`")
_SKILL_REFERENCE = re.compile(r"^([\w-]+):(?=[\w-]+/)", re.ASCII)
_WI_NAME = re.compile(r"(?<!\d)\d{8}-\d{6}-\d{3}\.md\b", re.ASCII)
_NAME = re.compile(r"[^\W\d][\w.-]{2,}")
REMOVE = (
    "説明を消してください。動作・手順・試験の内容は、名前と型とコードで表します。コードで表せない次の種類だけは、"
    f"末尾に`{MARK}(<種類>)`を付けて残せます: "
    + "、".join(f"{kind}（{meaning}）" for kind, meaning in KINDS.items())
    + "。動作の説明、作業の都合、後で直す予定は、どの種類にも当たりません。"
)
REMOVE_AGAIN = "説明を消してください。残せる種類と書き方は、同じファイルの最初の文と同じです。"
TEST_DOCSTRING = "試験の関数のdocstringを消してください。確かめる内容は関数名と試験のコードで表します。どの種類でも残せません。"
MISSING_LINK = (
    f"種類「{LINKED}」に、実在するパスか名前がありません。連動先がなければ説明を消してください。"
    "あれば、一緒に直すファイルのパスか、別の場所にある名前をバッククォートで囲んで書いてください。"
)
MISSING_WI = (
    f"種類「{DECISION}」に、ユーザーの発話があるWIのファイル名（`20261227-113254-269.md`の形）がありません。ファイル名を足してください。"
    "推奨への了承だけで決まった動作なら、この種類を使わず、説明を消してください。"
)


def _git(root: pathlib.Path, *arguments: str, data: str = "") -> str:
    result = git_command.run(
        ["-C", str(root), "-c", "submodule.recurse=false", *arguments],
        input=data.encode(),
        capture_output=True,
        check=False,
        timeout=60,
    )
    if result.returncode not in (0, 1):
        raise ValueError(f"Gitの照会に失敗: {result.stderr.decode('utf-8', 'replace').strip()}")
    return result.stdout.decode("utf-8", "replace")


class Links:
    def __init__(self, root: pathlib.Path) -> None:
        self._root = root
        self._paths: list[str] | None = None
        self._names: dict[tuple[str, str], bool] = {}

    def exists(self, relative: str, source: str, body: str) -> bool:
        return any(self._target(relative, source, body, text.strip()) for text in _QUOTED.findall(body))

    def _target(self, relative: str, source: str, body: str, text: str) -> bool:
        if self._paths is None:
            listed = _git(self._root, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
            self._paths = [path for path in listed.split("\0") if path]
        path = _SKILL_REFERENCE.sub(r"\1/skills/", text).removeprefix("./").rstrip("/")
        if path and any(
            entry != relative and (entry == path or entry.endswith(f"/{path}") or f"/{entry}".find(f"/{path}/") >= 0)
            for entry in self._paths
        ):
            return True
        name = text.removesuffix("()").rpartition(".")[2]
        if not _NAME.fullmatch(name):
            return False
        if source.count(name) > body.count(name):
            return True
        key = (relative, name)
        if key not in self._names:
            pathspec = (".", f":(exclude,top,literal){relative}")
            self._names[key] = bool(
                _git(self._root, "grep", "--untracked", "-l", "-w", "-F", "-e", name, "--", *pathspec).strip()
            )
        return self._names[key]


def _shows_module_docstring(tree: ast.Module) -> bool:
    return any(isinstance(node, ast.Name) and node.id == "__doc__" for node in ast.walk(tree))


def _statements(tree: ast.Module) -> Iterator[ast.AST]:
    pending: list[ast.AST] = [tree]
    while pending:
        node = pending.pop()
        yield node
        for _, value in ast.iter_fields(node):
            if isinstance(value, list) and value and isinstance(value[0], ast.stmt | ast.ExceptHandler | ast.match_case):
                pending.extend(value)


def _test_docstrings(tree: ast.Module) -> set[int]:
    return {
        node.body[0].lineno
        for node in _statements(tree)
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        and node.name.startswith("test_")
        and ast.get_docstring(node, clean=False) is not None
    }


def _candidates(hidden: str, suffix: str) -> list[Comment]:
    return [comment for comment in candidates(hidden, suffix, []) if not _DIRECTIVE.fullmatch(comment.body)]


def _blocks(source: str, comments: Iterable[Comment]) -> list[Comment]:
    lines = source.split("\n")
    blocks: list[Comment] = []
    end = 0
    for comment in comments:
        whole_line = not comment.docstring and not lines[comment.line - 1][: comment.column - 1].strip()
        previous = blocks[-1] if blocks else None
        if whole_line and previous and comment.line == end + 1 and comment.column == previous.column:
            blocks[-1] = dataclasses.replace(previous, body=f"{previous.body}\n{comment.body}")
        else:
            blocks.append(comment)
        end = comment.line + comment.body.count("\n") if whole_line else 0
    return [block for block in blocks if block.body.strip()]


def diagnose(relative: str, source: str, links: Links) -> list[tuple[Comment, str]]:
    suffix = pathlib.PurePosixPath(relative).suffix.lower()
    hidden = source.replace(MARK, _HIDDEN_MARK)
    blocks = _blocks(source, _candidates(hidden, suffix))
    tests: set[int] = set()
    shown = 0
    if ("def test_" in source or "__doc__" in source) and any(block.docstring for block in blocks):
        tree = ast.parse(source)
        tests = _test_docstrings(tree)
        if "__doc__" in source and _shows_module_docstring(tree) and ast.get_docstring(tree, clean=False) is not None:
            shown = tree.body[0].lineno
    problems = []
    for comment in blocks:
        if comment.docstring and comment.line == shown:
            continue
        marks = _MARKED.findall(comment.body)
        if comment.docstring and comment.line in tests:
            problems.append((comment, TEST_DOCSTRING))
        elif not marks or any(kind.strip() not in KINDS for kind in marks):
            problems.append((comment, REMOVE_AGAIN if any(message == REMOVE for _, message in problems) else REMOVE))
        elif LINKED in (kind.strip() for kind in marks) and not links.exists(relative, hidden, comment.body):
            problems.append((comment, MISSING_LINK))
        elif DECISION in (kind.strip() for kind in marks) and not _WI_NAME.search(comment.body):
            problems.append((comment, MISSING_WI))
    return problems


def check(root: pathlib.Path, files: list[pathlib.Path]) -> int:
    links = Links(root)
    failed = False
    for file in dict.fromkeys(files):
        path = root / file
        if path.suffix.lower() not in SUFFIXES or not path.is_file():
            continue
        resolved = path.resolve()
        relative = resolved.relative_to(root).as_posix() if resolved.is_relative_to(root) else resolved.as_posix()
        try:
            if path.suffix.lower() in {".py", ".pyi"}:
                with tokenize.open(path) as stream:
                    source = stream.read()
            else:
                source = path.read_text(encoding="utf-8-sig")
            problems = diagnose(relative, source, links)
        except (OSError, UnicodeError, SyntaxError, tokenize.TokenError) as error:
            print(f"{file}:1:1: error: コメントを検査できません: {error}。構文・文字コード・読取権限を確かめてください。")
            failed = True
            continue
        for comment, message in problems:
            print(f"{file}:{comment.line}:{comment.column}: error: {message}")
            failed = True
    return int(failed)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="説明だけのコメントとdocstringを見つけ、消すか残す種類を書くよう求める。")
    parser.add_argument("files", nargs="+", type=pathlib.Path, help="検査するファイル。")
    args = parser.parse_args(argv)
    try:
        return check(pathlib.Path.cwd().resolve(), args.files)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(Check.MISTAKE.explain(f"コメントの検査を続行できない: {error}"), file=sys.stderr)
        return 2


if __name__ == "__main__":
    gc.disable()
    raise SystemExit(main())
