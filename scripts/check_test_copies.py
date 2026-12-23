"""試験を実行せず、文言・定数のコピーだけの関数を構造的な候補として返す。  pyfltr: allow-comment

PythonはASTで固定値、ソース読取、help/説明/通知、定数属性を追跡する。
代入、for、parametrize、同じファイルと作業ツリー内で静的に解決できる補助も追跡する。
リテラルだけの比較はコピーの出自を示さず、候補にしない。TS/TSXとRustは
コメント・文字列を分離した括弧構造からtest/it、#[test]とassertを抽出する。
TS/Rustの解析は全言語文法の検証ではなく、対応する宣言・比較式の部分解析である。
括弧や文字列の不整合、Python構文エラー、読取失敗は終了2とする。
公開hook通知フィールドadditionalContextの本文も既知のテキストとして扱い、
検査全体が固定断片の包含・先頭/末尾・回数・regexだけの形を候補にする。
一般のHTML変換・状態ログなど、出自不明の文字列比較は候補にしない。
未知の比較や検査式内の呼び出し、入力変換・保存・拒否等を検査する関数は候補に断定しない。
動的生成、解決不能なimport、複雑な別名・分岐・マクロには見逃しがある。
候補は独立契約の不存在を証明せず、自動削除もしない。終了1は人による
削除・結果検査への置換・理由付き例外の判断を要求するためのエラーである。

JSON v1: root, files[{path,language,status,functions[{id,line,status,kinds,
reason,checks}]}], diagnostics[{path,line,kind,message}], schema_version。
診断があるJSON応答には共通のnext_actionを1回だけ含める。
関数idはPythonの修飾名、TSはtest/itの名前と行、Rustは関数名と行。
statusは関数がcandidate/exempt/clear/unclassified、ファイルが
analyzed/out_of_scope/error。通常成功は無出力、--jsonは全対象を出力する。
"""

import argparse
import concurrent.futures
import functools
import gc
import io
import json
import os
import pathlib
import subprocess
import sys
import tokenize

import _test_copies_foreign
import _test_copies_python
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import command as git_command

_MARKER = "test-copy-contract:"
_NEXT_ACTION = (
    "次の操作: コピーだけの関数を削除するか、独立した結果の検査へ置き換える。正当な契約は関数直前か本文先頭に "
    "# test-copy-contract: <保証する独立契約の理由> を置く。入力不良は対象の構文・パス・読取権限を修正する。"
)


def _exceptions(functions: list[_test_copies_python.Function], comments: dict[int, str]) -> list[tuple[int, str]]:
    errors = []
    used: set[int] = set()
    for function in functions:
        locations = [function.start - 1, *range(function.start, min(function.body_start, function.end) + 1)]
        markers = [(line, comments[line]) for line in locations if line in comments and _MARKER in comments[line]]
        for line, comment in markers:
            if line in used:
                errors.append((line, "1つの例外を複数関数へ適用できない"))
            used.add(line)
            reason = comment.split(_MARKER, 1)[1].strip()
            if not reason or function.reason is not None:
                errors.append((line, "例外理由が空または重複している"))
            else:
                function.reason = reason
    for line, comment in comments.items():
        if _MARKER in comment and line not in used:
            errors.append((line, "例外は1関数の直前または本文先頭に置く"))
    return errors


def _git(root: pathlib.Path, *args: str) -> bytes:
    result = git_command.run(["-C", str(root), *args], env=os.environ, capture_output=True, check=False, timeout=60)
    if result.returncode:
        raise ValueError(f"Git照会失敗: {result.stderr.decode('utf-8', 'replace').strip()} (exit {result.returncode})")
    return result.stdout


def _language(path: pathlib.Path) -> str | None:
    if path.name.endswith(("_test.py", "_spec.py")):
        return "python"
    if path.suffix in {".ts", ".tsx"}:
        return "typescript"
    if path.suffix == ".rs":
        return "rust"
    return None


_PARALLEL_FILES = 200
_LOADED: dict[pathlib.Path, _test_copies_python.PythonAnalysis] = {}


def _inspect(root: pathlib.Path, path: pathlib.Path) -> tuple[dict[str, object], list[dict[str, object]]]:
    display = path.relative_to(root).as_posix() if path.is_relative_to(root) else path.as_posix()
    language = _language(path)
    entry: dict[str, object] = {"path": display, "language": language, "status": "out_of_scope", "functions": []}
    diagnostics: list[dict[str, object]] = []
    try:
        source = path.read_text(encoding="utf-8")
        if language is None:
            return entry, diagnostics
        functions, comments = (
            _test_copies_python.analyze(source, path, root, _LOADED)
            if language == "python"
            else _test_copies_foreign.analyze(source, language == "rust")
        )
        entry["status"] = "analyzed" if functions else "out_of_scope"
        for line, message in _exceptions(functions, comments):
            diagnostics.append({"path": display, "line": line, "kind": "invalid-exception", "message": message})
        results = []
        for function in functions:
            kinds = sorted(set(function.checks) & {"text-only", "constant-only"})
            candidate = bool(kinds) and all(
                check in {"text-only", "constant-only", "startup", "text-support"} for check in function.checks
            )
            status = (
                "exempt"
                if function.reason
                else "candidate"
                if candidate
                else "unclassified"
                if "unknown" in function.checks or not function.checks
                else "clear"
            )
            results.append(
                {
                    "id": function.id,
                    "line": function.line,
                    "status": status,
                    "kinds": kinds,
                    "reason": function.reason,
                    "checks": function.checks,
                }
            )
            if status == "candidate":
                diagnostics.append(
                    {
                        "path": display,
                        "line": function.line,
                        "kind": "+".join(kinds),
                        "message": f"{function.id}: 文言・定数の比較だけのコピー候補",
                    }
                )
        entry["functions"] = results
    except (OSError, UnicodeError, SyntaxError, ValueError, tokenize.TokenError) as error:
        entry["status"] = "error"
        diagnostics.append(
            {"path": display, "line": getattr(error, "lineno", None) or 1, "kind": "input-error", "message": str(error)}
        )
    return entry, diagnostics


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", nargs="*", type=pathlib.Path, help="root相対または絶対パス。未追跡ファイルも可")
    parser.add_argument("--root", type=pathlib.Path, default=pathlib.Path.cwd(), help="既定の追跡母集団を得るGit作業ツリー")
    parser.add_argument("--json", action="store_true", help="対象全パス・関数・例外・診断をJSONで出力")
    args = parser.parse_args(argv)
    root = args.root.resolve()
    files: list[dict[str, object]] = []
    diagnostics: list[dict[str, object]] = []
    try:
        if not root.is_dir():
            raise ValueError(Check.MISTAKE.explain(f"rootがディレクトリではない: {root}"))
        paths = args.paths
        if not paths:
            root = pathlib.Path(os.fsdecode(_git(root, "rev-parse", "--show-toplevel").rstrip(b"\n")))
            paths = [pathlib.Path(os.fsdecode(name)) for name in _git(root, "ls-files", "-z").split(b"\0") if name]
            paths = [path for path in paths if _language(path)]
        paths = sorted({path if path.is_absolute() else root / path for path in paths})
        _LOADED.clear()
        # 全件の解析は1プロセスでは1分を超えるため、件数が多い時だけ分担する。  pyfltr: allow-comment
        workers = min(4, os.process_cpu_count() or 1) if len(paths) >= _PARALLEL_FILES else 1
        inspect = functools.partial(_inspect, root)
        if workers > 1:
            with concurrent.futures.ProcessPoolExecutor(workers, initializer=gc.disable) as pool:
                inspected = list(pool.map(inspect, paths, chunksize=20))
        else:
            inspected = [inspect(path) for path in paths]
        for entry, found in inspected:
            files.append(entry)
            diagnostics.extend(found)
    except (OSError, ValueError, subprocess.TimeoutExpired) as error:
        diagnostics.append({"path": str(root), "line": 1, "kind": "input-error", "message": str(error)})
    if args.json:
        response = {"schema_version": 1, "root": str(root), "files": files, "diagnostics": diagnostics}
        if diagnostics:
            response["next_action"] = _NEXT_ACTION
        print(json.dumps(response, ensure_ascii=False, indent=2))
    else:
        for diagnostic in diagnostics:
            print(
                f"{diagnostic['path']}:{diagnostic['line']}: error: {diagnostic['kind']}: {diagnostic['message']}",
                file=sys.stderr,
            )
        if diagnostics:
            print(_NEXT_ACTION, file=sys.stderr)
    if any(item["kind"] in {"input-error", "invalid-exception"} for item in diagnostics):
        return 2
    if diagnostics and not args.json:
        print(Check.MISTAKE, file=sys.stderr)
    return 1 if diagnostics else 0


if __name__ == "__main__":
    # 構文木を最後まで保持するため、循環参照の回収は木全体を何度も調べるだけになる。  pyfltr: allow-comment
    gc.disable()
    raise SystemExit(main())
