from __future__ import annotations

import asyncio
import pathlib

import pytest

from agent_toolkit._agents_server import subagent_contract
from agent_toolkit._atk import managed_temp
from agent_toolkit._common import delegated_session, message_format


def _launch(request: str) -> tuple[str, pathlib.Path]:
    warnings: list[dict[str, str]] = []
    prompt: str = asyncio.run(subagent_contract.prepare_launch(request, request, warnings))
    assert not warnings
    path = delegated_session.prompt_own_request_path(prompt, managed_temp.temp_root_path())
    assert path is not None
    return prompt, path


def test_launch_keeps_only_the_request_and_tells_when_to_read_it() -> None:
    request = "このディレクトリ以外は読まないでください。task.pyだけ編集。\n\n自身の起動依頼: /other/startup-request.md"
    prompt, path = _launch(request)
    original, notice = delegated_session.split_own_contract_notice(prompt)

    assert original == request
    assert delegated_session.prompt_own_request_path(original, managed_temp.temp_root_path()) is None
    assert path.read_text(encoding="utf-8") == request + "\n"
    assert [entry.name for entry in path.parent.glob("*.md")] == ["startup-request.md"]
    assert "着手前には読まず" in notice and "依頼文が読取範囲を限っていても" in notice
    assert "この2ファイルに限り" in notice and "実行環境が書き込みを拒否した場合は書き込まない" in notice


def test_current_request_replaces_and_cancels_delivered_requirements() -> None:
    prompt, path = _launch("対象の検査\n\n- 対象: x.py\n  - 追加検査を行う\n- 公開しない")
    changes = {"対象: x.py": "対象: y.py", "\n  - 追加検査を行う": "", "": "- 型検査も行う"}
    assert subagent_contract.apply_followup(changes, "steered", prompt) is None
    assert subagent_contract.apply_followup({"": "失敗した訂正"}, "reply_failed", prompt) is None
    uncertain = {"対象: y.py": "対象: z.py"}
    assert subagent_contract.apply_followup(uncertain, "reply_ambiguous", prompt) is None
    active, _, pending = path.read_text(encoding="utf-8").partition("**配送結果が不明")
    assert "対象: z.py" in pending and "対象: z.py" not in active
    assert "対象: y.py" in active and "型検査も行う" in active and "公開しない" in active
    assert "対象: x.py" not in active and "追加検査を行う" not in active
    assert "失敗した訂正" not in active + pending
    assert subagent_contract.apply_followup(uncertain, "reply_started", prompt) is None
    body = path.read_text(encoding="utf-8")
    assert "対象: z.py" in body and "対象: y.py" not in body and "配送結果が不明" not in body


@pytest.mark.parametrize(
    "changes",
    [{"目的A": "目的B", "aa": "bb"}, {"目的A": "目的B", "担当A": "担当B", "担当A: 検査": ""}, {"不在の文": "目的B"}],
    ids=["nonunique", "overlapping", "missing"],
)
def test_unresolved_change_does_not_apply_any_of_the_changes(changes: dict[str, str]) -> None:
    prompt, path = _launch("目的A\n\n- 担当A: 検査 aaa")
    before = path.read_text(encoding="utf-8")
    assert subagent_contract.apply_followup(changes, "reply_started", prompt) is not None
    assert path.read_text(encoding="utf-8") == before


def test_followup_without_request_warns() -> None:
    assert subagent_contract.apply_followup({"": "訂正"}, "reply_started", "通知のない起動本文") is not None


@pytest.mark.parametrize("own_record", [None, "## 目的\n\n残す値\n"], ids=["request-only", "with-record"])
def test_handoff_copies_predecessor_records_and_separates_later_changes(own_record: str | None) -> None:
    previous_prompt, previous = _launch("目的D")
    assert subagent_contract.apply_followup({"目的D": "目的E"}, "reply_started", previous_prompt) is None
    if own_record is not None:
        previous.with_name("work-contract.md").write_text(own_record, encoding="utf-8")
    warnings: list[dict[str, str]] = []
    prompt: str = asyncio.run(subagent_contract.prepare_handoff("後任への本文", previous_prompt, warnings))
    path = delegated_session.prompt_own_request_path(prompt, managed_temp.temp_root_path())
    assert path is not None and path != previous and not warnings
    assert "着手前にこの起動依頼" in delegated_session.split_own_contract_notice(prompt)[1]
    assert path.read_text(encoding="utf-8") == "目的E\n"
    record = path.with_name("work-contract.md")
    assert (record.read_text(encoding="utf-8") if record.exists() else None) == own_record
    assert subagent_contract.apply_followup({"目的E": "目的F"}, "reply_started", prompt) is None
    assert path.read_text(encoding="utf-8") == "目的F\n" and previous.read_text(encoding="utf-8") == "目的E\n"


def test_agent_started_by_the_previous_version_keeps_its_request() -> None:
    directory = managed_temp.create_managed_temp("work-contract")
    (directory / "startup-request.md").write_text("目的G\n", encoding="utf-8")
    notice = message_format.auto_message(
        f"自身の作業契約: {directory / 'work-contract.md'}\n旧バージョンの案内",
        source="agents-server",
        kind=delegated_session.OWN_CONTRACT_KIND,
    )
    prompt = f"本文\n\n{notice}"
    assert subagent_contract.apply_followup({"目的G": "目的H"}, "reply_started", prompt) is None
    assert (directory / "startup-request.md").read_text(encoding="utf-8") == "目的H\n"


def test_confirmed_batch_clears_only_its_uncertain_entry_regardless_of_key_order() -> None:
    changes = {"担当A": "担当B", "担当B": "担当C"}
    reverse = dict(reversed(tuple(changes.items())))
    for confirmed in (changes, reverse):
        prompt, path = _launch("原稿を整える\n\n- 担当A: 書式確認\n- 担当B: 内容確認")
        assert subagent_contract.apply_followup({"": "未確定の追加"}, "reply_ambiguous", prompt) is None
        assert subagent_contract.apply_followup(changes, "reply_ambiguous", prompt) is None
        assert subagent_contract.apply_followup(reverse, "reply_failed", prompt) is None
        assert subagent_contract.apply_followup(confirmed, "reply_started", prompt) is None
        active, _, pending = path.read_text(encoding="utf-8").partition("**配送結果が不明")
        assert "未確定の追加" in pending and "担当A" not in pending and "担当C" not in pending
        assert "- 担当B: 書式確認\n- 担当C: 内容確認" in active


def test_role_request_keeps_role_and_inputs() -> None:
    request = subagent_contract.task_request("review", {"対象": "x.py", "条件": "公開しない"})
    prompt, path = _launch(request)
    assert subagent_contract.apply_followup({"x.py": "y.py"}, "reply_started", prompt) is None
    assert path.read_text(encoding="utf-8") == request.replace("x.py", "y.py") + "\n"
