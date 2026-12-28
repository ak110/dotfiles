import json
import pathlib
import uuid

import pytest

from agent_toolkit._atk.loop_state import orchestrator_identity
from agent_toolkit._atk.wi import add_question_review, uwi_reply, uwi_thread
from agent_toolkit._atk.wi import frontmatter as wi_frontmatter
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._common import delegated_session
from agent_toolkit._testing import wi_entry_files
from agent_toolkit._testing.serve_support import _disable_wi_git
from agent_toolkit._testing.wi_bodies import question_json


@pytest.mark.parametrize(
    ("autonomous", "review", "verdict", "saved"),
    [
        (True, None, None, False),
        (True, {"status": "ask_user", "reason": "自分で書いた判定"}, None, False),
        (True, {"session": "reviewer"}, "agent_decides", False),
        (True, {"session": "reviewer"}, "rewrite", False),
        (True, {"session": "reviewer"}, "ask_user", True),
        (True, {"status": "unavailable", "reason": "判定担当を起動できない"}, None, True),
        (False, None, None, False),
        (False, {"session": "reviewer"}, "ask_user", True),
        ("orchestrator", None, None, False),
        ("lane", None, None, False),
        ("lane", {"session": "reviewer"}, "ask_user", True),
        ("dialog", None, None, False),
        ("dialog", {"session": "reviewer"}, "ask_user", True),
    ],
)
def test_asking_again_needs_the_recorded_verdict(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    autonomous: bool | str,
    review: object,
    verdict: str | None,
    saved: bool,
) -> None:
    _disable_wi_git(monkeypatch)
    monkeypatch.setenv("CODEX_CI", "1")
    if isinstance(autonomous, str):
        supervisor, orchestrator = str(uuid.uuid4()), str(uuid.uuid4())
        directory = orchestrator_identity.supervisor_directory()
        directory.mkdir(parents=True)
        rows = [{"session_id": orchestrator}]
        (directory / "state.json").write_text(
            json.dumps({"supervisor_id": supervisor, "orchestrator": orchestrator, "orchestrators": rows}), encoding="utf-8"
        )
        for name in delegated_session.CURRENT_CONVERSATION_ENVS:
            monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(delegated_session.OWNER_SESSION_ENV, raising=False)
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", supervisor if autonomous == "orchestrator" else str(uuid.uuid4()))
        if autonomous == "lane":
            monkeypatch.setenv(delegated_session.OWNER_SESSION_ENV, supervisor)
    elif autonomous:
        monkeypatch.setenv("AGENT_TOOLKIT_RUN_SKILL_ID", "synthetic-run")
    monkeypatch.setattr(
        add_question_review,
        "_recorded_verdict",
        lambda _session, *, require_thread_context=False: (verdict, "理由", 1),
    )
    question, _extra, _type = uwi_thread.question_input_from_json(question_json("止めますか？", ("止める", "続ける")))
    data = {"state": "inbox", "type": "uwi", "target_repo": "github.com/example/a", "source": "process-loop"}
    path = wi_entry_files.entry_path(tmp_path, "1-q.md")
    path.write_text(
        wi_frontmatter.serialize_frontmatter(data, uwi_thread.new_question_thread(question).render()), encoding="utf-8"
    )
    before = path.read_text(encoding="utf-8")

    def ask() -> str:
        return uwi_reply.reply_uwi(tmp_path, filename="1-q.md", body="", question=question, question_review=review)

    if saved:
        assert ask() == uwi_thread.KIND_QUESTION
        assert "question_review" not in path.read_text(encoding="utf-8")
        return
    with pytest.raises(WebInputError):
        ask()
    assert path.read_text(encoding="utf-8") == before
