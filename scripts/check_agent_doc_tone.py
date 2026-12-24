#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.15"
# dependencies = ["markdown-it-py>=4"]
# ///

from __future__ import annotations

import argparse
import ast
import dataclasses
import enum
import io
import json
import pathlib
import re
import sys
import tokenize
import tomllib
from collections.abc import Iterator

import markdown_it
from check_rejection import Check

_FRONTMATTER_DELIMITER = "---"
_HTML_COMMENT_PATTERN = re.compile(r"<!--.*?-->", re.DOTALL)
_INLINE_CODE_PATTERN = re.compile(r"`[^`]*`")
_INLINE_CODE_PLACEHOLDER = "コード"
_TERM_EXAMPLE_MASK_START = "<!-- agent-doc-tone: example-mask:start -->"
_TERM_EXAMPLE_MASK_END = "<!-- agent-doc-tone: example-mask:end -->"

_NEGATIVE_ENDING_PATTERN = re.compile(r"(ない|せず|ず|しません|ません)[。）」]*\s*$")
_SUBJECT_WORD = "当該"

_MIN_SENTENCES_FOR_RATIO = 20
_MAX_NEGATIVE_ENDING_RATIO = 0.25
_MAX_SUBJECT_WORD_RATIO = 0.03
_MAX_EXCERPT_LENGTH = 40
_SUBJECT_WORD_CONTEXT = 10

_ATTRIBUTION_TERM = "ユーザーの決定などの帰属の注記"
# 語そのものを扱う判定用データ。説明文の同義語をここでは定めない。
_DENIED_PATTERNS = {
    "正本": r"(?<!是)正本|正本(?!文)",
    "足すものがない": r"足すものがない",
    "失効が効く": r"失効が効く",
    _ATTRIBUTION_TERM: r"[（(]ユーザーの(?:決定|指定|方針)",
}
_NAME_THE_OBJECT = (
    "1つの抽象語で済ませると、何を指すか、どれを編集するか、どう反映するか、食い違ったらどうするかが読めない。"
    "「ソース」「一次情報」など別の抽象語へ置き換えず、指している物の名前（ファイル、WI、会話の記録など）へ書き直す。"
    "写しや自動で作るファイルがある時は、編集するファイル、反映の方法、食い違った時の扱いも書く"
)
_DENIED_MESSAGES = {
    "正本": _NAME_THE_OBJECT,
    _ATTRIBUTION_TERM: (
        "条文に付けた帰属の注記は、技術的な規則を見直せない固定の制約にし、決めた責任をユーザーへ回す。"
        "技術的な規則なら守る害と理由で書き直す。"
        "ユーザーの領分（目的・要件・選好・認可）なら要件として書き、"
        "docs/development/concepts.md の該当の決定を参照で示す"
    ),
}
_INLINE_CODE_EXEMPT_TERMS = frozenset({_ATTRIBUTION_TERM})

_METAPHORICAL = "metaphorical"
_NAMING = "naming"
_ABSTRACT = "abstract"
_CONTRAST = "contrast"
_VERSION = "version"
_ORIGINAL = "original"
_VERSION_SUBJECT = (
    r"(?:ソフトウェア|プラグイン|パッケージ|配布物|実行ファイル|CLI|SDK|API|ツール|ファイルの内容"
    r"|Claude Code|Codex|agent-toolkit|agent-basics|pyfltr|pytilpack|pnpm|Python|Node\.js|mise)"
)
_VERSION_NOUN = r"(?:同じ版|(?:対象|基準|確認|現行|公開|取得|修正)版)"
_VERSION_OPERATION = r"(?:起動|実行|動か|更新|導入|インストール|ビルド|デプロイ)"
_VERSION_TERM = "版の定型"
_SOFTWARE_VERSION_REFERENCE = re.compile(rf"{_VERSION_SUBJECT}`? *の *(?:版|[新旧]版)(?=$|[ はがをにでもと、。・:：])")
_PLATFORM_VARIANT_SELECTION = re.compile(
    r" *[はを] *(?:(?:実行する|対応する|対象の) *)?(?:OS|プラットフォーム) *"
    r"(?:で|に合わせて|ごとに) *(?:選|切り替え)"
)
_SELECTION_CLAUSE_END = re.compile(r"[一-龯]*[ぁ-ゖー]*\s*[。．、,；;:：]")
_PLATFORM_VERSION_ASSIGNMENT = re.compile(
    r"\s*[A-Za-z][A-Za-z0-9 ._-]*?(?:では|なら|は)\s*(?:バージョン *)?"
    r"(?P<code>`*)v?[0-9]+(?:\.[0-9]+)+(?P=code)(?=$|[ をに、。・;；])"
)
_PREVIOUS_SOFTWARE_FALLBACK = re.compile(
    rf"{_VERSION_SUBJECT}`? *(?:を|の) *{_VERSION_OPERATION}[^。！？\n]*(?:できな|できず|失敗|見送)"
    r"[^。！？\n]*[、,] *既存版で(?:続行|起動|実行)"
)
_CAUTION_PATTERNS = {
    "原本": (r"原本(?!文)", _ORIGINAL),
    "道具": (r"道具", _NAMING),
    "置き場": (r"置き場(?!所)", _NAMING),
    "物差し": (r"物差し", _NAMING),
    "見立て": (r"見立て", _NAMING),
    "札": (r"札", _NAMING),
    "執筆モデル": (r"執筆モデル", _NAMING),
    "受け口": (r"受け口", _METAPHORICAL),
    "トークンを出す口": (r"トークンを出す口", _METAPHORICAL),
    "拾う": (r"拾(?:う|わない|わず|います|いました|いません|い、|える|えば|った|って)", _METAPHORICAL),
    "引く": (
        r"(?:データ|ファイル|本文|設定|ログ|情報|記録|テーブル|辞書|出力)(?:を|から).{0,12}引(?:く|かない|かず|きます|きました|きません|き、|ける|けば|いた|いて)",
        _METAPHORICAL,
    ),
    "響く": (r"(?<!影)響(?:く|かない|かず|きます|きました|きません|き、|けば|いた|いて)", _METAPHORICAL),
    "黙って": (r"黙って", _METAPHORICAL),
    "帰結": (r"帰結", _ABSTRACT),
    "素通り": (r"素通り", _METAPHORICAL),
    "焼く": (r"焼(?:く|か|き|け|い)", _METAPHORICAL),
    "崩す": (r"崩(?:す|さ|し|せ|そ)", _METAPHORICAL),
    "線引き": (r"線引き", _METAPHORICAL),
    "破綻": (r"破綻", _ABSTRACT),
    "ゲート": (r"(?<!サロ)ゲート", _METAPHORICAL),
    "単なる": (r"単なる", _CONTRAST),
    "というより": (r"というより", _CONTRAST),
    _VERSION_TERM: (
        r"版数と生成物|導入版(?!の)|(?:公開|現行)版と同じバージョン"
        r"|(?:スタンドアローン|standalone)版"
        rf"|{_VERSION_SUBJECT}の(?:版数|{_VERSION_NOUN})(?!の)"
        rf"|旧(?:npm|pip|uv|ネイティブ)版(?:の{_VERSION_SUBJECT}|を(?:{_VERSION_OPERATION}|終了|削除))"
        rf"|{_VERSION_SUBJECT}`? *のバージョン[^。！？\n]*、 *この版(?:を|で){_VERSION_OPERATION}"
        rf"|{_VERSION_SUBJECT}を{_VERSION_OPERATION}"
        r"(?:し(?:て|た(?:後(?:に|は)|ら))?|す(?:る)?(?:前に|と))[、,]? *"
        r"(?:版数|対象版)を(?:確認|記録)(?:し|す|で)"
        rf"|{_VERSION_NOUN}を(?:インストール|ビルド|起動|実行|デプロイ)"
        rf"|{_VERSION_NOUN}と{_VERSION_NOUN}が(?:同じ)?引数を(?:受け取|受け付け)",
        _VERSION,
    ),
}
_CAUTION_MESSAGES = {
    _ORIGINAL: f"{_NAME_THE_OBJECT}。引用、過去の記録、取得した資料そのものを指す時は残す",
    _NAMING: (
        "`agent-basics:writing-standards/references/naming.md`「名前の出所」に従い、"
        "画面・設定の名前か、分野で通じる名称（ツール、保存先、基準、仮説、バッジなど）に直す"
    ),
    _VERSION: "ソフトウェア・配布物・ファイルのバージョンを指す場合は「バージョン」と書く。文書の改訂を指す用法は残す",
    _CONTRAST: (
        "強調のために否定する側を並べる対比は、読み手に不要な解釈を求める。"
        "伝える内容を直接書き、誤解されやすい実在の選択肢を除く場合だけ「AではなくB」の形で示す"
    ),
    _METAPHORICAL: (
        "比喩や擬人化として使うと、実際の対象、状態または動作が曖昧になる。"
        "字義どおりの用法または定義済みの名称でなければ、別の比喩へ置き換えず、"
        "指している実体、状態または動作を直接書く"
    ),
    _ABSTRACT: (
        "文脈によって、実際の操作、判定対象、条件または結果が変わり得る。"
        "正確な専門語または定義済みの名称でなければ、実際の操作、判定対象、条件または結果を書き分ける"
    ),
}
_TERM_PATTERNS = tuple((name, re.compile(pattern)) for name, pattern in _DENIED_PATTERNS.items())
_CAUTION_TERM_PATTERNS = tuple((name, re.compile(pattern)) for name, (pattern, _category) in _CAUTION_PATTERNS.items())
_VERSION_TERM_PATTERNS = tuple(pattern for pattern in _CAUTION_TERM_PATTERNS if _CAUTION_PATTERNS[pattern[0]][1] == _VERSION)
_ORIGINAL_TERM_PATTERNS = (
    *(pattern for pattern in _TERM_PATTERNS if _DENIED_MESSAGES.get(pattern[0]) == _NAME_THE_OBJECT),
    *(pattern for pattern in _CAUTION_TERM_PATTERNS if _CAUTION_PATTERNS[pattern[0]][1] == _ORIGINAL),
)

# 計画の列・メタ情報と担当の返却値として保存する名称。周辺の説明も判定する。
# 「前提を疑う観点」はユーザーが確認で選んだ定義済みの名前であるため、この完全一致だけを除く。  pyfltr: allow-comment
# 名前の一部ではない同じ動詞の用法は引き続き検出する。
_STRUCTURAL_LABELS = (
    "消費主体と入口",
    "利用者と入口",
    "起動経路",
    "計画検査完了",
    "書込対象の検査",
    "選択肢と帰結",
    "前提を疑う観点",
)

_TERMINAL_ORDER_VALUE_PATTERN = re.compile(
    r'((?:プロジェクト固有の公開後の操作の順序|terminal_order)[^\n]*?)(?:`既定`|「既定」|"既定")'
)


def _without_structural_labels(text: str) -> str:
    """保存形式の名称だけを空白へ置き換え、説明文を残す。"""
    for label in _STRUCTURAL_LABELS:
        text = text.replace(label, " " * len(label))
    return _TERMINAL_ORDER_VALUE_PATTERN.sub(lambda match: match.group(1), text)


def _example_lines(text: str, start: int) -> Iterator[tuple[int, str]]:
    """自作の例と説明を返し、明示された逐語引用を保持する。"""
    quoted = False
    for offset, line in enumerate(text.splitlines()):
        stripped = line.strip()
        if stripped.startswith("逐語引用:"):
            quoted = True
        elif stripped.startswith(("書き換え:", "良い例:", "例文:", "解説:", "説明:")):
            quoted = False
        if quoted:
            continue
        yield start + offset, line


def _markdown_parser() -> markdown_it.MarkdownIt:
    """語と文の判定で共用するMarkdownの構文解析器を返す。"""
    return markdown_it.MarkdownIt("commonmark").enable("table")


def _paragraph_fragments(text: str, start: int) -> Iterator[tuple[int, str, str]]:
    lines = list(_example_lines(text, start))
    for index, (line, fragment) in enumerate(lines):
        following: list[str] = []
        if "版" in fragment:
            for expected, (number, content) in enumerate(lines[index + 1 :], start=line + 1):
                if number != expected:
                    break
                following.append(content)
        yield line, fragment, " ".join(following)


def _markdown_fragments(text: str) -> Iterator[tuple[int, str, str]]:
    """Markdownの構造から本文・見出し・表・自作の文を行番号付きで返す。"""
    quote_depth = 0
    for token in _markdown_parser().parse(text):
        if token.type == "blockquote_open":
            quote_depth += 1
        elif token.type == "blockquote_close":
            quote_depth -= 1
        if quote_depth or token.map is None:
            continue
        if token.type == "inline":
            yield from _paragraph_fragments(token.content, token.map[0] + 1)
        elif token.type == "html_block":
            yield from ((line, fragment, "") for line, fragment in _example_lines(token.content, token.map[0] + 1))
        elif token.type in {"fence", "code_block"}:
            start = token.map[0] + (2 if token.type == "fence" else 1)
            if token.info.strip() == "python":
                try:
                    fragments = list(_python_fragments(token.content))
                except SyntaxError, tokenize.TokenError:
                    fragments = list(_example_lines(token.content, 1))
                yield from ((start + line - 1, fragment, "") for line, fragment in fragments)
            else:
                yield from ((line, fragment, "") for line, fragment in _example_lines(token.content, start))


def _literal_text(node: ast.AST) -> str | None:
    """実行せずに読める文字列の連結を返す。"""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(
            part.value if isinstance(part, ast.Constant) and isinstance(part.value, str) else "{}" for part in node.values
        )
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _literal_text(node.left)
        right = _literal_text(node.right)
        if left is not None and right is not None:
            return left + right
    return None


def _call_name(node: ast.AST) -> str:
    """呼び出す関数またはメソッドの末尾の名前を返す。"""
    if isinstance(node, ast.Name):
        return node.id
    return node.attr if isinstance(node, ast.Attribute) else ""


def _python_fragments(text: str, *, detector_data: bool = False) -> Iterator[tuple[int, str]]:
    """コメント、docstringと表示用の文字列を返し、識別子と判定データを区別する。"""
    tree = ast.parse(text)
    test_data = any(
        isinstance(node, ast.Import)
        and any(alias.name == "pytest" for alias in node.names)
        or isinstance(node, ast.ImportFrom)
        and node.module == "pytest"
        for node in tree.body
    )
    comments = list(tokenize.generate_tokens(io.StringIO(text).readline))
    test_data = test_data or any(
        token.type == tokenize.COMMENT and token.string == "# agent-doc-tone: test-data" for token in comments
    )
    for token in comments:
        if token.type == tokenize.COMMENT:
            yield token.start[0], token.string
    # 木全体の走査は1ファイルで何度も要るため、節の並びと親を1回の走査で作る。  pyfltr: allow-comment
    nodes: list[ast.AST] = [tree]
    parents: dict[int, ast.AST] = {}
    for node in nodes:
        for child in ast.iter_child_nodes(node):
            parents[id(child)] = node
            nodes.append(child)
    standalone_strings = {
        id(node.value)
        for node in nodes
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)
    }
    consumed: set[int] = set()
    displayed: set[int] = set()

    def scope(node: ast.AST) -> ast.AST:
        while id(node) in parents:
            node = parents[id(node)]
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Module)):
                return node
        return tree

    assignments: dict[tuple[int, str], list[ast.AST]] = {}
    for node in nodes:
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if node.value is not None:
                for target in targets:
                    if isinstance(target, ast.Name):
                        assignments.setdefault((id(scope(node)), target.id), []).append(node.value)

    def mark_usage(node: ast.AST, destination: set[int]) -> None:
        if id(node) in destination:
            return
        destination.add(id(node))
        if isinstance(node, ast.Name):
            owner = scope(node)
            while True:
                if (id(owner), node.id) in assignments:
                    for value in assignments[(id(owner), node.id)]:
                        mark_usage(value, destination)
                    break
                if owner is tree:
                    break
                owner = scope(owner)
        for child in ast.iter_child_nodes(node):
            mark_usage(child, destination)

    for node in nodes:
        if isinstance(node, ast.Raise) and node.exc is not None:
            mark_usage(node.exc, displayed)
        if isinstance(node, ast.Assert):
            consumed.update(id(child) for child in ast.walk(node.test))
            if node.msg is not None:
                mark_usage(node.msg, displayed)
        if isinstance(node, ast.Call) and _call_name(node.func) in {
            "print",
            "write",
            "debug",
            "info",
            "warning",
            "error",
            "exception",
            "critical",
            "fail",
        }:
            for argument in node.args:
                mark_usage(argument, displayed)
        if isinstance(node, ast.Dict):
            consumed.update(id(child) for key in node.keys if key is not None for child in ast.walk(key))
        if isinstance(node, ast.Call) and _call_name(node.func) in {
            "Path",
            "PurePath",
            "PosixPath",
            "WindowsPath",
            "PurePosixPath",
            "PureWindowsPath",
            "open",
            "with_name",
            "with_suffix",
            "joinpath",
        }:
            arguments = node.args[:1] if _call_name(node.func) == "open" else node.args
            for argument in arguments:
                mark_usage(argument, consumed)
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "re"
            and node.func.attr == "compile"
            and node.args
        ):
            consumed.update(id(child) for child in ast.walk(node.args[0]))
    if detector_data:
        for node in tree.body:
            if isinstance(node, ast.Assign) and any(
                isinstance(target, ast.Name) and target.id in {"_DENIED_PATTERNS", "_CAUTION_PATTERNS"}
                for target in node.targets
            ):
                consumed.update(id(child) for child in ast.walk(node.value))
    for node in nodes:
        if id(node) in consumed or not isinstance(node, ast.expr):
            continue
        if test_data and id(node) not in standalone_strings and id(node) not in displayed:
            continue
        value = _literal_text(node)
        if value is not None:
            consumed.update(id(child) for child in ast.walk(node))
            span = (node.end_lineno or node.lineno) - node.lineno
            yield from ((node.lineno + min(index, span), line) for index, line in enumerate(value.splitlines()))


def _json_fragments(text: str) -> Iterator[tuple[int, str]]:
    """JSONのキーを保持し、文字列の値をデコードして返す。"""

    def values(value: object, key: str = "") -> Iterator[bool]:
        if isinstance(value, dict):
            for name, item in value.items():
                yield from values(item, name)
        elif isinstance(value, list):
            for item in value:
                yield from values(item, key)
        elif isinstance(value, str):
            yield _path_field(key)

    colon = re.compile(r"\s*:")
    matches = (match for match in re.finditer(r'"(?:[^"\\]|\\.)*"', text) if colon.match(text, match.end()) is None)
    line = 1
    offset = 0
    for match, path_value in zip(matches, values(json.loads(text)), strict=True):
        if not path_value:
            line += text.count("\n", offset, match.start())
            offset = match.start()
            yield line, json.loads(match.group())


def _path_field(key: str) -> bool:
    """保存するパスと宣言された欄を、説明の欄と区別する。"""
    return key.lower().split("_")[-1] in {"path", "paths", "filename", "filenames", "directory", "directories", "dir"}


def _toml_fragments(text: str) -> Iterator[tuple[int, str]]:
    """TOMLのキーを保持し、説明のコメントと文字列の値を返す。"""
    tomllib.loads(text)
    value = False
    key = ""
    tokens = list(tokenize.generate_tokens(io.StringIO(text).readline))
    for index, token in enumerate(tokens):
        if token.type == tokenize.NEWLINE:
            value = False
            key = ""
        elif token.type == tokenize.OP and token.string == "=":
            value = True
        elif token.type == tokenize.COMMENT:
            yield token.start[0], token.string
        elif token.type in {tokenize.NAME, tokenize.STRING} and tokens[index + 1].string == "=":
            key = token.string.strip("\"'")
        elif token.type == tokenize.STRING and value and not _path_field(key):
            yield token.start[0], tomllib.loads("value=" + token.string)["value"]


def term_violations(path: pathlib.Path, text: str) -> list[tuple[int, str]]:
    """説明文へ戻った失敗対象の語を行番号とともに返す。"""
    return _term_matches(_term_fragments(path, text), _TERM_PATTERNS)


def term_cautions(path: pathlib.Path, text: str) -> list[tuple[int, str]]:
    """説明文にある警告対象の語を行番号とともに返す。"""
    return _term_matches(_term_fragments(path, text), _CAUTION_TERM_PATTERNS)


def _mask_term_examples(text: str) -> str:
    """逐語引用・禁止例として明示した範囲を空白へ置き換え、物理行を保つ。"""
    masked: list[str] = []
    active = False
    for line in text.splitlines(keepends=True):
        if _TERM_EXAMPLE_MASK_START in line:
            active = True
        if active:
            masked.append(re.sub(r"[^\n]", " ", line))
        else:
            masked.append(line)
        if _TERM_EXAMPLE_MASK_END in line:
            active = False
    return "".join(masked)


def _term_fragments(path: pathlib.Path, text: str) -> list[tuple[int, str, str]]:
    """語の判定に使う説明文の断片を、保存形式の名称を除いた形で行番号とともに返す。

    構文解析と名称の除去は入力ごとに1回だけ行い、失敗対象と警告対象の語の表で同じ断片を共有する。
    """
    text = _mask_term_examples(text)
    if path.suffix == ".md":
        return [
            (line, _without_structural_labels(fragment), _without_structural_labels(following) if following else "")
            for line, fragment, following in _markdown_fragments(text)
        ]
    if path.suffix == ".py":
        fragments = _python_fragments(
            text,
            detector_data=path.resolve() == pathlib.Path(__file__).resolve(),
        )
    elif path.suffix == ".json":
        fragments = _json_fragments(text)
    elif path.suffix == ".toml":
        fragments = _toml_fragments(text)
    else:
        fragments = ((index, line) for index, line in enumerate(text.splitlines(), start=1))
    return [(line, _without_structural_labels(fragment), "") for line, fragment in fragments]


def _version_wording_in_context(text: str, following: str) -> bool:
    if "版" not in text:
        return False
    if _PREVIOUS_SOFTWARE_FALLBACK.search(text):
        return True
    for match in _SOFTWARE_VERSION_REFERENCE.finditer(text):
        context = f"{text[match.end() :]} {following}"
        selection = _PLATFORM_VARIANT_SELECTION.match(context)
        if selection is None:
            return True
        clause_end = _SELECTION_CLAUSE_END.match(context, selection.end())
        if clause_end and _PLATFORM_VERSION_ASSIGNMENT.match(context, clause_end.end()):
            return True
    return False


def _term_matches(
    fragments: list[tuple[int, str, str]], patterns: tuple[tuple[str, re.Pattern[str]], ...]
) -> list[tuple[int, str]]:
    """断片から指定した語に一致する箇所を行番号とともに返す。"""
    return sorted(
        {
            (line, name)
            for line, fragment, following in fragments
            for name, pattern in patterns
            if pattern.search(_INLINE_CODE_PATTERN.sub("", fragment) if name in _INLINE_CODE_EXEMPT_TERMS else fragment)
            or (name == _VERSION_TERM and _version_wording_in_context(fragment, following))
        }
    )


def _frontmatter_end(lines: list[str]) -> int:
    """先頭のYAML frontmatterの次の行の添字を返し、frontmatterがなければ0を返す。"""
    if not lines or lines[0].strip() != _FRONTMATTER_DELIMITER:
        return 0
    for index, line in enumerate(lines[1:], start=1):
        if line.strip() == _FRONTMATTER_DELIMITER:
            return index + 1
    return 0


@dataclasses.dataclass(frozen=True)
class _ProseLine:
    """本文として数える1行と、入力ファイルの物理行での位置。

    `spans`は`text`の各文字が由来する`source`の範囲を持つ。
    インラインコードを置換語へ置き換えた文字は、コード全体の範囲を指す。
    """

    line: int
    text: str
    source: str
    spans: tuple[tuple[int, int], ...]


def _prose_line(line: int, source: str) -> _ProseLine:
    """インラインコードを固定の置換語へ置き換え、各文字の由来を保持した行を返す。"""
    text: list[str] = []
    spans: list[tuple[int, int]] = []
    position = 0
    for match in _INLINE_CODE_PATTERN.finditer(source):
        for index in range(position, match.start()):
            text.append(source[index])
            spans.append((index, index + 1))
        text.append(_INLINE_CODE_PLACEHOLDER)
        spans.extend([match.span()] * len(_INLINE_CODE_PLACEHOLDER))
        position = match.end()
    for index in range(position, len(source)):
        text.append(source[index])
        spans.append((index, index + 1))
    return _ProseLine(line, "".join(text), source, tuple(spans))


def _prose_blocks(text: str) -> Iterator[list[_ProseLine]]:
    """段落と箇条の本文を、物理行の位置を持つブロックとして返す。

    構文解析が返す段落のinline本文とHTMLブロックを数える。
    frontmatterとHTMLコメントは含んでいた改行を残して除き、後続の物理行を保つ。
    引用内の段落も数え、見出し・表・コードの本文を除き、同じブロックの折返しを保持する。
    """
    without_comments = _HTML_COMMENT_PATTERN.sub(lambda match: "\n" * match.group().count("\n"), text)
    lines = without_comments.splitlines()
    frontmatter_end = _frontmatter_end(lines)
    body = "\n" * frontmatter_end + "\n".join(lines[frontmatter_end:])
    previous_type = ""
    for token in _markdown_parser().parse(body):
        if token.map is not None and (
            token.type == "inline" and previous_type == "paragraph_open" or token.type == "html_block"
        ):
            yield [
                _prose_line(token.map[0] + offset + 1, source.strip())
                for offset, source in enumerate(token.content.splitlines())
                if source.strip()
            ]
        previous_type = token.type


@dataclasses.dataclass(frozen=True)
class Sentence:
    """本文の1文と、その文が終わる物理行での文末の抜粋。"""

    text: str
    line: int
    excerpt: str


def _excerpt(source: str, start: int, end: int) -> str:
    """行の`start`から`end`までを、長ければ末尾側を残して返す。"""
    fragment = source[start:end].strip()
    if len(fragment) > _MAX_EXCERPT_LENGTH:
        return "…" + fragment[-_MAX_EXCERPT_LENGTH:]
    return fragment


def sentences_with_positions(text: str) -> list[Sentence]:
    """句点とMarkdownのブロック末で文を区切り、物理行と文末の抜粋を付けて返す。

    同じブロックの折返し行は連結し、文の終わる行は最後の文字を含む物理行とする。
    """
    return [sentence for block in _prose_blocks(text) for sentence in _block_sentences(block)]


def _block_sentences(prose: list[_ProseLine]) -> list[Sentence]:
    """1ブロックの折返しを連結し、各文末の文字の由来から位置と抜粋を返す。"""
    joined = "".join(item.text for item in prose)

    origins = [(row, column) for row, item in enumerate(prose) for column in range(len(item.text))]
    sentences: list[Sentence] = []
    position = 0
    for chunk in re.split(r"(?<=。)", joined):
        start, end = position, position + len(chunk)
        position = end
        while start < end and joined[start].isspace():
            start += 1
        while end > start and joined[end - 1].isspace():
            end -= 1
        if start == end:
            continue
        row, last_column = origins[end - 1]
        first_column = origins[start][1] if origins[start][0] == row else 0
        item = prose[row]
        excerpt = _excerpt(item.source, item.spans[first_column][0], item.spans[last_column][1])
        sentences.append(Sentence(joined[start:end], item.line, excerpt))
    return sentences


def split_sentences(text: str) -> list[str]:
    """本文を句点とMarkdownのブロック末で分割した文の一覧を返す。"""
    return [sentence.text for sentence in sentences_with_positions(text)]


@dataclasses.dataclass(frozen=True)
class Occurrence:
    """密度の指標が数えた1要素の物理行と、行の中で要素を区別する抜粋。"""

    line: int
    excerpt: str


@dataclasses.dataclass(frozen=True)
class DensityMetric:
    """数えた要素の位置の一覧から件数と比率を導く密度の指標。

    件数は`occurrences`の長さだけから導くため、位置を持たない指標は作成できない。
    閾値超過の診断も同じ一覧から生成する。
    """

    name: str
    unit: str
    limit: float
    action: str
    element_label: str
    occurrences: tuple[Occurrence, ...]
    sentences: int
    allowance: str

    @property
    def count(self) -> int:
        """数えた要素の件数を返す。"""
        return len(self.occurrences)

    @property
    def ratio(self) -> float:
        """文数に対する要素の比率を返す。"""
        return self.count / self.sentences if self.sentences else 0.0

    def exceeded(self) -> bool:
        """文数が判定の下限以上で、比率が上限を超えるかを返す。"""
        return self.sentences >= _MIN_SENTENCES_FOR_RATIO and self.ratio > self.limit

    def summary(self) -> str:
        """比率、上限、件数と次の操作を1行で返す。"""
        return (
            f"警告: {self.name} {self.ratio:.1%}（目安 {self.limit:.0%}、{self.count}{self.unit}/{self.sentences}文）。"
            f"位置を列挙した{self.element_label}を{self.action}。"
            f"{self.allowance}（終了コードには影響しない）。"
        )

    def element_messages(self) -> list[tuple[int, str]]:
        """数えた要素ごとの行番号と診断の本文を返す。"""
        return [
            (
                occurrence.line,
                f"警告: {self.name}の超過で数えた{self.element_label}: 「{occurrence.excerpt}」。{self.action}候補。",
            )
            for occurrence in self.occurrences
        ]


def _subject_word_occurrences(blocks: list[list[_ProseLine]]) -> tuple[Occurrence, ...]:
    """文数と同じ本文内の対象語を、物理行と前後の抜粋とともに返す。"""
    occurrences: list[Occurrence] = []
    for block in blocks:
        for item in block:
            for match in re.finditer(re.escape(_SUBJECT_WORD), item.text):
                start = max(0, item.spans[match.start()][0] - _SUBJECT_WORD_CONTEXT)
                end = min(len(item.source), item.spans[match.end() - 1][1] + _SUBJECT_WORD_CONTEXT)
                occurrences.append(Occurrence(item.line, item.source[start:end].strip()))
    return tuple(occurrences)


class Metrics:
    """1ファイルの文体指標。"""

    def __init__(self, path: pathlib.Path, text: str) -> None:
        blocks = list(_prose_blocks(text))
        sentences = [sentence for block in blocks for sentence in _block_sentences(block)]
        self.path = path
        self.sentences = len(sentences)
        self.negative_ending = DensityMetric(
            name="否定形終端率",
            unit="",
            limit=_MAX_NEGATIVE_ENDING_RATIO,
            action="見直し、不要な否定や回りくどい表現があれば肯定形へ書き換える",
            element_label="否定形で終わる文",
            occurrences=tuple(
                Occurrence(sentence.line, sentence.excerpt)
                for sentence in sentences
                if _NEGATIVE_ENDING_PATTERN.search(sentence.text)
            ),
            sentences=self.sentences,
            allowance="明確な禁止や制約は書き換えずに残してよい",
        )
        self.subject_word = DensityMetric(
            name="「当該」の出現率",
            unit="回",
            limit=_MAX_SUBJECT_WORD_RATIO,
            action="指す対象を直接書く平易な語へ書き換える",
            element_label="「当該」",
            occurrences=_subject_word_occurrences(blocks),
            sentences=self.sentences,
            allowance="引用、識別子、指す対象が文脈から明確な箇所は書き換えずに残してよい",
        )

    @property
    def density_metrics(self) -> tuple[DensityMetric, ...]:
        """閾値で判定するすべての密度の指標を返す。"""
        return (self.negative_ending, self.subject_word)

    @property
    def negative_endings(self) -> int:
        """否定形で終わる文の数を返す。"""
        return self.negative_ending.count

    @property
    def subject_words(self) -> int:
        """「当該」の出現数を返す。"""
        return self.subject_word.count

    def exceeded_metrics(self) -> list[DensityMetric]:
        """閾値を超えた密度の指標を返す。"""
        return [metric for metric in self.density_metrics if metric.exceeded()]

    def violations(self) -> list[str]:
        """閾値を満たさない指標の要約を返す。"""
        return [metric.summary() for metric in self.exceeded_metrics()]


def _print_report(metrics: list[Metrics]) -> None:
    """全ファイルの指標を表で標準出力へ書く。"""
    header = ("文数", "否定形終端", "当該", "ファイル")
    print("\t".join(header))
    for metric in metrics:
        print(
            "\t".join(
                (
                    str(metric.sentences),
                    str(metric.negative_endings),
                    str(metric.subject_words),
                    str(metric.path),
                )
            )
        )


class Severity(enum.StrEnum):
    """pyfltrが`error-pattern`の`severity`グループとして解釈する診断の重大度。"""

    ERROR = "error"
    WARNING = "warning"


class _Diagnostics:
    """位置付き診断を標準エラーへ書き、書いた診断の重大度から終了コードを導く。"""

    def __init__(self) -> None:
        self._has_error = False

    def emit(self, path: pathlib.Path, line: int, severity: Severity, message: str) -> None:
        """pyfltrが解析する`<パス>:<行番号>: <重大度>: <本文>`の診断を1行書く。"""
        if severity is Severity.ERROR:
            self._has_error = True
        print(f"{path}:{max(1, line)}: {severity}: {message}", file=sys.stderr)

    @property
    def returncode(self) -> int:
        """`error`の診断を1件でも書いていれば1、なければ0を返す。"""
        return 1 if self._has_error else 0


def _caution_text(term: str) -> str:
    message = _DENIED_MESSAGES[term] if term in _DENIED_PATTERNS else _CAUTION_MESSAGES[_CAUTION_PATTERNS[term][1]]
    return f"警告: 「{term}」を説明に使用している。{message}（終了コードには影響しない）。"


def main(argv: list[str] | None = None) -> int:
    """説明文の語と文体指標を確認し、失敗対象の語か閾値超過があれば1を返す。"""
    parser = argparse.ArgumentParser(description="説明文の語と文体の密度を確認する。")
    parser.add_argument("paths", metavar="PATH", nargs="+", type=pathlib.Path, help="確認する文書またはコードのファイル。")
    parser.add_argument("--report", action="store_true", help="判定せず、全ファイルの指標を表で出力する。")
    parser.add_argument(
        "--term-root",
        action="append",
        type=pathlib.Path,
        default=None,
        help="語の判定を適用するディレクトリまたはファイル。省略時は全入力へ適用する。",
    )
    parser.add_argument(
        "--version-only-root",
        action="append",
        type=pathlib.Path,
        default=[],
        help="バージョンの表記だけを警告するディレクトリまたはファイル（語の判定対象と重なる時は従来どおり検査する）。",
    )
    parser.add_argument(
        "--version-warning-root",
        action="append",
        type=pathlib.Path,
        default=[],
        help="従来の文体指標に、バージョンの表記の警告だけを加えるディレクトリまたはファイル。",
    )
    parser.add_argument(
        "--original-warning-root",
        type=pathlib.Path,
        action="append",
        default=[],
        help="バージョンの表記だけを調べる対象のうち、編集するファイルを抽象語で呼ぶ書き方の警告も加えるディレクトリ。",
    )
    args = parser.parse_args(argv)

    diagnostics = _Diagnostics()
    contents: list[tuple[pathlib.Path, str]] = []
    for path in args.paths:
        try:
            contents.append((path, path.read_text(encoding="utf-8")))
        except (OSError, UnicodeError) as error:
            diagnostics.emit(
                path,
                1,
                Severity.ERROR,
                f"入力を読み取れない: {error}。指定したファイルの読取権限を確かめ、"
                "文字コードの問題ならUTF-8で保存し直して同じコマンドを再実行する。",
            )
            return 2
    term_roots = [root.resolve() for root in args.term_root or []]
    version_roots = [root.resolve() for root in args.version_only_root]
    version_warning_roots = [root.resolve() for root in args.version_warning_root]
    original_roots = [root.resolve() for root in args.original_warning_root]
    full_terms: set[pathlib.Path] = set()
    version_only: set[pathlib.Path] = set()
    version_warnings: set[pathlib.Path] = set()
    for path, _ in contents:
        resolved = path.resolve()
        if term_roots and any(resolved.is_relative_to(root) for root in term_roots):
            full_terms.add(path)
        elif any(resolved.is_relative_to(root) for root in version_roots):
            if not path.name.endswith("_test.py"):
                version_only.add(path)
        elif any(resolved.is_relative_to(root) for root in version_warning_roots):
            if not path.name.endswith("_test.py"):
                version_warnings.add(path)
        elif not term_roots:
            full_terms.add(path)
    metrics = [
        Metrics(path, text) for path, text in contents if path.suffix == ".md" and (args.report or path not in version_only)
    ]
    if args.report:
        _print_report(metrics)
        return 0

    for path, text in contents:
        try:
            if path in version_only or path in version_warnings or path in full_terms:
                fragments = _term_fragments(path, text)
                if path in full_terms:
                    for line, term in _term_matches(fragments, _TERM_PATTERNS):
                        message = _DENIED_MESSAGES.get(term, "対象と動作が分かる文へ書き直す")
                        diagnostics.emit(path, line, Severity.ERROR, f"「{term}」を説明に使用している。{message}。")
                cautions = _CAUTION_TERM_PATTERNS if path in full_terms else _VERSION_TERM_PATTERNS
                if path not in full_terms and any(path.resolve().is_relative_to(root) for root in original_roots):
                    cautions += _ORIGINAL_TERM_PATTERNS
                for line, term in _term_matches(fragments, cautions):
                    diagnostics.emit(path, line, Severity.WARNING, _caution_text(term))
        except (SyntaxError, tokenize.TokenError, json.JSONDecodeError, tomllib.TOMLDecodeError) as error:
            diagnostics.emit(
                path,
                getattr(error, "lineno", 1) or 1,
                Severity.ERROR,
                Check.MISTAKE.explain(f"入力の構文を読み取れない: {error}。入力の構文を修正して再実行する。"),
            )
            return 2
    for metric in metrics:
        for density in metric.exceeded_metrics():
            diagnostics.emit(metric.path, 1, Severity.WARNING, density.summary())
            for line, message in density.element_messages():
                diagnostics.emit(metric.path, line, Severity.WARNING, message)
    if diagnostics.returncode:
        print(Check.MISTAKE, file=sys.stderr)
    return diagnostics.returncode


if __name__ == "__main__":
    sys.exit(main())
