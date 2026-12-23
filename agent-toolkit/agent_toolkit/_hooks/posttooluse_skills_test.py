"""posttooluse_skillsの契約テスト。"""

import json
import time

import pytest

from agent_toolkit._atk.wi import frontmatter, uwi_thread
from agent_toolkit._common import session_state, uwi_watch
from agent_toolkit._hooks import posttooluse


class TestUwiCompletionNotice:
    @pytest.mark.parametrize(
        "excluded",
        [
            None,
            "PostToolUseFailure",
            "PermissionDenied",
            "in-process",
            "AGENT_TOOLKIT_DELEGATED_SESSION",
            "AGENT_TOOLKIT_OWNER_SESSION",
        ],
    )
    @pytest.mark.cpu_limit(
        2.5,
        reason=(
            "UWI3件の回答差分をPost3回と主体別1回で確認し、通知と永続状態の両方を検証する（Linux限定再確認のCPU合計"
            "最大1.110秒）。"
        ),
    )
    def test_answer_transition_is_delivered_only_to_main(self, tmp_path, monkeypatch, capsys, excluded):
        for name in ("AGENT_TOOLKIT_DELEGATED_SESSION", "AGENT_TOOLKIT_OWNER_SESSION"):
            monkeypatch.delenv(name, raising=False)
        repo = "example.com/owner/repo"
        root = tmp_path / "private-notes"
        directory = root / "2026" / "11"
        directory.mkdir(parents=True)
        monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(root))
        entry = "---\nstate: inbox\ntarget_repo: " + repo + "\ntype: uwi\n---\n\n## 質問\n\n本文\n\n## 回答\n\n"
        new_answer, unanswered, unrecorded = (f"20261101-000000-00{index}.md" for index in (1, 2, 3))
        answered = directory / new_answer
        answered.write_text(entry, encoding="utf-8")
        (directory / unanswered).write_text(entry, encoding="utf-8")
        (directory / unrecorded).write_text(entry + "既存回答\n", encoding="utf-8")
        sid = "uwi-transition"
        assert uwi_watch.add(sid, [new_answer, unanswered])
        payload = {
            "session_id": sid,
            "hook_event_name": "PostToolUse",
            "tool_name": "Read",
            "tool_input": {"file_path": "README.md"},
            "cwd": str(tmp_path),
        }

        def run(event):
            capsys.readouterr()
            assert posttooluse.main(json.dumps(event)) == 0
            output = capsys.readouterr()
            assert not output.err
            if not output.out:
                return ""
            return json.loads(output.out)["hookSpecificOutput"]["additionalContext"]

        assert not run(payload)
        assert uwi_watch.awaiting(session_state.read_state(sid)) == [new_answer, unanswered]
        answered.write_text(entry + "回答する。\n", encoding="utf-8")
        if excluded is not None:
            with monkeypatch.context() as marks:
                event = dict(payload)
                if excluded == "in-process":
                    event["agent_id"] = "agent-1"
                elif excluded.startswith("AGENT_TOOLKIT_"):
                    marks.setenv(excluded, "1" if excluded == "AGENT_TOOLKIT_DELEGATED_SESSION" else "owner")
                else:
                    event["hook_event_name"] = excluded
                assert not run(event)
            assert uwi_watch.awaiting(session_state.read_state(sid)) == [new_answer, unanswered]

        context = run(payload)
        assert "新たに回答されたUWI" in context
        assert new_answer in context
        assert unrecorded not in context
        assert unanswered not in context
        assert uwi_watch.awaiting(session_state.read_state(sid)) == [unanswered]
        assert not run(payload)

    @pytest.mark.cpu_limit(2.5, reason="同じUWIへの回答4件を、実際の保存形式とhookの本体で順に届ける。")
    def test_every_answer_to_the_same_uwi_is_delivered_once(self, tmp_path, monkeypatch, capsys):
        """聞き直しの後の回答と、続けて投稿した回答も、文が前回と同じでも1回ずつ届く。  pyfltr: allow-comment"""
        root = tmp_path / "private-notes"
        monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(root))
        name = "20261224-000000-001.md"
        path = root / "2026" / "12" / name
        path.parent.mkdir(parents=True)
        metadata = {"state": "inbox", "type": "uwi", "target_repo": "example.com/owner/repo", "question_type": "choice"}
        question = uwi_thread.QuestionInput("方針は？", (uwi_thread.Choice("A"), uwi_thread.Choice("B")), "理由", "不要")
        thread = uwi_thread.new_question_thread(question)

        def post(*posts):
            nonlocal thread
            thread = thread.with_posts([*thread.posts, *posts])
            path.write_text(frontmatter.serialize_frontmatter(metadata, thread.render()), encoding="utf-8")

        sid = "uwi-repeated-answers"
        assert uwi_watch.add(sid, [name])
        payload = json.dumps({"session_id": sid, "hook_event_name": "PostToolUse", "tool_name": "Read", "tool_input": {}})

        def notified():
            capsys.readouterr()
            assert posttooluse.main(payload) == 0
            return "新たに回答されたUWI" in capsys.readouterr().out

        post(uwi_thread.user_post("A"))
        assert [notified(), notified()] == [True, False]
        post(uwi_thread.question_post(question))
        assert not notified()
        post(uwi_thread.user_post("B"))
        assert [notified(), notified()] == [True, False]
        post(uwi_thread.user_post("やはりA"))
        assert [notified(), notified()] == [True, False]

        # 通知を出力する前にhookが止まった回答は、次に知らせ直す。  pyfltr: allow-comment
        post(uwi_thread.user_post("Bに戻す"))
        with monkeypatch.context() as killed:
            killed.setattr(posttooluse, "emit_response", lambda _response: None)
            assert not notified()
        now = time.time() + 3600
        monkeypatch.setattr(time, "time", lambda: now)
        assert [notified(), notified()] == [True, False]
