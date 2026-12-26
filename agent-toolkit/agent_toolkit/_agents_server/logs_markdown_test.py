from __future__ import annotations

import json
import pathlib
import typing

import pytest

from agent_toolkit import atk
from agent_toolkit._agents_server import logs_markdown
from agent_toolkit._atk.serve.sessions_models import build_detail


def test_parent_filters_sidechain_and_meta_but_keeps_queued_user(tmp_path: pathlib.Path) -> None:
    records: list[dict[str, typing.Any]] = [
        {"type": "user", "timestamp": "2026-01-01T00:00:01Z", "message": {"content": "最初の質問"}},
        {
            "type": "assistant",
            "timestamp": "2026-01-01T00:00:02Z",
            "isSidechain": True,
            "message": {"content": [{"type": "text", "text": "中断された応答"}]},
        },
        {
            "type": "user",
            "timestamp": "2026-01-01T00:00:03Z",
            "isMeta": True,
            "message": {"content": "注入された指示"},
        },
        {"type": "queue-operation", "operation": "enqueue", "timestamp": "2026-01-01T00:00:04Z", "content": "追加の指示"},
        {
            "type": "queue-operation",
            "operation": "enqueue",
            "timestamp": "2026-01-01T00:00:05Z",
            "content": "<task-notification>内部通知</task-notification>",
        },
    ]

    markdown = logs_markdown.render_session("claude", records, "session-1", tmp_path / "session-1.jsonl")

    assert "最初の質問" in markdown
    assert "追加の指示" in markdown
    assert "中断された応答" not in markdown
    assert "注入された指示" not in markdown
    assert "内部通知" not in markdown


@pytest.mark.parametrize("array_enqueue", [False, True], ids=["text-enqueue", "array-enqueue"])
def test_absorbed_image_caption_appears_once_in_each_view(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], *, array_enqueue: bool
) -> None:
    text = "画面の説明をして"
    prompt = [
        {"type": "text", "text": "画面の"},
        {"type": "image", "source": {"type": "base64", "data": "aW1hZ2U="}, "text": "画像の偽本文"},
        {"type": "text", "text": "説明をして"},
    ]
    content = prompt if array_enqueue else text
    records: list[dict[str, typing.Any]] = [
        {"type": "queue-operation", "operation": "enqueue", "content": content},
        {"type": "queue-operation", "operation": "remove", "reason": "absorbed_mid_turn", "content": content},
        {"type": "attachment", "attachment": {"type": "queued_command", "prompt": prompt, "origin": {"kind": "human"}}},
    ]
    project = tmp_path / "projects" / "sample"
    project.mkdir(parents=True)
    (project / "session-1.jsonl").write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))

    outputs = []
    for args in ([], ["--verbose"], ["--format", "markdown"]):
        with pytest.raises(SystemExit, match="^0$"):
            atk.main(["agents", "logs", "session-1", *args])
        outputs.append(capsys.readouterr().out)
    detail = build_detail("claude", records, broken_lines=0, subagents=None, subagents_unavailable=False)
    outputs.extend(json.dumps(detail[key], ensure_ascii=False) for key in ("events", "conversation"))

    for output in outputs:
        assert output.count(text) == 1
        assert "aW1hZ2U=" not in output and "画像の偽本文" not in output


def test_matching_text_does_not_hide_other_utterances(tmp_path: pathlib.Path) -> None:
    text = "もう一度確認して"
    enqueue = {"type": "queue-operation", "operation": "enqueue", "content": text}
    remove = {"type": "queue-operation", "operation": "remove", "reason": "absorbed_mid_turn"}
    attachment = {
        "type": "attachment",
        "attachment": {
            "type": "queued_command",
            "prompt": [{"type": "text", "text": text}],
            "origin": {"kind": "human"},
        },
    }
    assistant = {"type": "assistant", "message": {"content": "確認した"}}
    records: list[dict[str, typing.Any]] = [
        enqueue,
        assistant,
        remove,
        attachment,
        assistant,
        enqueue,
        remove,
        attachment,
        assistant,
        enqueue,
    ]

    markdown = logs_markdown.render_session("claude", records, "session-1", tmp_path / "session-1.jsonl")

    assert markdown.count(text) == 3


def _enqueue(content: object, second: int) -> dict[str, typing.Any]:
    return {
        "type": "queue-operation",
        "operation": "enqueue",
        "content": content,
        "timestamp": f"2026-01-01T00:00:{second:02d}Z",
    }


def _image_delivery(text: str, second: int, *, origin: str = "human", delivery_id: str | None = None) -> dict[str, typing.Any]:
    attachment = {
        "type": "queued_command",
        "prompt": [{"type": "text", "text": text}, {"type": "image", "text": "画像の偽本文"}],
        "origin": {"kind": origin},
    }
    if delivery_id is not None:
        attachment["delivery_id"] = delivery_id
    return {"type": "attachment", "timestamp": f"2026-01-01T00:00:{second:02d}Z", "attachment": attachment}


def _absorb(content: object, *, delivery_id: str | None = None) -> dict[str, typing.Any]:
    record = {"type": "queue-operation", "operation": "remove", "reason": "absorbed_mid_turn", "content": content}
    if delivery_id is not None:
        record["deliveryId"] = delivery_id
    return record


@pytest.mark.parametrize("second_text", ["最初の画像を見て", "次の画像を見て"], ids=["same-text", "distinct-text"])
def test_multiple_pending_image_deliveries(tmp_path: pathlib.Path, second_text: str) -> None:
    first_text = "最初の画像を見て"
    records = [
        _enqueue(first_text, 1),
        _enqueue(second_text, 2),
        _absorb(first_text),
        _image_delivery(first_text, 3),
        _absorb(second_text),
        _image_delivery(second_text, 4),
    ]

    markdown = logs_markdown.render_session("claude", records, "session-1", tmp_path / "session-1.jsonl")

    assert markdown.split("## Human\n\n")[1].split() == [first_text, second_text]


def test_image_delivery_keeps_unabsorbed_same_text(tmp_path: pathlib.Path) -> None:
    text = "もう一度画像を見て"
    delivered = _image_delivery(text, 4)
    image_prompt = delivered["attachment"]["prompt"]
    records = [
        _enqueue(image_prompt, 1),
        _enqueue(text, 2),
        {"type": "assistant", "timestamp": "2026-01-01T00:00:03Z", "message": {"content": "間の応答"}},
        _absorb(image_prompt),
        delivered,
    ]

    markdown = logs_markdown.render_session("claude", records, "session-1", tmp_path / "session-1.jsonl")

    assert [line for line in markdown.splitlines() if line in (text, "間の応答")] == [text, "間の応答", text]


def test_batch_absorptions_pair_with_delivery_identity(tmp_path: pathlib.Path) -> None:
    text = "同じ説明をして"
    records = [
        _enqueue(text, 1),
        _enqueue(text, 2),
        _absorb(text, delivery_id="first"),
        _absorb(text, delivery_id="second"),
        _enqueue(text, 3),
        _image_delivery(text, 4, delivery_id="second"),
        _image_delivery(text, 5, delivery_id="first"),
    ]

    markdown = logs_markdown.render_session("claude", records, "session-1", tmp_path / "session-1.jsonl")

    assert markdown.split("## Human\n\n")[1].split() == [text, text, text]


@pytest.mark.parametrize("unknown_first", [True, False], ids=["unknown-first", "known-first"])
def test_contentless_remove_keeps_other_pending_delivery(tmp_path: pathlib.Path, *, unknown_first: bool) -> None:
    known_text = "本文のある画像を見て"
    unknown_text = "本文のない画像を見て"
    unknown_enqueue = _enqueue(None, 1 if unknown_first else 2)
    del unknown_enqueue["content"]
    known_enqueue = _enqueue(known_text, 2 if unknown_first else 1)
    unknown_remove = _absorb(None, delivery_id="unknown")
    del unknown_remove["content"]
    enqueues = [unknown_enqueue, known_enqueue] if unknown_first else [known_enqueue, unknown_enqueue]
    records = [
        *enqueues,
        unknown_remove,
        _absorb(known_text, delivery_id="known"),
        _image_delivery(unknown_text, 3, delivery_id="unknown"),
        _image_delivery(known_text, 4, delivery_id="known"),
    ]

    markdown = logs_markdown.render_session("claude", records, "session-1", tmp_path / "session-1.jsonl")

    assert [line for line in markdown.splitlines() if line in (unknown_text, known_text)] == [unknown_text, known_text]
    assert "画像の偽本文" not in markdown


@pytest.mark.parametrize("image_only", [False, True], ids=["with-caption", "image-only"])
def test_identified_contentless_absorption_does_not_block_later_legacy_delivery(
    tmp_path: pathlib.Path, *, image_only: bool
) -> None:
    previous = "本文のない画像を見て"
    later = "後の画像を見て"
    marker = "前の画像への応答"
    delivery = _image_delivery(previous, 2, delivery_id="first")
    if image_only:
        del delivery["attachment"]["prompt"][0]
    records = [
        _enqueue(None, 1),
        _absorb(None, delivery_id="first"),
        delivery,
        _enqueue(later, 3),
        {"type": "assistant", "timestamp": "2026-01-01T00:00:04Z", "message": {"content": marker}},
        _absorb(None),
        _image_delivery(later, 5),
    ]

    markdown = logs_markdown.render_session("claude", records, "session-1", tmp_path / "session-1.jsonl")

    body = [line for line in markdown.splitlines() if line in (previous, later, marker)]
    assert body == ([marker, later] if image_only else [previous, marker, later])


@pytest.mark.parametrize(
    ("pending_count", "drop_count"), [(1, 1), (2, 1), (2, 2)], ids=["known-drop", "ambiguous-drop", "all-dropped"]
)
def test_contentless_drop_does_not_hide_earlier_same_text(tmp_path: pathlib.Path, pending_count: int, drop_count: int) -> None:
    text = "同じ画像を見て"
    marker = "前の入力と再送の境界"
    pending = [_enqueue(text, 1), _enqueue("別の入力", 2)][:pending_count]
    drops = [{**_absorb(None, delivery_id=f"discarded-{i}"), "reason": "dropped_by_hook"} for i in range(drop_count)]
    records = [
        *pending,
        *drops,
        {"type": "assistant", "timestamp": "2026-01-01T00:00:03Z", "message": {"content": marker}},
        _enqueue(text, 4),
        _absorb(text, delivery_id="later"),
        _image_delivery(text, 5, delivery_id="later"),
    ]

    markdown = logs_markdown.render_session("claude", records, "session-1", tmp_path / "session-1.jsonl")

    body = [line for line in markdown.splitlines() if line in (text, marker)]
    assert body == ([text, marker, text, text] if drop_count < pending_count else [text, marker, text])


@pytest.mark.parametrize("later_drop", [False, True], ids=["one-cutoff", "two-cutoffs"])
def test_later_enqueues_do_not_keep_consumed_prefix(tmp_path: pathlib.Path, *, later_drop: bool) -> None:
    repeated = "同じ画像を見て"
    other = "前の別画像を見て"
    marker = "再送の境界"
    records = [
        _enqueue(repeated, 1),
        _enqueue(other, 2),
        {**_absorb(None, delivery_id="first-drop"), "reason": "dropped_by_hook"},
        _enqueue("中間の入力1", 3),
        _enqueue("中間の入力2", 4),
    ]
    if later_drop:
        records.append({**_absorb(None, delivery_id="later-drop"), "reason": "dropped_by_hook"})
    records.extend(
        [
            _absorb(other, delivery_id="other"),
            _image_delivery(other, 5, delivery_id="other"),
            {"type": "assistant", "timestamp": "2026-01-01T00:00:06Z", "message": {"content": marker}},
            _enqueue(repeated, 7),
            _absorb(repeated, delivery_id="retry"),
            _image_delivery(repeated, 8, delivery_id="retry"),
        ]
    )

    markdown = logs_markdown.render_session("claude", records, "session-1", tmp_path / "session-1.jsonl")

    assert [line for line in markdown.splitlines() if line in (repeated, other, marker)] == [repeated, other, marker, repeated]


def test_source_uuid_delivery_is_used_at_most_once(tmp_path: pathlib.Path) -> None:
    text = "同じ説明をして"
    removal = {**_absorb(text), "commandUuid": "source"}
    delivery = _image_delivery(text, 3)
    delivery["attachment"]["source_uuid"] = "source"
    records = [_enqueue(text, 1), _enqueue(text, 2), removal, removal, delivery]

    markdown = logs_markdown.render_session("claude", records, "session-1", tmp_path / "session-1.jsonl")

    assert markdown.count(text) == 2


@pytest.mark.parametrize(
    ("origin", "delivery_id", "expected_count"),
    [("human", "different", 2), ("peer", "expected", 1)],
    ids=["different-delivery", "peer"],
)
def test_unrelated_delivery_keeps_enqueue(tmp_path: pathlib.Path, origin: str, delivery_id: str, expected_count: int) -> None:
    text = "配送前の入力"
    records = [
        _enqueue(text, 1),
        _absorb(text, delivery_id="expected"),
        _image_delivery(text, 2, origin=origin, delivery_id=delivery_id),
    ]

    markdown = logs_markdown.render_session("claude", records, "session-1", tmp_path / "session-1.jsonl")

    assert markdown.count(text) == expected_count
    assert "画像の偽本文" not in markdown


def test_separate_assistant_messages_keep_turn_boundary_and_string_result(tmp_path: pathlib.Path) -> None:
    records = [
        {"type": "user", "timestamp": "2026-01-01T00:00:01Z", "message": {"content": "ファイルを読んで"}},
        {
            "type": "assistant",
            "timestamp": "2026-01-01T00:00:02Z",
            "message": {"id": "msg1", "content": [{"type": "text", "text": "読みます"}]},
        },
        {
            "type": "assistant",
            "timestamp": "2026-01-01T00:00:03Z",
            "message": {
                "id": "msg2",
                "content": [{"type": "tool_use", "id": "tool1", "name": "Read", "input": {"file_path": "/tmp/a"}}],
            },
        },
        {
            "type": "user",
            "timestamp": "2026-01-01T00:00:04Z",
            "message": {"content": [{"type": "tool_result", "tool_use_id": "tool1", "content": "内容"}]},
        },
    ]

    markdown = logs_markdown.render_session("claude", records, "session-1", tmp_path / "session-1.jsonl")

    assert markdown.count("## Assistant") == 2
    assert "<summary>Tool: Read" in markdown
    assert "**Result:**\n\n```\n内容\n```" in markdown
    assert markdown.count("## Human") == 1


def test_tool_summary_stays_on_one_line(tmp_path: pathlib.Path) -> None:
    command = "set -e\n\n# 見出し\necho a"
    tool = {"type": "tool_use", "id": "tool1", "name": "Bash", "input": {"command": command}}
    records = [{"type": "assistant", "timestamp": "2026-01-01T00:00:01Z", "message": {"id": "msg1", "content": [tool]}}]

    def lines(*, tool_details: bool) -> list[str]:
        path = tmp_path / "session-1.jsonl"
        return logs_markdown.render_session("claude", records, "session-1", path, tool_details=tool_details).splitlines()

    assert "<summary>Tool: Bash — `set -e # 見出し echo a`</summary>" in lines(tool_details=True)
    assert "> Tool: Bash — `set -e # 見出し echo a`" in lines(tool_details=False)
