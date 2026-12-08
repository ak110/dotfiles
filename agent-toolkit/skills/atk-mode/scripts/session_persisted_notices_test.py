import pytest
import session_review_evidence as evidence
from agent_toolkit._common import message_format, persisted_output_reference
from agent_toolkit._hooks.pretooluse import warning_context
from agent_toolkit._testing import session_evidence_support as support


@pytest.mark.parametrize("runtime", ["codex", "claude"])
def test_saved_hook_notices_restore_kinds_and_report_missing_files(tmp_path, capsys, runtime):
    """実生成したCodexの案内とClaudeの退避形式を照会し、Preview外の警告も数える。"""
    first = message_format.auto_message("先頭通知 " + "通知の詳細。" * 300, source="pretooluse", kind="warn")
    last = message_format.auto_message("分類対象の後段警告", source="read-delivery", kind="warn")
    body = first + "\n" + last
    if runtime == "codex":
        reference = warning_context.bounded_codex_context(body, session_id="persisted-notice-test")
        split = persisted_output_reference.codex_details_reference(reference)
        assert split is not None
        inline, path = split
        assert "分類対象の後段警告" in inline and first in path.read_text(encoding="utf-8")
    else:
        # 2026年11月に観測したClaude Codeのhook_additional_context退避形式。
        path = tmp_path / "hook-additionalContext.txt"
        path.write_text(body, encoding="utf-8")
        reference = (
            f"<persisted-output>\nOutput too large (8KB). Full output saved to: {path}\n\n"
            f"Preview (first 2KB):\n{body[:300]}\n</persisted-output>"
        )
    transcript = tmp_path / "notices.jsonl"
    support.write_jsonl(
        transcript,
        [support.hook_attachment({"type": "hook_additional_context", "toolUseID": "notice", "content": [reference]})],
    )
    assert evidence.main([str(transcript), "--hook-notices"]) == 0
    events = support.read_jsonl(capsys)
    kinds = {event["kind_text"]: event for event in events if event["kind"] == "hook-notice"}
    assert kinds["分類対象の後段警告"]["hook"] == "read-delivery"
    assert kinds["分類対象の後段警告"]["count"] == 1
    assert events[-1] == {"kind": "summary", "count": 2}
    assert not any("詳細を保存した" in kind for kind in kinds)
    path.unlink()
    assert evidence.main([str(transcript), "--hook-notices"]) == 0
    missing = support.read_jsonl(capsys)
    assert missing[0]["kind_text"].startswith("通知詳細未展開: ")
    assert "FileNotFoundError" in missing[0]["kind_text"]
    assert str(path) in missing[0]["kind_text"]
    assert "保存元の通知詳細ファイルの所在・読取権限・文字コードを確かめ" in missing[0]["kind_text"]
    # Codexは各通知の本文が欄に残るため、退避先が無くても欄の2件を数える。  pyfltr: allow-comment
    expected_count = 3 if runtime == "codex" else 1
    assert missing[-1] == {"kind": "summary", "count": expected_count, "unexpanded_count": 1}
