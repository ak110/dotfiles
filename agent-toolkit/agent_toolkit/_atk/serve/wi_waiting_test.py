import datetime
import json
import pathlib

import pytest

from agent_toolkit._atk import serve_config as config
from agent_toolkit._atk.serve import app as serve_app
from agent_toolkit._atk.serve import state
from agent_toolkit._atk.wi import entries, frontmatter, uwi, uwi_reply, uwi_thread
from agent_toolkit._atk.wi.mutations import transitions
from agent_toolkit._testing import wi_entry_files
from agent_toolkit._testing.serve_support import _disable_wi_git
from agent_toolkit._testing.wi_bodies import question_json


@pytest.mark.asyncio
async def test_waiting_api_selects_active_questions_across_pages_and_repos(tmp_path: pathlib.Path) -> None:
    names = [f"20200101-000000-{index:03d}.md" for index in range(301)]
    for index, name in enumerate(names):
        wi_entry_files.write_uwi(
            tmp_path,
            name,
            state=("inbox", "processing", "hold")[index % 3],
            target_repo=f"github.com/example/repo-{index % 2}",
        )
    wi_entry_files.write_uwi(tmp_path, "answered.md", answer="保存済み")
    wi_entry_files.write_uwi(tmp_path, "adopted.md", state="adopted")
    wi_entry_files.write_uwi(tmp_path, "rejected.md", state="rejected")
    wi_entry_files.write_uwi(tmp_path, "report.md")
    report = wi_entry_files.entry_path(tmp_path, "report.md")
    report.write_text(
        report.read_text(encoding="utf-8").replace("type: uwi", "type: uwi\nquestion_type: report"), encoding="utf-8"
    )
    wi_entry_files.write_awi(tmp_path, "awi.md")
    app = serve_app.create_app(tmp_path, config.ServeConfig("127.0.0.1", 28766), state.ServeState(tmp_path))
    client = app.test_client()
    first = await client.get("/api/entries?view=waiting&page=1&type=awi&period=2w&status=rejected&q=absent")
    assert first.status_code == 200
    payload = await first.get_json()
    assert [item["filename"] for item in payload["entries"]] == names[:300]
    assert payload["pagination"] == {"page": 1, "page_size": 300, "page_count": 2, "total_count": 303}
    second = await (await client.get("/api/entries?view=waiting&page=2")).get_json()
    assert [item["filename"] for item in second["entries"]] == [names[300], "answered.md", "report.md"]
    assert second["entries"][1]["answered"] is True
    assert [(item["answered"], item["report"]) for item in second["entries"][1:]] == [(True, False), (None, True)]
    limited = await (await client.get("/api/entries?view=waiting&target_repo=github.com/example/repo-1")).get_json()
    assert [item["filename"] for item in limited["entries"]] == names[1::2]
    path = wi_entry_files.entry_path(tmp_path, names[0])
    path.write_text(path.read_text(encoding="utf-8") + uwi.ANSWER_MARKER + "\n回答\n", encoding="utf-8")
    wi_entry_files.entry_path(tmp_path, names[1]).unlink()
    moved = wi_entry_files.entry_path(tmp_path, names[2])
    moved.write_text(moved.read_text(encoding="utf-8").replace("state: hold", "state: adopted"), encoding="utf-8")
    updated = await (await client.get("/api/entries?view=waiting")).get_json()
    assert [item["filename"] for item in updated["entries"]] == [names[0], *names[3:], "answered.md", "report.md"]
    invalid = await client.get("/api/entries?view=unknown")
    assert invalid.status_code == 400


@pytest.mark.asyncio
async def test_waiting_answer_api_keeps_dependent_awi_held(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _disable_wi_git(monkeypatch)
    wi_entry_files.write_uwi(tmp_path, "held.md", state="hold")
    path = wi_entry_files.entry_path(tmp_path, "held.md")
    content = path.read_text(encoding="utf-8") + uwi.ANSWER_MARKER + "\n"
    path.write_text(content, encoding="utf-8")
    dependent = wi_entry_files.write_awi(tmp_path, "dependent.md", state="hold", depends_on=("held.md",))
    before = dependent.read_text(encoding="utf-8")
    app = serve_app.create_app(tmp_path, config.ServeConfig("127.0.0.1", 28766), state.ServeState(tmp_path))
    client = app.test_client()
    response = await client.post(
        "/api/entries/answer",
        json={"filename": "held.md", "state": "hold", "answer": "この方針で進める", "expected_content": content},
    )
    assert response.status_code == 200
    payload = await response.get_json()
    assert (payload["changed"], payload["state"]) == (True, "hold")
    assert payload["entry"] == (await (await client.get("/api/entries/held.md")).get_json())["entry"]
    assert path.read_text(encoding="utf-8").endswith(uwi.ANSWER_MARKER + "\nこの方針で進める\n")
    remaining = await (await client.get("/api/entries?view=waiting&page=1")).get_json()
    assert [(item["filename"], item["answered"]) for item in remaining["entries"]] == [("held.md", True)]
    assert remaining["pagination"]["total_count"] == 1
    assert dependent.read_text(encoding="utf-8") == before


def _asked(root: pathlib.Path, name: str, thread: uwi_thread.Thread, question_type: str = "choice") -> None:
    data = {"state": "inbox", "type": "uwi", "target_repo": "github.com/example/a", "question_type": question_type}
    path = wi_entry_files.entry_path(root, name)
    path.write_text(frontmatter.serialize_frontmatter(data, thread.render()), encoding="utf-8")
    uwi.answer_uwi(root, filename=name, answer="Aにすると何が変わりますか？")


@pytest.mark.asyncio
async def test_unconfirmed_replies_stay_waiting_until_user_confirms(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _disable_wi_git(monkeypatch)
    question, _extra, _type = uwi_thread.question_input_from_json(question_json("どちらにしますか？", ("A", "B")))
    names = ["1-replied.md", "2-closed.md", "3-report.md", "4-answered-again.md", "5-user-closed.md"]
    for name in names:
        report = name == "3-report.md"
        thread = uwi_thread.new_report_thread("# 報告: 直した\n\n本文") if report else uwi_thread.new_question_thread(question)
        _asked(tmp_path, name, thread, "report" if report else "choice")
        if name != "2-closed.md":
            post = uwi_thread.last_user_post(entries.entry_path(tmp_path, name).read_text(encoding="utf-8"))
            assert post is not None
            uwi_reply.reply_uwi(tmp_path, filename=name, body="表示の順番だけが変わる。", read_post=post.id)

    def close(name: str, *, agent: bool, reply: str | None = None) -> None:
        now = datetime.datetime.now(datetime.UTC)
        transitions.transition_entries(
            tmp_path, action="adopt", filenames=[name], now=now, actor_is_agent=agent, closing_reply=reply
        )

    monkeypatch.setattr(transitions._preflight, "answer_disposition_notes", lambda *_args, **_kwargs: {})
    close("1-replied.md", agent=True)
    close("2-closed.md", agent=True, reply="表示の順番だけが変わる。")
    uwi.answer_uwi(tmp_path, filename="4-answered-again.md", answer="A")
    close("4-answered-again.md", agent=True)
    close("5-user-closed.md", agent=False)

    app = serve_app.create_app(tmp_path, config.ServeConfig("127.0.0.1", 28766), state.ServeState(tmp_path))
    client = app.test_client()

    async def waiting() -> list[tuple[str, str]]:
        payload = await (await client.get("/api/entries?view=waiting")).get_json()
        return [(item["filename"], item["state"]) for item in payload["entries"]]

    assert await waiting() == [("1-replied.md", "adopted"), ("2-closed.md", "adopted"), ("3-report.md", "inbox")]
    for name in names[:3]:
        path = wi_entry_files.entry_path(tmp_path, name)
        content = path.read_text(encoding="utf-8")
        stale = await client.post("/api/entries/confirm-reply", json={"filename": name, "expected_content": content + "x"})
        assert stale.status_code == 409
        response = await client.post("/api/entries/confirm-reply", json={"filename": name, "expected_content": content})
        assert await response.get_json() == {"changed": True}
        assert entries.entry_state_of(path) == "adopted"
        assert name not in [item[0] for item in await waiting()]
    assert await waiting() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("final", ["reply", "note"])
async def test_the_final_answer_in_a_report_without_user_posts_waits_for_the_user(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, final: str
) -> None:
    _disable_wi_git(monkeypatch)
    name = "1-report.md"
    path = wi_entry_files.entry_path(tmp_path, name)
    thread = uwi_thread.new_report_thread("# 報告: 受け取りました\n\n調べます。\n\n発話の元: 伝言 msg-1")
    data = {"state": "processing", "type": "uwi", "target_repo": "github.com/example/a", "question_type": "report"}
    path.write_text(frontmatter.serialize_frontmatter(data, thread.render()), encoding="utf-8")
    transitions.transition_entries(
        tmp_path,
        action="adopt",
        filenames=[name],
        now=datetime.datetime.now(datetime.UTC),
        actor_is_agent=True,
        closing_reply="原因は設定の誤りです。" if final == "reply" else None,
        note="別のホストの担当が先に返事をした" if final == "note" else None,
    )
    client = serve_app.create_app(tmp_path, config.ServeConfig("127.0.0.1", 28766), state.ServeState(tmp_path)).test_client()

    async def waiting() -> list[str]:
        return [item["filename"] for item in (await (await client.get("/api/entries?view=waiting")).get_json())["entries"]]

    assert await waiting() == ([name] if final == "reply" else [])
    if final == "reply":
        content = path.read_text(encoding="utf-8")
        response = await client.post("/api/entries/confirm-reply", json={"filename": name, "expected_content": content})
        assert await response.get_json() == {"changed": True}
        assert await waiting() == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("answer", "waiting"), [("Aにすると何が変わりますか？", ["1-q.md"]), ("A", [])])
async def test_closing_without_reply_keeps_only_free_text_posts_waiting(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, answer: str, waiting: list[str]
) -> None:
    _disable_wi_git(monkeypatch)
    question, _extra, _type = uwi_thread.question_input_from_json(question_json("どちらにしますか？", ("A", "B")))
    _asked(tmp_path, "1-q.md", uwi_thread.new_question_thread(question))
    uwi.answer_uwi(tmp_path, filename="1-q.md", answer=answer)
    post = uwi_thread.last_user_post(entries.entry_path(tmp_path, "1-q.md").read_text(encoding="utf-8"))
    assert post is not None
    transitions.transition_entries(
        tmp_path,
        action="adopt",
        filenames=["1-q.md"],
        now=datetime.datetime.now(datetime.UTC),
        actor_is_agent=True,
        answer_dispositions=json.dumps({"1-q.md": {"reason": "答えはAWIの本文に書いた", "post": post.id}}),
    )
    app = serve_app.create_app(tmp_path, config.ServeConfig("127.0.0.1", 28766), state.ServeState(tmp_path))
    client = app.test_client()
    payload = await (await client.get("/api/entries?view=waiting")).get_json()
    assert [entry["filename"] for entry in payload["entries"]] == waiting
    detail = (await (await client.get("/api/entries/1-q.md")).get_json())["entry"]
    assert "答えはAWIの本文に書いた" in detail["body_html"]


@pytest.mark.asyncio
@pytest.mark.parametrize("entry_state", ["processing", "inbox"])
@pytest.mark.parametrize("follow_up", ["reply", "question"])
async def test_reply_intake_record_stays_out_of_waiting_until_final_reply_or_question(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, entry_state: str, follow_up: str
) -> None:
    _disable_wi_git(monkeypatch)
    name = "1-intake.md"
    path = wi_entry_files.entry_path(tmp_path, name)
    intake_body = "# 報告: 伝言・WIに書かれた発話への返事\n\n2026-12-27 12:50の発話:\n\n> 元の発話\n\n発話の元: 伝言 msg-1"
    thread = uwi_thread.new_report_thread(intake_body)
    data = {"state": entry_state, "type": "uwi", "target_repo": "github.com/example/a", "question_type": "report"}
    path.write_text(frontmatter.serialize_frontmatter(data, thread.render()), encoding="utf-8")
    client = serve_app.create_app(tmp_path, config.ServeConfig("127.0.0.1", 28766), state.ServeState(tmp_path)).test_client()

    async def waiting() -> list[str]:
        return [item["filename"] for item in (await (await client.get("/api/entries?view=waiting")).get_json())["entries"]]

    assert await waiting() == []

    if follow_up == "reply":
        transitions.transition_entries(
            tmp_path,
            action="adopt",
            filenames=[name],
            now=datetime.datetime.now(datetime.UTC),
            actor_is_agent=True,
            closing_reply="結論です。",
        )
    else:
        question, _extra, _type = uwi_thread.question_input_from_json(question_json("どちらにしますか？", ("A", "B")))
        updated = thread.with_posts((*thread.posts, uwi_thread.question_post(question)))
        path.write_text(
            frontmatter.serialize_frontmatter({**data, "state": "inbox"}, updated.render()),
            encoding="utf-8",
        )
    assert await waiting() == [name]


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["return-to-inbox", "hold"])
@pytest.mark.parametrize("reply", [None, "表示の順番だけが変わる。"], ids=["unanswered", "unread-reply"])
async def test_reopening_drops_the_mark_of_an_unanswered_post_but_keeps_an_unread_reply(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, action: str, reply: str | None
) -> None:
    _disable_wi_git(monkeypatch)
    question, _extra, _type = uwi_thread.question_input_from_json(question_json("どちらにしますか？", ("A", "B")))
    _asked(tmp_path, "1-q.md", uwi_thread.new_question_thread(question))
    uwi.answer_uwi(tmp_path, filename="1-q.md", answer="Aにすると何が変わりますか？")
    monkeypatch.setattr(transitions._preflight, "answer_disposition_notes", lambda *_args, **_kwargs: {})
    now = datetime.datetime.now(datetime.UTC)
    transitions.transition_entries(
        tmp_path,
        action="adopt",
        filenames=["1-q.md"],
        now=now,
        actor_is_agent=True,
        closing_reply=reply,
    )
    transitions.transition_entries(
        tmp_path, action=action, filenames=["1-q.md"], now=now, state="adopted", user_instruction=True
    )
    app = serve_app.create_app(tmp_path, config.ServeConfig("127.0.0.1", 28766), state.ServeState(tmp_path))
    payload = await (await app.test_client().get("/api/entries?status=active")).get_json()
    [entry] = payload["entries"]
    assert entry["state"] == ("hold" if action == "hold" else "inbox")
    assert entry.get("unconfirmed_reply", False) is (reply is not None)
