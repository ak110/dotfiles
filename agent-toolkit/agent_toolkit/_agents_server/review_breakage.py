"""レビュー担当は、依頼なく消えた公開の定義と書き換えられた試験を、差分の目視では見落としていた。
2026年12月25〜29日に、4リポジトリの12件が実行レビューを通った。 pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import ast
import collections
import dataclasses
import pathlib
import re
import subprocess
from collections.abc import Iterable, Iterator, Mapping

from agent_toolkit._agents_server import lane_naming
from agent_toolkit._atk import lane_merge_preflight
from agent_toolkit._common.message_format import auto_message
from agent_toolkit._git import blobs, command

_ROLE = "exec-review.subagent.md"
_BASE_INPUTS = ("開始時のHEAD", "修正系列の開始時のHEAD")
_NAMES_PER_LINE = 10
_LINES = 40

_TEST_FILE = re.compile(
    r"(?:^|/)(?:(?:tests?|__tests__|e2e|[^/]*\.Tests)/|(?:test_[^/]*|conftest|[^/]*(?:_test|\.test|\.spec|Tests?))\.\w+$)"
)
_JS = (".js", ".mjs", ".cjs", ".jsx", ".ts", ".mts", ".cts", ".tsx", ".svelte")
_VIM = (".vim", "vimrc", "vimrc.tmpl")
_JS_EXPORT = re.compile(
    r"^\s*export\s+(?:default\s+)?(?:declare\s+)?(?:abstract\s+)?(?:async\s+)?"
    r"(?:function\s*\*?|class|const\s+enum|const|let|var|interface|type|enum|namespace)\s+([\w$]+)",
    re.MULTILINE,
)
_JS_EXPORT_LIST = re.compile(r"^\s*export\s+(?:type\s+)?\{([^}]*)\}", re.MULTILINE)
_JS_TEST = re.compile(r"(?<![A-Za-z0-9_])(?:test|it)(?:\.\w+)*\(\s*(['\"`])(.+?)\1")
_RUST = re.compile(
    r"^\s*pub\s+(?:(?:async|unsafe|const|default|extern(?:\s+\"[^\"]*\")?)\s+)*"
    r"(?:fn|struct|enum|union|trait|type|const|static(?:\s+mut)?|mod|macro)\s+(\w+)",
    re.MULTILINE,
)
_RUST_TEST = re.compile(r"#\[(?:\w+::)*test(?![A-Za-z0-9_])[^\]]*\]\s*(?:#\[[^\]]*\]\s*)*(?:pub\s+)?(?:async\s+)?fn\s+(\w+)")
_CSHARP = re.compile(r"^\s*public\s+[^=;{(\n]*?(\w+)\s*(?:<[^>\n]*>\s*)?(?=[({=;:]|$)", re.MULTILINE)
_VIM_FUNCTION = re.compile(r"^\s*fu\w*!?\s+((?:g:)?[A-Z]\w*|\w+(?:#\w+)+)\s*\(", re.MULTILINE)
_VIM_COMMAND = re.compile(r"^\s*com\w*!?\s+(?:-\S+\s+)*([A-Z]\w*)", re.MULTILINE)
_ASSERTION = re.compile(r"(?<![A-Za-z0-9_])(?:expect\w*[(.]|assert\w*(?:!|\.\w+)?\s*\(|Assert\.\w+)")
_HUNK = re.compile(r"@@ -(\d+)(?:,(\d+))? ")


@dataclasses.dataclass(frozen=True)
class _Source:
    definitions: dict[str, int]
    tests: dict[str, range]
    checks: dict[int, str]

    def checks_of(self, test: str) -> collections.Counter[str]:
        return collections.Counter(line for number, line in self.checks.items() if number in self.tests[test])


@dataclasses.dataclass(frozen=True)
class _File:
    old: str | None
    new: str | None
    before: _Source
    after: _Source


def section(document_name: str, params: Mapping[str, str], cwd: object, *, shown: str = "") -> str:
    """`shown`は、同じ担当へ渡した起動の本文。 pyfltr: allow-comment(判断の理由)"""
    base = next((value for name in _BASE_INPUTS if (value := params.get(name, "").strip())), None)
    if document_name != _ROLE or base is None or not isinstance(cwd, str) or not cwd:
        return ""
    head = params.get("対象HEAD", "").strip() or "HEAD"
    try:
        rows = _rows(pathlib.Path(cwd), base, head)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return _message([f"消えた公開の定義と書き換えられた試験を抽出できなかったため、差分から自分で探す: {error}"])
    if not rows:
        return ""
    added = [row for row in rows if row not in shown.splitlines()]
    if not added:
        return _message(["依頼の有無を確かめる定義と試験は、起動時の一覧から増えていない。"])
    lines = [
        f"{base[:12]}から{head[:12]}までに消えたか改名された公開の定義と、消えたか書き換えられた既存の試験"
        "（行は変更前の番号。統合先に入っている変更は除く）。"
        "役割文書「手順」に従い、1件ずつ依頼の有無を確かめる。",
        *added[:_LINES],
    ]
    if len(added) > _LINES:
        lines.append(f"- ほか{len(added) - _LINES}行は省いた。`git diff {base[:12]} {head[:12]}`で確かめる")
    if len(added) < len(rows):
        lines.append(f"- 起動時の一覧と同じ{len(rows) - len(added)}行は省いた")
    return _message(lines)


def _message(lines: list[str]) -> str:
    return auto_message("\n".join(lines), source="agents-server", kind="review-breakage")


def _rows(repo: pathlib.Path, base: str, head: str) -> list[str]:
    files = _changed_files(repo, base, head)
    definitions: dict[str, _File] = {}
    tests: dict[str, list[_File]] = {}
    for file in files:
        for name in file.after.definitions.keys() - file.before.definitions.keys():
            definitions.setdefault(name, file)
        for name in file.after.tests.keys() - file.before.tests.keys():
            tests.setdefault(name, []).append(file)
    rows = []
    for file in files:
        gone = {name: line for name, line in file.before.definitions.items() if name not in file.after.definitions}
        if gone:
            names = [
                f"{name}（{line}行{f'。{moved.new}に同じ名前がある' if (moved := definitions.get(name)) else ''}）"
                for name, line in gone.items()
                if name.rpartition(".")[0] not in gone
            ]
            rows.append(f"- 公開の定義 {file.old}: {_joined(names)}")
        deleted, rewritten = [], []
        for name, lines in file.before.tests.items():
            if name in file.after.tests:
                continue
            if not (moved_to := tests.get(name)):
                deleted.append(f"{name}（{lines.start}行）")
            # 確認の行がそろったまま別のファイルへ移した試験は、確かめる内容を失わない。 pyfltr: allow-comment(判断の理由)
            elif not any(file.before.checks_of(name) <= target.after.checks_of(name) for target in moved_to):
                rewritten.append(f"{name}（{lines.start}行。{moved_to[0].new}へ移動）")
        if deleted:
            rows.append(f"- 消えた試験 {file.old}: {_joined(deleted)}")
        if file.before.checks and file.new is not None:
            lost = [lines for name, lines in file.before.tests.items() if name not in file.after.tests]
            changed = _removed_lines(repo, base, head, file) & file.before.checks.keys()
            kept = sorted(line for line in changed if not any(line in lines for lines in lost))
            rewritten += _by_test(kept, file.before.tests)
        if rewritten:
            rows.append(f"- 書き換えた確認 {file.old}: {_joined(rewritten)}")
    return rows


def _joined(items: list[str]) -> str:
    rest = len(items) - _NAMES_PER_LINE
    return "、".join(items[:_NAMES_PER_LINE]) + (f"、ほか{rest}件" if rest > 0 else "")


def _by_test(lines: list[int], tests: Mapping[str, range]) -> list[str]:
    found: dict[str, list[str]] = {}
    for line in lines:
        name = next((name for name, body in tests.items() if line in body), "試験の外")
        found.setdefault(name, []).append(str(line))
    return [f"{name}（{'・'.join(numbers[:3])}{'ほか' if len(numbers) > 3 else ''}行）" for name, numbers in found.items()]


def _integrated(repo: pathlib.Path, head: str) -> list[str]:
    """戻されたブランチを引き継ぐと、担当の変更もマージの第2親から入るため、マージかどうかでは見分けられない。
    先端が統合先に入った後のレビューで全部を除かないよう、先端を含む統合先は使わない。 pyfltr: allow-comment(判断の理由)
    """
    base_branch = (lane_naming.lane_record(str(repo)) or {}).get("base_branch", "")
    names = sorted(filter(None, lane_merge_preflight.shared_branches(repo, base_branch, repo)))
    patterns = [f"{prefix}/{name}" for name in names for prefix in ("refs/heads", "refs/remotes/*")]
    return command.output(["for-each-ref", "--format=%(refname)", f"--no-contains={head}", *patterns], repo).splitlines()


def _changed_files(repo: pathlib.Path, base: str, head: str) -> list[_File]:
    own = {
        name.strip("\n")
        for name in command.output(
            [
                "log",
                "--no-merges",
                "--no-renames",
                "--format=",
                "--name-only",
                "-z",
                f"{base}..{head}",
                "--not",
                *_integrated(repo, head),
            ],
            repo,
        ).split("\0")
    }
    fields = iter(
        command.output(["diff", "--name-status", "-M", "-z", "--diff-filter=AMDRT", base, head, "--"], repo).split("\0")
    )
    pairs: list[tuple[str | None, str | None]] = []
    for status in fields:
        if not status:
            continue
        path = next(fields)
        old = None if status == "A" else path
        new = next(fields) if status.startswith("R") else None if status == "D" else path
        if (old in own or new in own) and _supported(path):
            pairs.append((old, new))
    names = [name for old, new in pairs for name in (f"{base}:{old or new}", f"{head}:{new or old}")]
    texts = blobs.read(repo, names)
    return [
        _File(old, new, _source(old, before), _source(new, after))
        for (old, new), before, after in zip(pairs, texts[::2], texts[1::2], strict=True)
    ]


def _supported(path: str) -> bool:
    return path.endswith((".py", ".rs", ".cs", *_JS, *_VIM))


def _source(path: str | None, text: str | None) -> _Source:
    if path is None or text is None:
        return _Source({}, {}, {})
    testing = _TEST_FILE.search(path) is not None
    if path.endswith(".py"):
        return _python(text, testing=testing)
    tests: dict[str, range] = {}
    patterns: tuple[re.Pattern[str], ...]
    if path.endswith(_JS):
        found, patterns = [(match[2], match.start()) for match in _JS_TEST.finditer(text)], (_JS_EXPORT,)
    elif path.endswith(".rs"):
        found, patterns = [(match[1], match.start()) for match in _RUST_TEST.finditer(text)], (_RUST,)
    elif path.endswith(".cs"):
        found, patterns = [(match[1], match.start()) for match in _CSHARP.finditer(text)] if testing else [], (_CSHARP,)
    else:
        found, patterns = [], (_VIM_FUNCTION, _VIM_COMMAND)
    starts = [_line(text, position) for _, position in found]
    ends = [*starts[1:], text.count("\n") + 2] if starts else []
    for (name, _), start, end in zip(found, starts, ends, strict=True):
        tests.setdefault(name, range(start, max(end, start + 1)))
    definitions: dict[str, int] = {}
    if not testing:
        for pattern in patterns:
            for match in pattern.finditer(text):
                definitions.setdefault(match[1], _line(text, match.start(1)))
        if path.endswith(_JS):
            for match in _JS_EXPORT_LIST.finditer(text):
                for item in filter(None, (item.strip() for item in match[1].split(","))):
                    definitions.setdefault(item.split()[-1], _line(text, match.start(1)))
    checks = {
        number: line.strip()
        for number, line in enumerate(text.splitlines(), 1)
        if _ASSERTION.search(line) and (testing or any(number in body for body in tests.values()))
    }
    return _Source(definitions, tests, checks)


def _line(text: str, position: int) -> int:
    return text.count("\n", 0, position) + 1


def _python(text: str, *, testing: bool) -> _Source:
    try:
        tree = ast.parse(text)
    except SyntaxError, ValueError:
        return _Source({}, {}, {})
    named = list(_python_names(tree.body, ""))
    if not testing:
        return _Source({name: node.lineno for name, node in named}, {}, {})
    tests = {
        name: range(min([node.lineno, *(item.lineno for item in node.decorator_list)]), (node.end_lineno or node.lineno) + 1)
        for name, node in named
        if name.rpartition(".")[2].startswith("test") and not isinstance(node, ast.ClassDef)
    }
    numbers = {
        line
        for node in _python_checks(tree)
        for line in range(node.lineno, (getattr(node, "end_lineno", None) or node.lineno) + 1)
    }
    source = text.splitlines()
    return _Source({}, tests, {number: source[number - 1].strip() for number in sorted(numbers) if number <= len(source)})


type _Definition = ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef


def _python_names(body: Iterable[ast.stmt], prefix: str) -> Iterator[tuple[str, _Definition]]:
    for node in body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if node.name.startswith("_"):
                continue
            yield f"{prefix}{node.name}", node
            if isinstance(node, ast.ClassDef):
                yield from _python_names(node.body, f"{prefix}{node.name}.")
        elif isinstance(node, (ast.If, ast.Try, ast.With)):
            blocks = [node.body, getattr(node, "orelse", []), getattr(node, "finalbody", [])]
            blocks += [handler.body for handler in getattr(node, "handlers", [])]
            for block in blocks:
                yield from _python_names(block, prefix)


def _python_checks(tree: ast.AST) -> Iterator[ast.expr | ast.stmt]:
    """期待値は、`assert`の文だけでなく、`parametrize`の表と例外の期待にも書かれる。 pyfltr: allow-comment(判断の理由)"""
    for node in ast.walk(tree):
        if isinstance(node, ast.Assert):
            yield node
        elif isinstance(node, ast.Call):
            name = node.func.attr if isinstance(node.func, ast.Attribute) else ""
            if name in {"parametrize", "raises"} or name.startswith("assert"):
                yield node


def _removed_lines(repo: pathlib.Path, base: str, head: str, file: _File) -> set[int]:
    """字下げか位置だけを変えた行は、確かめる内容が同じなので除く。 pyfltr: allow-comment(判断の理由)"""
    diff = command.output(
        [
            "diff",
            "-U0",
            "-M",
            "--no-ext-diff",
            "--no-textconv",
            "--no-color",
            base,
            head,
            "--",
            *filter(None, (file.old, file.new)),
        ],
        repo,
    )
    removed: list[tuple[int, str]] = []
    added: collections.Counter[str] = collections.Counter()
    number = 0
    for line in diff.splitlines():
        if (hunk := _HUNK.match(line)) is not None:
            number = int(hunk[1])
        elif number and line.startswith("-"):
            removed.append((number, line[1:].strip()))
            number += 1
        elif number and line.startswith("+"):
            added[line[1:].strip()] += 1
    found = set()
    for position, text in removed:
        if added[text] > 0:
            added[text] -= 1
        elif text:
            found.add(position)
    return found
