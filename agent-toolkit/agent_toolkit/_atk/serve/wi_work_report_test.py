"""作業完了の報告を保存してから、回答待ちの画面と回答後の遷移まで通す。  pyfltr: allow-comment"""

import datetime
import os
import pathlib

import pytest

from agent_toolkit._atk.serve import app as serve_app
from agent_toolkit._atk.serve import config, state
from agent_toolkit._atk.wi import add, layout, sync, uwi, uwi_scan
from agent_toolkit._testing import git_repository

_REPORT = "# 報告: 処理結果\n\n2026-12-06のpackageの作業結果について、この対応で問題ありませんか？\n\n確認した。"


@pytest.mark.asyncio
async def test_saved_work_report_waits_for_answer_and_follows_post_approval(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_TOOLKIT_RUN_SKILL_ID", raising=False)
    notes = git_repository.init_repository(pathlib.Path(os.environ["AGENT_TOOLKIT_PRIVATE_NOTES"]))
    storage = sync.Storage(local_only=True)
    approved, corrected = (
        add.add_entries(
            notes,
            messages=[_REPORT],
            target_repo="github.com/test/package",
            source="process-wi",
            now=datetime.datetime.now(datetime.UTC),
            storage=storage,
            entry_type="uwi",
            question_type="post-approval",
        )[0]
        for _ in range(2)
    )
    client = serve_app.create_app(notes, config.ServeConfig("127.0.0.1", 28767), state.ServeState(notes)).test_client()
    waiting = await (await client.get("/api/entries?view=waiting")).get_json()
    assert {item["filename"]: item["answered"] for item in waiting["entries"]} == {approved: False, corrected: False}

    uwi.answer_uwi(notes, filename=approved, answer="その対応で問題無い", storage=storage)
    uwi.answer_uwi(notes, filename=corrected, answer="問題がある\n成果欄にAWIのファイル名を足す", storage=storage)

    paths = {path.name: path for path in layout.iter_entry_paths(notes)}
    assert layout.entry_state_of(paths[approved]) == "adopted"
    assert layout.entry_state_of(paths[corrected]) == "inbox"
    assert uwi_scan.answer_label(paths[corrected].read_text(encoding="utf-8")) == "answered"
    waiting = await (await client.get("/api/entries?view=waiting")).get_json()
    assert {item["filename"]: item["answered"] for item in waiting["entries"]} == {corrected: True}
