"""レーンの候補が統合の前に要る検証を続けて実行する。  pyfltr: allow-comment

`atk run-script lane-run`が、レビューの前と、統合先を取り込んだ後に呼ぶ（`pyproject.toml`の`[tool.agent-toolkit.lane-run]`）。
レビューの前は手元の検査までとし、手元で確かめられない変更だけを候補のCIに通す。
統合先を取り込んだ後（`--integration`）は、統合の順番を待って候補のCI全体を通す。
"""

import argparse
import pathlib
import sys

import ci_candidate
import pyfltr_precommit
from agent_toolkit import wait_ci
from agent_toolkit._git import command as git
from agent_toolkit._git.commit_format import verify_publication_candidate

_RETRY_CI = 75
_INTEGRATION_TIMEOUT = 3 * 60 * 60
"""lane-runは判定待ちで止まるため、前のレーンのCIと統合が続く間も1回の起動で待てる秒数にする。  pyfltr: allow-comment"""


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
    parser.add_argument(
        "--integration", action="store_true", help="統合の順番を待ち、最新の統合先を取り込んだ候補をCI全体に通す。"
    )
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
    if args.integration:
        return _candidate_ci(["--timeout", str(_INTEGRATION_TIMEOUT)])
    return _candidate_ci(["--required-only", base])


if __name__ == "__main__":
    sys.exit(main())
