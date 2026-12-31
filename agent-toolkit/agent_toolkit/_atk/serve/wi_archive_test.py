import dataclasses
import hashlib
import pathlib

import pytest

from agent_toolkit._atk import serve_config as config
from agent_toolkit._atk.serve import app as serve_app
from agent_toolkit._atk.serve import state, wi_operations, wi_routes
from agent_toolkit._atk.wi import archive, attachments, layout
from agent_toolkit._common import wi_archive
from agent_toolkit._testing.git_repository import commit_all, git_output, init_repository, run_git


@pytest.mark.asyncio
async def test_archived_entries_from_synced_repository(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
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
    find = layout.unique_dated_entry_path
    (root / relative).parent.mkdir(parents=True, exist_ok=True)
    (root / relative).write_text(text, encoding="utf-8")

    def archived(notes: pathlib.Path, filename: str) -> pathlib.Path | None:
        path = find(notes, filename)
        if filename == name:
            assert path is not None
            path.unlink()
        return path

    monkeypatch.setattr(layout, "unique_dated_entry_path", archived)
    origins = await (await client.get(f"/api/wi-origins?parent={name}&parent={other}")).get_json()
    assert origins["missing"] == [other]
    assert origins["incomplete"]
    assert [item["filename"] for item in origins["sections"]] == [name]
    assert "過去の項目" in origins["sections"][0]["html"]
    assert origins["sections"][0]["attachments"] == [{"name": "log.txt", "image": False}]


@pytest.mark.asyncio
async def test_origin_without_awi_and_missing_parent(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    awi, question, broken, absent = (f"20250101-123456-00{i}.md" for i in range(1, 5))
    (tmp_path / "2025/01").mkdir(parents=True)
    (tmp_path / "2025/01" / question).write_text("---\ntype: uwi\nstate: hold\n---\n質問", encoding="utf-8")
    (tmp_path / "2025/01" / awi).write_text("---\ntype: awi\nstate: inbox\n---\n依頼 attachment:a.txt", encoding="utf-8")
    (tmp_path / "2025/01" / broken).write_bytes(b"\xff")
    client = serve_app.create_app(tmp_path, config.ServeConfig("127.0.0.1", 28766), state.ServeState(tmp_path)).test_client()
    empty = await (await client.get(f"/api/wi-origins?parent={question}")).get_json()
    assert empty == {"sections": [], "incomplete": False, "missing": []}

    attachment = tmp_path / "attachments" / awi[:-3] / "a.txt"
    attachment.parent.mkdir(parents=True)
    attachment.write_bytes(b"test")
    paths = attachments.paths

    def removed(notes: pathlib.Path, name: str) -> list[pathlib.Path]:
        result = paths(notes, name)
        attachment.unlink()
        return result

    monkeypatch.setattr(attachments, "paths", removed)
    response = await client.get(f"/api/wi-origins?parent={question}&parent={awi}&parent={broken}&parent={absent}")
    result = await response.get_json()
    assert result["incomplete"]
    assert result["missing"] == [broken, absent]
    assert [item["filename"] for item in result["sections"]] == [awi]
    assert "依頼" in result["sections"][0]["html"]
    assert not result["sections"][0]["attachments"]


@pytest.mark.asyncio
async def test_origin_ignores_quotation_heading_after_append_section(tmp_path: pathlib.Path) -> None:
    initial_awi, refined_awi = "20250101-123456-001.md", "20250101-123456-002.md"
    (tmp_path / "2025/01").mkdir(parents=True)
    (tmp_path / "2025/01" / initial_awi).write_text(
        "---\ntype: awi\nstate: inbox\n---\n\n最初の発話\n\n## 追記: 方針改訂\n\n追記本文\n\n"
        "## ユーザー発言の逐語引用\n\n後日の回答\n",
        encoding="utf-8",
    )
    (tmp_path / "2025/01" / refined_awi).write_text(
        "---\ntype: awi\nstate: inbox\n---\n\n要約\n\n## ユーザー発言の逐語引用\n\n> 詳細化前の発話\n\n"
        "## 追記: 補足\n\n## ユーザー発言の逐語引用\n\n追記の発話\n",
        encoding="utf-8",
    )
    client = serve_app.create_app(tmp_path, config.ServeConfig("127.0.0.1", 28767), state.ServeState(tmp_path)).test_client()
    result = await (await client.get(f"/api/wi-origins?parent={initial_awi}&parent={refined_awi}")).get_json()
    sections = {item["filename"]: item["html"] for item in result["sections"]}
    assert "最初の発話" in sections[initial_awi] and "後日の回答" not in sections[initial_awi]
    assert "詳細化前の発話" in sections[refined_awi] and "追記の発話" not in sections[refined_awi]


@pytest.mark.asyncio
async def test_entry_page_reads_only_its_archived_bodies(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = "github.com/example/repo"
    awi, uwi = {"type": "awi", "target_repo": repo}, {"type": "uwi", "target_repo": repo}
    report = {**uwi, "question_type": "report"}
    kinds = [(awi, False), (uwi, True), (awi, False), (uwi, False), (report, False), (awi, False), (uwi, True)]
    texts, metadata = {}, {}
    for index, (fields, answered) in enumerate(kinds):
        name = f"20250101-123456-00{index}.md"
        metadata[name] = {**fields, "state": "rejected" if index == 5 else "adopted"}
        header = "".join(f"{key}: {value}\n" for key, value in metadata[name].items())
        texts[name] = f"---\n{header}---\n\n## 質問\n\n項目{index}\n\n## 回答\n\n{'済み' if answered else ''}\n"
    notes = init_repository(tmp_path / "notes", files={f"2025/01/{name}": text for name, text in texts.items()})
    commit = commit_all(notes, "完了")
    records = {
        name: wi_archive.Record(
            path := f"2025/01/{name}",
            commit,
            git_output(notes, "rev-parse", f"HEAD:{path}"),
            metadata[name],
            answered,
            None,
            "Git",
        )
        for (name, (_fields, answered)) in zip(texts, kinds, strict=True)
    }
    for name in texts:
        (notes / "2025/01" / name).unlink()
    live = notes / "2025/01/20250131-000000-001.md"
    live.write_text(f"---\nstate: inbox\ntype: awi\ntarget_repo: {repo}\n---\n\n未着手\n", encoding="utf-8")
    ledger = wi_archive.ledger_path(notes, "202501")
    ledger.parent.mkdir()
    ledger.write_bytes(wi_archive.encode(records))
    client = serve_app.create_app(notes, config.ServeConfig("127.0.0.1", 28766), state.ServeState(notes)).test_client()
    monkeypatch.setattr(wi_routes, "_ENTRY_PAGE_SIZE", 2)
    read: list[str] = []
    bodies = archive.bodies

    def counted(notes: pathlib.Path, items: dict[str, wi_archive.Record]) -> dict[str, str]:
        read.extend(items)
        return bodies(notes, items)

    monkeypatch.setattr(archive, "bodies", counted)
    for query, total in (
        ({"status": "all"}, 8),
        ({"status": "adopted"}, 6),
        ({"status": "all", "answered": "yes"}, 2),
        ({"status": "all", "answered": "no"}, 1),
        ({"status": "all", "q": "項目2"}, 1),
    ):
        everything = (await (await client.get("/api/entries", query_string=query)).get_json())["entries"]
        assert len(everything) == total
        for page in range(1, (total + 1) // 2 + 1):
            read.clear()
            shown = await (await client.get("/api/entries", query_string={**query, "page": page})).get_json()
            assert shown["entries"] == everything[(page - 1) * 2 : page * 2]
            assert shown["pagination"]["total_count"] == total
            assert shown["state_counts"]["unstarted"] == (query == {"status": "all"})
            if "q" not in query:
                reports = {name for name, item in metadata.items() if "answered" in query and "question_type" in item}
                assert set(read) == {row["filename"] for row in shown["entries"] if row["filename"] in texts} | reports


def test_archive_ledger_is_parsed_again_only_after_a_change(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    metadata = {"state": "adopted", "type": "awi", "target_repo": "example/repo"}
    names = [f"20250101-123456-00{index}.md" for index in range(2)]
    items = {name: wi_archive.Record(f"2025/01/{name}", "0" * 40, "1" * 40, metadata, False, None, "Git") for name in names}
    ledger = wi_archive.ledger_path(tmp_path, "202501")
    ledger.parent.mkdir()
    ledger.write_bytes(wi_archive.encode({names[0]: items[names[0]]}))
    monkeypatch.setattr(wi_archive.file_times, "settled", lambda *_stamps, read_started_ns: True)
    parsed: list[str] = []
    decode = wi_archive.decode

    def counted(raw: bytes, month: str, wanted: set[str] | None = None) -> dict[str, wi_archive.Record]:
        parsed.append(month)
        return decode(raw, month, wanted)

    monkeypatch.setattr(wi_archive, "decode", counted)
    wi_archive.records(tmp_path).clear()
    assert list(wi_archive.records(tmp_path)) == names[:1]
    assert parsed == ["202501"]
    ledger.write_bytes(wi_archive.encode(items))
    assert list(wi_archive.records(tmp_path)) == names
    ledger.unlink()
    assert not wi_archive.records(tmp_path)
