"""期限を過ぎた配布物の複製を、新しい複製を作った時に消す独立したプロセス。

複製は更新のたびに増えるため、日次の掃引だけでは期限を過ぎた分がたまる。
削除は数十秒かかりうるため、複製を作った側の起動を待たせないよう切り離す。 pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import sys
import time

from agent_toolkit._agents_server import logging_config
from agent_toolkit._atk import managed_temp


def main() -> int:
    logging_config.configure_logging()
    managed_temp.remove_expired_plugin_copies(time.time())
    return 0


if __name__ == "__main__":
    sys.exit(main())
