"""統括の画面のルートが、要求を受け付けず、報告・状態・要求と処置の組を返すことを確かめる。  pyfltr: allow-comment"""

from __future__ import annotations

import os
import pathlib
import time

import psutil
import pytest
import quart

from agent_toolkit._atk.loop import model as m
from agent_toolkit._atk.loop import store as loop_store
from agent_toolkit._atk.serve import process_loop_routes, shell_routes
from agent_toolkit._common.process_identity import ProcessIdentity

NOW = 1_800_000_000.0
pytestmark = pytest.mark.asyncio


def report(report_id: str) -> m.Report:
    counts = m.Counts(integrated=0, closed_wis=0, in_lanes=0, ready_in_queue=2, processing_in_queue=0, overdue=0)
    return m.Report(
        report_id=report_id,
        at=NOW,
        kind="periodic",
        since=NOW - 3600,
        headline="レーン0本",
        counts=counts,
        lanes=(),
        decisions=(),
        escalations=(),
        notices=(),
        qcd=m.Capacity(),
        pending_requests=(),
    )


@pytest.fixture
def directory(tmp_path: pathlib.Path) -> pathlib.Path:
    store = loop_store.Store(tmp_path)
    for report_id in ("r-20261205-0700", "r-20261205-0800"):
        store.write_report(report(report_id))
    return tmp_path


@pytest.fixture
def client(directory: pathlib.Path) -> quart.typing.TestClientProtocol:
    app = quart.Quart(__name__)
    shell_routes.register_error_handlers(app)
    process_loop_routes.register_process_loop_routes(app, lambda: directory)
    return app.test_client()


async def test_the_screen_accepts_no_request(client, directory: pathlib.Path) -> None:
    response = await client.post(
        "/api/process-loop/requests", json={"kind": "abort"}, headers={"Sec-Fetch-Site": "same-origin"}
    )

    assert response.status_code == 405
    assert not (directory / "inbox").exists() or list((directory / "inbox").glob("*.json")) == []


async def test_older_reports_are_reached_page_by_page(client, directory: pathlib.Path) -> None:
    store = loop_store.Store(directory)
    for minute in range(25):
        store.write_report(report(f"r-20261204-00{minute:02d}"))
    seen: list[str] = []
    before = None
    while True:
        query = {"limit": "10", **({"before": before} if before else {})}
        page = await (await client.get("/api/process-loop/reports", query_string=query)).get_json()
        seen.extend(item["report_id"] for item in page["reports"])
        before = page["next_before"]
        if before is None:
            break

    assert len(seen) == 27 and seen == sorted(seen, reverse=True)


async def test_requests_are_listed_newest_first_with_their_responses(client, directory: pathlib.Path) -> None:
    pause = m.InboxRequest(request_id="q1", at=NOW, kind="action", action=m.PauseSelection(kind="pause_selection"))
    loop_store.submit_request(directory, pause)
    (directory / "inbox" / "q1.json").replace(directory / "requests" / "q1.json")
    action = m.AppliedAction(kind="pause_selection", ok=True, detail="新しい選定を止めた")
    loop_store.Store(directory).write_response(
        m.Response(request_id="q1", at=NOW + 5, status="handled", text="止めた", actions=(action,))
    )
    loop_store.submit_request(directory, m.InboxRequest(request_id="q2", at=NOW + 10, kind="abort"))
    (directory / "requests" / "q0.json").write_text(
        '{"request_id": "q0", "at": 1.0, "kind": "comment", "body": "止めて", "origin": "user", "channel": "serve"}',
        encoding="utf-8",
    )

    listed = (await (await client.get("/api/process-loop/requests")).get_json())["requests"]

    assert [(item["request"]["request_id"], item["accepted"]) for item in listed] == [("q2", False), ("q1", True), ("q0", True)]
    assert listed[1]["response"]["text"] == "止めた"
    assert listed[1]["response"]["actions"][0]["kind"] == "pause_selection"
    assert listed[0]["response"] is None and listed[2]["request"]["kind"] == "comment"


@pytest.mark.parametrize(("age", "running"), [(0, True), (process_loop_routes.STALE_SECONDS + 60, False)])
async def test_state_shows_running_only_while_the_cycle_is_fresh(
    client, directory: pathlib.Path, age: float, running: bool
) -> None:
    at = time.time() - age
    process = ProcessIdentity.capture(psutil.Process()).payload()
    loop_store.write_heartbeat(
        directory, pid=os.getpid(), process=process, started_at=at, cycle_at=at, version="x", scheduler_id="s"
    )
    (directory / "state.json").write_text(m.LoopState().model_dump_json(), encoding="utf-8")

    data = await (await client.get("/api/process-loop/state")).get_json()

    assert (data["recorded"], data["running"], data["state"]["mode"]) == (True, running, "running")
