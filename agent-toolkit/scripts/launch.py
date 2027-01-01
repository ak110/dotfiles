# /// script
# requires-python = ">=3.15,<4.0"
# dependencies = [
#     "argcomplete>=3.6.3",
#     "claude-agent-sdk>=0.2.144,<0.3",
#     "cryptography>=50.0.2",
#     "fido2>=2.3.0",
#     "filelock>=3.30",
#     # hypercorn 0.19.0〜0.19.2は停止時にgraceful_timeoutより前にserver.close_clients()で全接続を閉じるため、
#     # 停止中の503応答とSSEの終端が届かない。graceful_timeout中に進行中リクエストの応答送信が通るバージョンが出たら外す。
#     "hypercorn<0.19",
#     "markdown-it-py[linkify]>=4.0.0",
#     "mcp>=2.0.0,<3",
#     "mdit-py-plugins>=0.6",
#     "pillow",
#     "platformdirs>=4.0",
#     "psutil>=6",
#     "pydantic>=2",
#     "pyfltr2>=3.38.0",
#     "pygments",
#     "pytilpack2[quart]>=1.60.2",
#     "pywebpush>=2.5.0",
#     "pyyaml",
#     "requests>=2.32.5",
#     # 再帰inotify監視がKeyErrorで停止するバージョンを除外する（PYTHONDEVMODE=1のbrowser-e2eで再現）。
#     "watchdog>=6.0.0,!=7.0.0",
# ]
#
# [tool.uv]
# # サプライチェーン攻撃対策: 公開直後の新バージョンは1日待ってから取り込む
# exclude-newer = "1 day"
# exclude-newer-package = { pyfltr2 = false, pytilpack2 = false }
# ///
"""処理の本体は`agent_toolkit/_agents_server/launch_runtime.py`に置く。
Pythonは起動対象のファイルを毎回コンパイルし、インポートしたモジュールだけコンパイル結果を再利用するためである。
pyfltr: allow-comment(外部制約)
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agent_toolkit._agents_server import launch_runtime  # noqa: E402

if __name__ == "__main__":
    sys.exit(launch_runtime.main())
