from __future__ import annotations

import pathlib

import pytest

from agent_toolkit._agents_server import agent_operations
from agent_toolkit._testing import manager_conversation
from agent_toolkit._testing.agents_server_support import _manager_with_fake, _observed_input_params, _recording_candidates


def _write_review_plan(root: pathlib.Path) -> None:
    (root / "plan.md").write_text("# 計画\n## 概要\n### 計画メタ情報\n- 関連WI: なし\n", encoding="utf-8")


async def _start_exec_review_session(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path):
    _write_review_plan(tmp_path)
    _recording_candidates(monkeypatch)
    async with _manager_with_fake("codex") as (manager, backend):
        manager_conversation.use(monkeypatch, manager)
        started = await agent_operations.start(
            str(tmp_path),
            subagent_md_path="exec-review",
            extra_params=_observed_input_params("exec-review.subagent.md", tmp_path),
        )
        return manager, backend, started
