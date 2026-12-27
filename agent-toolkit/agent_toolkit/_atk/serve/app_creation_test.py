import asyncio
import contextlib
import datetime
import pathlib
import subprocess
import threading
import typing

import filelock
import pytest

from agent_toolkit._atk import git_sync
from agent_toolkit._atk import serve_config as config
from agent_toolkit._atk.serve import app as serve_app
from agent_toolkit._atk.serve import state, wi_operations
from agent_toolkit._atk.wi import frontmatter
from agent_toolkit._atk.wi import repo as awi_repo
from agent_toolkit._atk.wi import sync as _wi_sync
from agent_toolkit._atk.wi.layout import entry_path
from agent_toolkit._testing.serve_app_support import (
    _SINGLE_SHOW_TEXT,
    _fixed_path,
    _patch_single_add_operations,
    _saved_files,
    _serve_app,
)
from agent_toolkit._testing.serve_support import _BATCH_TEXT, _patch_batch_repo_operations


@pytest.mark.asyncio
async def test_batch_invalid_date_is_correctable(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_batch_repo_operations(monkeypatch)
    client = _serve_app(tmp_path).test_client()
    invalid = "20260230-000000-001.md"
    text = _BATCH_TEXT + _BATCH_TEXT.replace("keep.md", invalid)
    response = await client.post("/api/entries/batch", json={"text": text})
    assert response.status_code == 400
    result = await response.get_json()
    assert invalid in result["error"] and result["next_action"]
    assert not _saved_files(tmp_path)
    corrected = text.replace(invalid, "20260228-000000-001.md")
    response = await client.post("/api/entries/batch", json={"text": corrected})
    assert response.status_code == 201
    assert len(_saved_files(tmp_path)) == 2


@pytest.mark.asyncio
async def test_batch_does_not_replay_after_incomplete_rollback(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_batch_repo_operations(monkeypatch)
    client = _serve_app(tmp_path).test_client()
    headers = {"X-Atk-Write-Id": "partial-batch"}
    text = _BATCH_TEXT + _BATCH_TEXT.replace("keep.md", "later.md")
    original_open, original_unlink = pathlib.Path.open, pathlib.Path.unlink

    def write(path, mode="r", *args, **kwargs):
        if path.name == "later.md" and mode == "xb":
            raise PermissionError
        return original_open(path, mode, *args, **kwargs)

    def unlink(path, *args, **kwargs):
        if path.name == "keep.md":
            raise PermissionError
        return original_unlink(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(pathlib.Path, "open", write)
        patch.setattr(pathlib.Path, "unlink", unlink)
        response = await client.post("/api/entries/batch", json={"text": text}, headers=headers)
    assert response.status_code == 403
    assert list(_saved_files(tmp_path)) == ["keep.md"]
    resent = await client.post("/api/entries/batch", json={"text": text}, headers=headers)
    assert resent.status_code == 403
    assert list(_saved_files(tmp_path)) == ["keep.md"]


@pytest.mark.asyncio
async def test_add_api_rejects_missing_type(tmp_path: pathlib.Path) -> None:
    app = serve_app.create_app(
        tmp_path,
        config.ServeConfig("127.0.0.1", 28766),
        state.ServeState(tmp_path),
    )
    response = await app.test_client().post(
        "/api/entries",
        json={"messages": ["x"], "target_repo": "example/repo"},
    )
    assert response.status_code == 400


@pytest.mark.asyncio
async def test_add_choice_requires_two_and_keeps_commas(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_wi_sync, "commit_and_push", lambda *_args, **_kwargs: None)
    client = _serve_app(tmp_path).test_client()
    payload = {
        "type": "uwi",
        "target_repo": "github.com/example/repo",
        "messages": ["どの案ですか？"],
        "question_type": "choice",
        "choices": ["A"],
    }
    rejected = await client.post("/api/entries", json=payload)
    assert rejected.status_code == 400
    assert "2つ以上" in (await rejected.get_json())["error"]
    assert not list(tmp_path.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))
    accepted = await client.post("/api/entries", json={**payload, "choices": ["A案（安い, 遅い）", "B"]})
    assert accepted.status_code == 201
    filename = (await accepted.get_json())["filenames"][0]
    detail = await (await client.get(f"/api/entries/inbox/{filename}")).get_json()
    assert detail["entry"]["choices"] == ["A案（安い, 遅い）", "B"]


@pytest.mark.parametrize(
    "payload",
    [
        {"messages": ["本文"], "target_repo": "~no-such-user-for-test/repo"},
        {"messages": ["---\ntarget_repo: ~no-such-user-for-test/repo\n---\n\n本文"]},
    ],
    ids=["field", "frontmatter"],
)
@pytest.mark.asyncio
async def test_add_refuses_unknown_user_home_with_next_action(tmp_path: pathlib.Path, payload: dict[str, typing.Any]) -> None:
    response = await _serve_app(tmp_path).test_client().post("/api/entries", json={"type": "awi", **payload})

    assert response.status_code == 400
    result = await response.get_json()
    assert "~no-such-user-for-test/repo" in result["error"] and result["next_action"]


@pytest.mark.asyncio
async def test_add_replaces_half_of_a_cut_emoji(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_wi_sync, "commit_and_push", lambda *_args, **_kwargs: None)
    client = _serve_app(tmp_path).test_client()

    response = await client.post(
        "/api/entries",
        json={"type": "awi", "messages": ["切れた\ud83d 残った😀"], "target_repo": "github.com/example/repo"},
    )

    assert response.status_code == 201
    (filename,) = (await response.get_json())["filenames"]
    assert "切れた\ufffd 残った😀" in entry_path(tmp_path, filename).read_text(encoding="utf-8")


@pytest.mark.parametrize("path", ["/api/entries", "/api/entries/batch"])
@pytest.mark.parametrize("failure", ["lock", "rebase", "commit", "commit-rebase"])
@pytest.mark.asyncio
async def test_resent_creation_returns_the_same_failure_and_a_new_press_runs_again(tmp_path, monkeypatch, path, failure):
    _patch_single_add_operations(monkeypatch)
    client = _serve_app(tmp_path).test_client()
    payload = (
        {"type": "awi", "messages": ["本文"], "target_repo": "github.com/example/foo"}
        if path == "/api/entries"
        else {"text": _BATCH_TEXT}
    )
    headers = {"X-Atk-Write-Id": "retry"}

    def fail(*_args, **_kwargs):
        if failure == "lock":
            raise filelock.Timeout("lock")
        if failure == "commit":
            raise subprocess.CalledProcessError(1, ["git", "commit"])
        raise git_sync.RebaseInProgressError("リベース中", tmp_path)

    saved = failure.startswith("commit")
    with monkeypatch.context() as patch:
        patch.setattr(_wi_sync, "commit_and_push" if saved else "repo_lock", fail)
        first = await client.post(path, json=payload, headers=headers)
    assert first.status_code == (500 if failure == "commit" else 409)
    assert len(_saved_files(tmp_path)) == int(saved)

    headers["X-Atk-Write-Age"] = "30000"
    resent = await client.post(path, json=payload, headers=headers)
    assert resent.status_code == first.status_code
    assert await resent.get_json() == await first.get_json()
    assert len(_saved_files(tmp_path)) == int(saved)
    if not saved:
        pressed = await client.post(path, json=payload, headers={"X-Atk-Write-Id": "pressed-again"})
        assert (await pressed.get_json())["filenames"] == list(_saved_files(tmp_path))


@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.asyncio
async def test_resent_creation_after_write_denied(tmp_path, monkeypatch, partial):
    _patch_single_add_operations(monkeypatch)
    client = _serve_app(tmp_path).test_client()
    payload = {"type": "awi", "messages": ["先頭", "本文"] if partial else ["本文"], "target_repo": "github.com/example/foo"}
    headers = {"X-Atk-Write-Id": "write-denied"}
    write = frontmatter.write_entry_text

    def deny(path, content):
        if "先頭" in content:
            return write(path, content)
        raise PermissionError

    with monkeypatch.context() as patch:
        patch.setattr(frontmatter, "write_entry_text", deny)
        first = await client.post("/api/entries", json=payload, headers=headers)
    assert first.status_code == 403
    assert len(_saved_files(tmp_path)) == int(partial)
    resent = await client.post("/api/entries", json=payload, headers=headers)
    assert resent.status_code == 403
    assert len(_saved_files(tmp_path)) == int(partial)
    if not partial:
        pressed = await client.post("/api/entries", json=payload, headers={"X-Atk-Write-Id": "pressed-again"})
        assert pressed.status_code == 201
        assert len(_saved_files(tmp_path)) == 1


@pytest.mark.parametrize("path", ["/api/entries", "/api/entries/batch"])
@pytest.mark.asyncio
async def test_resent_creation_adds_only_once(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, path: str) -> None:
    started, release = threading.Event(), threading.Event()
    calls: list[str] = []

    def add(_operations: object, content: typing.Any, **_options: object) -> typing.Any:
        calls.append(str(content))
        started.set()
        assert release.wait(20)
        return [f"{len(calls)}.md"] if path == "/api/entries" else {"filenames": [f"{len(calls)}.md"]}

    monkeypatch.setattr(wi_operations.Operations, "add" if path == "/api/entries" else "add_batch", add)
    client = _serve_app(tmp_path).test_client()
    content = {"type": "awi", "messages": ["本文"]} if path == "/api/entries" else {"text": "本文"}

    async def send(creation_id: str) -> list[str]:
        response = await client.post(path, json=content, headers={"X-Atk-Write-Id": creation_id})
        assert response.status_code == 201
        return (await response.get_json())["filenames"]

    first = asyncio.create_task(send("first"))
    await asyncio.to_thread(started.wait, 20)
    first.cancel()
    resent = asyncio.create_task(send("first"))
    await asyncio.sleep(0)
    release.set()
    assert await resent == ["1.md"]
    assert await send("first") == ["1.md"]
    assert await send("second") == ["2.md"], "別の追加まで同じ結果にする"

    restarted = (
        await _serve_app(tmp_path)
        .test_client()
        .post(path, json=content, headers={"X-Atk-Write-Id": "first", "X-Atk-Write-Age": "20000"})
    )
    assert restarted.status_code == 409 and (await restarted.get_json())["code"] == "shutdown"
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_add_confirm_plan_awi_and_rejects_uwi(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_single_add_operations(monkeypatch)
    client = _serve_app(tmp_path).test_client()

    created = await client.post(
        "/api/entries",
        json={
            "type": "awi",
            "target_repo": "github.com/example/repo",
            "messages": ["# 方針確認テスト\n\n## 反映内容と反映先\n\nテスト\n"],
            "confirm_plan": True,
        },
    )
    assert created.status_code == 201
    filename = (await created.get_json())["filenames"][0]
    saved = _saved_files(tmp_path)[filename]
    assert "confirm_plan: true" in saved

    rejected = await client.post(
        "/api/entries",
        json={
            "type": "uwi",
            "target_repo": "github.com/example/repo",
            "messages": ["確認ですか？"],
            "question_type": "yes-no",
            "confirm_plan": True,
        },
    )
    assert rejected.status_code == 400
    assert "confirm_plan" in (await rejected.get_json())["error"]


@pytest.mark.asyncio
async def test_batch_api_input_error_returns_reason_and_next_action(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_single_add_operations(monkeypatch)
    invalid = "### broken.md [inbox]\n---\ntype: awi\n---\n\n対象リポジトリの無い本文\n"

    response = await _serve_app(tmp_path).test_client().post("/api/entries/batch", json={"text": invalid})

    assert response.status_code == 400
    body = await response.get_json()
    assert set(body) == {"error", "next_action"}
    assert "broken.md" in body["error"]
    assert "次の操作" not in body["error"]
    assert "target_repo" in body["next_action"]
    assert body["next_action"].endswith("再投入する")
    assert _saved_files(tmp_path) == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("auto", [False, True])
@pytest.mark.parametrize(
    ("body", "problem"),
    [
        ("-\n", "実質空"),
        ("# 題名\n\n自由記述の本文\n", None),
        ("# 題名\n\n## 反映内容と反映先\n\n変更対象\n", None),
    ],
)
async def test_web_batch_checks_later_draft_before_saving(tmp_path, monkeypatch, auto, body, problem):
    _patch_single_add_operations(monkeypatch)
    draft = f"### draft.md\n---\ntarget_repo: github.com/example/foo\ntype: awi\nsource: agent\n---\n\n{body}"
    text = _BATCH_TEXT + "\n" + draft
    path = "/api/entries" if auto else "/api/entries/batch"
    payload = {"type": "awi", "messages": [text.strip()], "raw_text": text} if auto else {"text": text}
    response = await _serve_app(tmp_path).test_client().post(path, json=payload)
    diagnostic = await response.get_json()
    if problem is None:
        assert response.status_code == 201
        assert set(_saved_files(tmp_path)) == set(diagnostic["filenames"])
        assert len(diagnostic["filenames"]) == 2
    else:
        assert response.status_code == 400 and "draft.md" in diagnostic["error"]
        assert problem in diagnostic["error"] and not _saved_files(tmp_path)


@pytest.mark.asyncio
async def test_entries_api_period_limits_by_filename_creation_time(tmp_path: pathlib.Path) -> None:
    inbox = _fixed_path(tmp_path, "entry.md").parent
    inbox.mkdir(parents=True, exist_ok=True)
    now = datetime.datetime.now()
    names = {days: f"{now - datetime.timedelta(days=days):%Y%m%d-%H%M%S}-001.md" for days in (1, 20, 40, 70)}
    for name in [*names.values(), "unnamed.md"]:
        _fixed_path(tmp_path, name).write_text(
            "---\nstate: inbox\ntype: awi\ntarget_repo: example/repo\n---\n\n本文\n", encoding="utf-8"
        )

    client = _serve_app(tmp_path).test_client()

    async def filenames(query: str) -> list[str]:
        response = await client.get(f"/api/entries?status=inbox{query}")
        assert response.status_code == 200
        return [item["filename"] for item in (await response.get_json())["entries"]]

    every = sorted([*names.values(), "unnamed.md"], reverse=True)
    assert await filenames("") == every
    assert await filenames("&period=all") == every
    assert await filenames("&period=2w") == sorted([names[1], "unnamed.md"], reverse=True)
    assert await filenames("&period=4w") == sorted([names[1], names[20], "unnamed.md"], reverse=True)
    assert await filenames("&period=8w") == sorted([names[1], names[20], names[40], "unnamed.md"], reverse=True)
    invalid = await client.get("/api/entries?period=1w")
    assert invalid.status_code == 400


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "payload"),
    [
        ("/api/entries", {"type": "awi", "messages": ["awi"]}),
        (
            "/api/entries",
            {"type": "uwi", "messages": ["UWIですか？"], "scope": "test", "question_type": "yes-no"},
        ),
    ],
)
async def test_web_add_mutations_require_target_repo(
    tmp_path: pathlib.Path,
    path: str,
    payload: dict[str, object],
) -> None:
    app = serve_app.create_app(
        tmp_path,
        config.ServeConfig("127.0.0.1", 28766),
        state.ServeState(tmp_path),
    )
    response = await app.test_client().post(path, json=payload)
    assert response.status_code == 400
    error = await response.get_json()
    assert "target_repo" in error["error"]
    assert error["code"] == "missing_target_repo"
    assert "対象リポジトリを選ぶ" in error["next_action"]


@pytest.mark.asyncio
@pytest.mark.parametrize("question_type", [None, "free-form"])
async def test_create_uwi_rejects_missing_or_free_form_question_type(
    tmp_path: pathlib.Path,
    question_type: str | None,
) -> None:
    app = serve_app.create_app(
        tmp_path,
        config.ServeConfig("127.0.0.1", 28766),
        state.ServeState(tmp_path),
    )
    payload: dict[str, object] = {
        "type": "uwi",
        "messages": ["どちらの案を採用しますか？"],
        "target_repo": "github.com/example/repo",
    }
    if question_type is not None:
        payload["question_type"] = question_type

    response = await app.test_client().post("/api/entries", json=payload)

    assert response.status_code == 400
    assert "choice" in (await response.get_json())["error"]
    assert not list(tmp_path.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "payload", "expected_target"),
    [
        (
            "/api/entries",
            {
                "type": "awi",
                "messages": ["---\nsource: add-awi\n---\n\nawi"],
                "target_repo": "https://github.com/Example/Specified.git",
            },
            "github.com/example/specified",
        ),
        (
            "/api/entries",
            {
                "type": "uwi",
                "messages": ["---\nsource: add-awi\n---\n\nUWIですか？"],
                "scope": "test",
                "question_type": "yes-no",
                "target_repo": "https://github.com/Example/Specified.git",
            },
            "github.com/example/specified",
        ),
    ],
)
async def test_add_api_resolves_target_repo_into_frontmatter(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    payload: dict[str, object],
    expected_target: str,
) -> None:
    monkeypatch.setenv("AI_AGENT", "1")

    def resolve(value: str | None, *, cwd: pathlib.Path | None = None) -> str:
        del cwd
        if value is None:
            return "github.com/example/current"
        if value == "https://github.com/Example/Specified.git":
            return "github.com/example/specified"
        raise AssertionError(value)

    @contextlib.contextmanager
    def lock(_path: pathlib.Path, **_kwargs: object) -> typing.Generator[None]:
        yield

    monkeypatch.setattr(awi_repo, "resolve_repo_id_or_raise", resolve)
    monkeypatch.setattr(_wi_sync, "repo_lock", lock)
    monkeypatch.setattr(_wi_sync, "pull", lambda _path: None)
    monkeypatch.setattr(_wi_sync, "commit_and_push", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(_wi_sync, "push_pending_commits", lambda _path: None)
    monkeypatch.setattr(_wi_sync, "repo_lock", lock)
    monkeypatch.setattr(_wi_sync, "pull", lambda _path: None)
    monkeypatch.setattr(_wi_sync, "commit_and_push", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(_wi_sync, "repo_lock", lock)
    monkeypatch.setattr(_wi_sync, "pull", lambda _path: None)
    monkeypatch.setattr(_wi_sync, "commit_and_push", lambda *_args, **_kwargs: None)
    app = serve_app.create_app(
        tmp_path,
        config.ServeConfig("127.0.0.1", 28766),
        state.ServeState(tmp_path),
    )
    response = await app.test_client().post(path, json=payload)
    assert response.status_code == 201
    body = await response.get_json()
    content = entry_path(tmp_path, body["filenames"][0]).read_text(encoding="utf-8")
    assert f"target_repo: {expected_target}" in content
    assert "target_repo: \n" not in content
    assert "source:" not in content


@pytest.mark.asyncio
async def test_batch_api_imports_entries(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_batch_repo_operations(monkeypatch)
    app = serve_app.create_app(
        tmp_path,
        config.ServeConfig("127.0.0.1", 28766),
        state.ServeState(tmp_path),
    )

    response = await app.test_client().post("/api/entries/batch", json={"text": _BATCH_TEXT})

    assert response.status_code == 201
    assert await response.get_json() == {
        "filenames": ["keep.md"],
        "mapping": {"keep.md": "keep.md"},
        "skipped": [],
        "warnings": [],
    }
    assert entry_path(tmp_path, "keep.md").read_text(encoding="utf-8") == (
        "---\nstate: inbox\ntarget_repo: github.com/example/foo\ntype: awi\n---\n\n取り込む本文\n"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("entry_type", ["awi", "uwi"])
@pytest.mark.parametrize("text", [_BATCH_TEXT, _SINGLE_SHOW_TEXT], ids=["show-all", "show-single"])
async def test_single_entry_api_switches_show_format_to_batch_import(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    entry_type: str,
    text: str,
) -> None:
    _patch_single_add_operations(monkeypatch)
    batch_root = tmp_path / "batch"
    single_root = tmp_path / "single"
    batch_response = await _serve_app(batch_root).test_client().post("/api/entries/batch", json={"text": text})
    payload: dict[str, object] = {"type": entry_type, "messages": [text.strip()], "raw_text": text}
    if entry_type == "uwi":
        payload["question_type"] = "yes-no"

    response = await _serve_app(single_root).test_client().post("/api/entries", json=payload)

    assert batch_response.status_code == 201
    assert response.status_code == 201
    assert await response.get_json() == {**(await batch_response.get_json()), "batch": True, "ignored_fields": []}
    assert _saved_files(single_root) == _saved_files(batch_root)
    assert list(_saved_files(single_root)) == ["keep.md"]


@pytest.mark.asyncio
async def test_single_entry_api_reports_ignored_single_fields(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_single_add_operations(monkeypatch)

    response = (
        await _serve_app(tmp_path)
        .test_client()
        .post(
            "/api/entries",
            json={
                "type": "uwi",
                "messages": [_BATCH_TEXT.strip()],
                "raw_text": _BATCH_TEXT,
                "target_repo": "github.com/example/foo",
                "scope": "範囲",
                "question_type": "choice",
                "choices": ["はい", "いいえ"],
            },
        )
    )

    assert response.status_code == 201
    body = await response.get_json()
    assert body["batch"] is True
    assert body["ignored_fields"] == ["target_repo", "scope", "question_type", "choices"]
    assert list(_saved_files(tmp_path)) == ["keep.md"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text",
    [
        pytest.param("---\ntarget_repo: github.com/Example/Repo\n---\n\n通常の本文\n", id="frontmatter"),
        pytest.param(
            "---\ntarget_repo: github.com/Example/Repo\n---\n\n# 書式の例\n\n"
            "### 20260101-000000-001.md\n---\ntype: awi\n---\n\n引用した例\n",
            id="quoted-example",
        ),
        pytest.param("# 見出し\n\n本文だけの依頼\n", id="plain"),
    ],
)
async def test_single_entry_api_keeps_non_show_text_single(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    text: str,
) -> None:
    _patch_single_add_operations(monkeypatch)
    payload: dict[str, object] = {"type": "awi", "messages": [text.strip()], "raw_text": text}
    if not text.startswith("---"):
        payload["target_repo"] = "github.com/Example/Repo"

    response = await _serve_app(tmp_path).test_client().post("/api/entries", json=payload)

    assert response.status_code == 201
    body = await response.get_json()
    assert set(body) == {"filenames"}
    saved = _saved_files(tmp_path)
    assert list(saved) == body["filenames"]
    assert text.strip().splitlines()[-1] in saved[body["filenames"][0]]


@pytest.mark.asyncio
async def test_single_entry_api_rejects_invalid_show_format_without_saving(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_single_add_operations(monkeypatch)
    invalid = "### broken.md [inbox]\n---\ntype: awi\n---\n\n対象リポジトリの無い本文\n"
    batch_response = await _serve_app(tmp_path / "batch").test_client().post("/api/entries/batch", json={"text": invalid})

    response = (
        await _serve_app(tmp_path / "single")
        .test_client()
        .post(
            "/api/entries",
            json={"type": "awi", "messages": [invalid.strip()], "raw_text": invalid, "target_repo": "github.com/Example/Repo"},
        )
    )

    assert batch_response.status_code == 400
    assert response.status_code == 400
    assert await response.get_json() == await batch_response.get_json()
    assert _saved_files(tmp_path / "single") == {}


@pytest.mark.parametrize("operation", ["add", "commit"])
@pytest.mark.asyncio
async def test_interrupted_git_keeps_draft(tmp_path, monkeypatch, operation):
    _patch_single_add_operations(monkeypatch)
    client = _serve_app(tmp_path).test_client()

    def interrupt(*_args, **_kwargs):
        raise subprocess.CalledProcessError(-9, ["git", operation])

    monkeypatch.setattr(_wi_sync, "commit_and_push", interrupt)
    response = await client.post(
        "/api/entries", json={"type": "awi", "messages": ["本文"], "target_repo": "github.com/example/foo"}
    )
    assert response.status_code == 500
    body = await response.get_json()
    assert body["code"] == "git_interrupted"
    assert "未反映なら" in body["next_action"]
