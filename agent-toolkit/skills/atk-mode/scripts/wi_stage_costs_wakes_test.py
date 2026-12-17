"""オーケストレーターの消費を、起こした契機ごとに分ける集計。  pyfltr: allow-comment"""

from __future__ import annotations

import json
import pathlib
from typing import Any

import pytest
from agent_toolkit._atk.loop import supervisor_lines
from agent_toolkit._testing.session_evidence_support import write_jsonl
from wi_stage_costs_records import wake_kind
from wi_stage_costs_test import ORCHESTRATOR, SUPERVISOR, _run

_MODEL = "claude-sonnet-5"
_REPEATED = supervisor_lines.item_line(
    {"id": "end-2", "session": "a", "status": "completed", "body": "/events/2.md", "repeat": True, "next_action": "応答待ち"}
)


@pytest.mark.parametrize(
    ("lines", "expected"),
    [
        (["- [notice-1] 担当 a", "- [end-2] 担当 a", "- 定期: queue"], "担当の通知"),
        (["- [end-2] 担当 a", "    - [notice-9] 本文の引用"], "担当の終了だけ"),
        (["- 定期: queue", "- [audit-3] 監査役の結果。伝言は無い。"], "定期の仕事だけ"),
        (["- [audit-3] 監査役の伝言。処置する"], "監査役の伝言だけ"),
        (["- 交代: 前任", "- [msg-1] ユーザー"], "引き継ぎの受領"),
        (["- [msg-1] ユーザー", "- [end-2] 担当 a"], "ユーザーの伝言・回答"),
        (["- [release-1] ユーザーが伝言を取り消した", "- 定期: queue"], "ユーザーの伝言・回答"),
        (["- 定期: queue", _REPEATED], "定期の仕事だけ"),
        (["- リリースの便", _REPEATED], "リリースの締切だけ"),
        ([_REPEATED, "- [audit-3] 監査役の伝言。処置する"], "監査役の伝言だけ"),
        ([_REPEATED], "担当の終了だけ"),
        ([_REPEATED, "- [end-9] 担当 b のturnが終わった。"], "担当の終了だけ"),
        (["- 確認: 起こした"], "その他"),
    ],
)
def test_a_wake_is_named_by_its_most_important_item(lines: list[str], expected: str) -> None:
    assert wake_kind("<atk-auto>x</atk-auto>\n[スーパーバイザーから 12-06 10:00]\n" + "\n".join(lines)) == expected


def test_other_prompts_are_not_wakes() -> None:
    assert wake_kind("- 定期: queue") is None


def test_period_splits_the_orchestrator_cost_by_wake(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    homes = {name: tmp_path / name for name in ("state", "codex", "claude")}
    supervisor = homes["state"] / "process-loop" / "supervisor" / "state.json"
    supervisor.parent.mkdir(parents=True)
    supervisor.write_text(
        json.dumps({"supervisor_id": SUPERVISOR, "orchestrators": [{"session_id": ORCHESTRATOR}]}), encoding="utf-8"
    )

    def said(minute: int, prompt: str, text: str) -> dict[str, Any]:
        at = f"2026-12-06T12:{minute:02}:00Z"
        return {"type": "user", "timestamp": at, "promptId": prompt, "message": {"role": "user", "content": text}}

    def answered(minute: int, ident: str, read: int) -> dict[str, Any]:
        usage = {"input_tokens": 0, "output_tokens": 0, "cache_read_input_tokens": read}
        message = {"id": ident, "model": _MODEL, "usage": usage}
        return {"type": "assistant", "timestamp": f"2026-12-06T12:{minute:02}:30Z", "message": message}

    periodic = "[スーパーバイザーから 12-06 21:00]\n- 定期: queue"
    write_jsonl(
        homes["claude"] / "projects" / "p" / f"{ORCHESTRATOR}.jsonl",
        [
            said(0, "p0", "オーケストレーターとして動く"),
            answered(0, "r0", 100),
            answered(1, "r1", 300),
            said(2, "p1", periodic),
            answered(2, "r2", 400),
            said(3, "p2", "[スーパーバイザーから 12-06 21:10]\n- [end-2] 担当 a"),
            answered(3, "r3", 500),
            said(4, "p3", periodic),
            answered(4, "r4", 600),
        ],
    )
    period = ("--since", "2026-12-06T00:00:00Z", "--until", "2026-12-07T00:00:00Z")
    api = _run(homes, capsys, "period", *period)["api_cost"]
    wakes = api["orchestrator_wakes"]
    assert {kind: (row["turns"], row["responses"], row["mean_context_tokens"]) for kind, row in wakes.items()} == {
        "定期の仕事だけ": (2, 2, 500),
        "担当の終了だけ": (1, 1, 500),
        "起動した最初のturn": (1, 2, 200),
    }
    assert list(wakes)[0] == "定期の仕事だけ", "費用の大きい順に並べる"
    assert sum(row["known_usd"] for row in wakes.values()) == pytest.approx(api["known_usd_by_role"]["オーケストレーター"])
