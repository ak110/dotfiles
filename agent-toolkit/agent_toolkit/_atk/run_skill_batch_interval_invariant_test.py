"""自動振り返りの起動入力が、終了契約（完了報告の手順書）と、batchだけの手順書の所在を示すことを検査する。"""

import io
import json
import pathlib
import sys

import pytest

from agent_toolkit import hook
from agent_toolkit._atk.run_skill_test import _engine_env
from agent_toolkit._atk.wi.run_skill_scope_invariant_test import _skill_invocation

# pytestがモジュールの属性から取得する共有fixtureを公開する。
__all__ = ["_engine_env", "_skill_invocation"]


@pytest.mark.parametrize("mode", [None, "batch"])
def test_goal_separates_child_completion_from_launcher_verification(mode, skill_invocation, monkeypatch, capsys):
    scope = "agent-toolkit:review-session" + (" batch" if mode else "")
    data = skill_invocation("agent-toolkit:review-session", mode, scope)
    assert data["mode"] == mode
    with monkeypatch.context() as scoped:
        scoped.setenv("AGENT_TOOLKIT_SESSION_START_INPUT", json.dumps(data))
        payload = json.dumps({"hook_event_name": "SessionStart", "source": "startup"}).encode("utf-8")
        scoped.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(payload)))
        assert hook.main(["rules_context"]) == 0
    context = json.loads(capsys.readouterr().out)["hookSpecificOutput"]["additionalContext"]
    assert str(pathlib.Path("report-to-user/SKILL.md")) in context
    assert ("review-session/references/batch.md" in context) is (mode == "batch")
