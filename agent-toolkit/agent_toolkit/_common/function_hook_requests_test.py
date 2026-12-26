import asyncio
import json
import pathlib
import time

import pytest

from agent_toolkit._common import function_hook_requests as requests


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "interactive,expected_version,actual_version,expected",
    [
        (True, None, None, True),
        (False, None, "2.1.325", False),
        (True, "2.1.325", "2.1.325", True),
        (True, "2.1.325", "2.1.324", False),
        (True, "2.1.325", "2.1.325-dev.20261115", False),
        (True, "2.1.325", None, False),
        (False, "2.1.325", "2.1.325", False),
    ],
)
@pytest.mark.parametrize("context_ok", [False, True])
async def test_interactive_requires_actual_mod_response(interactive, expected_version, actual_version, expected, context_ok):
    task = asyncio.create_task(
        asyncio.to_thread(
            requests.interactive_available,
            "interactive-session",
            expected_version=expected_version,
            context_check=lambda reply: reply.get("context_ok") is True,
        )
    )
    base = requests.state_path("interactive-session", "ui-request")
    try:
        while not (paths := list(base.parent.glob(f"{base.stem}-*.txt"))):
            await asyncio.sleep(0)
        pending = json.loads(paths[0].read_text(encoding="utf-8"))
        assert pending["operation"] == "interactive_available"
        requests.request_path("interactive-session", "ui-response", pending["id"]).write_text(
            json.dumps(
                {
                    "id": pending["id"],
                    "ok": True,
                    "interactive": interactive,
                    "version": actual_version,
                    "context_ok": context_ok,
                }
            ),
            encoding="utf-8",
        )
        assert await task is (expected and context_ok)
    finally:
        await task
    assert not list(base.parent.glob(f"{base.stem}-*.txt"))


@pytest.mark.asyncio
async def test_concurrent_requests_do_not_overwrite_each_other():
    tasks = [asyncio.create_task(requests.request("parallel", "send_to_user", {"message": str(index)})) for index in range(2)]
    base = requests.state_path("parallel", "ui-request")
    try:
        while len(paths := list(base.parent.glob(f"{base.stem}-*.txt"))) != 2:
            await asyncio.sleep(0)
        identifiers = set()
        for path in paths:
            pending = json.loads(path.read_text(encoding="utf-8"))
            identifiers.add(pending["id"])
            requests.request_path("parallel", "ui-response", pending["id"]).write_text(
                json.dumps({"id": pending["id"], "ok": True}), encoding="utf-8"
            )
        assert len(identifiers) == 2
        assert len(await asyncio.gather(*tasks)) == 2
    finally:
        await asyncio.gather(*tasks)
    assert not list(base.parent.glob(f"{base.stem}-*.txt"))


@pytest.mark.asyncio
async def test_missing_acknowledgement_is_not_success():
    with pytest.raises(TimeoutError, match="期限内"):
        await requests.request("conversation", "send_to_user", {}, timeout=0)
    assert not requests.state_path("conversation", "ui-request").exists()


@pytest.mark.parametrize("session_id", ["../outside", "with space", "quoted'identifier"])
def test_session_path_validation(session_id, monkeypatch):
    monkeypatch.setattr(requests.host_homes, "claude_config_dir", lambda: pytest.fail("不正IDで保存領域を参照した"))
    with pytest.raises(ValueError, match="会話ID"):
        requests.state_path(session_id, "ui-request")
    requests.cleanup(session_id)


@pytest.fixture(name="denied")
def _denied(monkeypatch: pytest.MonkeyPatch) -> set[pathlib.Path]:
    # Windowsでは、別のプロセスが開いているファイルの削除が`PermissionError`になる。 pyfltr: allow-comment(外部制約)
    denied: set[pathlib.Path] = set()
    unlink = pathlib.Path.unlink

    def deny(path: pathlib.Path, missing_ok: bool = False) -> None:
        if path in denied:
            raise PermissionError(13, "別のプロセスが使用中", str(path))
        unlink(path, missing_ok=missing_ok)

    monkeypatch.setattr(pathlib.Path, "unlink", deny)
    return denied


def _answered(session: str) -> tuple[pathlib.Path, pathlib.Path]:
    identifier, _ = requests.enqueue(session, "background_snapshot", {"ids": []})
    response = requests.request_path(session, "ui-response", identifier)
    return requests.request_path(session, "ui-request", identifier), response


@pytest.mark.parametrize("held", ["ui-request", "ui-response"])
def test_cleanup_skips_file_held_by_another_hook_and_collects_it_later(
    denied: set[pathlib.Path], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], held: str
) -> None:
    pairs = [_answered("shared"), _answered("shared")]
    expires = 0.0
    for source, response in pairs:
        expires = json.loads(source.read_text(encoding="utf-8"))["expires"]
        response.write_text(json.dumps({"id": source.stem[-32:], "ok": True, "expires": expires}), encoding="utf-8")
    denied.update(source if held == "ui-request" else response for source, response in pairs[:1])
    monkeypatch.setattr("sys.argv", ["function_hook_requests", "--cleanup-session", "shared"])
    assert requests.main() == 1
    assert json.loads(capsys.readouterr().out) == {"complete": False}
    assert all(path.exists() for path in denied)
    assert not any(path.exists() for path in pairs[1])
    denied.clear()
    # 要求だけが消えた応答は、本体が読み終えていない応答と区別できないため、期限の後に消える。
    # pyfltr: allow-comment(判断の理由)
    now = time.time() if held == "ui-request" else expires + 1
    monkeypatch.setattr(requests.time, "time", lambda: now)
    assert requests.main() == 0
    assert not any(path.exists() for pair in pairs for path in pair)


@pytest.mark.asyncio
async def test_reply_is_returned_even_when_its_file_is_held(denied: set[pathlib.Path]) -> None:
    task = asyncio.create_task(requests.request("held", "send_to_user", {"message": "本文"}))
    base = requests.state_path("held", "ui-request")
    while not (paths := list(base.parent.glob(f"{base.stem}-*.txt"))):
        await asyncio.sleep(0)
    response = requests.request_path("held", "ui-response", paths[0].stem[-32:])
    denied.update({paths[0], response})
    response.write_text(json.dumps({"id": paths[0].stem[-32:], "ok": True}), encoding="utf-8")
    assert (await task)["ok"] is True


def test_interactive_missing_reply_is_false_even_with_ready_marker(monkeypatch):
    base = requests.state_path("missing-ui", "ui-request")
    base.parent.mkdir(parents=True, exist_ok=True)
    (base.parent / "marker-missing-ui.txt").write_text("ready", encoding="utf-8")
    enqueue = requests.enqueue
    monkeypatch.setattr(
        requests,
        "enqueue",
        lambda session, operation, inputs, **kwargs: enqueue(session, operation, inputs, timeout=0, detached=False),
    )
    assert requests.interactive_available("missing-ui") is False
    assert not list(base.parent.glob(f"{base.stem}-*.txt"))


def test_cleanup_does_not_collect_session_with_common_prefix():

    identifier, _ = requests.enqueue("prefix-S", "background_snapshot", {}, timeout=0)
    source = requests.request_path("prefix-S", "ui-request", identifier)
    response = requests.request_path("prefix-S", "ui-response", identifier)
    response.write_text(json.dumps({"id": identifier, "expires": 0}), encoding="utf-8")
    requests.cleanup("prefix")
    assert source.exists() and response.exists()
    requests.cleanup("prefix-S")
    assert not source.exists() and not response.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("accept", [True, False])
async def test_runtime_acknowledgement_is_left_only_for_an_accepted_receipt(accept: bool) -> None:
    task = asyncio.create_task(requests.request("runtime", "apply_runtime_changes", {"targets": ["plugins"]}))
    base = requests.state_path("runtime", "ui-request")
    while not (paths := list(base.parent.glob(f"{base.stem}-*.txt"))):
        await asyncio.sleep(0)
    source = paths[0]
    pending = json.loads(source.read_text(encoding="utf-8"))
    assert pending["input"]["receiptProtocol"] == 1
    response = requests.request_path("runtime", "ui-response", pending["id"])
    apply_by = time.time() * 1000 + 30_000
    response.write_text(json.dumps({"id": pending["id"], "ok": accept, "applyBy": apply_by}), encoding="utf-8")
    if accept:
        assert (await task)["ok"] is True
        assert json.loads(response.read_text(encoding="utf-8")) == {
            "id": pending["id"],
            "collected": True,
            "expires": apply_by / 1000,
        }
    else:
        with pytest.raises(requests.HookRequestRejected):
            await task
        assert not response.exists()
    assert not source.exists()


@pytest.mark.parametrize("kind", ["ui-request", "ui-response"])
@pytest.mark.parametrize("content", [b"{", b"\xff", b"[]", b"{}", b'{"id": "%s", "expires": "soon"}'])
def test_broken_file_does_not_stop_requests_and_is_collected_later(
    monkeypatch: pytest.MonkeyPatch, kind: requests.RequestKind, content: bytes
) -> None:
    identifier = "0" * 32
    broken = requests.request_path("broken", kind, identifier)
    broken.parent.mkdir(parents=True)
    broken.write_bytes(content.replace(b"%s", identifier.encode()))

    enqueued, _ = requests.enqueue("broken", "background_snapshot", {})
    assert requests.request_path("broken", "ui-request", enqueued).exists()
    assert broken.exists()

    now = time.time() + 121
    monkeypatch.setattr(requests.time, "time", lambda: now)
    assert requests.cleanup("broken")
    assert not broken.exists()
