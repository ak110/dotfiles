"""レーンの候補が統合の前に要る検証を続けて実行する。  pyfltr: allow-comment

`atk run-script lane-run`が、レビューの前と、統合先を取り込んだ後に呼ぶ（`pyproject.toml`の`[tool.agent-toolkit.lane-run]`）。
範囲試験は候補HEADの成功記録があれば省き、範囲を選べない時は候補のCI全体で代える。
"""

import argparse
import pathlib
import sys

import ci_candidate
import lane_pytest_impact
import verification_records


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("base", help="統合先との分岐点のcommit。HEADの祖先を指定する。")
    base = parser.parse_args(argv).base
    if verification_records.head_without_impact_record(pathlib.Path.cwd(), base) is not None:
        code = lane_pytest_impact.main([])
        if code == lane_pytest_impact.FULL_RUN_EXIT:
            return ci_candidate.main([base])
        if code:
            return code
    return ci_candidate.main(["--required-only", base])


if __name__ == "__main__":
    sys.exit(main())
