"""CIのpytestで、testscopeの依存の記録から今回の変更が影響する試験を選ぶ。  pyfltr: allow-comment

作業ツリーの内容を`.testscope/map.json`の記録時の内容と比べ、影響する試験のnode IDを標準出力へ1行に1件ずつ出す。
出力はpytestの引数ファイル（`pytest @FILE`）として渡せる。分割の全nodeを引数へ並べると1MBを超えるため、ファイルで渡す。
選ぶ単位はファイルで、選んだファイルのうち`--test-shard`の分割に入るnodeを出す。
変更した試験ファイル、記録に無い試験（新しい関数・パラメータ・分割の移動）を収集したファイル、
記録の届かない子プロセスを起動したファイル（`agent_toolkit._testing.impact_boundary`）は、記録の照合によらず選ぶ。
影響する試験が無ければ何も出さず終了0。全件が必要な時（記録が無い、形式が違う、ファイルモードの変更、影響範囲を限定できないファイルの変更、収集の失敗）は
理由を標準エラーへ出して終了3。

pyfltrの影響選択は選定の子プロセスを20秒で打ち切り、本リポジトリでは依存の索引の構築がそれを超えて毎回全件へ戻っていた。
本スクリプトは時間の上限を設けずに1回だけ選定し、選んだnodeをpytestへ直接渡す。
"""

import argparse
import os
import pathlib
import sys
import time

from agent_toolkit._common import process_tree
from agent_toolkit._testing import impact_boundary
from testscope import selection

FULL_RUN_EXIT = 3
_UNSCOPED_NAMES = frozenset({"conftest.py", ".gitignore"})
# 試験の外（静的検査、分割の配分）だけが読み、合否を変えない生成物。変更されても全件へ戻さない。  pyfltr: allow-comment
_RESULT_NEUTRAL = frozenset({".pyfltr-comment-baseline.json", "agent-toolkit/agent_toolkit/_testing/test_durations.json"})


def select_nodes(root: pathlib.Path, targets: list[str], shard: str | None) -> tuple[list[str] | None, str]:
    """影響する試験のnode IDと選定の説明を返す。全件が必要な時はnodeの代わりにNoneを返す。  pyfltr: allow-comment"""
    mapping = selection.load_map(str(root))
    if mapping is None or mapping.get("_from"):
        return None, "依存の記録が無い"
    if mapping.get("python") != sys.version.split()[0] or not mapping.get("tests"):
        return None, "記録の形式またはPythonのバージョンが不一致"
    boundary = impact_boundary.load(root)
    if boundary is None:
        return None, "記録の届かない子プロセスの記録が無い"
    recorded_modes, current_modes = impact_boundary.load_modes(root), impact_boundary.git_modes(root)
    if recorded_modes is None or current_modes is None:
        return None, "比較するファイルモードの記録が無い"
    mode_changes = sorted(p for p in recorded_modes.keys() & current_modes.keys() if recorded_modes[p] != current_modes[p])
    if mode_changes:
        return None, f"ファイルモードの変更: {', '.join(mode_changes)}"
    if os.sep != "/":
        mapping["deps"] = [d[:2] + d[2:].replace(os.sep, "/") if d[:2] in ("f:", "r:", "d:") else d for d in mapping["deps"]]
    found = selection.compute(str(root), mapping)
    if found.full:
        return None, found.full
    unscoped = [f for f in found.changed if pathlib.PurePosixPath(f).name in _UNSCOPED_NAMES]
    unobserved = [f for f in found.unobserved if f not in _RESULT_NEUTRAL]
    if unobserved or unscoped:
        return None, f"影響範囲を限定できないファイルの変更: {', '.join(unobserved + unscoped)}"
    collected = _collected_nodes(root, targets, shard)
    if collected is None:
        return None, "試験の収集に失敗"
    unrecorded = {_file(node) for node in collected if node not in mapping["tests"]}
    affected = {_file(node) for node in found.tests}
    boundary_files = {_file(node) for node in boundary} if found.changed else set()
    changed = set(found.changed)
    files = {
        path
        for path in {_file(node) for node in collected}
        if path in changed
        or path in unrecorded
        or path in affected
        or path in boundary_files
        or any(path == prefix or path.startswith(prefix.rstrip("/") + "/") for prefix in found.paths)
    }
    selected = [node for node in collected if _file(node) in files]
    return (
        selected,
        f"変更{len(found.changed)}件・未記録の試験{len(unrecorded)}ファイル・記録の届かない子プロセス{len(boundary_files)}ファイルから、"
        f"収集{len(collected)}件中{len(selected)}件（{len(files)}ファイル）を選択",
    )


def _file(node: str) -> str:
    return node.split("::", 1)[0]


def _collected_nodes(root: pathlib.Path, targets: list[str], shard: str | None) -> list[str] | None:
    shard_args = [f"--test-shard={shard}"] if shard else []
    completed = process_tree.run_with_timeout(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider", *shard_args, *targets],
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
    parser.add_argument("--test-shard", metavar="INDEX/COUNT", help="記録と同じpytestの分割を収集に渡す")
    parser.add_argument("targets", nargs="+", help="選定の範囲の試験ファイル（リポジトリルートからの相対パス）")
    args = parser.parse_args()
    started = time.monotonic()
    selected, summary = select_nodes(pathlib.Path.cwd(), args.targets, args.test_shard)
    elapsed = time.monotonic() - started
    if selected is None:
        print(f"影響選択: 全件を実行する（{summary}、{elapsed:.1f}秒）", file=sys.stderr)
        return FULL_RUN_EXIT
    print(f"影響選択: {summary}（{elapsed:.1f}秒）", file=sys.stderr)
    sys.stdout.write("".join(f"{node}\n" for node in selected))
    return 0


if __name__ == "__main__":
    sys.exit(main())
