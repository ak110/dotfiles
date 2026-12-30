import base64
import hashlib
import pathlib
import shutil
from collections.abc import Iterator

import pytest
import quart

from agent_toolkit._atk import secret_values, wi_save
from agent_toolkit._atk import serve_config as config
from agent_toolkit._atk.serve import app as serve_app
from agent_toolkit._atk.serve import state, wi_operations, wi_routes
from agent_toolkit._atk.wi import attachments, uwi_thread
from agent_toolkit._atk.wi.mutations import targets
from agent_toolkit._testing import git_repository as git
from agent_toolkit._testing.serve_support import _write_detail_entry
from agent_toolkit._testing.wi_entry_files import write_awi

_NAME = "20261220-010203-001.md"
_STEM = _NAME.removesuffix(".md")
_MIB = 1024 * 1024


@pytest.mark.asyncio
async def test_serve_attachment_dispositions(tmp_path: pathlib.Path) -> None:
    _write_detail_entry(tmp_path, "---\nstate: inbox\ntype: awi\n---\n\nattachment:pixel.png attachment:log.svg\n")
    folder = tmp_path / "attachments/entry"
    folder.mkdir(parents=True)
    pixel = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4//8/AAX+Av4N70a4AAAAAElFTkSuQmCC")
    (folder / "pixel.png").write_bytes(pixel)
    (folder / "log.svg").write_bytes(b"<svg xmlns='http://www.w3.org/2000/svg'/>")
    client = serve_app.create_app(tmp_path, config.ServeConfig("127.0.0.1", 28766), state.ServeState(tmp_path)).test_client()

    detail = await client.get("/api/entries/entry.md")
    assert (await detail.get_json())["entry"]["attachments"] == [
        {
            "name": "log.svg",
            "image": False,
            "size": 41,
            "sha256": hashlib.sha256((folder / "log.svg").read_bytes()).hexdigest(),
        },
        {"name": "pixel.png", "image": True, "size": 69, "sha256": hashlib.sha256(pixel).hexdigest()},
    ]
    image = await client.get("/api/wi-attachments/entry.md/pixel.png")
    assert image.headers["Content-Disposition"] == 'inline; filename="pixel.png"'
    assert image.headers["Content-Type"] == "image/png"
    assert await image.get_data() == pixel
    log = await client.get("/api/wi-attachments/entry.md/log.svg")
    assert log.headers["X-Content-Type-Options"] == "nosniff"
    assert log.headers["Content-Disposition"] == 'attachment; filename="log.svg"'
    assert (await client.get("/api/wi-attachments/missing.md/pixel.png")).status_code == 404


@pytest.mark.asyncio
async def test_markdown_attachment_is_rendered_for_reading_and_saved_as_written(tmp_path: pathlib.Path) -> None:
    _write_detail_entry(tmp_path, "---\nstate: inbox\ntype: awi\n---\n\nattachment:notes.md\n")
    folder = tmp_path / "attachments/entry"
    folder.mkdir(parents=True)
    source = "\ufeff---\r\nname: 例\r\n---\r\n\r\n# 見出し\r\n\r\n<script>alert(1)</script>\r\n".encode() + b"\xff\n"
    (folder / "notes.md").write_bytes(source)
    client = serve_app.create_app(tmp_path, config.ServeConfig("127.0.0.1", 28766), state.ServeState(tmp_path)).test_client()

    shown = await client.get("/api/wi-attachments/entry.md/notes.md?view=html")
    page = await shown.get_data(as_text=True)
    assert shown.headers["Content-Type"] == "text/html; charset=utf-8"
    assert "<th>name</th><td>例</td>" in page
    assert "<h1>見出し</h1>" in page
    assert "&lt;script&gt;" in page and "<script>" not in page
    assert "\ufffd" in page
    assert await (await client.get("/api/wi-attachments/entry.md/notes.md")).get_data() == source
    assert (await client.get("/api/wi-attachments/entry.md/missing.md?view=html")).status_code == 404


@pytest.mark.parametrize("step", ["_items", "paths"])
@pytest.mark.asyncio
async def test_attachment_removed_while_reading_does_not_hide_the_entry(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    _write_detail_entry(tmp_path, "---\nstate: inbox\ntype: awi\n---\n\n本文\n")
    folder = tmp_path / "attachments/entry"
    folder.mkdir(parents=True)
    for name in ("gone.txt", "kept.txt"):
        (folder / name).write_bytes(b"data")
    listed = getattr(attachments, step)

    def remove_after_listing(private_notes: pathlib.Path, filename: str) -> list[pathlib.Path]:
        found = listed(private_notes, filename)
        (folder / "gone.txt").unlink(missing_ok=True)
        return found

    monkeypatch.setattr(attachments, step, remove_after_listing)
    client = serve_app.create_app(tmp_path, config.ServeConfig("127.0.0.1", 28766), state.ServeState(tmp_path)).test_client()
    detail = await client.get("/api/entries/entry.md")
    assert detail.status_code == 200
    assert [item["name"] for item in (await detail.get_json())["entry"]["attachments"]] == ["kept.txt"]


def _item(name: str, data: bytes) -> dict[str, str]:
    return {"name": name, "data": base64.b64encode(data).decode()}


def _repository(tmp_path: pathlib.Path) -> tuple[pathlib.Path, quart.Quart, str]:
    notes = git.init_repository(tmp_path / "notes", initial_branch="main")
    entry = write_awi(notes, _NAME)
    folder = notes / "attachments" / _STEM
    folder.mkdir(parents=True)
    (folder / "old.txt").write_bytes(b"old")
    git.commit_all(notes, "初期状態")
    app = serve_app.create_app(notes, config.ServeConfig("127.0.0.1", 28766), state.ServeState(notes))
    return notes, app, entry.read_text(encoding="utf-8")


def _snapshot(notes: pathlib.Path) -> tuple[str, str, dict[str, bytes]]:
    files = {
        str(path.relative_to(notes)): path.read_bytes()
        for path in notes.rglob("*")
        if path.is_file() and ".git" not in path.parts
    }
    return git.git_output(notes, "rev-parse", "HEAD"), git.git_output(notes, "status", "--porcelain"), files


@pytest.mark.asyncio
async def test_creation_and_edit_save_body_and_attachments_in_one_commit(tmp_path: pathlib.Path) -> None:
    notes, app, content = _repository(tmp_path)
    client = app.test_client()
    created = await client.post(
        "/api/entries",
        json={
            "type": "awi",
            "messages": ["画面の不具合 attachment:shot.bin"],
            "target_repo": "github.com/example/repo",
            "attachments": [_item("shot.bin", b"shot")],
        },
    )
    assert created.status_code == 201, await created.get_json()
    name = (await created.get_json())["filenames"][0]
    assert git.git_output(notes, "rev-list", "--count", "HEAD") == "2"
    assert sorted(git.git_output(notes, "show", "--name-only", "--format=", "HEAD").splitlines()) == [
        f"{name[:4]}/{name[4:6]}/{name}",
        f"attachments/{name.removesuffix('.md')}/shot.bin",
    ]

    old = (await (await client.get(f"/api/entries/{_NAME}")).get_json())["entry"]["attachments"][0]
    edited = await client.put(
        f"/api/entries/{_NAME}",
        json={
            "content": content + "\n追記 attachment:new.txt\n",
            "expected_content": content,
            "attachments": [_item("new.txt", b"BOUNDARY_TOKENS = 385_000\nGH_TOKEN=k7Qzk7Qzk7Qzk7Qzk7Qz\n")],
            "removed_attachments": {"old.txt": old["sha256"]},
        },
    )
    assert await edited.get_json() == {
        "changed": True,
        "masked_attachments": ["new.txt"],
        "added_hashes": {"new.txt": hashlib.sha256(attachments.read_attachment(notes, _NAME, "new.txt")[0]).hexdigest()},
    }
    assert "GH_TOKEN=[伏せた秘匿値: " in attachments.read_attachment(notes, _NAME, "new.txt")[0].decode()
    assert git.git_output(notes, "rev-list", "--count", "HEAD") == "3"
    assert git.git_output(notes, "status", "--porcelain") == ""
    assert [path.name for path in attachments.paths(notes, _NAME)] == ["new.txt"]

    detail = (await (await client.get(f"/api/entries/{_NAME}")).get_json())["entry"]
    latest = detail["content"]
    detached = await client.put(
        f"/api/entries/{_NAME}",
        json={
            "content": latest,
            "expected_content": latest,
            "removed_attachments": {"new.txt": detail["attachments"][0]["sha256"]},
        },
    )
    assert await detached.get_json() == {"changed": True}
    assert attachments.paths(notes, _NAME) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("items", "removed", "expected", "status", "reason"),
    [
        ([("ok.txt", b"ok"), ("big.bin", b"x" * (5 * _MIB + 1))], [], True, 400, "big.binを添付できない"),
        ([("log.bin", b"\0password=k7Qzk7Qzk7Qzk7Qzk7Qz\0")], ["old.txt"], True, 400, "秘匿値が含まれ、伏せられない: log.bin"),
        ([("old.txt", b"same")], [], True, 400, "同名の添付がある: old.txt"),
        ([("../x", b"x")], [], True, 400, "添付名に使用できない名前"),
        ([("ok.txt", b"ok")], ["missing.txt"], True, 400, "添付が見つからない: missing.txt"),
        ([("ok.txt", b"ok")], ["old.txt"], False, 409, "編集中に他プロセスが対象を変更しました"),
    ],
    ids=["file-limit", "secret", "duplicate", "name", "missing", "conflict"],
)
async def test_rejected_edit_keeps_body_and_attachments(
    tmp_path: pathlib.Path, items: list[tuple[str, bytes]], removed: list[str], expected: bool, status: int, reason: str
) -> None:
    notes, app, content = _repository(tmp_path)
    before = _snapshot(notes)
    response = await app.test_client().put(
        f"/api/entries/{_NAME}",
        json={
            "content": content + "\n追記\n",
            "expected_content": content if expected else content + "別の内容",
            "attachments": [_item(*item) for item in items],
            **({"removed_attachments": dict.fromkeys(removed, hashlib.sha256(b"old").hexdigest())} if removed else {}),
        },
    )
    payload = await response.get_json()
    assert response.status_code == status, payload
    assert reason in payload["error"]
    assert "迂回せず" not in payload["error"] and "うっかり防止" not in payload["error"]
    assert status == 409 or payload["next_action"]
    assert _snapshot(notes) == before


@pytest.mark.asyncio
async def test_edit_over_the_item_limit_counts_saved_attachments(tmp_path: pathlib.Path) -> None:
    notes, app, content = _repository(tmp_path)
    with (notes / "attachments" / _STEM / "old.txt").open("r+b") as file:
        file.truncate(20 * _MIB - 1)
    before = _snapshot(notes)
    body = {"content": content + "追記\n", "expected_content": content, "attachments": [_item("new.bin", b"xx")]}
    response = await app.test_client().put(f"/api/entries/{_NAME}", json=body)
    assert response.status_code == 400
    assert "1件のWIの合計" in (await response.get_json())["error"]
    assert _snapshot(notes) == before


@pytest.mark.asyncio
async def test_failed_writes_leave_neither_body_nor_attachments(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    notes, app, content = _repository(tmp_path)
    before = _snapshot(notes)
    client = app.test_client()
    create = {"type": "awi", "messages": ["本文"], "target_repo": "github.com/example/repo"}
    rejected = await client.post(
        "/api/entries", json={**create, "attachments": [_item("log.bin", b"\0password=k7Qzk7Qzk7Qzk7Qzk7Qz\0")]}
    )
    assert rejected.status_code == 400
    assert _snapshot(notes) == before

    write = wi_save.write

    def fail(path: pathlib.Path, content: bytes | str, *, exclusive: bool = False) -> None:
        if path.suffix == ".md":
            raise OSError("書き込みの失敗")
        write(path, content, exclusive=exclusive)

    monkeypatch.setattr(wi_save, "write", fail)
    item = {"attachments": [_item("ok.txt", b"ok")]}
    assert (await client.post("/api/entries", json={**create, **item})).status_code == 500
    edit = {
        "content": content + "追記\n",
        "expected_content": content,
        "removed_attachments": {"old.txt": hashlib.sha256(b"old").hexdigest()},
        **item,
    }
    assert (await client.put(f"/api/entries/{_NAME}", json=edit)).status_code == 500
    assert _snapshot(notes) == before


@pytest.mark.asyncio
async def test_batch_rejects_attachments(tmp_path: pathlib.Path) -> None:
    notes, app, content = _repository(tmp_path)
    before = _snapshot(notes)
    show = f"### 20261220-010203-009.md [inbox]\n{content}"
    response = await app.test_client().post(
        "/api/entries",
        json={"type": "awi", "messages": [show], "raw_text": show, "attachments": [_item("a.txt", b"a")]},
    )
    assert response.status_code == 400
    assert _snapshot(notes) == before


@pytest.mark.asyncio
async def test_only_attachment_routes_accept_an_item_sized_body(tmp_path: pathlib.Path) -> None:
    _notes, app, content = _repository(tmp_path)
    client = app.test_client()
    item = {"name": "../x", "data": "A" * (20 * _MIB * 4 // 3 // 4 * 4)}
    create = {"type": "awi", "messages": ["本文"], "target_repo": "github.com/example/repo", "attachments": [item]}
    for response in (
        await client.post("/api/entries", json=create),
        await client.put(f"/api/entries/{_NAME}", json={"content": content, "attachments": [item]}),
    ):
        assert response.status_code == 400
        assert "添付名に使用できない名前" in (await response.get_json())["error"]
    assert (await client.post("/api/entries/batch", json={"text": "x" * (17 * _MIB)})).status_code == 413


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/api/entries", "/api/entries/batch"])
async def test_oversized_body_is_refused_without_an_internal_error(
    tmp_path: pathlib.Path, caplog: pytest.LogCaptureFixture, path: str
) -> None:
    _notes, app, _content = _repository(tmp_path)
    headers = {"Content-Type": "application/json", "Content-Length": str(1 << 40)}
    response = await app.test_client().post(path, data=b"{}", headers=headers)
    assert response.status_code == 413
    assert not [record for record in caplog.records if record.exc_info]


@pytest.mark.asyncio
async def test_answer_posts_and_edits_keep_attachments_in_the_same_commit(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    notes, app, _content = _repository(tmp_path)
    entry = notes / "2026" / "12" / _NAME
    header = "---\nstate: inbox\ntype: uwi\ntarget_repo: github.com/example/repo\nquestion_type: report\n---\n"
    entry.write_text(header + uwi_thread.new_report_thread("# 報告: 並び順\n\n本文").render(), encoding="utf-8")
    git.commit_all(notes, "UWI")
    client = app.test_client()

    async def answer(text: str, **fields: object) -> quart.Response:
        payload = {"filename": _NAME, "answer": text, "expected_content": entry.read_text(encoding="utf-8"), **fields}
        return await client.post("/api/entries/answer", json=payload)

    def bodies() -> list[str]:
        posts = uwi_thread.parse(uwi_thread.body_of(entry.read_text(encoding="utf-8"))).posts
        return [post.body for post in posts if post.is_user]

    def names() -> list[str]:
        return [path.name for path in attachments.paths(notes, _NAME)]

    first = await answer("1件目 attachment:a.txt", edit_latest=False, attachments=[_item("a.txt", b"a")])
    assert first.status_code == 200, await first.get_data()
    assert (await answer("2件目 attachment:b.txt", edit_latest=False, attachments=[_item("b.txt", b"b")])).status_code == 200
    assert bodies() == ["1件目 attachment:a.txt", "2件目 attachment:b.txt"]
    assert names() == ["a.txt", "b.txt", "old.txt"]
    assert git.git_output(notes, "status", "--porcelain") == ""

    before = _snapshot(notes)
    assert (await answer("3件目", edit_latest=False, attachments=[_item("a.txt", b"x")])).status_code == 400
    assert (await answer("3件目", edit_latest="no")).status_code == 400
    assert _snapshot(notes) == before

    assert (await answer("2件目 attachment:b.txt", edit_latest=True, attachments=[_item("c.txt", b"c")])).status_code == 200
    assert names() == ["a.txt", "b.txt", "c.txt", "old.txt"]
    detail = (await (await client.get(f"/api/entries/{_NAME}")).get_json())["entry"]
    removed = {item["name"]: item["sha256"] for item in detail["attachments"] if item["name"] in {"b.txt", "c.txt"}}
    (notes / "attachments" / _STEM / "c.txt").write_bytes(b"x")
    git.commit_all(notes, "差し替え")
    before = _snapshot(notes)
    for text in ("訂正", ""):
        assert (await answer(text, removed_attachments=removed)).status_code == 409
        assert _snapshot(notes) == before
    removed["c.txt"] = hashlib.sha256(b"x").hexdigest()
    assert (await answer("", removed_attachments=removed)).status_code == 200
    assert bodies() == ["1件目 attachment:a.txt"]
    assert names() == ["a.txt", "old.txt"]
    assert git.git_output(notes, "status", "--porcelain") == ""

    read = wi_routes._detail_with_attachments

    def another_reply(ops: wi_operations.Operations, state_name: str, filename: str) -> wi_routes._DetailWithAttachments:
        monkeypatch.setattr(wi_routes, "_detail_with_attachments", read)
        ops.answer_uwi(filename, "別の回答", entry.read_text(encoding="utf-8"), state_name, edit_latest=False)
        return read(ops, state_name, filename)

    monkeypatch.setattr(wi_routes, "_detail_with_attachments", another_reply)
    response = await answer("修正 attachment:a.txt", edit_latest=True)
    saved = await response.get_json()
    assert bodies() == ["修正 attachment:a.txt", "別の回答"]
    assert saved["saved_post_id"] == saved["entry"]["posts"][-2]["id"]

    monkeypatch.setenv("GIT_AUTHOR_NAME", "")
    response = await answer("コミットできない修正", edit_latest=True)
    refused = await response.get_json()
    assert (response.status_code, refused["code"]) == (500, "sync_incomplete")
    posts = uwi_thread.parse(uwi_thread.body_of(entry.read_text(encoding="utf-8"))).posts
    assert (posts[-1].body, posts[-1].id) == ("コミットできない修正", refused["saved_post_id"])


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["entry", "folder"])
async def test_saved_answer_succeeds_while_its_files_are_briefly_missing(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    notes, app, _content = _repository(tmp_path)
    entry = notes / "2026" / "12" / _NAME
    header = "---\nstate: inbox\ntype: uwi\ntarget_repo: github.com/example/repo\nquestion_type: report\n---\n"
    entry.write_text(header + uwi_thread.new_report_thread("# 報告: 並び順\n\n本文").render(), encoding="utf-8")
    git.commit_all(notes, "UWI")
    folder = notes / "attachments" / _STEM
    detail = wi_operations.Operations.detail
    iterdir = pathlib.Path.iterdir

    def lose_entry(ops: wi_operations.Operations, state_name: str, filename: str) -> wi_operations.Detail:
        entry.unlink()
        return detail(ops, state_name, filename)

    def lose_folder(path: pathlib.Path) -> Iterator[pathlib.Path]:
        if path == folder:
            shutil.rmtree(folder)
        return iterdir(path)

    if missing == "entry":
        monkeypatch.setattr(wi_operations.Operations, "detail", lose_entry)
    else:
        monkeypatch.setattr(pathlib.Path, "iterdir", lose_folder)
    response = await app.test_client().post("/api/entries/answer", json={"filename": _NAME, "answer": "保存する回答"})
    saved = await response.get_json()
    assert response.status_code == 200, saved
    assert saved["entry"]["posts"][-1]["body"] == "保存する回答"
    assert "保存する回答" in git.git_output(notes, "show", f"HEAD:2026/12/{_NAME}")


@pytest.mark.asyncio
async def test_edit_rejects_replaced_or_unverified_removal(tmp_path: pathlib.Path) -> None:
    notes, app, content = _repository(tmp_path)
    client = app.test_client()
    url = f"/api/entries/{_NAME}"
    old = (await (await client.get(url)).get_json())["entry"]["attachments"][0]
    (notes / "attachments" / _STEM / "old.txt").write_bytes(b"new")
    git.commit_all(notes, "差し替え")
    before = _snapshot(notes)
    body = {"expected_content": content, "content": content + "追記\n", "attachments": [_item("new.txt", b"x")]}
    for removed, status in ((["old.txt"], 400), ({"old.txt": None}, 400), ({"old.txt": old["sha256"]}, 409)):
        response = await client.put(url, json={**body, "removed_attachments": removed})
        assert response.status_code == status, await response.get_json()
        assert _snapshot(notes) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("added", ["old.txt", "new.txt"])
async def test_replacement_while_preparing_an_upload_keeps_the_external_edit(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, added: str
) -> None:
    notes, app, content = _repository(tmp_path)
    client = app.test_client()
    url = f"/api/entries/{_NAME}"
    old = (await (await client.get(url)).get_json())["entry"]["attachments"][0]
    path = notes / "attachments" / _STEM / "old.txt"
    mask = attachments.mask

    def replace(data: bytes, catalog: secret_values.Catalog) -> bytes:
        if data == b"mine":
            path.write_bytes(b"new")
        return mask(data, catalog)

    monkeypatch.setattr(attachments, "mask", replace)
    before = _snapshot(notes)
    response = await client.put(
        url,
        json={
            "expected_content": content,
            "content": content + "追記\n",
            "attachments": [_item(added, b"mine")],
            "removed_attachments": {"old.txt": old["sha256"]},
        },
    )
    assert response.status_code == 409, await response.get_json()
    head, _, files = _snapshot(notes)
    assert head == before[0]
    assert files == {**before[2], str(path.relative_to(notes)): b"new"}
    assert git.git_output(notes, "diff", "--cached", "--name-only") == ""
    latest = (await (await client.get(url)).get_json())["entry"]["attachments"][0]
    retry = {"expected_content": content, "content": content, "removed_attachments": {"old.txt": latest["sha256"]}}
    assert (await client.put(url, json=retry)).status_code == 200
    assert not path.exists()


@pytest.mark.asyncio
async def test_old_format_answer_rejects_attachments_without_writing(tmp_path: pathlib.Path) -> None:
    notes, app, _content = _repository(tmp_path)
    entry = notes / "2026" / "12" / _NAME
    header = "---\nstate: inbox\ntype: uwi\ntarget_repo: github.com/example/repo\n---\n"
    marker = "<!-- ユーザーはこの行以降に回答を追記する -->"
    entry.write_text(f"{header}\n## 質問\n\n問い\n\n## 回答\n\n{marker}\n", encoding="utf-8")
    git.commit_all(notes, "UWI")
    before = _snapshot(notes)
    response = await app.test_client().post(
        "/api/entries/answer", json={"filename": _NAME, "answer": "はい", "attachments": [_item("a.txt", b"a")]}
    )
    assert response.status_code == 400
    assert "以前の形式" in (await response.get_json())["error"]
    assert _snapshot(notes) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["add", "commit"])
async def test_retry_saved_attachments(tmp_path: pathlib.Path, operation: str) -> None:
    notes, app, content = _repository(tmp_path)
    remote = git.init_bare_repository(tmp_path / "remote.git")
    git.run_git(notes, "remote", "add", "origin", str(remote))
    git.run_git(notes, "push", "-u", "origin", "main")
    if operation == "add":
        refusal = notes / ".git/info/exclude"
        refusal.write_text("new.txt\n", encoding="utf-8")
    else:
        refusal = notes / ".git/hooks/pre-commit"
        refusal.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        refusal.chmod(0o755)
    response = await app.test_client().put(
        f"/api/entries/{_NAME}",
        json={
            "content": content + "\n追記 attachment:new.txt\n",
            "expected_content": content,
            "attachments": [_item("new.txt", b"new")],
        },
    )
    assert response.status_code == 500
    assert (await response.get_json())["code"] == "sync_incomplete"
    wi_save.recover_if_pending(notes)
    refusal.unlink()
    targets.cmd_commit(notes)
    assert "追記" in git.git_output(remote, "show", f"main:2026/12/{_NAME}")
    assert git.git_output(remote, "show", f"main:attachments/{_STEM}/new.txt") == "new"
