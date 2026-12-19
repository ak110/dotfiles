#!/usr/bin/env python3
"""会話から伏せる値の一覧を、ツール結果を置き換えるmod（`hooks/redact_secrets.ts`）へJSONで渡す。  pyfltr: allow-comment

値を含むため、modがメモリで受け取る標準出力だけへ書く。
"""

import json
import sys

from agent_toolkit._atk import secret_values


def main() -> int:
    json.dump(secret_values.exported(secret_values.collect()), sys.stdout)
    return 0


if __name__ == "__main__":
    sys.exit(main())
