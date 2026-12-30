import json
import os
import pathlib
import time

import pytest

from agent_toolkit import atk
from agent_toolkit._atk import serve_config
from agent_toolkit._atk.serve import app as serve_app
from agent_toolkit._atk.serve import state as serve_state
from agent_toolkit._atk.serve import wi_operations
from agent_toolkit._atk.wi import entries as _wi_entries
from agent_toolkit._atk.wi import entry_index, frontmatter, sections
from agent_toolkit._atk.wi import sync as _wi_sync
from agent_toolkit._common import file_times

_REPO = "github.com/example/repo"
_OTHER_REPO = "github.com/example/other"
_UNRESOLVABLE_REPO = "/missing/legacy-repo"


def _write(
    notes: pathlib.Path, state: str, filename: str, *, kind: str, target_repo: str, source: str | None, answered: bool
) -> None:
    lines = ["---", f"state: {state}", f"type: {kind}", f"target_repo: {target_repo}"]
    if source is not None:
        lines.append(f"source: {source}")
    if kind == "uwi":
        lines.append("question_type: post-approval" if state == "hold" else "question_type: yes-no")
    lines.extend(["---", ""])
    if kind == "uwi":
        answer = "はい\n" if answered else ""
        lines.extend(["## 質問", "", "続けるか", "", "## 回答", "", "<!-- ユーザーはこの行以降に回答を追記する -->", answer])
    else:
        lines.extend(["本文", ""])
    directory = notes / filename[:4] / filename[4:6]
    directory.mkdir(parents=True, exist_ok=True)
    (directory / filename).write_text("\n".join(lines), encoding="utf-8")


@pytest.fixture(name="notes")
def _notes(tmp_path: pathlib.Path) -> pathlib.Path:
    notes = tmp_path / "private-notes"
    _write(notes, "inbox", "20260101-000000-001.md", kind="awi", target_repo=_REPO, source="session-review", answered=False)
    _write(notes, "inbox", "20260101-000000-002.md", kind="awi", target_repo=_OTHER_REPO, source=None, answered=False)
    _write(notes, "processing", "20260101-000000-003.md", kind="uwi", target_repo=_REPO, source=None, answered=True)
    _write(notes, "hold", "20260101-000000-004.md", kind="uwi", target_repo=_REPO, source="session-review", answered=False)
    _write(notes, "adopted", "20260101-000000-005.md", kind="awi", target_repo=_REPO, source="session-review", answered=False)
    _write(notes, "rejected", "20260101-000000-006.md", kind="uwi", target_repo=_OTHER_REPO, source=None, answered=True)
    _write(notes, "inbox", "20260101-000000-007.md", kind="awi", target_repo=_UNRESOLVABLE_REPO, source=None, answered=False)
    for index, source in enumerate(("''", "human", "user", "implement", "add-awi-by-user"), 8):
        _write(notes, "inbox", f"20260101-000000-{index:03d}.md", kind="awi", target_repo=_REPO, source=source, answered=False)
    return notes


def _cli_filenames(
    notes: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    filters: dict[str, str],
) -> set[str]:
    monkeypatch.setattr(_wi_sync, "ensure_environment", lambda _home: notes)
    argv = ["wi", "list", "--skip-pull", "--jsonl", f"--state={filters['status']}", f"--answered={filters['answered']}"]
    if "source" in filters:
        argv.append(f"--source={filters['source']}")
    argv.append(f"--target-repo={filters.get('target_repo', 'all')}")
    capsys.readouterr()
    with pytest.raises(SystemExit) as exc_info:
        atk.main(argv, home=notes.parent)
    assert exc_info.value.code == 0
    return {json.loads(line)["filename"] for line in capsys.readouterr().out.splitlines() if line}


def _web_filenames(notes: pathlib.Path, filters: dict[str, str]) -> set[str]:
    entries, warnings = wi_operations.Operations(notes).entries_with_warnings({"type": "all", **filters})
    assert not warnings
    return {str(entry["filename"]) for entry in entries}


_FILTERS = [
    {"status": status, "answered": answered, **extra}
    for status in ("active", "processable", "all", "hold")
    for answered in ("all", "yes", "no")
    for extra in (
        {},
        {"source": "session-review"},
        {"source": "!session-review"},
        {"target_repo": _REPO},
        {"target_repo": _OTHER_REPO, "source": "!session-review"},
    )
] + [
    {"status": "all", "answered": "all", "source": source}
    for source in ("all", "human", "agent", "implement", "add-awi-by-user")
]


@pytest.mark.parametrize("filters", _FILTERS, ids=lambda filters: ",".join(f"{k}={v}" for k, v in filters.items()))
def test_cli_and_web_list_return_same_entries(
    notes: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    filters: dict[str, str],
) -> None:
    assert _cli_filenames(notes, monkeypatch, capsys, filters) == _web_filenames(notes, filters)


@pytest.mark.parametrize("command", ["list", "grep", "show"])
@pytest.mark.parametrize("cache_state", ["absent", "valid", "corrupt", "external-edit"])
def test_wi_commands_keep_uncached_output(
    notes: pathlib.Path,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: str,
    cache_state: str,
) -> None:
    cache = tmp_path / "index.json"
    monkeypatch.setattr(entry_index, "default_cache_path", lambda: cache)
    monkeypatch.setattr(_wi_sync, "ensure_environment", lambda _home: notes)
    common = ["--target-repo=all", "--skip-pull", "--type=all", "--summary-only", "--state=all"]
    options = {"list": [], "grep": ["-F", "本文"], "show": ["--all"]}[command]
    past = time.time() - 10
    for path in notes.glob("*/*/*.md"):
        os.utime(path, (past, past))

    def invoke() -> str:
        capsys.readouterr()
        with pytest.raises(SystemExit) as result:
            atk.main(["wi", command, *options, *common], home=tmp_path)
        assert result.value.code == 0
        captured = capsys.readouterr()
        assert not captured.err
        return captured.out

    if cache_state != "absent":
        invoke()
        assert cache.is_file()
    if cache_state == "corrupt":
        cache.write_text("{", encoding="utf-8")
    if cache_state == "external-edit":
        path = notes / "2026" / "01" / "20260101-000000-001.md"
        before = path.stat()
        path.write_text(path.read_text(encoding="utf-8").replace("本文", "更新"), encoding="utf-8")
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        assert path.stat().st_size == before.st_size
        assert path.stat().st_mtime_ns == before.st_mtime_ns
    original = _wi_entries.iter_entries

    def uncached(*args, **kwargs):
        kwargs["indexed"] = False
        return original(*args, **kwargs)

    with monkeypatch.context() as uncached_context:
        uncached_context.setattr(_wi_entries, "iter_entries", uncached)
        expected = invoke()

    assert invoke() == expected
    assert json.loads(cache.read_text(encoding="utf-8"))["entries"]
    if cache_state == "external-edit" and command == "grep":
        assert "20260101-000000-001.md" not in expected


@pytest.mark.parametrize("status", ["active", "all"])
def test_unresolvable_target_repo_matches_stored_value_in_cli_selection_and_web(notes: pathlib.Path, status: str) -> None:
    selected = _wi_entries.select_entries(
        notes, status=[status], target_repo=[_UNRESOLVABLE_REPO], entry_type=["all"], answered=["all"], source=None
    )
    web = _web_filenames(notes, {"status": status, "answered": "all", "target_repo": _UNRESOLVABLE_REPO})
    assert {entry[0].name for entry in selected} == web == {"20260101-000000-007.md"}


@pytest.mark.parametrize("kind", ["awi", "uwi"])
@pytest.mark.asyncio
async def test_bom_preserves_cli_and_web_summaries(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    kind: str,
) -> None:
    notes = tmp_path / "notes"
    name = "20260101-000000-001.md"
    _write(notes, "inbox", name, kind=kind, target_repo=_REPO, source=None, answered=False)
    path = notes / "2026" / "01" / name
    original = path.read_text(encoding="utf-8")
    monkeypatch.setattr(_wi_sync, "ensure_environment", lambda _home: notes)
    monkeypatch.setattr(file_times, "settled", lambda *_stamps, **_read: False)
    outputs: list[list[str]] = []
    summaries: list[object] = []
    original_parse = frontmatter.parse_frontmatter
    parsed_inputs: list[str] = []

    def counting_parse(text: str) -> tuple[dict[str, object], str] | None:
        parsed_inputs.append(text)
        return original_parse(text)

    for prefix in ("", "\ufeff"):
        path.write_text(prefix + original, encoding="utf-8")
        current: list[str] = []
        for command in (
            ["list", "--target-repo=all", "--type=all"],
            ["grep", "github.com/example/repo", "--target-repo=all", "--type=all"],
            ["show", name],
        ):
            capsys.readouterr()
            with pytest.raises(SystemExit) as raised:
                atk.main(["wi", *command, "--skip-pull", "--summary-only"], home=tmp_path)
            assert raised.value.code == 0
            captured = capsys.readouterr()
            assert not captured.err, captured.err
            current.extend((captured.out, captured.err))
        outputs.append(current)
        parsed_inputs.clear()
        app = serve_app.create_app(notes, serve_config.ServeConfig("127.0.0.1", 28766), serve_state.ServeState(notes))
        with monkeypatch.context() as parser_patch:
            parser_patch.setattr(frontmatter, "parse_frontmatter", counting_parse)
            response = await app.test_client().get("/api/entries?type=all&status=inbox&period=all")
        assert response.status_code == 200
        payload = await response.get_json()
        entries = payload["entries"]
        assert parsed_inputs == [prefix + original]
        assert not payload["warnings"]
        assert len(entries) == 1
        assert entries[0]["filename"] == name
        assert entries[0]["kind"] == kind
        summaries.append(entries[0]["summary"])
    assert outputs[0] == outputs[1]
    assert summaries[0] == summaries[1] == ("本文" if kind == "awi" else "続けるか")


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("## 質問\n\n進めるか？\n\n## 選択肢と帰結\n\n進む\n\n## 判断材料\n\n資料", "進めるか？"),
        ("## 質問\n\n# 題名つきの問いか？\n\n説明\n\n## 回答\n", "# 題名つきの問いか？"),
        ("# 以前の位置の表題か？\n\n## 質問\n\n補足の説明\n\n## 回答\n", "# 以前の位置の表題か？"),
        ("# 報告: 作業完了\n\n## 判断材料\n\n結果\n", "# 報告: 作業完了"),
        ("## 質問\n\n記録は足りるか？\n\n## 回答\n\n## 処理結果\n採用", "記録は足りるか？"),
        ("## 質問\n<!-- 旧説明 -->\n## 回答\n", ""),
        ("## 旧見出し\n\n<!-- 注記 -->\n\n旧形式の問いか？\n", "旧形式の問いか？"),
        ("## 質問\n```python\n``` 説明\n例のコード\n```   \n本当の問いか？\n", "本当の問いか？"),
        ("~~~text\n~~~ 説明\n旧形式の例のコード\n~~~~\t\n旧形式の問いか？\n", "旧形式の問いか？"),
        ("## 質問\n\n" + "あ" * 160 + "\n\n## 回答\n", "あ" * 160),
        ("## 質問\n\n" + "い" * 161 + "\n\n## 回答\n", "い" * 161),
    ],
    ids=[
        "current",
        "h1",
        "legacy-h1",
        "report",
        "processed",
        "empty",
        "legacy",
        "backtick-info-is-not-close",
        "tilde-info-is-not-close",
        "width-limit",
        "over-limit",
    ],
)
@pytest.mark.asyncio
async def test_uwi_question_summary_matches_cli_in_web_list_and_detail(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    body: str,
    expected: str,
) -> None:
    notes = tmp_path / "notes"
    name = "20260101-000000-001.md"
    directory = notes / "2026" / "01"
    directory.mkdir(parents=True)
    path = directory / name
    state = "adopted" if body.startswith("# 報告: ") else "inbox"
    question_type = "report" if state == "adopted" else "yes-no"
    path.write_text(
        f"---\nstate: {state}\ntype: uwi\ntarget_repo: {_REPO}\nquestion_type: {question_type}\n---\n\n{body}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(_wi_sync, "ensure_environment", lambda _home: notes)
    with pytest.raises(SystemExit) as raised:
        atk.main(
            ["wi", "list", "--skip-pull", "--summary-only", "--state=all", "--target-repo=all", "--type=uwi"], home=tmp_path
        )
    assert raised.value.code == 0
    cli = json.loads(capsys.readouterr().out)
    assert cli["summary"] == expected
    assert sections.title(path.read_text(encoding="utf-8")) == expected.removeprefix("# ")
    web_summary = cli["summary"].removeprefix("# ")[:160]
    app = serve_app.create_app(notes, serve_config.ServeConfig("127.0.0.1", 28766), serve_state.ServeState(notes))
    client = app.test_client()
    listed = await client.get("/api/entries?type=all&status=all&period=all")
    assert listed.status_code == 200
    assert [(row["filename"], row["summary"]) for row in (await listed.get_json())["entries"]] == [(name, web_summary)]
    detail = await client.get(f"/api/entries/{name}")
    assert detail.status_code == 200
    assert (await detail.get_json())["entry"]["summary"] == web_summary
