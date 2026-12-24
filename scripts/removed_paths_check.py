"""基点からHEADまでに消した・改名したファイルのパスを、同じ範囲で変わったファイルが参照していないか探す。  pyfltr: allow-comment

複数レーンを合成した候補で、一方のレーンが消したファイルを他方のレーンの変更（試験の読み先、文書の参照）が
参照する不整合を、統合時の検証より前の短い検査で見つける。
探すのは基点からHEADまでに追加・変更したファイルに限り、`docs/`の記録（履歴として旧パスを述べる文）は除く。
変わっていないファイルは消した側のレーンにも同じ内容であるため、合成で新たに生じる参照は変わったファイルにだけ現れる。
追跡ファイルの全体を探すと、試験のデータや許可の一覧に残る旧パスの誤検出が増える。
パス全体に加え、ファイル名がHEADの他のファイルと重ならないときはファイル名でも探す。
"""

from __future__ import annotations

import argparse
import io
import pathlib
import re
import subprocess
import sys

from check_rejection import Check

_EXCLUDED_PREFIXES = ("docs/",)


def _git(root: pathlib.Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, encoding="utf-8", check=True).stdout


def removed_paths(root: pathlib.Path, base: str) -> list[str]:
    output = _git(root, "diff", "--name-status", "--no-renames", "--diff-filter=D", f"{base}..HEAD")
    return [line.split("\t", 1)[1] for line in output.splitlines() if line.startswith("D\t")]


def changed_files(root: pathlib.Path, base: str) -> list[str]:
    output = _git(root, "diff", "--name-only", "--no-renames", "--diff-filter=AM", f"{base}..HEAD")
    return [path for path in output.splitlines() if path and not path.startswith(_EXCLUDED_PREFIXES)]


def references(root: pathlib.Path, base: str) -> dict[str, list[str]]:
    """消したパスごとに、変わったファイルの中の参照（`<ファイル>:<行>`）を返す。  pyfltr: allow-comment"""
    removed = removed_paths(root, base)
    changed = changed_files(root, base)
    if not removed or not changed:
        return {}
    remaining = {pathlib.PurePosixPath(path).name for path in _git(root, "ls-files").splitlines()}
    found: dict[str, list[str]] = {}
    for path in removed:
        name = pathlib.PurePosixPath(path).name
        needles = [path] if name in remaining else [path, name]
        # 改名で前に語を足したファイル（`queue.py`から`lane_queue.py`）を、旧い名前の参照と数えない。  pyfltr: allow-comment
        pattern = re.compile(rf"(?<![\w.-])(?:{'|'.join(map(re.escape, needles))})", re.ASCII)
        hits = []
        for relative in changed:
            try:
                lines = (root / relative).read_text(encoding="utf-8").splitlines()
            except UnicodeDecodeError, FileNotFoundError:
                continue
            hits.extend(f"{relative}:{number}" for number, line in enumerate(lines, start=1) if pattern.search(line))
        if hits:
            found[path] = hits
    return found


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(
        description="基点からHEADまでに消した・改名したファイルへの、同じ範囲で変わったファイルの参照を探し、あれば終了1とする。"
    )
    parser.add_argument("base", help="基点のコミット（合成した候補では統合先の完全OID）")
    args = parser.parse_args(argv)
    found = references(pathlib.Path.cwd(), args.base)
    for path, hits in found.items():
        print(f"消したファイル{path}への参照が残る: {', '.join(hits)}")
    if found:
        print("参照先を残ったファイルへ付け替えるか、参照を除いてから統合時の検証を始める。")
    if found:
        print(Check.MISTAKE, file=sys.stderr)
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
