import pathlib

import pytest

from agent_toolkit._atk import serve_config as config
from agent_toolkit._atk import service_versions as versions
from agent_toolkit._atk.serve import app as serve_app
from agent_toolkit._atk.serve import state
from agent_toolkit._common import state_paths


def _create(root: pathlib.Path, *, encrypted: bool):
    return serve_app.create_app(
        root, config.ServeConfig("127.0.0.1", 28766, encrypted_transport=encrypted), state.ServeState(root)
    )


def test_secret_key_is_created_once_and_shared_by_both_modes(tmp_path: pathlib.Path) -> None:
    path = state_paths.state_dir() / "serve" / "secret_key"
    assert serve_app.secret_key_path() == path
    assert not path.exists()
    disabled = _create(tmp_path, encrypted=False)
    assert path.read_bytes() == disabled.secret_key
    assert len(disabled.secret_key) >= 32
    assert _create(tmp_path, encrypted=True).secret_key == disabled.secret_key
    assert _create(tmp_path, encrypted=False).secret_key == disabled.secret_key


@pytest.mark.asyncio
@pytest.mark.parametrize("encrypted", [True, False])
async def test_plain_requests_are_refused_only_when_encrypted(tmp_path: pathlib.Path, encrypted: bool) -> None:
    app = _create(tmp_path, encrypted=encrypted)
    client = app.test_client()
    response = await client.get("/api/repos")
    assert (response.status_code == 403) is encrypted
    identity = await client.get(versions.IDENTITY_PATH)
    assert identity.status_code != 403
    worker = await client.get("/__transport/sw.js")
    text = await worker.get_data(as_text=True)
    assert ("'push'" in text) is encrypted
    assert ("await self.registration.unregister();" in text) is not encrypted
