import json
import pathlib
from typing import Any

import pytest

from agent_toolkit import atk
from agent_toolkit._atk.wi import frontmatter
from agent_toolkit._common import agents_db, message_format, state_paths, task_documents
from agent_toolkit._testing.wi_add_support import _isolate_managed_temp as _isolate_managed_temp
from agent_toolkit._testing.wi_add_support import _patch_cmd_add_operations
from agent_toolkit._testing.wi_bodies import question_json
from agent_toolkit.atk_test import _FIXED_DT, _setup_notes

_SESSION = "0c9b4a1e-1111-4222-8333-444455556666"
_CODEX_SESSION = "01a2aaaa-1111-7222-8333-444455556666"


def _launch(role: str, *, include_thread_context: bool = False) -> str:
    header = task_documents.task_prompt_header(pathlib.Path(f"/plugin/skills/delegate/roles/{role}.subagent.md"))
    extra = "\nスレッド全文: /tmp/thread.md\n過去の要求: /tmp/past.md" if include_thread_context else ""
    body = message_format.xml_message(
        "atk-auto", f"{header}\n原稿: /tmp/question.json{extra}", {"source": "agents-server", "kind": "delivery"}
    )
    return f"{body}\n{message_format.request_marker(7)}"


def _record(
    root: pathlib.Path,
    engine: str,
    replies: list[str],
    role: str = "uwi-question-review",
    *,
    include_thread_context: bool = False,
) -> str:
    turns = [("user", _launch(role, include_thread_context=include_thread_context))]
    for reply in replies:
        turns += [("assistant", reply), ("user", "直した原稿をもう一度判定してください。")]
    turns.pop()
    rows: list[dict[str, Any]]
    if engine == "claude":
        path, session = root / f"claude/projects/repo/{_SESSION}.jsonl", _SESSION
        rows = [{"type": who, "message": {"role": who, "content": [{"type": "text", "text": text}]}} for who, text in turns]
    else:
        path = root / f"codex/sessions/2026/12/22/rollout-2026-12-22T00-00-00-{_CODEX_SESSION}.jsonl"
        session = _CODEX_SESSION
        rows = [
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": who,
                    "content": [{"type": "input_text" if who == "user" else "output_text", "text": text}],
                },
            }
            for who, text in turns
        ]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")
    return session


def _add(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, session: str, **fields: Any) -> tuple[int, list[dict]]:
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    for name, value in (
        ("CODEX_CI", "1"),
        ("CLAUDE_CONFIG_DIR", str(tmp_path / "claude")),
        ("CODEX_HOME", str(tmp_path / "codex")),
    ):
        monkeypatch.setenv(name, value)
    draft = tmp_path / "question.json"
    draft.write_text(question_json(frontmatter={"question_review": {"session": session}}, **fields), encoding="utf-8")
    argv = ["wi", "add", "--type=uwi", "--target-repo", "github.com/example/repo", "--source=process-loop"]
    code = 0
    try:
        atk.main([*argv, "--question-file", str(draft)], home=tmp_path, now=_FIXED_DT)
    except SystemExit as error:
        code = int(error.code or 0)
    saved = [frontmatter.parse_frontmatter(path.read_text(encoding="utf-8")) for path in notes.glob("2024/01/*.md")]
    return code, [parsed[0] for parsed in saved if parsed is not None]


@pytest.mark.parametrize("engine", ["claude", "codex"])
@pytest.mark.parametrize(
    ("prefix", "separator"), [("", " "), ("状態: completed\n結果: ", " "), ("", ""), ("", "\n"), ("", "\n\n")]
)
def test_last_recorded_verdict_allows_saving_without_the_record(tmp_path, monkeypatch, engine, prefix, separator):
    reason = "失効は取り消せず、利用中の端末をユーザーだけが知っている。\n- 失効すると、その証明書の端末は接続できない。"
    session = _record(
        tmp_path,
        engine,
        ["判定: rewrite\n理由: 証明書の用途が画面に無い。", f"{prefix}判定: ask_user\n理由:{separator}{reason}"],
    )
    code, saved = _add(tmp_path, monkeypatch, session, question="試験用サーバーの古い接続証明書を失効させますか？")
    assert code == 0
    assert len(saved) == 1 and "question_review" not in saved[0]


@pytest.mark.parametrize(("role", "status"), [("uwi-question-review", 0), ("exec", 1)], ids=["reviewer", "another-role"])
def test_agent_identifier_reads_the_current_conversation(tmp_path, monkeypatch, capsys, role, status):
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path / "state")
    previous = _record(tmp_path, "codex", ["判定: rewrite\n理由: 前の会話の判定。"], role)
    current = _record(tmp_path, "claude", ["判定: ask_user\n理由: ユーザーだけが知っている。"], role)
    columns = {"owner_root": "root", "owner_writer": "root.json", "cwd": "/", "plugin_root": "/", "launcher": "root"}
    with agents_db.connect() as connection:
        agent_id = agents_db.adopt(connection, current, caller={}, resume={}, row={"turn_seq": 1}, **columns)
        connection.execute("INSERT INTO conversations(conv_id, agent_id) VALUES(?,?)", (previous, agent_id))
    code, saved = _add(tmp_path, monkeypatch, agent_id)
    assert code == status
    if status:
        assert saved == [] and "uwi-question-review" in capsys.readouterr().err
    else:
        assert len(saved) == 1 and "question_review" not in saved[0]


@pytest.mark.parametrize(
    ("question", "verdict", "reason", "next_action"),
    [
        (
            "接続手順の説明文を今の動作に合わせて直しますか？",
            "agent_decides",
            "制約を変えない説明の改訂は担当が決める。",
            "自分で決めて",
        ),
        ("稼働中の中継を止めますか？", "agent_decides", "使われている機能を止める根拠がない。", "自分で決めて"),
        ("項目A-12の扱いをどうしますか？", "rewrite", "A-12が何を指すかと、選択後の変化が分からない。", "原稿を直し"),
    ],
)
def test_question_the_reviewer_turned_down_is_not_saved(tmp_path, monkeypatch, capsys, question, verdict, reason, next_action):
    session = _record(tmp_path, "claude", [f"判定: {verdict}\n理由: {reason}"])
    code, saved = _add(tmp_path, monkeypatch, session, question=question)
    assert (code, saved) == (1, [])
    diagnostic = capsys.readouterr().err
    assert reason in diagnostic and next_action in diagnostic


@pytest.mark.parametrize(
    ("role", "replies", "expected"),
    [
        (None, [], "uwi-question-review"),
        ("exec", ["判定: ask_user\n理由: 別の担当の応答。"], "uwi-question-review"),
        ("uwi-question-review", ["根拠を読んでいます。"], "atk agents wait"),
        ("uwi-question-review", ["判定: ask_user\n理由:"], "atk agents wait"),
        ("uwi-question-review", ["判定: ask_user\n理由: \n \n"], "atk agents wait"),
    ],
)
def test_session_without_a_review_verdict_is_rejected(tmp_path, monkeypatch, capsys, role, replies, expected):
    session = _SESSION if role is None else _record(tmp_path, "claude", replies, role)
    code, saved = _add(tmp_path, monkeypatch, session)
    assert (code, saved) == (1, [])
    assert expected in capsys.readouterr().err


def test_reply_and_closing_reply_require_review_except_exceptions(tmp_path, monkeypatch):
    from agent_toolkit._atk.wi import uwi_reply, uwi_thread
    from agent_toolkit._atk.wi.mutations import transitions

    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    for name, value in (
        ("CODEX_CI", "1"),
        ("CLAUDE_CONFIG_DIR", str(tmp_path / "claude")),
        ("CODEX_HOME", str(tmp_path / "codex")),
    ):
        monkeypatch.setenv(name, value)
    session_without_context = _record(tmp_path, "codex", ["判定: ask_user\n理由: 観点確認済み。"])
    session = _record(tmp_path, "claude", ["判定: ask_user\n理由: 観点を満たす。"], include_thread_context=True)
    q = uwi_thread.QuestionInput(
        question="この方針で進めてよいですか？",
        choices=(uwi_thread.Choice("この方針で進めて", "進める"), uwi_thread.Choice("直す", "直す")),
        body="方針本文。",
    )
    initial = uwi_thread.question_message(q, frontmatter={"question_review": {"session": session}}, now=_FIXED_DT)
    saved_review = {"status": "ask_user", "reason": "初回", "session": "前の担当"}
    uwi_path = notes / "2024/01/20240101-000000-001.md"
    uwi_path.parent.mkdir(parents=True, exist_ok=True)
    parsed_initial = frontmatter.parse_frontmatter(initial)
    assert parsed_initial is not None
    uwi_path.write_text(
        frontmatter.serialize_frontmatter(
            {
                "target_repo": "github.com/example/repo",
                "type": "uwi",
                "state": "processing",
                "question_type": "choice",
                "question_review": saved_review,
            },
            parsed_initial[1],
        ),
        encoding="utf-8",
    )

    with pytest.raises(Exception, match="question_review"):
        uwi_reply.reply_uwi(notes, filename=uwi_path.name, body="調査結果を報告します。原因は設定の不足です。")

    with pytest.raises(Exception, match="question_review"):
        uwi_reply.reply_uwi(notes, filename=uwi_path.name, body="ご指摘を受け取りました。原因を調べます。")

    with pytest.raises(Exception, match="スレッド全文"):
        uwi_reply.reply_uwi(
            notes,
            filename=uwi_path.name,
            body="原因を調べて再発防止のAWIを登録しました。",
            question_review={"session": session_without_context},
        )

    uwi_reply.reply_uwi(
        notes,
        filename=uwi_path.name,
        body="原因を調べて再発防止のAWIを登録しました。",
        question_review={"session": session},
    )

    user_p = uwi_thread.user_post("この方針で進めて", now=_FIXED_DT)
    answered = uwi_path.read_text(encoding="utf-8").replace(
        uwi_thread.THREAD_END_MARKER, f"{user_p.marker()}\n\n{user_p.body}\n\n{uwi_thread.THREAD_END_MARKER}"
    )
    uwi_path.write_text(answered, encoding="utf-8")
    last_post = uwi_thread.last_user_post(answered)
    assert last_post is not None
    dispositions = json.dumps({uwi_path.name: {"artifact": "AWIへ反映した", "post": last_post.id}})

    transitions.transition_entries(
        notes,
        action="adopt",
        filenames=[uwi_path.name],
        now=_FIXED_DT,
        actor_is_agent=True,
        skip_push=True,
        answer_dispositions=dispositions,
        closing_reply="承知しました。この方針で進めます。",
    )
    closed = frontmatter.parse_frontmatter(uwi_path.read_text(encoding="utf-8"))
    assert closed is not None and closed[0]["question_review"] == saved_review


def test_closing_reply_to_free_text_answer_requires_review(tmp_path, monkeypatch):
    from agent_toolkit._atk.wi import uwi_thread
    from agent_toolkit._atk.wi.mutations import transitions

    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    monkeypatch.setenv("CODEX_CI", "1")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    session = _record(tmp_path, "claude", ["判定: ask_user\n理由: 再発防止も含めて適切。"], include_thread_context=True)
    q = uwi_thread.QuestionInput(
        question="この方針で進めてよいですか？",
        choices=(uwi_thread.Choice("この方針で進めて", "進める"), uwi_thread.Choice("直す", "直す")),
        body="方針本文。",
    )
    initial = uwi_thread.question_message(q, now=_FIXED_DT)
    uwi_path = notes / "2024/01/20240101-000000-002.md"
    uwi_path.parent.mkdir(parents=True, exist_ok=True)
    text = frontmatter.serialize_frontmatter(
        {"target_repo": "github.com/example/repo", "type": "uwi", "state": "processing", "question_type": "choice"},
        initial,
    )
    user_p = uwi_thread.user_post("3点だけでいいの？ほかにも問題あるのでは？", now=_FIXED_DT)
    text = text.replace(uwi_thread.THREAD_END_MARKER, f"{user_p.marker()}\n\n{user_p.body}\n\n{uwi_thread.THREAD_END_MARKER}")
    uwi_path.write_text(text, encoding="utf-8")
    last_post = uwi_thread.last_user_post(text)
    assert last_post is not None
    dispositions = json.dumps({uwi_path.name: {"artifact": "6点へ広げた", "post": last_post.id}})

    with pytest.raises(Exception, match="question_review"):
        transitions.transition_entries(
            notes,
            action="adopt",
            filenames=[uwi_path.name],
            now=_FIXED_DT,
            actor_is_agent=True,
            skip_push=True,
            answer_dispositions=dispositions,
            closing_reply="承知しました。この方針で進めます。",
        )

    transitions.transition_entries(
        notes,
        action="adopt",
        filenames=[uwi_path.name],
        now=_FIXED_DT,
        actor_is_agent=True,
        skip_push=True,
        answer_dispositions=dispositions,
        closing_reply="6点へ広げたAWIを登録しました。",
        review_session=session,
    )
    closed = uwi_path.read_text(encoding="utf-8")
    assert "6点へ広げたAWIを登録しました。" in closed and "question_review" not in closed


def test_report_now_understanding_exception_and_rejects_acknowledgment_prose(tmp_path, monkeypatch):
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    monkeypatch.setenv("CODEX_CI", "1")
    understanding_file = tmp_path / "understanding.md"
    understanding_file.write_text(
        "# 報告: 週報に集計日を添えるご提案\n\n2026-12-27 12:50の発話:\n\n> 集計日を出してほしい\n\n"
        "## 発話の理解\n\n- 週報の本文へ集計日を載せる要望と読んだ。\n\n発話の元: msg-1\n",
        encoding="utf-8",
    )
    argv = [
        "wi",
        "add",
        "--type=uwi",
        "--question-type=report",
        "--notice=now",
        "--source=user-reply",
        "--target-repo=github.com/example/repo",
        "--body-file",
        str(understanding_file),
    ]
    try:
        atk.main(argv, home=tmp_path, now=_FIXED_DT)
    except SystemExit as result:
        assert result.code == 0
    assert len(list(notes.glob("2024/01/*.md"))) == 1

    ack_file = tmp_path / "ack.md"
    ack_file.write_text(
        "# 報告: ご指摘の調査開始\n\nご指摘を受け取りました。原因を調べます。\n\n発話の元: msg-1\n", encoding="utf-8"
    )
    with pytest.raises(SystemExit) as rejected:
        atk.main([*argv[:-1], str(ack_file)], home=tmp_path, now=_FIXED_DT)
    assert rejected.value.code != 0


@pytest.mark.parametrize(
    ("title", "options", "saved"),
    [
        ("# 報告: 週次の設計の点検の結果（2026-12-30、全リポジトリ）", [], False),
        ("# 報告: 設定の整理の結果（2026-12-30、repo）", ["--notice=now"], False),
        ("# 報告: 振り返りの結果（2026-12-30、repo）", ["--notice=findings"], False),
        ("# 一覧の並び順が変わった", ["--notice=change"], True),
    ],
)
def test_only_an_explicit_change_notice_is_saved_without_review(tmp_path, monkeypatch, capsys, title, options, saved):
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    monkeypatch.setenv("CODEX_CI", "1")
    body = tmp_path / "report.md"
    body.write_text(f"{title}\n\n結果を書いた本文。\n", encoding="utf-8")
    argv = ["wi", "add", "--type=uwi", "--question-type=report", "--source=process-loop", *options]
    argv += ["--target-repo=github.com/example/repo", "--body-file", str(body)]
    code = 0
    try:
        atk.main(argv, home=tmp_path, now=_FIXED_DT)
    except SystemExit as result:
        code = int(result.code or 0)
    error = capsys.readouterr().err
    assert (code == 0) is saved, error
    assert len(list(notes.glob("2024/01/*.md"))) == int(saved)
    assert saved or "uwi-question-review" in error


def test_understanding_post_exception_allows_once_per_user_turn_and_rejects_plain_acknowledgment():
    from agent_toolkit._atk.wi import add_question_review, uwi_thread

    understanding = "## 発話の理解\n\n- 設定の既定値を変える提案と読んだ。"
    assert add_question_review.is_understanding_post(understanding)
    assert add_question_review.is_understanding_post(
        "# 報告: 設定の既定値の見直し\n\n2026-12-27 12:50の発話:\n\n> 既定値を変えたい\n\n"
        "## 発話の理解\n\n- 既定値変更の提案と読んだ。\n\n発話の元: 伝言 msg-1\n"
    )
    for rejected in (
        "受け取りました。調べます。",
        "受け取りました。原因を調べます。",
        "## 発話の理解\n",
        "本文が先にある。\n\n## 発話の理解\n\n- 箇条書き",
    ):
        assert not add_question_review.is_understanding_post(rejected), rejected

    q, _, _ = uwi_thread.question_input_from_json(
        '{"title": "確認", "question": "よいか", "question_type": "yes-no", "choices": ["はい", "いいえ"]}'
    )
    thread = uwi_thread.new_question_thread(q)
    thread = thread.with_posts((*thread.posts, uwi_thread.user_post("別の案にしたい")))
    assert add_question_review.is_first_understanding_for_turn(thread.render(), understanding)
    thread = thread.with_posts((*thread.posts, uwi_thread.agent_post(understanding, kind=uwi_thread.KIND_REPLY)))
    assert not add_question_review.is_first_understanding_for_turn(thread.render(), understanding)
    thread = thread.with_posts((*thread.posts, uwi_thread.user_post("前提が違う")))
    assert add_question_review.is_first_understanding_for_turn(thread.render(), understanding)


def test_followup_on_the_original_wi_has_its_own_understanding():
    from agent_toolkit._atk.wi import add_question_review, uwi_thread

    first = "> 最初の依頼\n\n## 発話の理解\n\n- 設定の変更。\n\n発話の元: WI 20261228-000000-001.md"
    thread = uwi_thread.new_report_thread("# 報告: 設定\n\n" + first)
    assert not add_question_review.is_first_understanding_for_turn(thread.render(), first)
    second = first.replace("最初の依頼", "追記した質問")
    assert add_question_review.is_first_understanding_for_turn(thread.render(), second)
    thread = thread.with_posts((*thread.posts, uwi_thread.agent_post(second, kind=uwi_thread.KIND_REPLY)))
    assert not add_question_review.is_first_understanding_for_turn(thread.render(), second.replace("設定", "表示"))
    assert not add_question_review.is_first_understanding_for_turn(thread.render(), "修正しました。")


@pytest.mark.parametrize("action", ["adopt", "reject"])
def test_closing_reply_requires_review_even_with_understanding_heading(tmp_path, monkeypatch, action):
    from agent_toolkit._atk.wi import uwi_thread
    from agent_toolkit._atk.wi.mutations import transitions

    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    monkeypatch.setenv("CODEX_CI", "1")
    uwi_path = notes / "2024/01/20240101-000000-010.md"
    uwi_path.parent.mkdir(parents=True, exist_ok=True)
    thread = uwi_thread.new_report_thread("# 報告: 原因の調査", now=_FIXED_DT)
    thread = thread.with_posts((*thread.posts, uwi_thread.user_post("なぜ起きたの？", now=_FIXED_DT)))
    text = frontmatter.serialize_frontmatter(
        {"target_repo": "github.com/example/repo", "type": "uwi", "state": "processing", "question_type": "report"},
        thread.render(),
    )
    uwi_path.write_text(text, encoding="utf-8")
    last_post = uwi_thread.last_user_post(text)
    assert last_post is not None
    dispositions = json.dumps({uwi_path.name: {"artifact": "調査結果を返答", "post": last_post.id}})
    body = "## 発話の理解\n\n原因は設定の誤りで、直しました。結論は3件です。"

    with pytest.raises(Exception, match="question_review"):
        transitions.transition_entries(
            notes,
            action=action,
            filenames=[uwi_path.name],
            now=_FIXED_DT,
            actor_is_agent=True,
            skip_push=True,
            answer_dispositions=dispositions,
            closing_reply=body,
        )


def test_report_title_can_be_edited_after_follow_up_posts_without_altering_bodies():
    from agent_toolkit._atk.wi import uwi_thread
    from agent_toolkit._atk.wi.mutations import entry_edit
    from agent_toolkit._atk.wi.web_input import WebInputError

    thread = uwi_thread.new_report_thread("# 報告: 仮の主題\n\n## 発話の理解\n\n- 仮の理解。\n\n発話の元: 伝言 msg-1")
    thread = thread.with_posts((*thread.posts, uwi_thread.user_post("主題は別の件です")))
    stored_body = thread.render()
    stored_data = {"type": "uwi", "question_type": "report"}
    renamed = stored_body.replace("# 報告: 仮の主題", "# 報告: 正しい主題", 1)
    updated = entry_edit.normalize_thread_edit(stored_data, stored_data, stored_body, renamed)
    assert updated.lstrip("\n").startswith("# 報告: 正しい主題\n")

    tampered = renamed.replace("- 仮の理解。", "- 書き換えた理解。", 1)
    with pytest.raises(WebInputError, match="表題だけ"):
        entry_edit.normalize_thread_edit(stored_data, stored_data, stored_body, tampered)


def test_choice_only_proceed_rejects_substantive_replies(tmp_path):
    from agent_toolkit._atk.wi import add_question_review, uwi_thread

    q = uwi_thread.QuestionInput(
        question="この方針で進めてよいですか？",
        choices=(uwi_thread.Choice("この方針で進めて", "進める"), uwi_thread.Choice("直す", "直す")),
        body="方針本文。",
    )
    initial = uwi_thread.question_message(q, now=_FIXED_DT)
    user_p = uwi_thread.user_post("この方針で進めて", now=_FIXED_DT)
    thread_text = initial.replace(
        uwi_thread.THREAD_END_MARKER, f"{user_p.marker()}\n\n{user_p.body}\n\n{uwi_thread.THREAD_END_MARKER}"
    )
    assert add_question_review.is_choice_only_proceed_reply(thread_text, "承知しました。この方針で進めます。")
    assert not add_question_review.is_choice_only_proceed_reply(
        thread_text, "了解しました。ただし対象は一覧画面だけに絞り、ほかの画面は見送って進めます。"
    )
    assert not add_question_review.is_choice_only_proceed_reply(
        thread_text, "この方針で進めました。原因は設定漏れで、再発防止は不要と判断しました。"
    )


@pytest.mark.parametrize("action", ["adopt", "reject"])
def test_closing_reply_validates_attachment_references(tmp_path, monkeypatch, action):
    from agent_toolkit._atk.wi import uwi_thread
    from agent_toolkit._atk.wi.mutations import transitions

    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    monkeypatch.setenv("CODEX_CI", "1")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    session = _record(tmp_path, "claude", ["判定: ask_user\n理由: 適切。"], include_thread_context=True)
    q = uwi_thread.QuestionInput(
        question="この方針で進めてよいですか？",
        choices=(uwi_thread.Choice("はい", "はい"), uwi_thread.Choice("いいえ", "いいえ")),
        body="方針本文。",
    )
    uwi_path = notes / "2024/01/20240101-000000-003.md"
    uwi_path.parent.mkdir(parents=True, exist_ok=True)
    text = frontmatter.serialize_frontmatter(
        {"target_repo": "github.com/example/repo", "type": "uwi", "state": "processing", "question_type": "choice"},
        uwi_thread.question_message(q, now=_FIXED_DT),
    )
    uwi_path.write_text(text, encoding="utf-8")

    with pytest.raises(Exception, match="missing.png"):
        transitions.transition_entries(
            notes,
            action=action,
            filenames=[uwi_path.name],
            now=_FIXED_DT,
            actor_is_agent=True,
            skip_push=True,
            closing_reply="確認画像: attachment:missing.png",
            closing_attachment_directory=tmp_path,
            review_session=session,
        )

    att_dir = notes / "attachments" / uwi_path.stem
    att_dir.mkdir(parents=True, exist_ok=True)
    (att_dir / "saved.png").write_bytes(b"png")
    transitions.transition_entries(
        notes,
        action=action,
        filenames=[uwi_path.name],
        now=_FIXED_DT,
        actor_is_agent=True,
        skip_push=True,
        closing_reply="確認画像: attachment:saved.png",
        closing_attachment_directory=tmp_path,
        review_session=session,
    )
