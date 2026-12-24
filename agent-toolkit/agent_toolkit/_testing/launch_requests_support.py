from __future__ import annotations

import pathlib
from types import SimpleNamespace as _SimpleNamespace


def _prepare_exec_review_plan(root: pathlib.Path) -> None:
    (root / "plan.md").write_text("# 計画\n## 概要\n### 計画メタ情報\n- 関連WI: なし\n", encoding="utf-8")


class TaskManager(_SimpleNamespace):
    def launcher_record_context(self) -> dict[str, str]:
        return {"status": "unresolved"}

    def launcher_session_id(self) -> None:
        pass
