"""`pyproject.toml`の`[tool.agent-toolkit.exec-review]`の`head-check`から呼ばれ、終了1で依頼を止める。
pyfltr: allow-comment(連動先)
"""

from __future__ import annotations

import pathlib
import sys

import verification_records


def main(argv: list[str]) -> int:
    [head] = argv
    if not verification_records.review_static_unfinished(pathlib.Path.cwd(), head):
        return 0
    print("最後の`--review-static`が失敗したか、まだ終わっていない")
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
