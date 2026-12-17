from __future__ import annotations

import ast
import hashlib
import json
import os
import runpy
import shutil
from datetime import UTC, datetime
from pathlib import Path

import draft_review_records
import draft_review_rounds
import pytest
from agent_toolkit._agents_server import wait_summary

_NO_CLASSIFICATIONS = dict.fromkeys(draft_review_rounds.CLASSIFICATIONS, 0)


def _time(day: int) -> datetime:
    return datetime(2026, 11, day, tzinfo=UTC)


def _judgment(path: str, verdict: str, identity: str = "", *, stage: str = "本文") -> str:
    label = f"- 要求識別子: {identity}\n" if identity else ""
    subject = f"対象資料: {path}\n" if path else ""
    return f"{label}判定: {verdict}\n確認段階: {stage}\n{subject}"


class _Log:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.entries: list[dict] = []

    def call(self, tool: str, args: dict, result: object, *, day: int = 26, sent_day: int | None = None) -> None:
        call_id = str(len(self.entries))
        self.entries.extend(
            [
                {
                    "type": "assistant",
                    "timestamp": _time(sent_day or day).isoformat(),
                    "message": {"content": [{"type": "tool_use", "name": tool, "id": call_id, "input": args}]},
                },
                {
                    "type": "user",
                    "timestamp": _time(day).isoformat(),
                    "message": {
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": call_id,
                                "content": result if isinstance(result, str) else json.dumps(result),
                            }
                        ]
                    },
                },
            ]
        )

    def start(self, session: str, **kwargs: object) -> None:
        self.call("mcp__agents_server__start", kwargs, {"session_id": session})

    def wait(self, session: str, body: str, *, day: int = 26, sent_day: int | None = None, status: str = "completed") -> None:
        text = (
            f"{wait_summary.TERMINAL_LINE_PREFIX}session_id={session} label=原稿 status={status}\n"
            f"{wait_summary.WAIT_BODY_START_PREFIX}{session}\n{body}"
            f"{wait_summary.WAIT_BODY_END_PREFIX}{session}\n"
        )
        self.call("Bash", {"command": f"/example/scripts/atk agents wait {session}"}, text, day=day, sent_day=sent_day)

    def collect(self) -> draft_review_rounds._Collected:
        self.path.write_text("".join(json.dumps(entry, ensure_ascii=False) + "\n" for entry in self.entries), encoding="utf-8")
        return draft_review_rounds.collect([self.path.parent])


_ROLE = "/example/roles/wi-draft-review.subagent.md"


@pytest.mark.parametrize("virtual", [False, True], ids=["ordinary", "repl"])
def test_review_rounds_from_claude_tool_results(tmp_path: Path, virtual: bool) -> None:
    log = _Log(tmp_path / "parent.jsonl")
    log.start("reviewer", subagent_md_path=_ROLE)
    log.wait("reviewer", _judgment("/draft.md", "修正要", "item"))
    log.call("mcp__agents_server__send_message", {"session_id": "reviewer", "message": "再判定せよ"}, {})
    log.wait("reviewer", _judgment("/draft.md", "合格"), day=27)
    if virtual:
        for index in range(1, len(log.entries), 2):
            entry = log.entries[index]
            block = entry["message"]["content"][0]
            body = block["content"]
            block["content"] = ""
            entry["isVirtual"] = True
            entry["toolUseResult"] = (
                {"stdout": body} if log.entries[index - 1]["message"]["content"][0]["name"] == "Bash" else body
            )

    result = draft_review_rounds.period(log.collect(), _time(26), _time(26))
    assert result["passed"] == 1
    assert result["failed"] == result["no_second"] == 0


def _wrap_codex(entries: list[dict[str, object]], code: str, output: str, *, day: int = 26) -> None:
    call_id = str(len(entries))
    for payload in (
        {"type": "custom_tool_call", "name": "functions.exec", "input": code},
        {"type": "custom_tool_call_output", "output": "Script completed\nWall time: 1 seconds\nOutput:\n" + output},
    ):
        entries.append(
            {
                "type": "response_item",
                "timestamp": _time(day).isoformat(),
                "payload": {**payload, "call_id": call_id},
            }
        )


def test_collects_wrapped_codex_start_and_wait(tmp_path: Path) -> None:
    path = tmp_path / "rollout-parent.jsonl"
    entries: list[dict[str, object]] = []

    for index, verdict in enumerate(("修正要", "合格"), 1):
        if index == 1:
            _wrap_codex(
                entries,
                f'text((await tools.mcp__agents_server__start({{ subagent_md_path: "{_ROLE}" }})).structuredContent)',
                '{"session_id":"reviewer"}',
            )
        _wrap_codex(
            entries,
            "text(await tools.mcp__agents_server__wait({}))",
            json.dumps(
                {
                    "structuredContent": {
                        "sessions": [
                            {
                                "session_id": "reviewer",
                                "status": "completed",
                                "agent_message": _judgment("/draft.md", verdict),
                            }
                        ]
                    }
                }
            ),
        )
    path.write_text("".join(json.dumps(entry, ensure_ascii=False) + "\n" for entry in entries), encoding="utf-8")
    assert draft_review_rounds.period(draft_review_rounds.collect([path]), _time(25), _time(27))["passed"] == 1


def test_collects_wrapped_codex_async_start_and_lane_label(tmp_path: Path) -> None:
    path = tmp_path / "rollout-parent.jsonl"
    entries: list[dict[str, object]] = []
    _wrap_codex(
        entries,
        'text(await tools.mcp__agents_server__start_submit({request_id: "r", arguments: {label: "lane-02-wi-draft-review"}}))',
        '{"request_status":"pending"}',
    )
    for request_id, status in (("r", "pending"), ("other", "started"), ("r", "started"), ("r", "started")):
        _wrap_codex(
            entries,
            f'text(await tools.mcp__agents_server__start_status({{request_id: "{request_id}"}}))',
            json.dumps({"request_status": status, "session_id": "reviewer"}),
        )
    for verdict in ("修正要", "合格"):
        _wrap_codex(
            entries,
            "text(await tools.mcp__agents_server__wait({}))",
            json.dumps(
                {
                    "sessions": [
                        {
                            "session_id": "reviewer",
                            "status": "completed",
                            "agent_message": _judgment("/draft.md", verdict),
                        }
                    ]
                }
            ),
        )
    path.write_text("".join(json.dumps(entry, ensure_ascii=False) + "\n" for entry in entries), encoding="utf-8")
    collected = draft_review_rounds.collect([path])
    assert collected.roles == {"reviewer": "wi-draft-review"}
    assert draft_review_rounds.period(collected, _time(25), _time(27))["passed"] == 1


@pytest.mark.parametrize("dynamic", [False, True])
@pytest.mark.parametrize("label", ["wi-draft-review", "draft-review-custom"])
def test_collects_codex_async_start_by_response_request_id(tmp_path: Path, dynamic: bool, label: str) -> None:
    path = tmp_path / "rollout-parent.jsonl"
    entries: list[dict[str, object]] = []
    request_id = "d4506b0e-712b-4ba4-9e34-ae73f14165b7"
    expr = 'load("req")' if dynamic else json.dumps(request_id)
    _wrap_codex(
        entries,
        f"text(await tools.mcp__agents_server__start_submit({{request_id: {expr},"
        f' arguments: {{subagent_md_path: "{_ROLE}", label: "{label}"}}}}))',
        json.dumps({"request_id": request_id, "request_status": "pending"}),
    )
    for response_id, session in (("other", "unrelated"), (request_id, "reviewer"), (request_id, "reviewer")):
        status_expr = ('load("other")' if session == "unrelated" else expr) if dynamic else json.dumps(response_id)
        _wrap_codex(
            entries,
            f"text(await tools.mcp__agents_server__start_status({{request_id: {status_expr}}}))",
            json.dumps({"request_id": response_id, "request_status": "started", "session_id": session, "label": label}),
        )
    for verdict in ("修正要", "合格"):
        _wrap_codex(
            entries,
            "text(await tools.mcp__agents_server__wait({}))",
            json.dumps(
                {
                    "sessions": [
                        {
                            "session_id": "reviewer",
                            "status": "completed",
                            "label": label,
                            "agent_message": _judgment("/draft.md", verdict),
                        }
                    ]
                }
            ),
        )
    path.write_text("".join(json.dumps(entry, ensure_ascii=False) + "\n" for entry in entries), encoding="utf-8")
    collected = draft_review_rounds.collect([path])
    assert collected.roles == {"reviewer": "wi-draft-review"}
    assert len(collected.requests["reviewer"]) == 1
    assert draft_review_rounds.period(collected, _time(25), _time(27))["passed"] == 1


@pytest.mark.parametrize("pragma", ["", '// @exec: {"yield_time_ms": 1000}\n'])
def test_collects_wait_process_completion_once(tmp_path: Path, pragma: str) -> None:
    path = tmp_path / "rollout-parent.jsonl"
    entries: list[dict[str, object]] = []
    wait = 'text(await tools.exec_command({cmd:"/example/scripts/atk agents wait"}))'

    def wrap(code: str, *, day: int = 26, **output: object) -> None:
        _wrap_codex(entries, pragma + code, json.dumps(output), day=day)

    def poll(process: int, *, day: int = 26, **output: object) -> None:
        wrap(f'text(await tools.write_stdin({{session_id:{process}, chars:""}}))', day=day, **output)

    def result(session: str, path: str) -> str:
        return (
            f"{wait_summary.TERMINAL_LINE_PREFIX}session_id={session} label=原稿 status=completed\n"
            f"{wait_summary.WAIT_BODY_START_PREFIX}{session}\n{_judgment(path, '合格')}\n"
            f"{wait_summary.WAIT_BODY_END_PREFIX}{session}\n"
        )

    first, second, unrelated = result("one", "/one.md"), result("two", "/two.md"), result("other", "/other.md")
    wrap(wait, exit_code=0, output=first, day=25)
    wrap(wait, session_id=901, output=first[:25])
    wrap(wait, session_id=902, output="")
    wrap('text(await tools.exec_command({cmd:"echo agents wait"}))', session_id=903, output="")
    poll(903, exit_code=0, output=unrelated)
    poll(904, exit_code=0, output=unrelated)
    poll(902, exit_code=1, output=unrelated)
    poll(902, exit_code=0, output=unrelated)
    poll(901, session_id=901, output=first[25:])
    poll(901, exit_code=0, output=second)
    poll(901, exit_code=0, output=unrelated)
    wrap(wait, exit_code=0, output=second, day=27)
    wrap(wait, exit_code=1, output=unrelated, day=27)
    _wrap_codex(
        entries,
        'text(await tools.mcp__agents_server__send_message({session_id:"two", prompt:"再レビュー"}))',
        '{"delivery":"reply_started"}',
        day=28,
    )
    wrap(wait, exit_code=0, output=second, day=28)
    path.write_text("".join(json.dumps(entry, ensure_ascii=False) + "\n" for entry in entries), encoding="utf-8")
    assert [(row.timestamp, row.session, row.digest) for row in draft_review_rounds.collect([path]).receipts] == [
        (_time(day), session, hashlib.sha256(_judgment(subject, "合格").strip().encode("utf-8")).hexdigest())
        for day, session, subject in ((25, "one", "/one.md"), (26, "two", "/two.md"), (28, "two", "/two.md"))
    ]


def test_rounds_with_handoff_and_receipt_time(tmp_path: Path) -> None:
    log = _Log(tmp_path / "parent.jsonl")
    log.start("reviewer", subagent_md_path=_ROLE)
    log.start("successor", handoff_from="reviewer")
    log.start("other", subagent_md_path="/example/roles/exec-review.subagent.md")
    log.wait("other", _judgment("/unrelated.md", "合格"))
    log.wait(
        "reviewer",
        "レビュー結果:\n"
        + _judgment("/passed.md", "修正要", "a")
        + _judgment("/failed.md", "修正要", "b")
        + _judgment("/first.md", "合格", "c")
        + _judgment("/no-second.md", "修正要", "d")
        + _judgment("", "修正要", "e")
        + _judgment("/policy.md", "合格", "f", stage="方針"),
        sent_day=25,
    )
    log.wait("successor", _judgment("/passed.md", "合格"), day=27)
    log.wait("reviewer", _judgment("/failed.md", "修正要"), day=27)
    log.wait("reviewer", _judgment("/no-second.md", "合格"), status="failed")
    assert draft_review_rounds.period(log.collect(), _time(26), _time(26)) == {
        "passed": 1,
        "failed": 1,
        "first_pass": 1,
        "no_second": 1,
        "missing_path": 1,
        "unassigned": 0,
        "pass_rate": 0.5,
        "second_classifications": _NO_CLASSIFICATIONS,
        "excluded": {"要求追加": 0},
    }


def test_second_judgment_counts_findings_by_classification(tmp_path: Path) -> None:
    log = _Log(tmp_path / "parent.jsonl")
    log.start("reviewer", subagent_md_path=_ROLE)
    log.wait("reviewer", "レビュー結果:\n" + _judgment("/a.md", "修正要", "a") + _judgment("/b.md", "修正要", "b"))
    log.wait(
        "reviewer",
        "レビュー結果:\n"
        + _judgment("/a.md", "修正要", "a")
        + "  未解決指摘: 3\n  指摘:\n"
        + "  - 手順2が欠落\n    区分: 修正に起因\n"
        + "  - 新しい要求\n    区分: `要求追加`\n"
        + "  - 前回の不足\n    検収: 手順3\n"
        + _judgment("/b.md", "修正要", "b")
        + "  未解決指摘: 2\n  指摘:\n  - 前回の不足\n  - 別の不足\n",
        day=27,
    )
    result = draft_review_rounds.period(log.collect(), _time(26), _time(27))
    assert result["failed"] == 2
    assert result["second_classifications"] == {**_NO_CLASSIFICATIONS, "修正に起因": 1, "要求追加": 1, "区分なし": 3}


def test_second_judgment_counts_classification_with_trailing_explanation(tmp_path: Path) -> None:
    log = _Log(tmp_path / "parent.jsonl")
    log.start("reviewer", subagent_md_path=_ROLE)
    log.wait("reviewer", _judgment("/a.md", "修正要", "a"))
    log.wait(
        "reviewer",
        _judgment("/a.md", "修正要", "a")
        + "  未解決指摘: 2\n  指摘:\n"
        + "  - 回収経路が1つ抜けている\n    区分: 修正に起因。前回の修正で書き直した反映内容1が見落としている。\n"
        + "  - 冒頭の断定が残っている\n    区分: 前回から残存（原因分析28行目）\n",
        day=27,
    )
    result = draft_review_rounds.period(log.collect(), _time(26), _time(27))
    assert result["failed"] == 1
    assert result["second_classifications"] == {**_NO_CLASSIFICATIONS, "修正に起因": 1, "前回から残存": 1}


def test_second_judgment_with_only_added_requirements_is_excluded(tmp_path: Path) -> None:
    log = _Log(tmp_path / "parent.jsonl")
    log.start("reviewer", subagent_md_path=_ROLE)
    log.wait("reviewer", "レビュー結果:\n" + _judgment("/a.md", "修正要", "a") + _judgment("/b.md", "修正要", "b"))
    log.wait(
        "reviewer",
        "レビュー結果:\n"
        + _judgment("/a.md", "修正要", "a")
        + "  未解決指摘: 2\n  指摘:\n"
        + "  - 新しい要求\n    区分: 要求追加\n"
        + "  - 別の新しい要求\n    区分: 要求追加\n"
        + _judgment("/b.md", "修正要", "b")
        + "  未解決指摘: 2\n  指摘:\n"
        + "  - 新しい要求\n    区分: 要求追加\n"
        + "  - 区分の無い不足\n",
        day=27,
    )
    result = draft_review_rounds.period(log.collect(), _time(26), _time(27))
    assert (result["passed"], result["failed"]) == (0, 1)
    assert result["excluded"] == {"要求追加": 1}
    assert result["second_classifications"] == {**_NO_CLASSIFICATIONS, "要求追加": 3, "区分なし": 1}


def test_missing_identity_requires_unique_attribution(tmp_path: Path) -> None:
    log = _Log(tmp_path / "parent.jsonl")
    log.start("reviewer", subagent_md_path=_ROLE)
    log.wait("reviewer", _judgment("/same.md", "修正要", "a") + _judgment("/same.md", "修正要", "b"))
    log.wait("reviewer", _judgment("/same.md", "合格"))
    log.wait("reviewer", _judgment("/same.md", "合格"))
    assert draft_review_rounds.period(log.collect(), _time(26), _time(26)) == {
        "passed": 0,
        "failed": 0,
        "first_pass": 0,
        "no_second": 2,
        "missing_path": 0,
        "unassigned": 1,
        "pass_rate": "判定不能",
        "second_classifications": _NO_CLASSIFICATIONS,
        "excluded": {"要求追加": 0},
    }
    log.call(
        "mcp__agents_server__send_message",
        {"session_id": "reviewer", "prompt": "要求識別子: b\n対象資料: /same.md"},
        {"session_id": "reviewer", "status": "running"},
        day=27,
    )
    log.wait("reviewer", _judgment("/same.md", "合格"), day=27)
    result = draft_review_rounds.period(log.collect(), _time(26), _time(26))
    assert (result["passed"], result["unassigned"], result["no_second"], result["pass_rate"]) == (1, 1, 1, 1.0)


def test_collects_named_rejudgment_from_wrapped_codex(tmp_path: Path) -> None:
    path = tmp_path / "rollout-parent.jsonl"
    draft = r"C:\drafts\shared.md"
    entries: list[dict[str, object]] = []
    _wrap_codex(
        entries,
        f'text(await tools.mcp__agents_server__start({{ subagent_md_path: "{_ROLE}" }}))',
        '{"session_id":"reviewer"}',
    )

    def wait(body: str, *, day: int) -> None:
        _wrap_codex(
            entries,
            "text(await tools.mcp__agents_server__wait({}))",
            json.dumps({"session_id": "reviewer", "status": "completed", "agent_message": body}),
            day=day,
        )

    wait(_judgment(draft, "修正要", "a") + _judgment(draft, "修正要", "b"), day=26)
    args = {"session_id": "reviewer", "instruction": "再判定せよ", "extra_params": {"原稿": draft, "要求識別子": "b"}}
    _wrap_codex(
        entries,
        f"text(await tools.mcp__agents_server__send_message({json.dumps(args, ensure_ascii=False)}))",
        '{"delivery":"reply_started"}',
        day=27,
    )
    wait(_judgment(draft, "合格"), day=27)
    path.write_text("".join(json.dumps(entry, ensure_ascii=False) + "\n" for entry in entries), encoding="utf-8")
    result = draft_review_rounds.period(draft_review_rounds.collect([path]), _time(26), _time(27))
    assert (result["passed"], result["unassigned"], result["no_second"]) == (1, 0, 1)


@pytest.mark.parametrize(("shared_path", "moved_draft"), [(False, False), (True, False), (False, True), (True, True)])
def test_rejudgment_uses_draft_and_identity_from_named_continuation(
    tmp_path: Path, shared_path: bool, moved_draft: bool
) -> None:
    log = _Log(tmp_path / "parent.jsonl")
    log.start("reviewer", subagent_md_path=_ROLE)
    draft = "/shared.md"
    first = _judgment(draft, "修正要", "b")
    if shared_path:
        first = _judgment(draft, "修正要", "a") + first
    log.wait("reviewer", first)
    if moved_draft:
        draft = "/corrected.md"
    log.call(
        "mcp__agents_server__send_message",
        {
            "session_id": "reviewer",
            "instruction": "再判定せよ",
            "extra_params": {
                "原稿": "/mapping.json" if shared_path and moved_draft else draft,
                "要求識別子": "b",
                "指摘の扱い": "/corrections.md",
            },
        },
        {"delivery": "reply_started"},
        day=27,
    )
    log.wait("reviewer", _judgment(draft, "合格"), day=27)
    result = draft_review_rounds.period(log.collect(), _time(26), _time(27))
    assert (result["passed"], result["unassigned"], result["no_second"]) == (1, 0, int(shared_path))


@pytest.mark.parametrize("prior_paths", [["/before.md"], ["/before.md", "/another.md"]])
def test_single_draft_rejudgment_uses_the_only_prior_judgment(tmp_path: Path, prior_paths: list[str]) -> None:
    log = _Log(tmp_path / "parent.jsonl")
    log.start("reviewer", subagent_md_path=_ROLE, extra_params={"原稿": prior_paths[0]})
    log.wait("reviewer", "".join(_judgment(path, "修正要") for path in prior_paths))
    log.call(
        "mcp__agents_server__send_message",
        {
            "session_id": "reviewer",
            "instruction": "再判定せよ",
            "extra_params": {"原稿": "/corrected.md", "指摘の扱い": "/corrections.md"},
        },
        {"delivery": "reply_started"},
        day=27,
    )
    log.wait("reviewer", _judgment("/corrected.md", "合格"), day=27)
    result = draft_review_rounds.period(log.collect(), _time(26), _time(27))
    expected = (1, 0, 0) if len(prior_paths) == 1 else (0, 1, 2)
    assert (result["passed"], result["unassigned"], result["no_second"]) == expected
    assert result["first_pass"] == 0


@pytest.mark.parametrize(
    ("second", "expected"),
    [
        pytest.param(_judgment("/shared.md", "合格") + _judgment("/shared.md", "修正要"), (0, 0, 2, 2), id="ambiguous"),
        pytest.param(_judgment("/shared.md", "合格"), (1, 0, 0, 1), id="single"),
        pytest.param(
            _judgment("/corrected-a.md", "合格") + _judgment("/corrected-b.md", "合格"),
            (0, 0, 2, 2),
            id="different-paths",
        ),
        pytest.param(
            _judgment("/shared.md", "修正要", "a") + _judgment("/shared.md", "合格"),
            (1, 1, 0, 0),
            id="explicit-other",
        ),
        pytest.param(
            _judgment("/shared.md", "修正要") + _judgment("/shared.md", "合格", "b"),
            (1, 0, 1, 1),
            id="explicit-selected",
        ),
    ],
)
def test_rejudgment_assigns_only_unique_candidate_for_an_id(
    tmp_path: Path, second: str, expected: tuple[int, int, int, int]
) -> None:
    log = _Log(tmp_path / "parent.jsonl")
    log.start("reviewer", subagent_md_path=_ROLE)
    log.wait("reviewer", _judgment("/shared.md", "修正要", "a") + _judgment("/shared.md", "修正要", "b"))
    log.call(
        "mcp__agents_server__send_message",
        {
            "session_id": "reviewer",
            "instruction": "再判定せよ",
            "extra_params": {"原稿": "/mapping.json", "要求識別子": "b", "指摘の扱い": "/corrections.md"},
        },
        {"delivery": "reply_started"},
        day=27,
    )
    log.wait("reviewer", second, day=27)
    result = draft_review_rounds.period(log.collect(), _time(26), _time(27))
    assert (result["passed"], result["failed"], result["unassigned"], result["no_second"]) == expected
    assert result["first_pass"] == 0


def test_index_reuses_unchanged_records_across_periods(tmp_path, monkeypatch, capsys):
    first = _Log(tmp_path / "first.jsonl")
    first.call("mcp__agents_server__start", {"subagent_md_path": _ROLE}, {"session_id": "reviewer"}, day=23)
    first.wait("reviewer", _judgment("/draft.md", "修正要"))
    first.collect()
    later = _Log(tmp_path / "later.jsonl")
    later.wait("reviewer", _judgment("/draft.md", "合格"))
    later.collect()
    for item in (first.path, later.path):
        os.utime(item, (1, 1))
    index = tmp_path / "index.json"
    roots = [first.path, later.path]
    full = draft_review_rounds.period(draft_review_rounds.collect(roots), _time(26), _time(27))
    assert full["passed"] == 1
    for parsed, reused in ((2, 0), (0, 2)):
        cached = draft_review_rounds.collect(roots, index=index)
        assert draft_review_rounds.period(cached, _time(26), _time(27)) == full
        assert f"解析={parsed}件、再利用={reused}件" in capsys.readouterr().err
    later.wait("reviewer", _judgment("/next.md", "修正要"))
    later.collect()
    os.utime(later.path, (2, 2))
    assert draft_review_rounds.collect(roots, index=index) == draft_review_rounds.collect(roots)
    assert "解析=1件、再利用=1件" in capsys.readouterr().err
    monkeypatch.setattr(draft_review_rounds.derived_index, "code_version", lambda *args, **kwargs: "new")
    assert draft_review_rounds.collect(roots, index=index) == draft_review_rounds.collect(roots)
    assert "解析=2件、再利用=0件" in capsys.readouterr().err


def test_interrupted_index_prunes_deleted_values_and_recovers(tmp_path, monkeypatch, capsys):
    first = _Log(tmp_path / "first.jsonl")
    first.start("reviewer", subagent_md_path=_ROLE, prompt="要求識別子: item-1\n要求識別子: item-1\n本文保全の検査")
    first.start("other", subagent_md_path=_ROLE, prompt="要求識別子: one\n要求識別子: two\n保存しない依頼")
    first.wait("reviewer", "保存しない返却\n" + _judgment("/draft.md", "修正要"))
    first.collect()
    later = _Log(tmp_path / "later.jsonl")
    later.wait("reviewer", _judgment("/draft.md", "合格"))
    later.collect()
    for item in (first.path, later.path):
        os.utime(item, (1, 1))
    index = tmp_path / "index.json"
    monkeypatch.setattr(draft_review_rounds, "_CHECKPOINT_RECORDS", 1)
    extract = draft_review_rounds._extract

    def interrupt(path):
        if path == later.path:
            raise KeyboardInterrupt
        return extract(path)

    with monkeypatch.context() as suspend:
        suspend.setattr(draft_review_rounds, "_extract", interrupt)
        with pytest.raises(KeyboardInterrupt):
            draft_review_rounds.collect([tmp_path], index=index)
    text = index.read_text(encoding="utf-8")
    assert "本文保全の検査" in text
    assert "保存しない依頼" not in text
    assert "保存しない返却" not in text
    assert draft_review_rounds.collect([tmp_path], index=index) == draft_review_rounds.collect([tmp_path])
    assert "解析=1件、再利用=1件" in capsys.readouterr().err

    first.path.unlink()
    assert draft_review_rounds.collect([tmp_path], index=index) == draft_review_rounds.collect([tmp_path])
    assert "本文保全の検査" not in index.read_text(encoding="utf-8")
    temporary = tmp_path / ".index.json.abandoned.tmp"
    temporary.write_text(text, encoding="utf-8")
    later.wait("reviewer", _judgment("/another.md", "合格"))
    later.collect()
    os.utime(later.path, (2, 2))
    monkeypatch.setattr(draft_review_rounds, "_INDEX_MAX_BYTES", 1)
    assert draft_review_rounds.collect([tmp_path], index=index) == draft_review_rounds.collect([tmp_path])
    assert not index.exists()
    assert not temporary.exists()
    assert "容量上限を超えた" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("prompts", "passed", "unassigned"),
    [
        (("要求識別子: a",), 1, 0),
        (("要求識別子: a\n要求識別子: a",), 1, 0),
        (("要求識別子: a\n要求識別子: b",), 0, 1),
        (("要求識別子: a", "要求識別子: a"), 1, 0),
        (("要求識別子: a", "要求識別子: a\n別の依頼"), 0, 1),
    ],
)
def test_index_preserves_attribution_from_same_timestamp_requests(tmp_path, prompts, passed, unassigned):
    log = _Log(tmp_path / "source.jsonl")
    log.start("reviewer", subagent_md_path=_ROLE)
    log.wait("reviewer", _judgment("/same.md", "修正要", "a") + _judgment("/same.md", "修正要", "b"))
    for prompt in prompts:
        log.call(
            "mcp__agents_server__send_message",
            {"session_id": "reviewer", "prompt": prompt + "\n対象資料: /same.md"},
            {"delivery": "steered"},
            day=27,
        )
    log.wait("reviewer", _judgment("/same.md", "合格"), day=28)
    expected = draft_review_rounds.period(log.collect(), _time(26), _time(28))
    assert (expected["passed"], expected["unassigned"]) == (passed, unassigned)
    os.utime(log.path, (1, 1))
    index = tmp_path / "index.json"
    for _ in range(2):
        found = draft_review_rounds.collect([log.path], index=index)
        assert draft_review_rounds.period(found, _time(26), _time(28)) == expected


@pytest.fixture(name="copied_sources")
def _copied_sources(tmp_path, monkeypatch):
    root = tmp_path / "sources"
    ignore = shutil.ignore_patterns("__pycache__")
    package = Path(draft_review_rounds.derived_index.__file__).resolve().parents[1]
    shutil.copytree(package, root / "agent_toolkit", ignore=ignore)
    shutil.copytree(draft_review_rounds._SCRIPT_ROOT, root / "scripts", ignore=ignore)
    monkeypatch.setattr(draft_review_rounds.derived_index, "_PACKAGE_ROOT", root)
    monkeypatch.setattr(draft_review_rounds, "_SCRIPT_ROOT", root / "scripts")
    draft_review_rounds.derived_index.code_version.cache_clear()
    yield root
    draft_review_rounds.derived_index.code_version.cache_clear()


def _append(path: Path, text: str) -> None:
    with path.open("a", encoding="utf-8") as file:
        file.write(text)
    draft_review_rounds.derived_index.code_version.cache_clear()


_UNRELATED = [
    "agent_toolkit/_atk/help_text.py",
    "agent_toolkit/_atk/wi/add.py",
    "agent_toolkit/_agents_server/tool_descriptions.py",
    "agent_toolkit/_agents_server/state.py",
    "scripts/review_second_round.py",
    "scripts/session_evidence_extract.py",
    "scripts/session_evidence_tool_calls_records.py",
    "scripts/session_evidence_stats.py",
    "agent_toolkit/_common/session_family.py",
    "agent_toolkit/_common/record_metadata_index.py",
]
_RELATED = [
    "scripts/draft_review_records.py",
    "scripts/session_evidence_calls.py",
    "scripts/session_evidence_execution.py",
    "agent_toolkit/_common/session_record_data.py",
    "agent_toolkit/_common/agy_records.py",
]


def test_index_follows_only_extraction_code_changes(tmp_path, capsys, copied_sources):
    """抽出に使わないコードの変更は値を再利用し、使うコード（推移的importを含む）の変更は再解析する。

    pyfltr: allow-comment
    """
    log = _Log(tmp_path / "records" / "source.jsonl")
    log.path.parent.mkdir()
    log.start("reviewer", subagent_md_path=_ROLE)
    log.wait("reviewer", _judgment("/draft.md", "合格"))
    expected = log.collect()
    os.utime(log.path, (1, 1))
    index = tmp_path / "index.json"
    assert draft_review_rounds.collect([log.path], index=index) == expected
    assert "解析=1件、再利用=0件" in capsys.readouterr().err

    def check(changed, reparsed):
        found = draft_review_rounds.collect([log.path], index=index)
        assert found == draft_review_rounds.collect([log.path]) == expected
        assert ("解析=1件、再利用=0件" if reparsed else "解析=0件、再利用=1件") in capsys.readouterr().err, changed

    for changed in _UNRELATED:
        _append(copied_sources / changed, "\nUNRELATED_CHANGE = True\n")
    check("抽出に使わないコード", False)
    for changed in _RELATED:
        path = copied_sources / changed
        _append(path, "\n# 変更\n")
    check("コメント", False)
    for changed in _RELATED:
        path = copied_sources / changed
        source = path.read_text(encoding="utf-8")
        doc = ast.get_docstring(ast.parse(source), clean=False)
        description = "説明だけの変更。\nimport draft_review_rounds"
        source = source.replace(doc, description, 1) if doc else f'"""{description}"""\n{source}'
        path.write_text(source, encoding="utf-8")
        draft_review_rounds.derived_index.code_version.cache_clear()
    check("文書文字列", False)
    aggregate = copied_sources / "scripts/draft_review_rounds.py"
    source = aggregate.read_text(encoding="utf-8").replace('counts["first_pass"] += 1', 'counts["first_pass"] += 2')
    aggregate.write_text(source, encoding="utf-8")
    updated = runpy.run_path(str(aggregate))
    reused = updated["collect"]([log.path], index=index)
    assert "解析=0件、再利用=1件" in capsys.readouterr().err
    fresh = updated["collect"]([log.path])
    result = updated["period"](reused, _time(26), _time(28))
    assert result == updated["period"](fresh, _time(26), _time(28))
    assert result["first_pass"] == 2
    for changed, old, new in (
        (_RELATED[0], "record.parents,", "record.reviewers,"),
        (_RELATED[0], 'selected = params.get("要求識別子")', 'selected = params.get("別の識別子")'),
        (_RELATED[1], 'value = block.get("input")', 'value = block.get("arguments")'),
        (_RELATED[2], 'return " ".join(map(str, command))', 'return "".join(map(str, command))'),
        (_RELATED[3], "value / 1000", "value / 100"),
        (_RELATED[4], "hook_view: bool = False", "hook_view: bool = True"),
    ):
        path = copied_sources / changed
        source = path.read_text(encoding="utf-8")
        assert old in source
        path.write_text(source.replace(old, new, 1), encoding="utf-8")
        draft_review_rounds.derived_index.code_version.cache_clear()
        check(changed, True)


def test_index_version_tracks_every_import_used_for_extraction():
    """抽出モジュールのimportを加えたら、抽出に使うかを判定してこの一覧と`_index_version`を直す。

    抽出に使うモジュールは`_EXTRACTION_MODULES`へ、値だけを使う定数は`_index_version`の定数へ加える。
    pyfltr: allow-comment
    """
    tree = ast.parse(Path(draft_review_records.__file__).read_text(encoding="utf-8"))
    imported = {
        f"{node.module}.{alias.name}" if isinstance(node, ast.ImportFrom) else alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import | ast.ImportFrom) and (not isinstance(node, ast.ImportFrom) or node.module)
        for alias in node.names
    }
    local = {
        name
        for name in imported
        if name.startswith("agent_toolkit.") or (draft_review_rounds._SCRIPT_ROOT / f"{name.split('.')[0]}.py").is_file()
    }
    constants = {"agent_toolkit._agents_server.wait_summary", "agent_toolkit._common.agents_server_tools.MCP_NAMESPACES"}
    roots = draft_review_rounds._EXTRACTION_MODULES
    extraction = {name for name in local if any(name == root or name.startswith(root + ".") for root in roots)}
    assert local - extraction == constants


def test_index_retries_only_unreadable_records(tmp_path, monkeypatch, capsys):
    log = _Log(tmp_path / "source.jsonl")
    log.start("reviewer", subagent_md_path=_ROLE)
    log.wait("reviewer", _judgment("/draft.md", "修正要"))
    log.wait("reviewer", _judgment("/draft.md", "合格"), day=27)
    log.collect()
    empty = tmp_path / "empty.jsonl"
    empty.touch()
    for path in (log.path, empty):
        os.utime(path, (1, 1))
    index = tmp_path / "index.json"
    opened = Path.open

    def inaccessible(path, *args, **kwargs):
        if path == log.path:
            raise PermissionError(path)
        return opened(path, *args, **kwargs)

    with monkeypatch.context() as denied:
        denied.setattr(Path, "open", inaccessible)
        assert not draft_review_rounds.collect([tmp_path], index=index).receipts
    expected = draft_review_rounds.collect([tmp_path])
    assert draft_review_rounds.period(expected, _time(26), _time(27))["passed"] == 1
    assert draft_review_rounds.collect([tmp_path], index=index) == expected
    assert "解析=1件、再利用=1件" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("field", "replacement"),
    [
        (0, {"child": ["parent"]}),
        (1, [{}]),
        (2, [["2026-11-26T10:00:00+00:00", "reviewer", "digest", 1, None]]),
        (2, [["2026-11-26T10:00:00", "reviewer", "digest", 1, []]]),
        (2, [["2026-11-26T10:00:00+00:00", [], "digest", 1, []]]),
        (2, [["2026-11-26T10:00:00+00:00", "reviewer", "digest", 1, [{"判定": []}]]]),
        (3, {"reviewer": [["2026-11-26T10:00:00+00:00", "digest", 42, "prompt"]]}),
    ],
)
def test_index_rebuilds_corrupted_derived_values(tmp_path, capsys, field, replacement):
    log = _Log(tmp_path / "source.jsonl")
    log.start("reviewer", subagent_md_path=_ROLE, prompt="要求識別子: item")
    log.wait("reviewer", _judgment("/draft.md", "合格"))
    expected = log.collect()
    os.utime(log.path, (1, 1))
    index = tmp_path / "index.json"
    assert draft_review_rounds.collect([log.path], index=index) == expected
    capsys.readouterr()
    saved = json.loads(index.read_text(encoding="utf-8"))
    saved["entries"][str(log.path)][3 + field] = replacement
    index.write_text(json.dumps(saved), encoding="utf-8")
    assert draft_review_rounds.collect([log.path], index=index) == expected
    assert "解析=1件、再利用=0件" in capsys.readouterr().err
    assert draft_review_rounds.collect([log.path], index=index) == expected
    assert "解析=0件、再利用=1件" in capsys.readouterr().err


@pytest.mark.parametrize("broken", [False, True])
def test_invalid_index_drops_deleted_record_even_when_no_records_remain(tmp_path, monkeypatch, broken):
    log = _Log(tmp_path / "source.jsonl")
    log.start("reviewer", subagent_md_path=_ROLE, prompt="要求識別子: item\n削除する依頼本文")
    log.collect()
    os.utime(log.path, (1, 1))
    index = tmp_path / "index.json"
    draft_review_rounds.collect([log.path], index=index)
    prior = index.read_text(encoding="utf-8")
    assert "削除する依頼本文" in prior
    temporary = tmp_path / ".index.json.interrupted.tmp"
    temporary.write_text(prior, encoding="utf-8")
    if broken:
        index.write_text(prior[:-1], encoding="utf-8")
    else:
        monkeypatch.setattr(draft_review_rounds.derived_index, "code_version", lambda *args, **kwargs: "new")
    log.path.unlink()
    assert draft_review_rounds.collect([log.path], index=index) == draft_review_rounds.collect([log.path])
    assert json.loads(index.read_text(encoding="utf-8"))["entries"] == {}
    assert not temporary.exists()


def test_classification_with_a_leading_phrase_counts_by_its_value() -> None:
    fields = {"区分": "前回から残存\n補足の文の後に修正に起因\n区分を書き忘れた", "未解決指摘": "3"}

    counts = draft_review_rounds._classifications(fields, draft_review_rounds.CLASSIFICATIONS)

    assert counts == {"前回から残存": 1, "修正に起因": 1, "区分なし": 1}
