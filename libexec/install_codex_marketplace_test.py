import io
import json
from typing import Any, Self

import pytest

from libexec import install_codex_marketplace as subject


class _AppServer:
    def __init__(self, settings: dict[str, Any]) -> None:
        version = "sha256:user-layer"
        user = {
            "name": {"type": "user", "profile": None},
            "version": version,
            "config": {"marketplaces": {subject.NAME: settings}},
        }
        messages = (
            {"id": 0, "result": {}},
            {"id": 1, "result": {"layers": [user]}},
            {"id": 2, "result": {"status": "ok"}},
        )
        self.stdout = io.StringIO("".join(json.dumps(message) + "\n" for message in messages))
        self.stdin = io.StringIO()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_args: Any) -> None:
        pass

    def poll(self) -> int:
        return 0


@pytest.mark.parametrize(
    ("addition", "writes", "exit_code"),
    [
        (None, True, 0),
        (("sparse_paths", subject.SPARSE_PATHS), False, 0),
        (("source", "https://github.com/example/custom.git"), False, 1),
        (("ref", "custom"), False, 1),
    ],
)
def test_migration_changes_only_the_owned_git_catalog(
    addition: tuple[str, Any] | None, writes: bool, exit_code: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    source: dict[str, Any] = {"source_type": "git", "source": subject.OFFICIAL_URL}
    if addition is not None:
        source[addition[0]] = addition[1]
    app = _AppServer(source)
    monkeypatch.setattr(subject.subprocess, "Popen", lambda *_args, **_kwargs: app)

    assert subject.main() == exit_code

    requests = [json.loads(line) for line in app.stdin.getvalue().splitlines()]
    names = ["initialize", "initialized", "config/read"]
    assert [request["method"] for request in requests] == names + (["config/value/write"] if writes else [])
    if writes:
        assert requests[-1]["params"] == {
            "keyPath": f"marketplaces.{subject.NAME}.sparse_paths",
            "value": subject.SPARSE_PATHS,
            "mergeStrategy": "upsert",
            "expectedVersion": "sha256:user-layer",
        }
