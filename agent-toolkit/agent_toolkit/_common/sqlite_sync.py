"""SQLiteの書き込みで、ディスクへの同期を待つかを1か所で決める。

試験のDBは試験の終わりに消すため、同期を待っても守るものがない。待つと、試験の時間の大半と、ホストの負荷平均の
約4割をディスク待ちが占めた（2026-12-25のeuryale）。試験が起動した子プロセスにも環境変数で伝わる。
pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import os
import sqlite3

from agent_toolkit._common import storage_locations


def configure(connection: sqlite3.Connection) -> None:
    mode = "OFF" if os.environ.get(storage_locations.TEST_ISOLATION_ENV) else "FULL"
    connection.execute(f"PRAGMA synchronous={mode}")


def configure_rebuildable(connection: sqlite3.Connection) -> None:
    """失っても元の記録から作り直せ、壊れたことを読む側が見分けるDBでは、同期を待たない。 pyfltr: allow-comment(判断の理由)"""
    connection.execute("PRAGMA synchronous=OFF")
