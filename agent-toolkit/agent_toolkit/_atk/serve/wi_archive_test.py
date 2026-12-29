import dataclasses
import hashlib
import pathlib

import pytest

from agent_toolkit._atk import serve_config as config
from agent_toolkit._atk.serve import app as serve_app
from agent_toolkit._atk.serve import state, wi_operations
from agent_toolkit._common import wi_archive
from agent_toolkit._testing.git_repository import commit_all, git_output, init_repository, run_git


@pytest.mark.asyncio
async def test_archived_entries_from_synced_repository(tmp_path: pathlib.Path) -> None:
    name = "20250101-123456-001.md"
    relative = f"2025/01/{name}"
    repo = "github.com/example/repo"
    metadata = {"state": "adopted", "type": "awi", "target_repo": repo}
    text = f"---\nstate: adopted\ntype: awi\ntarget_repo: {repo}\n---\n\n過去の項目\n\n検索語 attachment:log.txt\n"
    notes = init_repository(tmp_path / "notes", files={relative: text, f"attachments/{name[:-3]}/log.txt": "log"})
    commit = commit_all(notes, "完了")
    record = wi_archive.Record(
        relative, commit, git_output(notes, "rev-parse", f"HEAD:{relative}"), metadata, False, None, "Git"
    )
    (notes / relative).unlink()
    ledger = wi_archive.ledger_path(notes, "202501")
    ledger.parent.mkdir()
    ledger.write_bytes(wi_archive.encode({name: record}))
    commit_all(notes, "退避")
    run_git(tmp_path, "clone", "notes", "client")
    root = tmp_path / "client"
    client = serve_app.create_app(root, config.ServeConfig("127.0.0.1", 28766), state.ServeState(root)).test_client()
    other = "20250101-123456-002.md"
    missing = dataclasses.replace(record, blob="0" * 40, path=f"2025/01/{other}", metadata={**metadata, "state": "rejected"})
    wi_archive.ledger_path(root, "202501").write_bytes(wi_archive.encode({name: record, other: missing}))

    operations = wi_operations.Operations(root)
    operations.warm_index()
    operations.preload_entry_texts()
    assert operations.entries_with_warnings({"status": "active"}) == ([], [])
    assert operations.entries_with_warnings({"period": "2w"}) == ([], [])
    assert operations.target_repos("all") == [repo]
    listing = await client.get("/api/entries", query_string={"status": "adopted", "q": "検索語"})
    rows = (await listing.get_json())["entries"]
    assert [(row["filename"], row["summary"]) for row in rows] == [(name, "過去の項目")]
    detail = (await (await client.get(f"/api/entries/{name}")).get_json())["entry"]
    assert detail["content"] == text
    assert detail["attachments"] == [
        {"name": "log.txt", "image": False, "size": 3, "sha256": hashlib.sha256(b"log").hexdigest()}
    ]
    assert await (await client.get(f"/api/wi-attachments/{name}/log.txt")).get_data() == b"log"
    failure = await client.get(f"/api/entries/{other}")
    assert failure.status_code == 500
    assert "git fetch" in (await failure.get_json())["next_action"]
    assert (await client.get("/api/entries/20250101-123456-003.md")).status_code == 404
    origins = await (await client.get(f"/api/wi-origins?parent={name}&parent={other}")).get_json()
    assert origins["incomplete"]
    assert [item["filename"] for item in origins["sections"]] == [name]
    assert "過去の項目" in origins["sections"][0]["html"]
    assert origins["sections"][0]["attachments"] == [{"name": "log.txt", "image": False}]
