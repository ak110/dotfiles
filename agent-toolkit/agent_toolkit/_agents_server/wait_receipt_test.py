import json

import pytest

from agent_toolkit._agents_server import delegation_ownership, handoff_wait, shared_layout, wait_receipt, wait_run, wait_summary
from agent_toolkit._common import session_record_paths


def _write_transcript(tmp_path, monkeypatch, output):
    record = tmp_path / "owner.jsonl"
    row = {"type": "user", "message": {"content": [{"type": "tool_result", "content": output}]}}
    record.write_text(json.dumps(row) + "\n", encoding="utf-8")
    monkeypatch.setattr(
        session_record_paths,
        "find_session_record",
        lambda *_args, **_kwargs: session_record_paths.SessionRecord("claude", (record,)),
    )


def _inspected_repl(field, text):
    source_lines = text.splitlines(keepends=True)
    fragments = " +\n    ".join(repr(line) for line in source_lines)
    return f"<system>REPL</system>\n<event id=1>\n<result>{{\n  exit: 0,\n  {field}: {fragments}\n}}</result>"


@pytest.mark.parametrize("presentation", ("direct", "raw-repl", "out", "head", "stored", "in-quoted-body"))
@pytest.mark.parametrize("content", ("absent", "mismatch", "matching"))
def test_wait_receipt_only_accepts_visible_recoverable_notice_reference(tmp_path, monkeypatch, presentation, content):
    path = tmp_path / "run.json"
    notice_path = tmp_path / "notices.md"
    rows = [{"session_id": "child", "notices": [{"notice_id": "1", "body": "第一通知\n引用 ' と \\ を含む"}]}]
    run = wait_run.RunningRun(run_id="run", targets=["child"]).publish(json.dumps(rows[0]), 0, "stdout")
    marker = wait_run.handoff_receipt_line(path)
    monkeypatch.setattr(wait_receipt.managed_temp, "temp_root_path", lambda: tmp_path)
    if content != "absent":
        body = wait_summary.notice_text(rows) if content == "matching" else "Another wait result"
        notice_path.write_text(body, encoding="utf-8", newline="")
    text = f"{marker}\n{wait_summary.NOTICE_FILE_PREFIX}{notice_path}\n"
    shown = {
        "direct": text,
        "raw-repl": f"<system>REPL</system>\n<event id=1>\n<result>{text}</result>",
        "out": _inspected_repl("out", text),
        "head": _inspected_repl("head", text),
        "stored": "",
        "in-quoted-body": f"<result>古い出力を引用\n{text}</result>",
    }[presentation]
    _write_transcript(tmp_path, monkeypatch, shown)
    receipt = wait_receipt.HandoffReceipts(tmp_path).received("former", path, run, "child")
    assert receipt == wait_receipt.Receipt(
        notice_ids=frozenset({"1"}) if content == "matching" and presentation in {"direct", "raw-repl", "out"} else frozenset()
    )


@pytest.mark.parametrize("reference", ("none", "wrong-run", "matching-run", "inline"))
def test_wait_receipt_keeps_notice_unread_when_only_marker_is_visible(tmp_path, monkeypatch, reference):
    path = tmp_path / "run.json"
    row = {"session_id": "child", "notices": [{"notice_id": "1", "body": "本文"}]}
    run = wait_run.RunningRun(run_id="run", targets=["child"]).publish(json.dumps(row), 0, "stdout")
    path.write_text(run.model_dump_json(), encoding="utf-8")
    text = wait_run.handoff_receipt_line(path) + "\n"
    text += {
        "none": "",
        "wrong-run": f"{wait_summary.NOTICE_RUN_PREFIX}{path.with_name('elsewhere.json')}\n",
        "matching-run": f"{wait_summary.NOTICE_RUN_PREFIX}{path}\n",
        "inline": wait_summary.body_block("child", "本文"),
    }[reference]
    _write_transcript(tmp_path, monkeypatch, text)
    receipt = wait_receipt.HandoffReceipts(tmp_path).received("former", path, run, "child")
    assert receipt == wait_receipt.Receipt(
        notice_ids=frozenset({"1"}) if reference in {"matching-run", "inline"} else frozenset()
    )


@pytest.mark.parametrize("visible", ("marker", "wrong-row", "missing-file", "ref", "inline"))
def test_wait_receipt_distinguishes_result_body_and_recoverable_reference(tmp_path, monkeypatch, visible):
    path = tmp_path / "run.json"
    ref = tmp_path / "body.md"
    row = {"session_id": "child", "status": "completed", "agent_message_path": str(ref), "agent_message": "結果"}
    run = wait_run.RunningRun(run_id="run", targets=["child"]).publish(json.dumps(row), 0, "stdout")
    if visible == "ref":
        ref.write_text("結果", encoding="utf-8")
    terminal = wait_summary.terminal_line(row) + "\n"
    text = wait_run.handoff_receipt_line(path) + "\n"
    text += {
        "marker": "",
        "wrong-row": wait_summary.terminal_line({**row, "session_id": "other"}) + "\n",
        "missing-file": terminal,
        "ref": terminal,
        "inline": terminal + wait_summary.body_block("child", "結果"),
    }[visible]
    _write_transcript(tmp_path, monkeypatch, text)
    receipt = wait_receipt.HandoffReceipts(tmp_path).received("former", path, run, "child")
    assert receipt == wait_receipt.Receipt(result=visible in {"ref", "inline"})


@pytest.mark.parametrize(
    ("recorded", "retained", "presentation", "confirmed"),
    [
        ("published", False, "inline", False),
        ("delivered", False, "none", True),
        ("withheld", False, "none", False),
        ("delivered", True, "none", False),
        ("delivered", True, "inline", True),
        ("published", True, "inline", True),
    ],
)
def test_current_route_requires_the_exact_delivered_turn(tmp_path, monkeypatch, recorded, retained, presentation, confirmed):
    path = tmp_path / "run.json"
    row = {"session_id": "child", "status": "completed", "agent_message": "結果"}
    output = "" if recorded == "withheld" else json.dumps(row)
    published = wait_run.RunningRun(run_id="run", targets=["child"]).publish(
        output, 0, "stdout", result_turns={"child": 2}, retain_for_handoff=retained
    )
    run = published if recorded == "published" else published.deliver(continuable=False)
    path.write_text(run.model_dump_json(), encoding="utf-8")
    visible = (
        wait_run.handoff_receipt_line(path)
        + "\n"
        + wait_summary.terminal_line(row)
        + "\n"
        + wait_summary.body_block("child", "結果")
        if presentation == "inline"
        else ""
    )
    _write_transcript(tmp_path, monkeypatch, visible)
    assert wait_receipt.confirmed_deliveries(tmp_path, {"child": 1}, "next", tmp_path) == set()
    assert wait_receipt.confirmed_deliveries(tmp_path, {"child": 2}, "next", tmp_path) == ({"child"} if confirmed else set())


@pytest.mark.parametrize(
    ("same_body", "visible_count", "expected"),
    [
        (False, 0, frozenset()),
        (False, 1, frozenset({"1"})),
        (False, 2, frozenset({"1", "2"})),
        (True, 1, frozenset()),
        (True, 2, frozenset({"1", "2"})),
    ],
)
def test_wait_receipt_keeps_ambiguous_notice_ids(tmp_path, monkeypatch, same_body, visible_count, expected):
    path = tmp_path / "run.json"
    bodies = ("先行通知", "先行通知" if same_body else "後続通知")
    row = {
        "session_id": "child",
        "notices": [{"notice_id": str(i), "body": body} for i, body in enumerate(bodies, 1)],
    }
    run = wait_run.RunningRun(run_id="run", targets=["child"]).publish(json.dumps(row), 0, "stdout")
    complete = "".join(wait_summary.body_block("child", body) for body in bodies[:visible_count])
    partial = "本文開始: session_id=child\n途" if visible_count < len(bodies) else ""
    _write_transcript(tmp_path, monkeypatch, wait_run.handoff_receipt_line(path) + "\n" + complete + partial)
    assert wait_receipt.HandoffReceipts(tmp_path).received("former", path, run, "child").notice_ids == expected


@pytest.mark.parametrize("source", ("result-stash", "handoff-snapshot", "other-turn", "missing", "partial"))
def test_wait_receipt_uses_only_same_retained_result_when_body_file_is_gone(tmp_path, monkeypatch, source):
    path = tmp_path / "root.json" / "run.json"
    row = {
        "session_id": "child",
        "status": "completed",
        "turn_seq": 4,
        "finalized_at": "2026-12-03T20:20:00+00:00",
        "agent_message_path": str(tmp_path / "removed.md"),
    }
    run = wait_run.RunningRun(run_id="run", targets=["child"]).publish(json.dumps(row), 0, "stdout")
    payload = {**row, "agent_message": "既読の本文"}
    if source == "other-turn":
        payload["turn_seq"] = 3
    if source in {"result-stash", "other-turn", "partial"}:
        stash = path.with_suffix("") / "results" / "child.json"
        stash.parent.mkdir(parents=True)
        stash.write_text(json.dumps(payload), encoding="utf-8")
    elif source == "handoff-snapshot":
        stash = path.with_suffix("") / "handoff-results" / "child.json"
        stash.parent.mkdir(parents=True)
        stash.write_text(json.dumps({"prior": {"payload": payload, "received": False}}), encoding="utf-8")
    block = wait_summary.body_block("child", payload["agent_message"])
    if source == "partial":
        block = block.partition(wait_summary.WAIT_BODY_END_PREFIX)[0]
    _write_transcript(
        tmp_path, monkeypatch, f"{wait_run.handoff_receipt_line(path)}\n{wait_summary.terminal_line(row)}\n{block}"
    )
    assert wait_receipt.HandoffReceipts(tmp_path).received("former", path, run, "child").result == (
        source in {"result-stash", "handoff-snapshot"}
    )


@pytest.mark.parametrize("damage", ("invalid-json", "unreadable"))
@pytest.mark.parametrize("storage", ("handoff-results", "results"))
def test_unreadable_receipt_evidence_does_not_stop_ownership_move(tmp_path, monkeypatch, damage, storage):
    route = ("former", "root.json")
    directory = shared_layout.status_directory(route[0], tmp_path) / "wait-results" / route[1]
    path = directory / "run.json"
    broken = path.with_suffix("") / storage / "broken.json"
    broken.parent.mkdir(parents=True)
    broken.write_text("{aborted", encoding="utf-8")
    healthy = {
        "session_id": "healthy",
        "status": "completed",
        "agent_message": "届いた終了本文",
    }
    body = {
        "session_id": "broken",
        "status": "completed",
        "agent_message_path": str(tmp_path / "no-body.md"),
    }
    healthy_stash = path.with_suffix("") / "results" / "healthy.json"
    healthy_stash.parent.mkdir(exist_ok=True)
    healthy_stash.write_text(json.dumps(healthy), encoding="utf-8")
    output = "\n".join(map(json.dumps, (body, healthy)))
    run = wait_run.RunningRun(run_id="run", targets=["broken", "healthy"]).publish(output, 0, "stdout")
    path.write_text(run.model_dump_json(), encoding="utf-8")
    text = (
        f"{wait_run.handoff_receipt_line(path)}\n{wait_summary.terminal_line(body)}\n"
        f"{wait_summary.terminal_line(healthy)}\n{wait_summary.body_block('healthy', healthy['agent_message'])}"
    )
    _write_transcript(tmp_path, monkeypatch, text)
    if damage == "unreadable":
        reader = type(broken).read_text

        def deny_only_broken(candidate, *args, **kwargs):
            if candidate == broken:
                raise PermissionError("読取不能の退避")
            return reader(candidate, *args, **kwargs)

        monkeypatch.setattr(type(broken), "read_text", deny_only_broken)
    receipts = wait_receipt.HandoffReceipts(tmp_path)
    for identifier, expected in (("broken", ((*route, "run"),)), ("healthy", ())):
        pins = handoff_wait.pending_stashes(route, identifier, tmp_path, owner="former", receipts=receipts)
        assert pins == expected
        assert delegation_ownership.move(
            identifier, previous="former", successor="next", source=route, wait_stashes=pins, root=tmp_path
        )
    assert broken.is_file()
