"""process-loop画面の「伝言を送る」が、`tell`と同じ伝言を共有の受付へ保存し、配達の状態を示すことを確かめる。

private-notesは、bareのremoteを共有する一時の複製で模す。  pyfltr: allow-comment
"""

import json
import pathlib
import time

import pytest
import quart

from agent_toolkit._atk import place
from agent_toolkit._atk.loop import message_box
from agent_toolkit._atk.serve import process_loop_tell, shell_routes
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.message_box_support import NOW, clone

pytestmark = [pytest.mark.cpu_limit(1.0, reason="実Gitの複製とbareのremoteで、伝言の保存・push・印の取得を確かめる")]

_REQUEST = 'PR #365を確認してマージして\n理由: "急ぎ" & $HOME `x` %PATH%'


def _client(notes: pathlib.Path) -> quart.typing.TestClientProtocol:
    app = quart.Quart(__name__)
    shell_routes.register_error_handlers(app)
    process_loop_tell.register(app, notes)
    return app.test_client()


def _saved(notes: pathlib.Path) -> list[dict[str, object]]:
    return list(message_box.read_messages(notes).values())


@pytest.mark.parametrize("keep", [False, True])
@pytest.mark.asyncio
async def test_screen_message_has_the_shape_of_tell_and_is_pushed(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, keep: bool
) -> None:
    """依頼文をユーザーの指示の欄へそのまま入れ、送信の時刻を発話の時刻にし、選んだ時だけ解除まで守る指示にする。

    委譲先の会話の環境変数を持つプロセスでも、画面からの送信はCLIの委譲先の拒否に当たらない。  pyfltr: allow-comment
    """
    monkeypatch.setenv("AGENT_TOOLKIT_DELEGATED_SESSION", "1")
    notes = clone(tmp_path, "serve")
    before = time.time()
    response = await _client(notes).post("/api/process-loop/tell", json={"text": _REQUEST, "keep": keep})
    body = await response.get_json()
    assert response.status_code == 202, body
    assert body["state"] == "undelivered" and body["pushed"] is True and body["has_remote"] is True
    [record] = _saved(notes)
    expected = {"at", "text", "said_at", *(["keep"] if keep else [])}
    assert set(record) == expected, record
    assert record["text"] == _REQUEST.strip()
    said_at = record["said_at"]
    assert isinstance(said_at, float) and before <= said_at <= time.time() + 1
    assert record.get("keep", False) is keep
    assert body["id"] == message_box.ident_of(next(iter(message_box.read_messages(notes))), record)
    # pyfltr: allow-comment CLIと同じ受付へpush済みで、別のホストの複製からも同じ伝言を取得できる。
    seen = message_box.status(clone(tmp_path, "other"), body["id"])
    assert seen.record == record and not seen.marks


@pytest.mark.asyncio
async def test_status_shows_undelivered_then_the_first_delivery_mark(tmp_path: pathlib.Path) -> None:
    notes = clone(tmp_path, "serve")
    client = _client(notes)
    sent = await (await client.post("/api/process-loop/tell", json={"text": "レーン2を止めて", "keep": False})).get_json()
    response = await client.get(f"/api/process-loop/tell/{sent['id']}")
    assert response.status_code == 200
    assert (await response.get_json())["state"] == "undelivered"
    # pyfltr: allow-comment 別のホストのスーパーバイザーが配達の印をpushした後は、配達の印のホストと時刻を示す。
    assert message_box.claim(clone(tmp_path, "euryale"), "supervisor-1", now=NOW) is not None
    body = await (await client.get(f"/api/process-loop/tell/{sent['id']}")).get_json()
    assert body["state"] == "delivered", body
    assert [(row["place"], row["at"]) for row in body["places"]] == [(str(place.current()), NOW)]
    assert body["followers"] == []
    missing = await client.get("/api/process-loop/tell/msg-1-nowhere-1")
    assert missing.status_code == 404
    assert (await client.get("/api/process-loop/tell/release-1-x-1")).status_code == 400


@pytest.mark.parametrize(
    ("kwargs", "code"),
    [
        ({"json": {"text": "x", "keep": False}, "headers": {"Sec-Fetch-Site": "cross-site"}}, 403),
        ({"data": "text=x"}, 400),
        ({"json": {"text": "x"}}, 400),
        ({"json": {"text": "x", "keep": "yes"}}, 400),
        ({"json": {"text": "x", "keep": False, "note": "n"}}, 400),
        ({"json": {"text": "x", "keep": False, "to": 1}}, 400),
        ({"json": {"text": "x", "keep": False, "to": "a b"}}, 409),
        ({"json": {"text": " \n", "keep": False}}, 409),
        ({"json": {"text": "x" * 8001, "keep": False}}, 409),
    ],
)
@pytest.mark.asyncio
async def test_rejected_requests_save_nothing(tmp_path: pathlib.Path, kwargs: dict[str, object], code: int) -> None:
    notes = clone(tmp_path, "serve")
    response = await _client(notes).post("/api/process-loop/tell", **kwargs)
    assert response.status_code == code, await response.get_data(as_text=True)
    assert _saved(notes) == []
    assert json.loads(await response.get_data(as_text=True))["error"]


@pytest.mark.asyncio
async def test_status_shows_withdrawn_and_reports_an_unreachable_remote(tmp_path: pathlib.Path) -> None:
    """配達の前に解除した伝言は取り下げと示し、private-notesを取得できない照会は失敗を返す。  pyfltr: allow-comment"""
    notes = clone(tmp_path, "serve")
    client = _client(notes)
    sent = await (await client.post("/api/process-loop/tell", json={"text": "指示A", "keep": True})).get_json()
    message_box.post(clone(tmp_path, "circe"), {"release": sent["id"], "at": NOW}, target=sent["id"])
    assert message_box.claim(clone(tmp_path, "euryale"), "supervisor-1", now=NOW) is not None
    body = await (await client.get(f"/api/process-loop/tell/{sent['id']}")).get_json()
    assert body["state"] == "withdrawn" and len(body["followers"]) == 1, body
    git_repository.run_git(notes, "remote", "set-url", "origin", str(tmp_path / "missing.git"))
    response = await client.get(f"/api/process-loop/tell/{sent['id']}")
    assert response.status_code == 502
    assert (await response.get_json())["error"].startswith("private-notesを取得できません")


@pytest.mark.asyncio
async def test_release_endpoint_posts_release_message_and_rejects_invalid_id(tmp_path: pathlib.Path) -> None:
    notes = clone(tmp_path, "serve")
    client = _client(notes)
    sent = await (await client.post("/api/process-loop/tell", json={"text": "続けて守る指示", "keep": True})).get_json()
    released = await client.post(f"/api/process-loop/tell/{sent['id']}/release")
    assert released.status_code == 202
    body = await released.get_json()
    assert body["release"] == sent["id"]
    assert body["id"].startswith("release-")
    bad = await client.post("/api/process-loop/tell/invalid-id/release")
    assert bad.status_code == 400
