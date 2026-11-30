import pathlib
import subprocess

import pytest

from agent_toolkit import atk
from agent_toolkit._atk import wait_ci_forge
from agent_toolkit._atk.wi import frontmatter as frontmatter_parser
from agent_toolkit._atk.wi import processing_owner
from agent_toolkit._testing.wi_mutations_content_support import _edit_body_args
from agent_toolkit.atk_test import _make_subprocess_fake, _setup_notes

_OWNER = processing_owner.Owner("host-a", "session-a")


def _processing_entry(
    notes: pathlib.Path, *, source: str = "process-wi", entry_type: str = "awi", owner: str = "session-a"
) -> pathlib.Path:
    directory = notes / "2026" / "10"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "fb-001.md"
    path.write_text(
        "---\n"
        "state: processing\n"
        "target_repo: github.com/example/foo\n"
        f"type: {entry_type}\n"
        f"source: {source}\n"
        "processing_owner:\n"
        "  host: host-a\n"
        f"  session: {owner}\n"
        "---\n\n編集前\n",
        encoding="utf-8",
    )
    return path


@pytest.fixture(name="agent_env")
def fixture_agent_env(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> pathlib.Path:
    monkeypatch.setenv("AI_AGENT", "1")
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
    monkeypatch.setattr(processing_owner, "current", lambda: _OWNER)
    return _setup_notes(tmp_path)


def _detail(tmp_path: pathlib.Path, text: str, *args: str) -> int:
    with pytest.raises(SystemExit) as exc_info:
        atk.main([*_edit_body_args(tmp_path, "fb-001.md", text), "--detail", *args], home=tmp_path)
    return int(exc_info.value.code or 0)


def test_owner_details_once_and_second_replacement_is_rejected(agent_env: pathlib.Path, tmp_path: pathlib.Path) -> None:
    path = _processing_entry(agent_env)

    assert _detail(tmp_path, "# 詳細化した要求\n\n本文\n") == 0
    parsed = frontmatter_parser.parse_frontmatter(path.read_text(encoding="utf-8"))
    assert parsed is not None
    assert parsed[0]["detailed"] in (True, "true")
    assert "詳細化した要求" in parsed[1]

    saved = path.read_text(encoding="utf-8")
    assert _detail(tmp_path, "# 二回目\n") == 2
    assert path.read_text(encoding="utf-8") == saved


def test_owner_details_user_awi_with_origin_review_warning(agent_env: pathlib.Path, tmp_path: pathlib.Path, capsys) -> None:
    path = _processing_entry(agent_env, source="user")
    quote = "請求書の取引日を表示する"
    old = path.read_text(encoding="utf-8") + f"\n## ユーザー指摘の逐語引用\n\n{quote}\n"
    path.write_text(old, encoding="utf-8")
    draft = f"# 詳細化した要求\n\n取引日のない行は未登録と表示する。\n\n## ユーザー指摘の逐語引用\n\n{quote}\n"
    assert _detail(tmp_path, draft) == 0
    assert "原要求の検収が不成立" in capsys.readouterr().err
    saved = path.read_text(encoding="utf-8")
    parsed = frontmatter_parser.parse_frontmatter(saved)
    assert parsed is not None
    assert parsed[0]["source"] == "user"
    assert parsed[0]["detailed"] in (True, "true")
    assert "取引日のない行は未登録と表示する。" in parsed[1]
    assert _detail(tmp_path, draft) == 2
    assert path.read_text(encoding="utf-8") == saved


@pytest.mark.parametrize(
    ("source", "owner"),
    [
        ("process-wi", "session-b"),
        ("user", "session-b"),
        ("add-awi-by-user", "session-a"),
        ("process-user-comments", "session-a"),
        ("implement", "session-a"),
    ],
    ids=["other-conversation", "user-other-conversation", "add-awi-by-user", "process-user-comments", "implement"],
)
def test_detail_is_rejected_for_other_conversation_and_exempt_sources(
    agent_env: pathlib.Path, tmp_path: pathlib.Path, source: str, owner: str
) -> None:
    path = _processing_entry(agent_env, source=source, owner=owner)
    original = path.read_text(encoding="utf-8")

    assert _detail(tmp_path, "# 置換\n") == 2
    assert path.read_text(encoding="utf-8") == original


def test_detail_is_rejected_for_uwi(agent_env: pathlib.Path, tmp_path: pathlib.Path) -> None:
    path = _processing_entry(agent_env, entry_type="uwi")
    original = path.read_text(encoding="utf-8")

    assert _detail(tmp_path, "# 置換\n") != 0
    assert path.read_text(encoding="utf-8") == original


def test_replacement_without_detail_stays_rejected(agent_env: pathlib.Path, tmp_path: pathlib.Path) -> None:
    path = _processing_entry(agent_env)
    original = path.read_text(encoding="utf-8")

    with pytest.raises(SystemExit) as exc_info:
        atk.main(_edit_body_args(tmp_path, "fb-001.md", "# 置換\n"), home=tmp_path)

    assert exc_info.value.code == 2
    assert path.read_text(encoding="utf-8") == original


def test_body_frontmatter_cannot_set_detailed(agent_env: pathlib.Path, tmp_path: pathlib.Path) -> None:
    path = _processing_entry(agent_env)
    original = path.read_text(encoding="utf-8")

    assert _detail(tmp_path, "---\ndetailed: true\n---\n# 置換\n") != 0
    assert path.read_text(encoding="utf-8") == original


def _hold_entry(notes: pathlib.Path, header: str) -> pathlib.Path:
    path = notes / "2026" / "10" / "fb-001.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"---\nstate: hold\ntarget_repo: github.com/example/foo\ntype: awi\n{header}---\n\n編集前\n", encoding="utf-8"
    )
    return path


@pytest.mark.parametrize(
    ("header", "frozen"),
    [
        ("source: process-wi\ndetailed: true\n", True),
        ("source: implement\n", True),
        ("source: add-awi-by-user\n", False),
    ],
    ids=["detailed", "implement", "add-awi-by-user"],
)
def test_hold_awi_body_freeze(agent_env: pathlib.Path, tmp_path: pathlib.Path, header: str, frozen: bool) -> None:
    path = _hold_entry(agent_env, header)
    saved = path.read_text(encoding="utf-8")
    with pytest.raises(SystemExit) as exc_info:
        atk.main(_edit_body_args(tmp_path, "fb-001.md", "# 置換\n"), home=tmp_path)
    if frozen:
        assert exc_info.value.code == 2
        assert path.read_text(encoding="utf-8") == saved
    else:
        assert (exc_info.value.code or 0) == 0
        assert "置換" in path.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("status", "conclusion", "information"),
    [
        ("completed", "success", "push CI成功: 42"),
        ("completed", "failure", "42:completed/failure"),
        ("in_progress", None, "42:in_progress/None"),
        (None, None, "照会できない"),
    ],
)
def test_implement_hold_awi_merge_update_reports_ci_without_gating(
    agent_env: pathlib.Path,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    status: str | None,
    conclusion: str | None,
    information: str,
) -> None:
    path = _hold_entry(agent_env, "source: implement\n")
    oid = "a" * 40

    def fetch(sha: str) -> list[wait_ci_forge.RunRecord]:
        assert sha == oid
        if status is None:
            raise wait_ci_forge.RunListError("照会できない")
        return [
            {
                "databaseId": 42,
                "event": "push",
                "workflowName": "CI",
                "headSha": oid,
                "status": status,
                "conclusion": conclusion,
            }
        ]

    monkeypatch.setattr(wait_ci_forge, "_default_run_list_fn", lambda *_args: fetch)
    monkeypatch.setattr(wait_ci_forge, "_gh_job_list", lambda *_args: [{"name": "test", "conclusion": "success"}])
    merge_update = f"---\ntype: awi\nmerge_branch: feat/example\nmerge_commit: {oid}\n---\n\n# 本文\n"
    with pytest.raises(SystemExit) as exc_info:
        atk.main(_edit_body_args(tmp_path, "fb-001.md", merge_update), home=tmp_path)
    assert exc_info.value.code == 0
    assert any(line.startswith("情報: ") and information in line for line in capsys.readouterr().out.splitlines())
    parsed = frontmatter_parser.parse_frontmatter(path.read_text(encoding="utf-8"))
    assert parsed is not None
    assert parsed[0]["state"] == "hold"
    assert parsed[0]["merge_commit"] == oid


@pytest.mark.parametrize(("session", "accepted"), [("session-a", True), ("session-b", False)])
def test_processing_merge_update_is_accepted_only_for_the_owner(
    agent_env: pathlib.Path,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    session: str,
    accepted: bool,
) -> None:
    path = _processing_entry(agent_env, source="implement")
    oid = "b" * 40
    monkeypatch.setattr(processing_owner, "current", lambda: processing_owner.Owner("host-a", session))
    monkeypatch.setattr(wait_ci_forge, "_default_run_list_fn", lambda *_args: lambda _sha: [])
    monkeypatch.setattr(wait_ci_forge, "_gh_job_list", lambda *_args: [])
    saved = path.read_text(encoding="utf-8")
    merge_update = f"---\ntype: awi\nmerge_branch: feat/example\nmerge_commit: {oid}\n---\n\n# 本文\n"

    with pytest.raises(SystemExit) as exc_info:
        atk.main(_edit_body_args(tmp_path, "fb-001.md", merge_update), home=tmp_path)

    parsed = frontmatter_parser.parse_frontmatter(path.read_text(encoding="utf-8"))
    assert parsed is not None
    if accepted:
        assert (exc_info.value.code or 0) == 0
        assert parsed[0]["state"] == "processing"
        assert parsed[0]["merge_commit"] == oid
    else:
        assert exc_info.value.code == 2
        assert path.read_text(encoding="utf-8") == saved
