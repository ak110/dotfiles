import base64
import json
import pathlib
import typing
import zlib

import pytest

from agent_toolkit._atk.serve import sessions
from agent_toolkit._testing.serve_sessions_support import _load_remote_helper, _write


def test_remote_helper_sends_uncompressed_record_when_compression_does_not_shrink(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """圧縮で小さくならない本文は、圧縮を要求されても従来の`data`で返す。 pyfltr: allow-comment"""
    monkeypatch.setenv("HOME", str(tmp_path))
    helper = _load_remote_helper()
    path = _write(tmp_path / ".claude/projects/repo/s.jsonl", [{"type": "user"}])
    payload = helper._read_payload(base64.b64encode(str(path).encode()).decode(), compress="zlib")
    assert "data_zlib" not in payload
    assert base64.b64decode(payload["data"]) == path.read_bytes()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "broken",
    [
        pytest.param(lambda data: {"data_zlib": base64.b64encode(zlib.compress(data)[:-4]).decode()}, id="truncated"),
        pytest.param(
            lambda data: {"data_zlib": base64.b64encode(zlib.compress(data + b" " * (5 * 1024 * 1024))).decode()},
            id="over-limit",
        ),
        pytest.param(lambda data: {"data_zlib": base64.b64encode(zlib.compress(data) + b"x").decode()}, id="trailing"),
        pytest.param(lambda data: {"data_zlib": "!!!"}, id="not-base64"),
        pytest.param(lambda data: {"data_zlib": base64.b64encode(b"not zlib").decode()}, id="not-zlib"),
        pytest.param(
            lambda data: {"data_zlib": base64.b64encode(zlib.compress(data)).decode(), "data": base64.b64encode(data).decode()},
            id="both",
        ),
    ],
)
async def test_remote_detail_rejects_invalid_compressed_record(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, broken: typing.Any
) -> None:
    """不正な圧縮の本文や上限を超える展開は、成功として表示しない。 pyfltr: allow-comment"""
    monkeypatch.setenv("HOME", str(tmp_path))
    helper = _load_remote_helper()
    path = _write(tmp_path / ".claude/projects/repo/s.jsonl", [{"type": "user", "message": {"content": "やあ"}}])

    async def runner(_host: str, _op: str, args: list[str]) -> str:
        payload = helper._read_payload(args[0])
        data = base64.b64decode(payload.pop("data"))
        return json.dumps(payload | broken(data))

    context = sessions.create_context(
        hostname="local",
        claude_home=tmp_path / ".claude",
        codex_home=tmp_path / "codex",
        remote_hosts=["remote"],
        ssh_runner=runner,
    )
    with pytest.raises(ValueError, match="リモートの記録本文"):
        await sessions.session_detail(context, "claude", "remote", str(path))
