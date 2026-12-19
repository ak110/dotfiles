"""回答待ちと確定した事実の信号で、質問と編集が送信・実行の前に止まるか通るかの契約テスト。  pyfltr: allow-comment"""

import datetime
import json
import pathlib
import time

import pytest

from agent_toolkit._atk import decision_signal
from agent_toolkit._testing.pretooluse_support import _run, _run_posttooluse, denial_reason

_SESSION = "decision-signal-session"
_BUDGET = "# 予算\n\n- Effibot: 0名分\n- Claude Team: 3名分\n"


@pytest.fixture(name="cli")
def _cli(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path):
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", _SESSION)
    monkeypatch.chdir(tmp_path)

    def run(*argv: str) -> int:
        return decision_signal.main(list(argv))

    return run


def _edit(path: pathlib.Path, old: str, new: str, transcript: pathlib.Path | None = None) -> dict:
    payload = {
        "session_id": _SESSION,
        "cwd": str(path.parent),
        "tool_name": "Edit",
        "tool_input": {"file_path": str(path), "old_string": old, "new_string": new},
    }
    if transcript is not None:
        payload["transcript_path"] = str(transcript)
    return payload


def _blocked(payload: dict) -> bool:
    result = _run(payload)
    assert result.returncode == 0
    if not result.stdout:
        return False
    return json.loads(result.stdout).get("hookSpecificOutput", {}).get("permissionDecision") == "deny"


def _ask(*questions: str) -> dict:
    return {
        "session_id": _SESSION,
        "tool_name": "AskUserQuestion",
        "tool_input": {
            "questions": [
                {"question": text, "header": "確認", "options": [{"label": "はい", "description": "進める"}]}
                for text in questions
            ]
        },
    }


def _answer(*questions: str) -> None:
    payload = _ask(*questions) | {
        "hook_event_name": "PostToolUse",
        "tool_use_id": "toolu_answer",
        "tool_response": {"answers": {text: "はい" for text in questions}},
    }
    assert _run_posttooluse(payload, {}).returncode == 0


def _transcript(path: pathlib.Path, prompts: list[tuple[float, str]]) -> pathlib.Path:
    lines = [
        json.dumps(
            {
                "type": "user",
                "origin": {"kind": "human"},
                "message": {"role": "user", "content": text},
                "timestamp": datetime.datetime.fromtimestamp(at, datetime.UTC).isoformat(),
            },
            ensure_ascii=False,
        )
        for at, text in prompts
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


class TestPendingRequirement:
    def test_only_the_unanswered_item_is_held(self, cli, tmp_path: pathlib.Path) -> None:
        budget = tmp_path / "budget.md"
        budget.write_text(_BUDGET, encoding="utf-8")
        add_effibot = _edit(budget, "- Effibot: 0名分", "- Effibot: 1名分")
        assert not _blocked(add_effibot)

        assert cli("pending", "--subject", "新人分のEffibot", "--target", "budget.md", "--item", "Effibot") == 0
        reason = denial_reason(_run(add_effibot))
        assert "新人分のEffibot" in reason
        assert not _blocked(_edit(budget, "- Claude Team: 3名分", "- Claude Team: 4名分"))
        assert not _blocked(_edit(tmp_path / "other.md", "a", "b"))

    def test_answer_to_the_same_subject_resumes(self, cli, tmp_path: pathlib.Path) -> None:
        budget = tmp_path / "budget.md"
        budget.write_text(_BUDGET, encoding="utf-8")
        cli("pending", "--subject", "新人分のEffibot", "--target", str(budget))
        _answer("新人分にEffibotを含めますか。\n確認区分: 要件: 別の費用")
        assert _blocked(_edit(budget, "0名分", "1名分"))

        _answer("新人分にEffibotを含めますか。\n確認区分: 要件: 新人分の Effibot")
        assert not _blocked(_edit(budget, "0名分", "1名分"))

    def test_corrected_answer_holds_again(self, cli, tmp_path: pathlib.Path) -> None:
        budget = tmp_path / "budget.md"
        budget.write_text(_BUDGET, encoding="utf-8")
        cli("pending", "--subject", "新人分のEffibot", "--target", str(budget))
        _answer("確認区分: 要件: 新人分のEffibot")
        assert not _blocked(_edit(budget, "0名分", "1名分"))

        cli("pending", "--subject", "新人分のEffibot", "--target", str(budget))
        assert _blocked(_edit(budget, "0名分", "1名分"))

    def test_quote_counts_only_from_a_later_human_prompt(self, cli, tmp_path: pathlib.Path) -> None:
        budget = tmp_path / "budget.md"
        budget.write_text(_BUDGET, encoding="utf-8")
        before = time.time() - 60
        cli("pending", "--subject", "新人分のEffibot", "--target", str(budget))
        cli("answer", "--subject", "新人分のEffibot", "--quote", "新人はEffibotは要らない")
        stale = _transcript(tmp_path / "stale.jsonl", [(before, "新人はEffibotは要らない")])
        reason = denial_reason(_run(_edit(budget, "0名分", "1名分", stale)))
        assert "逐語" in reason

        fresh = _transcript(tmp_path / "fresh.jsonl", [(time.time() + 1, "新人はEffibotは要らない。ほかは要る")])
        assert not _blocked(_edit(budget, "0名分", "1名分", fresh))

    def test_answered_uwi_resumes(self, cli, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
        budget = tmp_path / "budget.md"
        budget.write_text(_BUDGET, encoding="utf-8")
        answered = {"value": False}
        monkeypatch.setattr(decision_signal, "uwi_answered", lambda _name: answered["value"])
        assert cli("pending", "--subject", "新人分のEffibot", "--target", str(budget), "--uwi", "20261207-000000-001.md") == 0
        assert _blocked(_edit(budget, "0名分", "1名分"))
        answered["value"] = True
        assert not _blocked(_edit(budget, "0名分", "1名分"))

    def test_show_separates_judged_and_unjudged(self, cli, capsys: pytest.CaptureFixture[str]) -> None:
        cli("pending", "--subject", "新人分のEffibot", "--target", "budget.md")
        capsys.readouterr()
        assert cli("show") == 0
        output = capsys.readouterr().out
        assert "新人分のEffibot: 未回答" in output
        assert "未判定:" in output


class TestEstablishedFact:
    _FACT_QUESTION = "年の途中で席を足した時はいつ計上しますか。\n確認区分: ユーザー固有の値: 年払いシートの年途中追加の計上"
    _AUTHORIZATION = "新人分のClaude Teamの席を購入してよいですか。\n確認区分: 認可: 年払いシートの年途中追加の計上"

    def test_fact_question_is_held_and_authorization_reaches_the_user(self, cli) -> None:
        assert not _blocked(_ask(self._FACT_QUESTION))
        assert (
            cli(
                "fact",
                "--subject",
                "年払いシートの年途中追加の計上",
                "--value",
                "追加月から日割りで計上する",
                "--source",
                "https://example.com/billing",
            )
            == 0
        )
        reason = denial_reason(_run(_ask(self._AUTHORIZATION, self._FACT_QUESTION)))
        assert "質問2" in reason and "質問1" not in reason
        assert "追加月から日割りで計上する" in reason
        assert not _blocked(_ask(self._AUTHORIZATION))
        assert not _blocked(_ask("確認区分: 方針の認識合わせ: 年払いシートの年途中追加の計上\nこの方針で進めてよいですか？"))
        assert not _blocked(_ask("確認区分: 選好: 表の並び順"))

    def test_removed_fact_no_longer_holds(self, cli) -> None:
        cli("fact", "--subject", "年払いシートの年途中追加の計上", "--value", "日割り", "--source", "資料")
        assert _blocked(_ask(self._FACT_QUESTION))
        assert cli("remove", "--kind", "fact", "--subject", "年払いシートの年途中追加の計上") == 0
        assert not _blocked(_ask(self._FACT_QUESTION))
