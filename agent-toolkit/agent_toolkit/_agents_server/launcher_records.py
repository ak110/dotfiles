from __future__ import annotations

import logging

from agent_toolkit._agents_server import manager_types, record_paths

_LOG = logging.getLogger("agent-toolkit.agents-server.mcp")


def launcher_record(launcher: str | None) -> manager_types.LauncherRecord:
    """`start`が委譲先へ付ける委譲元の記録（`kind="launcher-record"`）を作る。

    使う側は明示された出所や取得済みの`record`・`line`を優先し、この記録も元の発話と一致するかを確かめる。
    pyfltr: allow-comment(判断の理由)
    """
    if launcher is None:
        return {"status": "unresolved"}
    try:
        record = record_paths.find_session_record(launcher)
    except OSError as error:
        # 記録の所在を表示する公開操作も同じ探索を実行するため回復の手段にならない。
        # 失敗した探索対象のパスは例外が保持するので、それを案内に使う。 pyfltr: allow-comment(判断の理由)
        _LOG.warning(
            "委譲元の記録を探索中に読取に失敗しました: session_id=%s、対象=%s。対象のパスの存在と読取権限を確認してください",
            launcher,
            error.filename if error.filename is not None else "不明（直後の例外を参照）",
            exc_info=True,
        )
        return {"launcher_session_id": launcher, "status": "unreadable", "reason": str(error)}
    if record is None or not record.paths:
        return {"launcher_session_id": launcher, "status": "missing"}
    if len(record.paths) != 1:
        return {
            "launcher_session_id": launcher,
            "record_engine": record.engine,
            "status": "ambiguous",
            "record_candidates": [str(p.resolve()) for p in record.paths],
        }
    return {
        "launcher_session_id": launcher,
        "record_engine": record.engine,
        "status": "resolved",
        "record_path": str(record.paths[0].resolve()),
    }
