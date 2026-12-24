#!/usr/bin/env python3
"""値を含むため、modがメモリで受け取る標準出力だけへ書く。 pyfltr: allow-comment(判断の理由)"""

import json
import sys

from agent_toolkit._atk import secret_values


def main() -> int:
    json.dump(secret_values.exported(secret_values.collect()), sys.stdout)
    return 0


if __name__ == "__main__":
    sys.exit(main())
