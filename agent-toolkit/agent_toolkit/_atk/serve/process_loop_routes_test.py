"""統括の画面のルートが、受付の認可・要求の保存・報告と処置の組を返すことを確かめる。  pyfltr: allow-comment"""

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


KEY = "0123456789abcdef0123456789abcdef"


async def post(client, payload: object, site: str | None = "same-origin"):
    headers = {"Sec-Fetch-Site": site} if site else {}
    if isinstance(payload, dict):
        payload = {"client_key": KEY, **payload}
    return await client.post("/api/process-loop/requests", json=payload, headers=headers)


@pytest.mark.parametrize("site", [None, "cross-site", "same-site", "none"])
async def test_request_without_same_origin_is_rejected(client, directory: pathlib.Path, site: str | None) -> None:
    response = await post(client, {"kind": "comment", "body": "止めて"}, site)

    assert response.status_code == 403
    assert list((directory / "inbox").glob("*.json")) == []


async def test_comment_is_saved_as_user_input_and_listed_under_its_report(client, directory: pathlib.Path) -> None:
    response = await post(
        client, {"kind": "comment", "report_id": "r-20261205-0800", "body": " lane-01を止めて ", "urgent": True}
    )

    assert response.status_code == 201
    request_id = (await response.get_json())["request_id"]
    saved = m.InboxRequest.model_validate_json((directory / "inbox" / f"{request_id}.json").read_bytes())
    assert (saved.body, saved.urgent) == ("lane-01を止めて", True)
    (taken,) = [request for _, request in loop_store.Store(directory).take_requests()]
    assert (taken.request_id, taken.origin, taken.channel) == (request_id, "user", "serve")
    listed = await (await client.get("/api/process-loop/reports")).get_json()
    assert [item["report_id"] for item in listed["reports"]] == ["r-20261205-0800", "r-20261205-0700"]
    comments = await (await client.get("/api/process-loop/comments")).get_json()
    (comment,) = comments["reports"]["r-20261205-0800"]
    assert (comment["request"]["request_id"], comment["accepted"], comment["response"]) == (request_id, False, None)


async def test_resent_request_with_the_same_key_is_accepted_once(client, directory: pathlib.Path) -> None:
    first = await post(client, {"kind": "comment", "body": "急いで"})
    request_id = (await first.get_json())["request_id"]
    (directory / "inbox" / f"{request_id}.json").replace(directory / "requests" / f"{request_id}.json")

    again = await post(client, {"kind": "comment", "body": "急いで"})

    assert (first.status_code, again.status_code) == (201, 200)
    assert (await again.get_json()) == {"request_id": request_id, "created": False}
    assert list((directory / "inbox").glob("*.json")) == []
    assert [path.stem for path in (directory / "requests").glob("*.json")] == [request_id]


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


async def test_accepted_request_is_paired_with_its_response(client, directory: pathlib.Path) -> None:
    request = m.InboxRequest(request_id="q1", at=NOW, kind="comment", body="急いで")
    (directory / "requests" / "q1.json").write_text(request.model_dump_json(), encoding="utf-8")
    action = m.AppliedAction(kind="pause_selection", ok=True, detail="新しい選定を止めた")
    loop_store.Store(directory).write_response(
        m.Response(request_id="q1", at=NOW + 5, status="handled", text="止めた", actions=(action,), judgment_id="j-1")
    )

    listed = await (await client.get("/api/process-loop/comments")).get_json()

    (comment,) = listed["general"]
    assert comment["accepted"] is True
    assert comment["response"]["text"] == "止めた"
    assert comment["response"]["actions"][0]["kind"] == "pause_selection"


@pytest.mark.parametrize(
    "payload",
    [
        {"kind": "comment", "body": "   "},
        {"kind": "comment", "body": "x", "report_id": "r-missing"},
        {"kind": "comment", "body": "x", "report_id": "../state"},
        {"kind": "comment", "body": "x" * 2001},
        {"kind": "delete"},
        {"kind": "comment", "body": "x", "client_key": "../x"},
        ["comment"],
    ],
)
async def test_invalid_request_is_rejected_without_saving(client, directory: pathlib.Path, payload: object) -> None:
    response = await post(client, payload)

    assert response.status_code == 400
    assert list((directory / "inbox").glob("*.json")) == []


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
