"""原本を解決できないときに圧縮指示を変更しない。"""

import json

import pytest

from agent_toolkit._common import session_record_paths
from agent_toolkit._hooks import precompact


@pytest.mark.parametrize("resolved", [True, False])
def test_compaction_guidance_requires_record(monkeypatch, tmp_path, capsys, resolved):
    record = tmp_path / "conversation.jsonl"
    record.write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(precompact, "find_claude_records", lambda _session: (record,) if resolved else ())
    assert precompact.main(json.dumps({"session_id": "conversation"})) == 0
    text = capsys.readouterr().out
    assert bool(text) is resolved
    if resolved:
        for item in ("取り下げた手段と理由", "検証の結果", "次の一手と完了の条件"):
            assert item in text


def test_compaction_guidance_does_not_list_other_engine_records(monkeypatch, tmp_path, capsys):
    """Claude Codeに記録の無い会話は、Codexなど他の実行系の保存先を一覧せずに指示を省く。"""

    def list_other_engine(*_args, **_kwargs):
        pytest.fail("Claude Code以外の保存先を一覧した")

    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    (tmp_path / "claude" / "projects" / "project").mkdir(parents=True)
    monkeypatch.setattr(session_record_paths, "find_codex_records", list_other_engine)
    monkeypatch.setattr(session_record_paths, "_find_agy_or_opencode_record", list_other_engine)
    assert precompact.main(json.dumps({"session_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"})) == 0
    assert not capsys.readouterr().out


def test_codex_auto_compaction_keeps_host_default(monkeypatch, capsys):
    def find_claude_records(_session):
        pytest.fail("Codexの圧縮でClaude Codeの記録を探した")

    monkeypatch.setattr(precompact, "find_claude_records", find_claude_records)
    payload = {"hook_event_name": "PreCompact", "trigger": "auto", "session_id": "codex", "turn_id": "turn"}
    assert precompact.main(json.dumps(payload)) == 0
    assert not capsys.readouterr().out
