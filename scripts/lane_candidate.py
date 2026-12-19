"""レーンの候補が統合の前に要る検証を続けて実行する。  pyfltr: allow-comment

`atk run-script lane-run`が、レビューの前と、統合先を取り込んだ後に呼ぶ（`pyproject.toml`の`[tool.agent-toolkit.lane-run]`）。
Pythonファイルか役割文書を変えた候補は、CI全体の成功記録が無い時に候補のCIを通す。
"""

import argparse
import pathlib
import sys

import ci_candidate
import pyfltr_precommit
import verification_records
from agent_toolkit import wait_ci
from agent_toolkit._git import command as git
from agent_toolkit._git.commit_format import verify_publication_candidate

_RETRY_CI = 75


def _candidate_ci(argv: list[str]) -> int:
    code = ci_candidate.main(argv)
    if code in {wait_ci.EXIT_TIMEOUT, wait_ci.EXIT_GH_ERROR, wait_ci.EXIT_NO_RUNS}:
        print("候補CIの判定待ち。次の操作: 上の`ci-candidate:`の案内に従い、同じ検証を再実行する。", file=sys.stderr)
        return _RETRY_CI
    return code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("base", help="統合先との分岐点のcommit。HEADの祖先を指定する。")
    parser.add_argument("--target-branch", default="develop", help="統合先のローカルブランチ。単独実行で省略するとdevelop。")
    args = parser.parse_args(argv)
    root, base = pathlib.Path.cwd(), args.base
    try:
        publication = verify_publication_candidate(root, git.output(["rev-parse", "HEAD"], root), args.target_branch)
    except ValueError as error:
        print(f"{error}\n次の操作: 候補の書式と公開先の取得済みの基点を確認し、同じ検証を再実行する。", file=sys.stderr)
        return 1
    if publication["status"] == "unverified":
        print(f"公開候補のcommit書式は未確認: {publication['reason']}", file=sys.stderr)
    if code := pyfltr_precommit.main(["--review-static", base]):
        return 1 if code == _RETRY_CI else code
    if verification_records.head_without_impact_record(root, base) is not None:
        return _candidate_ci([base])
    return _candidate_ci(["--required-only", base])


if __name__ == "__main__":
    sys.exit(main())
