"""操作を頼んだ会話の識別と、担当の結果の届け先を、担当の状態を持たずに求める。  pyfltr: allow-comment"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping

from agent_toolkit._agents_server import manager_types, record_paths, shared_layout, shared_roots, state
from agent_toolkit._agents_server.file_operations import run_file_operation
lazy from agent_toolkit._agents_server import manager

_LOG = logging.getLogger("agent-toolkit.agents-server.mcp")


class CallerConversation:
    """MCPのツールと`atk agents`を呼び出した会話。  pyfltr: allow-comment"""

    def __init__(self, identity: shared_roots.StatusFileIdentity, environment: Mapping[str, str]) -> None:
        self._identity = identity
        self._codex_thread_id = environment.get("CODEX_THREAD_ID")

    @property
    def root_session_id(self) -> str:
        return self._identity.root_session_id

    @property
    def file_name(self) -> str:
        """結果を待つ側の区別に使う名前。担当のDBの`owner_writer`と、古い状態ファイルの名前に当たる。  pyfltr: allow-comment"""
        return self._identity.file_name

    def launcher_session_id(self) -> str | None:
        """起動する担当の委譲元の会話を返す。  pyfltr: allow-comment

        委譲先自身の会話、所有ルート（プロセス専用ルートを除く）、環境の`CODEX_THREAD_ID`の順に解決する。
        """
        if (host := self._host_session_id()) is not None:
            return host
        if not self.root_session_id.startswith(shared_roots.PROCESS_ROOT_PREFIX):
            return self.root_session_id
        thread_id = self._codex_thread_id
        return thread_id if thread_id and shared_layout.valid_session_id(thread_id) else None

    def launcher_is_codex(self, session_id: str) -> bool:
        return session_id == self._codex_thread_id

    def launcher_record_context(self) -> manager_types.LauncherRecord:
        return launcher_record(self.launcher_session_id())

    async def has_weekly_limit_for_all(self, phase: str, launch_kind: state.LaunchKind, launch: manager_types.Launch) -> bool:
        """工程の全候補が週間上限に達したことを、この会話が起動した担当の記録から確かめる。  pyfltr: allow-comment"""
        launcher = await run_file_operation(self.launcher_session_id)
        async with manager.AgentsServerManager(launcher=launcher) as reader:
            return await reader.has_weekly_limit_for_all(phase, launch_kind, launch)

    def _host_session_id(self) -> str | None:
        writer_session_id = self._identity.host_session_id
        if writer_session_id is None:
            return None
        path = shared_layout.hosts_directory(self.root_session_id) / f"{writer_session_id}.json"
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except OSError, UnicodeError, json.JSONDecodeError:
            return writer_session_id
        host_session_id = payload.get("host_session_id") if isinstance(payload, dict) else None
        if (
            isinstance(payload, dict)
            and payload.get("version") == 1
            and isinstance(host_session_id, str)
            and shared_layout.valid_session_id(host_session_id)
        ):
            return host_session_id
        return writer_session_id


def launcher_record(launcher: str | None) -> manager_types.LauncherRecord:
    """`start`が委譲先へ付ける委譲元の記録（`kind="launcher-record"`）を作る。  pyfltr: allow-comment

    使う側は明示された出所や取得済みの`record`・`line`を優先し、この記録も元の発話と一致するかを確かめる。
    """
    if launcher is None:
        return {"status": "unresolved"}
    try:
        record = record_paths.find_session_record(launcher)
    except OSError as error:
        # 記録の所在を表示する公開操作も同じ探索を実行するため回復の手段にならない。  pyfltr: allow-comment
        # 失敗した探索対象のパスは例外が保持するので、それを案内に使う。  pyfltr: allow-comment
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
