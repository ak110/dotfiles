import ast
import pathlib

import pytest

from scripts.verification_scan_rules import scan_files

_CALLS = frozenset({"compile", "search", "match", "fullmatch", "split", "findall", "finditer", "sub", "subn"})
_ALLOWED: dict[tuple[str, str], str] = {
    (
        "agent-toolkit/agent_toolkit/_common/diagnostic_redaction.py",
        "_NAMED_SECRET",
    ): "「tokenの値: …」のように日本語が続く名前も、秘匿値の名前として読む",
    (
        "agent-toolkit/agent_toolkit/_common/powershell_commands.py",
        "_EXPANSION",
    ): "PowerShellの変数名には日本語も使える",
    (
        "agent-toolkit/agent_toolkit/_common/powershell_commands.py",
        "_statements",
    ): "PowerShellの変数名には日本語も使える",
    (
        "agent-toolkit/agent_toolkit/_common/response_language_check.py",
        "_MACHINE_IDENTIFIER_PATTERN",
    ): "「入力/出力」の区切りをパスの始まりと読むと、日本語の地の文まで判定から外れる",
    (
        "agent-toolkit/agent_toolkit/_hooks/user_prompt_submit.py",
        "_SKILL_COMMAND_PATTERN",
    ): "「/commitして」のように日本語が続く文は、スキルの呼び出しではない",
    (
        "agent-toolkit/agent_toolkit/_atk/run_skill_batch_evidence.py",
        "_LOCAL_PATH",
    ): "「入力/出力」の区切りを、1階層のパスと読まない",
    (
        "agent-toolkit/skills/atk-mode/scripts/session_evidence_tool_calls_resources.py",
        "_SHELL_ABSOLUTE_PATH",
    ): "コマンドに書かれた「入力/出力」の区切りを、読んだファイルのパスとして扱わない",
}


def _depends_on_japanese(pattern: str) -> bool:
    lookarounds: list[bool] = []
    in_class = False
    index = 0
    while index < len(pattern):
        char = pattern[index]
        if char == "\\":
            escaped = pattern[index + 1 : index + 2]
            if (escaped in {"b", "B"} and not in_class) or (escaped in {"w", "W"} and any(lookarounds)):
                return True
            index += 2
            continue
        if in_class:
            in_class = char != "]"
        elif char == "[":
            in_class = True
            index += len("^]") if pattern.startswith("^]", index + 1) else pattern.startswith("]", index + 1)
        elif char == "(":
            lookarounds.append(pattern.startswith(("(?=", "(?!", "(?<=", "(?<!"), index))
        elif char == ")" and lookarounds:
            lookarounds.pop()
        index += 1
    return False


def _pattern(node: ast.AST, names: dict[str, str]) -> str:
    match node:
        case ast.Constant(value=str(value)):
            return value
        case ast.JoinedStr(values=values):
            return "".join(_pattern(value, names) for value in values)
        case ast.FormattedValue(value=value) | ast.Attribute(value=value):
            return _pattern(value, names)
        case ast.BinOp(left=left, right=right):
            return _pattern(left, names) + _pattern(right, names)
        case ast.Name(id=name):
            return names.get(name, "")
    return ""


def _violations(path: pathlib.Path, source: str) -> list[str]:
    if "re." not in source or not any(escape in source for escape in ("\\b", "\\B", "\\w", "\\W")):
        return []
    failures = []
    names: dict[str, str] = {}

    def visit(node: ast.AST, owner: str) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            owner = node.name
        elif isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
            names[node.targets[0].id] = _pattern(node.value, names)
            owner = owner or node.targets[0].id
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and ast.unparse(node.func.value) == "re"
            and node.func.attr in _CALLS
            and node.args
        ):
            flags = " ".join(ast.unparse(value) for value in [*node.args[1:], *(item.value for item in node.keywords)])
            pattern = _pattern(node.args[0], names)
            if "re.ASCII" not in flags and _depends_on_japanese(pattern) and (path.as_posix(), owner) not in _ALLOWED:
                failures.append(f"{path}:{node.lineno}: {owner or '<module>'}")
        for child in ast.iter_child_nodes(node):
            visit(child, owner)

    visit(ast.parse(source, filename=str(path)), "")
    return failures


@pytest.mark.cpu_limit(8.0, reason="全追跡製品Pythonの構文木から正規表現を調べる全量走査が必要")
def test_regular_expressions_do_not_treat_japanese_as_part_of_a_word() -> None:
    root = pathlib.Path(__file__).resolve().parent
    paths = scan_files(__file__)
    assert paths
    failures = [item for path in paths for item in _violations(path.relative_to(root), path.read_text(encoding="utf-8"))]
    assert not failures, (
        "日本語に続く値を見落とす正規表現。`re.ASCII`を付ける（`\\s`が全角の空白を含まなくなる）か、`\\b`を"
        "`(?<![A-Za-z0-9_])`か`(?![A-Za-z0-9_])`で書く。日本語の語を探すなら、理由を`_ALLOWED`に書く:\n" + "\n".join(failures)
    )


# `b0760f9053`が直す前と後の、`scripts/removed_paths_check.py`の正規表現。 pyfltr: allow-comment(判断の理由)
_MISSED = """pattern = re.compile(rf"(?<![\\w.-])(?:{'|'.join(map(re.escape, needles))})")\n"""


@pytest.mark.parametrize(
    ("source", "found"),
    [
        (_MISSED, True),
        (_MISSED.replace('})")', '})", re.ASCII)'), False),
        ('START = r"\\bname"\nre.search(START, text)\n', True),
        ('re.search(rf"\\b{name}", text, re.IGNORECASE)\n', True),
        ('re.search(rf"\\b{name}", text, re.IGNORECASE | re.ASCII)\n', False),
        ('re.sub(r"\\bname", "", text, flags=re.ASCII)\n', False),
        ('re.compile(r"name(?=[)\\w])")\n', True),
        ('re.compile(r"(?=x)[\\w\\b]+")\n', False),
        ('re.compile(rb"\\bname")\n', False),
    ],
)
def test_scan_detects_only_word_rules_that_include_japanese(source: str, found: bool) -> None:
    assert bool(_violations(pathlib.Path("sample.py"), source)) is found
