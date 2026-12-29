from __future__ import annotations

import datetime
import json
import pathlib
from typing import Any

import pytest
from agent_toolkit._atk.loop.supervisor_lines import item_line
from agent_toolkit._testing.session_evidence_support import write_jsonl
from wi_stage_costs import main
from wi_stage_costs_period import cost_table
from wi_stage_costs_records import wake_kind
from wi_stage_costs_test import ORCHESTRATOR, SUPERVISOR, _run

_MODEL = "claude-sonnet-5"
_REPEATED = (
    "- [end-2] 担当 a のターンが終わった。状態 completed。本文 /events/2.md"
    "\n  本文は先に通知で届いた報告を指すだけで、新しい事項は無い。\n  次の操作: 応答待ち"
)


@pytest.mark.parametrize(
    ("lines", "expected"),
    [
        (["- [notice-1] 担当 a", "- [end-2] 担当 a", "- 定期: queue"], "担当の通知"),
        (["- [end-2] 担当 a", "    - [notice-9] 本文の引用"], "担当の終了だけ"),
        (["- 定期: queue", "- [audit-3] 監査役の結果。伝言は無い。"], "定期の仕事だけ"),
        (["- [audit-3] 監査役の伝言。処置する"], "監査役の伝言だけ"),
        (["- 交代: 前任", "- [msg-1] ユーザー"], "ユーザーの指示・回答"),
        (["- 交代: 前任"], "引き継ぎの受領だけ"),
        (["- [msg-1] ユーザー", "- [end-2] 担当 a"], "ユーザーの指示・回答"),
        (["- [release-1] ユーザーが伝言を取り消した", "- 定期: queue"], "ユーザーの指示・回答"),
        (["- 定期: queue", _REPEATED], "定期の仕事だけ"),
        (["- [periodic-queue-1800000000] 定期: queue", "- [audit-3] 監査役の結果。伝言は無い。"], "定期の仕事だけ"),
        (["- リリースの便", _REPEATED], "リリースの締切だけ"),
        ([_REPEATED, "- [audit-3] 監査役の伝言。処置する"], "監査役の伝言だけ"),
        ([_REPEATED], "担当の終了だけ"),
        ([_REPEATED, "- [end-9] 担当 b のターンが終わった。"], "担当の終了だけ"),
        (["- 確認: 起こした"], "その他"),
        ([item_line({"id": "awi-1", "awi": "a.md"}), "- [end-2] 担当 a"], "ユーザーの指示・回答"),
        ([item_line({"id": "policies-1", "policies": {"外れた": ["a.md"]}}), "- 定期: queue"], "ユーザーの指示・回答"),
        ([item_line({"id": "kept-msg-1", "text": "控えて", "keep": True})], "ユーザーの指示・回答"),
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
        "起動した最初のターン": (1, 2, 200),
    }
    assert list(wakes)[0] == "定期の仕事だけ", "費用の大きい順に並べる"
    assert sum(row["known_usd"] for row in wakes.values()) == pytest.approx(api["known_usd_by_role"]["オーケストレーター"])

    child = homes["claude"] / "projects" / "p" / ORCHESTRATOR / "subagents" / "agent-a.jsonl"
    write_jsonl(child, [answered(5, "child", 100_000)])
    paths = ["--state-dir", str(homes["state"]), "--claude-home", str(homes["claude"]), "--codex-home", str(homes["codex"])]
    for minute, count in ((5, 1), (4, 2)):
        since = f"2026-12-06T12:0{minute}:00Z"
        flags = ["--since", since, "--until", period[-1]]
        full = _run(homes, capsys, "period", *flags)
        assert full["api_cost"]["orchestrator_wakes"]["定期の仕事だけ"]["responses"] == count
        assert main(["period", *paths, *flags, "--table"]) == 0
        assert (
            capsys.readouterr().out
            == cost_table(
                full["api_cost"], {}, datetime.datetime.fromisoformat(since), datetime.datetime.fromisoformat(period[-1])
            )
            + "\n"
        )


def test_the_table_names_every_role_in_cost_order() -> None:
    wake = {"turns": 2, "responses": 10, "mean_context_tokens": 150_000, "known_usd": 20.0}
    api = {
        "known_usd": 80.0,
        "known_usd_by_role": {"監査役": 5.0, "オーケストレーター": 30.0, "実装": 45.0},
        "known_usd_by_use": {"自分の出力": {"claude": 20.0}, "手順書の読み取り": {"claude": 40.0, "codex": 20.0}},
        "adopted": 9,
        "unassigned_adoptions": ["20261216-000000-001.md"],
        "unassigned_adoption_reasons": {"別の場所": 1},
        "missing_sessions": ["lost"],
        "pruned": True,
        "orchestrator_wakes": {"担当の通知": wake},
        "by_model": {
            "claude-opus-5-5": {"known_usd": 50.0},
            "claude-sonnet-5-5": {"known_usd": 10.0},
            "gpt-6.3-astra": {"known_usd": 20.0},
        },
        "methods": {
            "by_method": {
                "exec": {"adopted": 8, "known_usd": 40.0, "usd_per_adopted": 5.0},
                "merge": {"adopted": 2, "known_usd": 10.0, "usd_per_adopted": 5.0},
                "other": {"adopted": 10, "known_usd": 30.0, "usd_per_adopted": 3.0},
            },
            "overhead_usd_per_adopted": 3.0,
            "weekly_forecast_usd": 7200.0,
        },
    }
    since = datetime.datetime(2026, 12, 16, 1, tzinfo=datetime.UTC)
    complete = {**api, "missing_sessions": [], "pruned": False}
    table = cost_table(complete, {"claude": 20.0}, since, since + datetime.timedelta(days=1)).splitlines()
    assert "| claude | 20.0% | 60.00 | 0.33 | 6.00 | 18.0倍 |" in table
    assert "| codex | 不明 | 20.00 | 不明 | 2.00 | 不明 |" in table
    assert "| 合計 |  | 80.00 | 0.33 | 8.00 | 24.0倍 |" in table
    assert "| execの担当 | 8 | 40.00 | 50.0% | 5.00 |" in table
    assert "| 作業項目に付かない役割 | 全10 | 30.00 | 37.5% | 3.00 |" in table
    assert any(line.startswith("週900件の総額の見込み: 7200.00ドル") for line in table)
    assert "| 実装 | 45.00 | 56.2% | 4.50 |" in table
    roles = [line.split(" | ")[0] for line in table if line.startswith(("| 実装", "| オーケストレーター |", "| 監査役"))]
    assert roles == ["| 実装", "| オーケストレーター", "| 監査役"]
    uses = table.index("| 使い道 | ドル | 割合 | claude | codex |")
    assert table[uses + 2 : uses + 4] == [
        "| 手順書の読み取り | 60.00 | 75.0% | 40.00 | 20.00 |",
        "| 自分の出力 | 20.00 | 25.0% | 20.00 | 0.00 |",
    ]
    assert "| 担当の通知 | 2 | 10 | 150,000 | 20.00 | 25.0% |" in table
    table = cost_table(api, {}, since, since).splitlines()
    assert any(line.startswith("欠測: 費用を読めない会話1件、保持期間") for line in table)
    assert not any("process-loopの記録がない" in line for line in table)

    empty = {**api, "known_usd": 0.0, "known_usd_by_role": {}, "adopted": None, "orchestrator_wakes": {}, "by_model": {}}
    shown = cost_table(empty, {}, since, since)
    assert "採用: 不明件" in shown
    assert "このホストに、期間内のprocess-loopの記録がない" in shown
