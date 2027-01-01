from __future__ import annotations

from types import SimpleNamespace as _SimpleNamespace


class TaskManager(_SimpleNamespace):
    def launcher_record_context(self) -> dict[str, str]:
        return {"status": "unresolved"}

    def launcher_session_id(self) -> None:
        pass
