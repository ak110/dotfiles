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


def _launch(role: str) -> str:
    """runnerが渡した本文と同じく、末尾に印を付けた起動の依頼を返す。  pyfltr: allow-comment"""
    header = task_documents.task_prompt_header(pathlib.Path(f"/plugin/skills/delegate/roles/{role}.subagent.md"))
    body = message_format.xml_message(
        "atk-auto", f"{header}\n質問原稿: /tmp/question.json", {"source": "agents-server", "kind": "delivery"}
    )
    return f"{body}\n{message_format.request_marker(7)}"


def _record(root: pathlib.Path, engine: str, replies: list[str], role: str = "uwi-question-review") -> str:
    turns = [("user", _launch(role))]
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
@pytest.mark.parametrize("prefix", ["", "状態: completed\n結果: "])
def test_last_recorded_verdict_is_saved(tmp_path, monkeypatch, engine, prefix):
    """取り消せない失効は尋ねる。書き直した後の最後の判定と、複数行の理由を保存する。  pyfltr: allow-comment"""
    reason = "失効は取り消せず、利用中の端末をユーザーだけが知っている。\n- 失効すると、その証明書の端末は接続できない。"
    session = _record(
        tmp_path, engine, ["判定: rewrite\n理由: 証明書の用途が画面に無い。", f"{prefix}判定: ask_user\n理由: {reason}"]
    )
    code, saved = _add(tmp_path, monkeypatch, session, question="試験用サーバーの古い接続証明書を失効させますか？")
    assert code == 0
    assert [entry["question_review"] for entry in saved] == [{"status": "ask_user", "reason": reason, "session": session}]


@pytest.mark.parametrize(("role", "status"), [("uwi-question-review", 0), ("exec", 1)], ids=["reviewer", "another-role"])
def test_agent_identifier_reads_the_current_conversation(tmp_path, monkeypatch, capsys, role, status):
    """担当のIDでも、交代の後の会話の判定を1回で取り込む。別の役割の担当は断る。  pyfltr: allow-comment"""
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path / "state")
    previous = _record(tmp_path, "codex", ["判定: rewrite\n理由: 前の会話の判定。"], role)
    current = _record(tmp_path, "claude", ["判定: ask_user\n理由: ユーザーだけが知っている。"], role)
    columns = {"owner_root": "root", "owner_writer": "root.json", "cwd": "/", "plugin_root": "/", "launcher": "root"}
    with agents_db.connect() as connection:
        agent_id = agents_db.adopt(connection, current, caller={}, resume={}, row={"turn_seq": 1}, **columns)
        connection.execute("INSERT INTO conversations(conv_id, agent_id) VALUES(?,?)", (previous, agent_id))
    code, saved = _add(tmp_path, monkeypatch, agent_id)
    assert code == status
    reviews = [entry["question_review"] for entry in saved]
    if status:
        assert reviews == [] and "uwi-question-review.subagent.md`を起動し" in capsys.readouterr().err
    else:
        assert reviews == [{"status": "ask_user", "reason": "ユーザーだけが知っている。", "session": agent_id}]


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
        ("項目A-12の扱いをどうしますか？", "rewrite", "A-12が何を指すかと、選択後の変化が分からない。", "文面を直し"),
    ],
)
def test_question_the_reviewer_turned_down_is_not_saved(tmp_path, monkeypatch, capsys, question, verdict, reason, next_action):
    """2026-12-22、報告の要判断をそのまま質問にした2件へ、ユーザーが「何言ってるか分からん」と答えた。  pyfltr: allow-comment"""
    session = _record(tmp_path, "claude", [f"判定: {verdict}\n理由: {reason}"])
    code, saved = _add(tmp_path, monkeypatch, session, question=question)
    assert (code, saved) == (1, [])
    diagnostic = capsys.readouterr().err
    assert reason in diagnostic and next_action in diagnostic


@pytest.mark.parametrize(
    ("role", "replies", "expected"),
    [
        (None, [], "uwi-question-review.subagent.md`を起動し"),
        ("exec", ["判定: ask_user\n理由: 別の担当の応答。"], "uwi-question-review.subagent.md`を起動し"),
        ("uwi-question-review", ["根拠を読んでいます。"], "atk agents wait"),
    ],
)
def test_session_without_a_review_verdict_is_rejected(tmp_path, monkeypatch, capsys, role, replies, expected):
    session = _SESSION if role is None else _record(tmp_path, "claude", replies, role)
    code, saved = _add(tmp_path, monkeypatch, session)
    assert (code, saved) == (1, [])
    assert expected in capsys.readouterr().err
