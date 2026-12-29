import asyncio
import base64
import gc
import json
import logging
import pathlib
import threading
import warnings
from typing import Any

import pytest
import quart
import requests

from agent_toolkit._atk.serve import web_push, wi_operations
from agent_toolkit._atk.wi import uwi_thread
from agent_toolkit._testing import wi_entry_files

ENDPOINT = "https://fcm.googleapis.com/fcm/send/test"
UWI = {"state": "inbox", "kind": "uwi", "answered": False}


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://fcm.googleapis.com/fcm/send/test",
        "https://fcm.googleapis.com.evil.example/push",
        "https://fcm.googleapis.com@evil.example/push",
        "https://fcm.googleapis.com:443/push",
        "https://foo.evilnotify.windows.com/push",
        "https://fcm.googleapis.com/push#",
        "https://fcm.googleapis.com/push\\anything",
    ],
)
def test_endpoint_rejects_unapproved_destination(endpoint):
    with pytest.raises(ValueError):
        web_push._endpoint(endpoint)


@pytest.mark.parametrize(
    "endpoint",
    [
        ENDPOINT,
        "https://updates.push.services.mozilla.com/wpush/v2/test",
        "https://db5.notify.windows.com/w/?token=abc",
        "https://web.push.apple.com/QTest",
    ],
)
def test_endpoint_accepts_provider(endpoint):
    assert web_push._endpoint(endpoint) == endpoint


def test_known_items_survive_state_changes_removal_and_restart(tmp_path, monkeypatch):
    push = web_push.WebPush(tmp_path)
    push.update_subscription(ENDPOINT, {"endpoint": ENDPOINT})
    sent = []

    def send(_subscription, payload, _key_path, _timeout):
        sent.append(json.loads(payload)["url"])
        return 201

    monkeypatch.setattr(web_push, "_send", send)
    known = {**UWI, "filename": "known.md", "answered": True}
    new = {**UWI, "filename": "new.md"}
    awi = {"kind": "awi", "awaiting_observation": True, "state": "inbox", "filename": "review.md"}
    processing_awi = {**awi, "state": "processing", "filename": "review-processing.md"}
    normal_awi = {**awi, "awaiting_observation": False, "filename": "work.md"}
    answered = {**UWI, "filename": "answered.md", "answered": True}
    push.scan([known])
    push.scan([{**known, "answered": False}, new, answered, awi, processing_awi, normal_awi])
    push.scan([])
    web_push.WebPush(tmp_path).scan([known, new, awi, processing_awi, normal_awi])
    assert sent == ["./?filename=new.md"]


@pytest.mark.parametrize("end", ["answered", "closed", "superseded"])
def test_only_current_question_retries_pending_recipients(tmp_path, monkeypatch, end):
    push = web_push.WebPush(tmp_path)
    endpoints = [ENDPOINT, ENDPOINT + "2"]
    for endpoint in endpoints:
        push.update_subscription(endpoint, {"endpoint": endpoint})
    sent = []
    fail = True

    def deliver(endpoint, _payload):
        sent.append(endpoint)
        if fail and endpoint == endpoints[1]:
            raise web_push._DeliveryPending
        return True

    monkeypatch.setattr(push, "_deliver", deliver)

    def thread(current, history):
        return {
            **UWI,
            "filename": "item.md",
            "notice_path": "2026/12/item.md",
            "answered": current is None,
            "notify_posts": [current] if current else [],
            "question_posts": history,
            "first_post": "q1",
        }

    push.scan([thread("q1", ["old", "q1"])])
    push.scan([thread("old", ["old"])])
    assert sent == []
    push.scan([thread("q2", ["old", "q1", "q2"])])
    push.scan([thread("q2", ["old", "q1", "q2"])])
    assert sent == [*endpoints, endpoints[1]]
    sent.clear()
    push.scan([], [{"filename": "item.md"}])
    push.scan([{**UWI, "filename": "item.md", "notify_posts": [], "notice_unreadable": True}])
    push.scan([], [{"filename": "12", "unreadable_directory": "2026/12"}])
    assert sent == []
    push.scan([thread("q2", ["old", "q1", "q2"])])
    assert sent == [endpoints[1]]
    sent.clear()
    fail = False
    if end == "answered":
        push.scan([thread(None, ["old", "q1", "q2"])])
    elif end == "closed":
        push.scan([], [{"filename": "11", "unreadable_directory": "2026/11"}])
    else:
        push.scan([thread("q3", ["old", "q1", "q2", "q3"])])
    assert sent == (endpoints if end == "superseded" else [])
    restarted = web_push.WebPush(tmp_path)
    monkeypatch.setattr(restarted, "_deliver", deliver)
    sent.clear()
    restarted.scan([thread("q2", ["old", "q1", "q2"])])
    assert sent == []


@pytest.mark.parametrize("failure", ["rewrite", "unreadable", "deleted"])
def test_pending_recipients_after_interrupted_read(tmp_path, monkeypatch, failure):
    notes = tmp_path / "notes"
    path = wi_entry_files.entry_path(notes, "20261224-000000-001.md")
    operations = wi_operations.Operations(notes)
    push = web_push.WebPush(tmp_path)
    endpoints = [ENDPOINT, ENDPOINT + "2"]
    for endpoint in endpoints:
        push.update_subscription(endpoint, {"endpoint": endpoint})
    attempts = []

    def deliver(endpoint, _payload):
        attempts.append(endpoint)
        if endpoint == endpoints[1] and attempts.count(endpoint) == 1:
            raise web_push._DeliveryPending
        return True

    monkeypatch.setattr(push, "_deliver", deliver)
    push.scan(*operations.notification_entries())
    wi_entry_files.write_uwi(notes, path.name)
    push.scan(*operations.notification_entries())
    assert attempts == endpoints

    wi_entry_files.write_uwi(notes, path.name, source="first")
    read = pathlib.Path.read_text

    def interrupt(candidate, *args: Any, **kwargs: Any):
        text = read(candidate, *args, **kwargs)
        if candidate == path:
            if failure == "unreadable":
                raise PermissionError
            if failure == "deleted":
                path.unlink()
            else:
                wi_entry_files.write_uwi(notes, path.name, source="second")
        return text

    with monkeypatch.context() as patch:
        patch.setattr(pathlib.Path, "read_text", interrupt)
        push.scan(*operations.notification_entries())
    assert attempts == endpoints
    if failure == "deleted":
        wi_entry_files.write_uwi(notes, path.name)
    push.scan(*operations.notification_entries())
    push.scan(*operations.notification_entries())
    assert attempts == (endpoints if failure == "deleted" else [*endpoints, endpoints[1]])


@pytest.mark.parametrize("threaded", [False, True])
def test_item_read_while_being_written_is_sent_once_after_it_is_complete(tmp_path, monkeypatch, threaded):
    notes = tmp_path / "notes"
    wi_entry_files.write_uwi(notes, "20261224-000000-001.md")
    path = wi_entry_files.entry_path(notes, "20261224-000000-001.md")
    whole = path.read_text(encoding="utf-8")
    if threaded:
        question, _extra, _type = uwi_thread.question_input_from_json(
            '{"question": "確認事項", "choices": ["はい", "いいえ"], "body": "説明"}'
        )
        whole = whole.partition("\n## 質問")[0] + uwi_thread.new_question_thread(question).render()
    path.unlink()
    sent: list[str] = []
    monkeypatch.setattr(web_push, "atomic_write", lambda target, text, **_options: target.write_text(text, encoding="utf-8"))
    for size in range(0, len(whole), 3):
        push = web_push.WebPush(tmp_path / str(size))
        push.known_path.parent.mkdir()
        push.update_subscription(ENDPOINT, {"endpoint": ENDPOINT})
        monkeypatch.setattr(push, "_deliver", lambda _endpoint, payload: sent.append(json.loads(payload)["url"]) or True)
        operations = wi_operations.Operations(notes)
        push.scan(*operations.notification_entries())
        for text in (whole[:size], whole, whole):
            path.write_text(text, encoding="utf-8")
            push.scan(*operations.notification_entries())
        path.unlink()
        assert sent == ["./?filename=20261224-000000-001.md"], whole[:size]
        sent.clear()


def test_partial_baseline_seeds_only_the_unreadable_filename(tmp_path, monkeypatch):
    push = web_push.WebPush(tmp_path)
    push.update_subscription(ENDPOINT, {"endpoint": ENDPOINT})
    sent = []
    monkeypatch.setattr(push, "_deliver", lambda _ep, payload: sent.append(json.loads(payload)["url"]) or True)

    def row(name, question, directory="2026/10"):
        return {
            **UWI,
            "filename": name,
            "notice_path": directory + "/" + name,
            "question_posts": [question],
            "notify_posts": [question],
        }

    warning = [{"filename": "unreadable.md"}]
    push.scan([row("base.md", "q1")], [*warning, {"filename": "2025", "unreadable_directory": "2025"}])
    push.scan([row("base.md", "q1"), row("fresh.md", "q1")], [*warning, {"filename": "12", "unreadable_directory": "2025/12"}])
    assert sent == ["./?filename=fresh.md"]
    push.scan([row("unreadable.md", "q1")], [{"filename": "dec.md", "notice_path": "2025/12/dec.md"}])
    push.scan([row("unreadable.md", "q1"), row("dec.md", "q1", "2025/12")])
    assert sent == ["./?filename=fresh.md"]
    push.scan([row("unreadable.md", "q2"), row("dec.md", "q2", "2025/12")])
    assert sent == ["./?filename=fresh.md", "./?filename=unreadable.md", "./?filename=dec.md"]


def test_only_expired_subscriptions_are_deleted_and_processing_continues(tmp_path, monkeypatch, caplog):
    push = web_push.WebPush(tmp_path)
    outcomes = [404, 410, 500, 429, None, 201]
    endpoints = [f"{ENDPOINT}-{index}" for index in range(len(outcomes))]
    for endpoint in endpoints:
        push.update_subscription(endpoint, {"endpoint": endpoint})
    sent = []

    def send(subscription, _payload, _key_path, _timeout):
        endpoint = subscription["endpoint"]
        sent.append(endpoint)
        status = outcomes[endpoints.index(endpoint)]
        if status is None:
            raise OSError("機密の宛先: " + endpoint)
        return status

    monkeypatch.setattr(web_push, "_send", send)
    _fast_retry(monkeypatch)
    push.scan([])
    push.scan([{**UWI, "filename": "new.md"}])
    assert sent == [*endpoints[:2], *([endpoints[2]] * 3), *([endpoints[3]] * 3), *endpoints[4:]]
    assert list(push._subscriptions()) == endpoints[2:]
    assert sum(record.levelno == logging.WARNING for record in caplog.records) == 5
    assert ENDPOINT not in caplog.text


def _fast_retry(monkeypatch):
    retry = web_push.network_retry.retry_call
    monkeypatch.setattr(
        web_push.network_retry, "retry_call", lambda function, **kwargs: retry(function, initial_delay=0.01, **kwargs)
    )


def test_temporary_failure_retries_and_failed_recipient_remains_pending_after_restart(tmp_path, monkeypatch, caplog):
    _fast_retry(monkeypatch)
    push = web_push.WebPush(tmp_path)
    first, second = f"{ENDPOINT}/1", f"{ENDPOINT}/2"
    for endpoint in (first, second):
        push.update_subscription(endpoint, {"endpoint": endpoint})
    outcomes = {first: iter([503, 201]), second: iter([500, 500, 500, 201])}
    calls = []

    def send(subscription, _payload, _key_path, remaining):
        endpoint = subscription["endpoint"]
        calls.append(endpoint)
        assert 0 < remaining <= 5
        return next(outcomes[endpoint])

    monkeypatch.setattr(web_push, "_send", send)
    push.scan([])
    entries = [{**UWI, "filename": "new.md"}]
    push.scan(entries)
    first_state = json.loads(push.known_path.read_text(encoding="utf-8"))
    assert first_state["known"] == [] and len(first_state["pending"]["new.md"]) == 1
    restarted = web_push.WebPush(tmp_path)
    restarted.scan(entries)
    restarted.scan(entries)
    assert calls == [first, first, second, second, second, second]
    assert json.loads(push.known_path.read_text(encoding="utf-8")) == {"known": ["new.md"], "pending": {}}
    assert ENDPOINT not in caplog.text


@pytest.mark.asyncio
async def test_shutdown_leaves_remaining_deliveries_to_the_next_start(tmp_path, monkeypatch):
    push = web_push.WebPush(tmp_path)
    endpoints = [f"{ENDPOINT}/1", f"{ENDPOINT}/2"]
    for endpoint in endpoints:
        push.update_subscription(endpoint, {"endpoint": endpoint})
    push.scan([])
    entries: Any = [{**UWI, "filename": name} for name in ("a.md", "b.md")]
    calls = []
    sending = threading.Event()

    def send(subscription, payload, _key_path, _timeout):
        calls.append((json.loads(payload)["url"], subscription["endpoint"]))
        sending.set()
        assert push.stopping.wait(30)
        return 201

    restarted = web_push.WebPush(tmp_path)
    monkeypatch.setattr(web_push, "_send", send)
    monkeypatch.setattr(web_push, "WebPush", lambda _directory: push)
    app = quart.Quart(__name__)
    web_push.register(app, lambda: (entries, []), lambda: None, directory=tmp_path)
    await app.startup()
    assert await asyncio.to_thread(sending.wait, 30)
    await app.shutdown()
    assert len(calls) == 1
    restarted.scan(entries)
    assert sorted(calls) == sorted((f"./?filename={name}", endpoint) for name in ("a.md", "b.md") for endpoint in endpoints)


@pytest.mark.parametrize("failure", [requests.exceptions.SSLError("証明書を確かめられない"), 406])
def test_failure_on_the_way_is_sent_again_after_recovery(tmp_path, monkeypatch, failure):
    _fast_retry(monkeypatch)
    push = web_push.WebPush(tmp_path)
    push.update_subscription(ENDPOINT, {"endpoint": ENDPOINT})
    outcome = failure
    delivered = []

    def send(_subscription, payload, _key_path, _timeout):
        if isinstance(outcome, Exception):
            raise outcome
        if outcome == 201:
            delivered.append(json.loads(payload)["url"])
        return outcome

    monkeypatch.setattr(web_push, "_send", send)
    entries = [{**UWI, "filename": "new.md"}]
    push.scan([])
    push.scan(entries)
    outcome = 201
    push.scan(entries)
    push.scan(entries)
    assert delivered == ["./?filename=new.md"]


@pytest.mark.parametrize("status", [400, 403, 413, None])
def test_refusal_stays_on_the_subscription_until_a_delivery_succeeds(tmp_path, monkeypatch, status):
    push = web_push.WebPush(tmp_path)
    push.update_subscription(ENDPOINT, {"endpoint": ENDPOINT})
    outcome = status

    def send(_subscription, _payload, _key_path, _timeout):
        if outcome is None:
            raise ValueError("機密の宛先: " + ENDPOINT)
        return outcome

    monkeypatch.setattr(web_push, "_send", send)
    push.scan([])
    push.scan([{**UWI, "filename": "a.md"}, {**UWI, "filename": "b.md"}])
    assert push.update_subscription(ENDPOINT) == {"endpoint": ENDPOINT, "refused": status}
    outcome = 201
    assert push.notify("題名", "./") == web_push.Delivery(1, 1)
    assert push.update_subscription(ENDPOINT) == {"endpoint": ENDPOINT}


def test_payload_never_discloses_title_repository_or_body():
    entry = {"filename": "a+b.md", "summary": "# 内部の表題", "target_repo": "秘密のリポジトリ"}
    assert json.loads(web_push._payload(entry)) == {
        "title": "新規未回答UWI",
        "body": "",
        "url": "./?filename=a%2Bb.md",
    }
    assert "本文" not in web_push._payload({**entry, "summary": "本文の冒頭"})


@pytest.mark.asyncio
async def test_worker_request_cancelled_while_opening_leaves_no_open_file(tmp_path):
    app = quart.Quart(__name__)
    web_push.register(app, lambda: ([], []), lambda: None, directory=tmp_path)
    await app.startup()
    try:
        client = app.test_client()
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", ResourceWarning)
            for _ in range(50):
                request = asyncio.create_task(client.get("/wi-push-worker.js"))
                for _ in range(3):
                    await asyncio.sleep(0)
                request.cancel()
                await asyncio.gather(request, return_exceptions=True)
            await asyncio.sleep(0.05)
            gc.collect()
        leaked = [str(item.message) for item in caught if "wi_push_worker.js" in str(item.message)]
        assert not leaked
    finally:
        await app.shutdown()


@pytest.mark.asyncio
async def test_routes_save_and_remove_subscription_without_disclosing_it(tmp_path, monkeypatch):
    app = quart.Quart(__name__)
    web_push.register(app, lambda: ([], []), lambda: None, directory=tmp_path)
    await app.startup()
    try:
        client = app.test_client()
        settings = await (await client.get("/api/web-push")).get_json()
        assert set(settings) == {"public_key"}
        worker = await client.get("/wi-push-worker.js")
        assert worker.status_code == 200
        assert worker.mimetype == "text/javascript"
        worker_data = await worker.get_data()
        assert isinstance(worker_data, bytes)
        assert b"showNotification" in worker_data
        data = {
            "endpoint": ENDPOINT,
            "keys": {
                "p256dh": settings["public_key"],
                "auth": base64.urlsafe_b64encode(b"0123456789abcdef").decode().rstrip("="),
            },
        }
        invalid = await client.post("/api/web-push", json={"endpoint": ENDPOINT})
        assert invalid.status_code == 400
        added = await client.post("/api/web-push", json=data)
        assert await added.get_json() == {"subscribed": True}
        check = await client.post("/api/web-push", json={"endpoint": ENDPOINT, "check": True})
        assert await check.get_json() == {"subscribed": True}
        monkeypatch.setattr(web_push, "_send", lambda *_args: 403)
        web_push.WebPush(tmp_path).notify("題名", "./")
        check = await client.post("/api/web-push", json={"endpoint": ENDPOINT, "check": True})
        assert await check.get_json() == {"subscribed": True, "refused": 403}
        added = await client.post("/api/web-push", json=data)
        assert await added.get_json() == {"subscribed": True}
        removed = await client.delete("/api/web-push", json={"endpoint": ENDPOINT})
        assert await removed.get_json() == {"subscribed": False}
    finally:
        await app.shutdown()
    assert web_push.WebPush(tmp_path).public_key() == settings["public_key"]


def test_encrypts_with_pywebpush_without_following_redirect(tmp_path, monkeypatch):
    push = web_push.WebPush(tmp_path)
    subscription = {
        "endpoint": ENDPOINT,
        "keys": {
            "p256dh": push.public_key(),
            "auth": base64.urlsafe_b64encode(b"0123456789abcdef").decode().rstrip("="),
        },
    }
    prepared = []

    def send(_session, request, **kwargs):
        prepared.append(request)
        assert kwargs["allow_redirects"] is False
        response = requests.Response()
        response.status_code = 307
        response.headers["Location"] = "https://example.invalid/"
        response._content = b""
        return response

    monkeypatch.setattr(requests.Session, "send", send)
    assert web_push._send(subscription, "秘密の通知", push.key_path) == 307
    assert len(prepared) == 1
    assert prepared[0].url == ENDPOINT
    assert prepared[0].headers["Content-Encoding"] == "aes128gcm"
    assert "秘密の通知".encode() not in prepared[0].body


@pytest.mark.parametrize(
    ("statuses", "delivery"),
    [
        ([], web_push.Delivery(0, 0)),
        ([500, None], web_push.Delivery(2, 0)),
        ([500, 201], web_push.Delivery(2, 1)),
    ],
)
def test_send_tells_no_subscription_apart_from_all_failures(tmp_path, monkeypatch, statuses, delivery):
    _fast_retry(monkeypatch)
    monkeypatch.setattr(web_push, "default_directory", lambda: tmp_path)
    push = web_push.WebPush(tmp_path)
    endpoints = [f"{ENDPOINT}/{index}" for index in range(len(statuses))]
    for endpoint in endpoints:
        push.update_subscription(endpoint, {"endpoint": endpoint})

    def send(subscription, _payload, _key_path, _timeout):
        status = statuses[endpoints.index(subscription["endpoint"])]
        if status is None:
            raise OSError("届かない")
        return status

    monkeypatch.setattr(web_push, "_send", send)
    assert web_push.send("process-loopのオーケストレーターの起動が30分失敗し続けている", "/process-loop") == delivery
    assert delivery.failed == (delivery.subscribed > 0 and delivery.delivered == 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [201, 403, 410])
async def test_open_pages_are_told_after_each_result_is_decided(tmp_path, monkeypatch, status):
    monkeypatch.setattr(web_push, "_SCAN_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(web_push, "_send", lambda *_args: status)
    push = web_push.WebPush(tmp_path)
    push.scan([])
    push.update_subscription(ENDPOINT, {"endpoint": ENDPOINT})
    entries: list[Any] = []
    told: asyncio.Queue[dict] = asyncio.Queue()
    app = quart.Quart(__name__)
    web_push.register(app, lambda: (entries, []), lambda: told.put_nowait(push.outcomes()), directory=tmp_path)
    expected = {201: {ENDPOINT: "ok"}, 403: {ENDPOINT: 403}, 410: {}}[status]
    await app.startup()
    try:
        assert await told.get() == {ENDPOINT: "ok"}
        entries = [{**UWI, "filename": "new.md"}]
        assert await told.get() == expected
        push.update_subscription(ENDPOINT, {"endpoint": ENDPOINT, "keys": {}})
        if status != 201:
            assert await told.get() == {ENDPOINT: "ok"}
            web_push.WebPush(tmp_path).notify("題名", "./")
            assert await told.get() == expected
    finally:
        await app.shutdown()
    assert told.empty()
