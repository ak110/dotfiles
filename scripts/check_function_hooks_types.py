"""Function hooks全体をClaude Code生成型とTypeScript 5.9.3で検査する。"""

from __future__ import annotations

import argparse
import io
import json
import os
import pathlib
import re
import shutil
import sys
import tempfile

from pytools._internal.common import run_subprocess


def _claude_version() -> str | None:
    claude = shutil.which("claude")
    result = run_subprocess([claude, "--version"], timeout=15) if claude else None
    match = re.match(r"(\d+\.\d+\.\d+)\b", result.stdout.strip()) if result and result.returncode == 0 else None
    return match[1] if match else None


def _bundled_types() -> tuple[list[pathlib.Path], str]:
    version = _claude_version()
    if version is None:
        return [], "取得不能（PATH上のclaude --versionを確認）"
    temporary = pathlib.Path(tempfile.gettempdir())
    # UnixではClaude専用のユーザー別ディレクトリを一時領域の下に置く。
    bases = [temporary, *sorted(temporary.glob("claude-*"))]
    for base in bases:
        bundled = base / "bundled-skills" / version
        for path in sorted(bundled.glob("*/plugin-authoring/types/claude-code.d.ts")):
            with path.open(encoding="utf-8") as stream:
                header = stream.readline().strip()
            if header == f"// Written by Claude Code {version}.":
                return [path.resolve()], version
    return [], version


_VERSION = re.compile(r"\d+\.\d+\.\d+")
MATCH_LABEL = "型のバージョン確認: 使用した全ての型がPATH上のClaude Codeと一致 "
_OTHER_VERSIONS_SHOWN = 3
_COMMAND = "uv run --frozen pyfltr run --commands=function-hooks-types"


def _running_claude_version() -> str | None:
    match = re.fullmatch(r"claude-code_(\d+)-(\d+)-(\d+)(?:_.*)?", os.environ.get("AI_AGENT", ""))
    return ".".join(match.groups()) if match else None


def _other_bundled_types(version: str) -> list[tuple[str, pathlib.Path]]:
    temporary = pathlib.Path(tempfile.gettempdir())
    found: dict[str, pathlib.Path] = {}
    for base in [temporary, *sorted(temporary.glob("claude-*"))]:
        for path in sorted(base.glob("bundled-skills/*/*/plugin-authoring/types/claude-code.d.ts")):
            candidate = path.parts[-5]
            if candidate == version or candidate in found or not _VERSION.fullmatch(candidate):
                continue
            try:
                with path.open(encoding="utf-8") as stream:
                    header = stream.readline().strip()
            except OSError, UnicodeError:
                continue
            if header == f"// Written by Claude Code {candidate}.":
                found[candidate] = path.resolve()
    newest = sorted(found, key=lambda value: tuple(map(int, value.split("."))), reverse=True)
    return [(value, found[value]) for value in newest[:_OTHER_VERSIONS_SHOWN]]


def _missing_bundled_guidance(version: str) -> str:
    if not _VERSION.fullmatch(version):
        return (
            f"Claude Code生成型の対象バージョンを決められない（{version}）。"
            "claudeをPATHへ置いて同じコマンドを再実行するか、型を明示して検査する"
            f"（pyfltr経由はFUNCTION_HOOKS_TYPES=<claude-code.d.tsの絶対パス> {_COMMAND}、"
            "スクリプトを直接呼ぶ時は--types <絶対パス>）。"
        )
    running = _running_claude_version()
    lines = [f"Claude Code生成型が見つからない（対象バージョン: {version}、探した一時領域: {tempfile.gettempdir()}）。"]
    if running == version:
        lines.append(
            f"実行中のClaude Codeも{version}のため、ツールSkillでplugin-authoringを起動して型を一時領域へ展開し、"
            "同じコマンドをそのまま再実行する（展開後は自動で見つかるため、型の指定は不要）。"
        )
        return "".join(lines)
    session = f"実行中のClaude Codeが{running}の" if running else "Claude Codeの外（Codexなど）で実行している"
    lines.append(f"{session}ため、このセッションでplugin-authoringを起動しても{version}の型は得られない。次のどちらかを取る。")
    lines.append(
        f"(1) PATH上のclaude（{version}）で新しく起動したClaude Codeの担当へ、ツールSkillでplugin-authoringを起動してから"
        f"「{_COMMAND}」を再実行するよう渡す（委譲元か開発担当へ依頼する）。"
    )
    others = _other_bundled_types(version)
    if others:
        lines.append(
            "(2) 一時領域にある別バージョンの型で、バージョン差の警告付きで検査する"
            f"（pyfltr経由はFUNCTION_HOOKS_TYPES=<下のパス> {_COMMAND}、スクリプトを直接呼ぶ時は--types <下のパス>）。"
            "型の差で失敗か見逃しが起き得るため、結果は(1)で確かめ直すまで暫定として報告する。"
        )
        lines.extend(f"  {value}: {path}" for value, path in others)
    else:
        lines.append("(2) 一時領域に別バージョンの型も無いため、(1)を取る。")
    return "\n".join(lines)


def _types_version(path: pathlib.Path) -> str | None:
    try:
        with path.open(encoding="utf-8") as stream:
            header = stream.readline().strip()
    except OSError, UnicodeError:
        header = ""
    match = re.fullmatch(r"// Written by Claude Code (\d+\.\d+\.\d+)\.", header)
    return match[1] if match else None


def _report_types(label: str, paths: list[pathlib.Path], remedy: str, current: str | None = None) -> None:
    """使用した型のすべてのバージョンを示し、すべてがPATH上のclaudeと同じときだけ一致を出力する。  pyfltr: allow-comment

    1つでも異なるか分からない型があれば、結果を暫定と警告する（tscの終了値は変えない）。
    """
    versions = [_types_version(path) for path in paths]
    current = current or _claude_version()
    if len(paths) == 1:
        shown = versions[0] or "バージョン不明"
    else:
        shown = "、".join(f"{path.name}={version or 'バージョン不明'}" for path, version in zip(paths, versions, strict=True))
    print(f"{label}: {shown}、PATH上のClaude Code: {current or 'バージョン不明'}")
    if current and all(version == current for version in versions):
        print(f"{MATCH_LABEL}{current}")
        return
    print(
        f"警告: {label}（{shown}）が PATH上のClaude Code {current or 'バージョン不明'} と同じバージョンだと確かめられない。"
        f"この型で検査を続けるが、結果は暫定である。{remedy}",
        file=sys.stderr,
    )


def worktree_definitions(root: pathlib.Path) -> list[pathlib.Path]:
    plugin = root / "agent-toolkit"
    definitions = sorted((plugin / ".claude-plugin/types").rglob("*.d.ts"))
    definitions += sorted((root / ".claude-plugin/types").rglob("*.d.ts"))
    definitions += [path for path in (plugin / "types/claude-code.d.ts", root / "types/claude-code.d.ts") if path.is_file()]
    return definitions


def _npx_environment() -> dict[str, str]:
    """npxへ渡す環境として、pnpmの公開待機のキーを表記によらず除いた現在の環境を返す。  pyfltr: allow-comment

    pyfltrは検査の環境へこのキーを渡すが、npmはこのキーを知らず警告する。
    npmの公開待機は~/.npmrcのmin-release-ageが担い、依存のない固定版の取得はこのキーの有無で変わらない。
    """
    return {key: value for key, value in os.environ.items() if key.upper() != "NPM_CONFIG_MINIMUM_RELEASE_AGE"}


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--types", type=pathlib.Path, default=os.environ.get("FUNCTION_HOOKS_TYPES"))
    args = parser.parse_args()
    root = pathlib.Path.cwd()
    plugin = root / "agent-toolkit"
    version = "明示指定またはworktree内生成型"
    worktree_types = False
    if args.types is not None:
        definitions = [args.types.resolve()]
    else:
        definitions = worktree_definitions(root)
        worktree_types = bool(definitions)
        if not definitions:
            try:
                definitions, version = _bundled_types()
            except (OSError, UnicodeError) as error:
                print(
                    f"同梱型の読取に失敗した: {error}。ファイルの権限とUTF-8形式を確認し、"
                    "再実行するか、--typesまたはFUNCTION_HOOKS_TYPESで読み取れる型を指定する。",
                    file=sys.stderr,
                )
                return 2
    definitions = list(dict.fromkeys(path.resolve() for path in definitions))
    if args.types is not None and not definitions[0].is_file():
        print(
            f"明示した型が見つからない: {definitions[0]}。"
            "--typesかFUNCTION_HOOKS_TYPESのパスを直すか、指定を外して自動探索で再実行する。"
            "解消できない場合は、この出力を添えて開発担当へ報告する。",
            file=sys.stderr,
        )
        return 2
    if not definitions or any(not path.is_file() for path in definitions):
        print(
            _missing_bundled_guidance(version) + "\n解消できない場合は、この出力を添えて開発担当へ報告する。",
            file=sys.stderr,
        )
        return 2
    if args.types is not None:
        _report_types(
            "明示した型",
            definitions,
            "バージョンを揃える場合は実行中のClaude Codeで型を生成し、--typesまたはFUNCTION_HOOKS_TYPESで指定する。",
        )
    elif worktree_types:
        _report_types(
            "worktree内の生成型",
            definitions,
            "同じバージョンで確かめるには、worktree内の生成型を同じバージョンで作り直すか消してから再実行する。",
        )
    else:
        _report_types("一時領域の同梱型", definitions, "", current=version)
    sources = sorted(path.resolve() for path in (plugin / "hooks").rglob("*") if path.suffix in {".ts", ".tsx"})
    config = {
        "compilerOptions": {
            "target": "es2023",
            "lib": ["es2023"],
            "types": [],
            "module": "esnext",
            "moduleResolution": "bundler",
            "strict": True,
            "noUncheckedIndexedAccess": True,
            "noEmit": True,
            "skipLibCheck": False,
            "jsx": "react",
            "jsxFactory": "h",
            "jsxFragmentFactory": "Fragment",
            "allowImportingTsExtensions": True,
        },
        "files": [str(path) for path in [*definitions, *sources]],
    }
    with tempfile.TemporaryDirectory(prefix="function-hooks-types-") as directory:
        setting = pathlib.Path(directory) / "tsconfig.json"
        setting.write_text(json.dumps(config), encoding="utf-8")
        result = run_subprocess(
            [
                shutil.which("npx") or "npx",
                "--yes",
                "-p",
                "typescript@5.9.3",
                "tsc",
                "--project",
                str(setting),
                "--pretty",
                "false",
            ],
            timeout=120,
            env=_npx_environment(),
        )
        if result is None:
            print(
                "TypeScriptの起動に失敗した。Node.js・npmの導入と接続を確認して再実行する。"
                "解消できない場合は、この出力を添えて開発担当へ報告する。",
                file=sys.stderr,
            )
            return 2
        print(result.stdout, end="")
        print(result.stderr, end="", file=sys.stderr)
        return result.returncode


if __name__ == "__main__":
    sys.exit(main())
