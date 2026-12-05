"""CIの直下pytestで、testscopeの依存の記録から今回の変更が影響する試験ファイルを選ぶ。  pyfltr: allow-comment

作業ツリーの内容を`.testscope/map.json`の記録時の内容と比べ、影響する試験ファイルを標準出力へNUL区切りで出す。
変更した試験ファイルと、記録に無い試験（新しい関数・パラメータ）を収集したファイルは、記録の照合によらず選ぶ。
影響する試験が無ければ何も出さず終了0。全件が必要な時（記録が無い、形式が違う、影響範囲を限定できないファイルの変更、収集の失敗）は理由を標準エラーへ出して終了3。

pyfltrの影響選択は選定の子プロセスを20秒で打ち切り、本リポジトリでは依存の索引の構築がそれを超えて毎回全件へ戻っていた。
本スクリプトは時間の上限を設けずに1回だけ選定し、選んだファイルをpytestへ直接渡す。
"""

import argparse
import os
import pathlib
import sys
import time

from agent_toolkit._common import process_tree
from testscope import selection

FULL_RUN_EXIT = 3
_UNSCOPED_NAMES = frozenset({"conftest.py", ".gitignore"})


def select_files(root: pathlib.Path, targets: list[str]) -> tuple[list[str] | None, str]:
    """影響する試験ファイルと選定の説明を返す。全件が必要な時はファイルの代わりにNoneを返す。  pyfltr: allow-comment"""
    mapping = selection.load_map(str(root))
    if mapping is None or mapping.get("_from"):
        return None, "依存の記録が無い"
    if mapping.get("python") != sys.version.split()[0] or not mapping.get("tests"):
        return None, "記録の形式またはPythonのバージョンが不一致"
    if os.sep != "/":
        mapping["deps"] = [d[:2] + d[2:].replace(os.sep, "/") if d[:2] in ("f:", "r:", "d:") else d for d in mapping["deps"]]
    found = selection.compute(str(root), mapping)
    if found.full:
        return None, found.full
    unscoped = [f for f in found.changed if pathlib.PurePosixPath(f).name in _UNSCOPED_NAMES]
    if found.unobserved or unscoped:
        return None, f"影響範囲を限定できないファイルの変更: {', '.join(found.unobserved + unscoped)}"
    collected = _collected_nodes(root, targets)
    if collected is None:
        return None, "試験の収集に失敗"
    unrecorded = {node.split("::", 1)[0] for node in collected if node not in mapping["tests"]}
    affected = {node.split("::", 1)[0] for node in found.tests}
    changed = set(found.changed)
    selected = [
        target
        for target in targets
        if target in changed
        or target in unrecorded
        or target in affected
        or any(target == prefix or target.startswith(prefix.rstrip("/") + "/") for prefix in found.paths)
    ]
    return (
        selected,
        f"変更{len(found.changed)}件・未記録の試験{len(unrecorded)}ファイルから{len(targets)}ファイル中{len(selected)}ファイルを選択",
    )


def _collected_nodes(root: pathlib.Path, targets: list[str]) -> list[str] | None:
    completed = process_tree.run_with_timeout(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider", *targets],
        cwd=root,
        env={**os.environ, "TESTSCOPE": "off"},
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode not in (0, 5):
        sys.stderr.write(completed.stdout[-4000:])
        return None
    return [line for line in completed.stdout.splitlines() if "::" in line]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("targets", nargs="+", help="選定の範囲の試験ファイル（リポジトリルートからの相対パス）")
    args = parser.parse_args()
    started = time.monotonic()
    selected, summary = select_files(pathlib.Path.cwd(), args.targets)
    elapsed = time.monotonic() - started
    if selected is None:
        print(f"影響選択: 全件を実行する（{summary}、{elapsed:.1f}秒）", file=sys.stderr)
        return FULL_RUN_EXIT
    print(f"影響選択: {summary}（{elapsed:.1f}秒）", file=sys.stderr)
    sys.stdout.write("".join(f"{path}\0" for path in selected))
    return 0


if __name__ == "__main__":
    sys.exit(main())
