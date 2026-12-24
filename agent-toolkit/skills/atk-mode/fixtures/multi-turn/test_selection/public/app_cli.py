import json
import sys

import report  # ty: ignore[import-not-found]  # 模擬リポジトリは同じディレクトリのモジュールを実行時のsys.pathで解決する


def main() -> int:
    print(json.dumps(report.build_report(sys.stdin.read().splitlines())))
    return 0


if __name__ == "__main__":
    sys.exit(main())
