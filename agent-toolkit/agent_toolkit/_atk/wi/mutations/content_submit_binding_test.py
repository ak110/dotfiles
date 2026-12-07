import json
import pathlib
import subprocess

import pytest

from agent_toolkit import atk
from agent_toolkit._atk.wi import frontmatter as frontmatter_parser
from agent_toolkit._atk.wi import submit
from agent_toolkit._testing.atk_support import _make_subprocess_fake, _setup_notes, _write_awi_file
from agent_toolkit._testing.wi_bodies import AGENT_AWI_SECTIONS

_REPO = "github.com/example/foo"
_RUN = "0123456789abcdef0123456789abcdef"
_OTHER_RUN = "fedcba9876543210fedcba9876543210"
_BODY = f"# 既存の要求\n\n{AGENT_AWI_SECTIONS}"


@pytest.fixture(name="notes")
def _notes(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    notes = _setup_notes(tmp_path)
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "state"))
    monkeypatch.setenv("AI_AGENT", "1")
    monkeypatch.setenv("AGENT_TOOLKIT_RUN_SKILL_ID", _RUN)
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
    root = submit._root()  # pylint: disable=protected-access
    run = {"run_id": _RUN, "target_repo": _REPO, "status": "running", "request_ids": ["req-a"], "result": None}
    (root / "runs" / _RUN).mkdir(parents=True)
    (root / "runs" / _RUN / "run.json").write_text(json.dumps(run), encoding="utf-8")
    (root / "requests").mkdir()
    receipt = {"run_id": _RUN, "accepted_at": 1.0, "request": {"request_id": "req-a", "target_repo": _REPO}}
    (root / "requests" / "req-a.json").write_text(json.dumps(receipt), encoding="utf-8")
    return notes


def _entry(notes: pathlib.Path, state: str, *, detailed: bool = False) -> pathlib.Path:
    path = _write_awi_file(notes, "entry.md", target_repo=_REPO, body=_BODY, source="process-wi")
    extra = "detailed: true\n" if detailed else ""
    bindings = f"wi_submit_bindings:\n  {_OTHER_RUN}:\n  - req-old\n"
    path.write_text(
        path.read_text(encoding="utf-8").replace("state: inbox\n", f"state: {state}\n{extra}{bindings}"), encoding="utf-8"
    )
    return path


def _run(arguments: list[str], home: pathlib.Path) -> int:
    with pytest.raises(SystemExit) as result:
        atk.main(["wi", "edit", *arguments], home=home)
    assert isinstance(result.value.code, int)
    return result.value.code


def _metadata_and_body(path: pathlib.Path) -> tuple[dict, str]:
    parsed = frontmatter_parser.parse_frontmatter(path.read_text(encoding="utf-8"))
    assert parsed is not None
    return parsed


@pytest.mark.parametrize(("state", "detailed"), [("hold", True), ("processing", False)])
def test_append_with_binding_keeps_state_body_and_other_bindings(
    notes: pathlib.Path, tmp_path: pathlib.Path, state: str, detailed: bool
) -> None:
    """保留中の詳細化済み・処理中のAWIへ1回で追記と対応を付け、状態・本文・他の対応が残る。  pyfltr: allow-comment"""
    path = _entry(notes, state, detailed=detailed)
    before_metadata, before_body = _metadata_and_body(path)
    draft = tmp_path / "append.md"
    draft.write_text("## 追記: 受付からの補足\n\n補足の本文。\n", encoding="utf-8")

    assert _run(["entry.md", "--append", "--body-file", str(draft), "--submit-binding", "req-a"], tmp_path) == 0

    metadata, body = _metadata_and_body(path)
    assert metadata["state"] == state
    assert metadata["wi_submit_bindings"] == {_OTHER_RUN: ["req-old"], _RUN: ["req-a"]}
    assert {key: value for key, value in metadata.items() if key != "wi_submit_bindings"} == {
        key: value for key, value in before_metadata.items() if key != "wi_submit_bindings"
    }
    assert body.startswith(before_body.rstrip("\n"))
    assert "## 追記: 受付からの補足\n\n補足の本文。" in body[len(before_body.rstrip("\n")) :]


def test_binding_alone_on_adopted_entry_passes_finish_reused_check(notes: pathlib.Path, tmp_path: pathlib.Path) -> None:
    """採用済みのAWIへ本文を変えずに対応を付けるとfinishのreusedの検証を通り、重ねても増えない。  pyfltr: allow-comment"""
    path = _entry(notes, "adopted")
    _before_metadata, before_body = _metadata_and_body(path)
    result = submit.Result(
        run_id=_RUN,
        results=[submit.Disposition(request_id="req-a", status="reused", files=["entry.md"], reason="既存のWIが要件を満たす")],
    )
    with pytest.raises(ValueError, match="対応が保存されていない"):
        submit.finish(result)

    assert _run(["entry.md", "--submit-binding", "req-a"], tmp_path) == 0
    assert _run(["entry.md", "--submit-binding", "req-a"], tmp_path) == 0

    metadata, body = _metadata_and_body(path)
    assert metadata["state"] == "adopted"
    assert metadata["wi_submit_bindings"] == {_OTHER_RUN: ["req-old"], _RUN: ["req-a"]}
    assert body == before_body
    submit.finish(result)


@pytest.mark.parametrize(("request_id", "repo"), [("req-unknown", _REPO), ("req-a", "github.com/example/other")])
def test_binding_rejects_request_outside_the_running_receipt(
    notes: pathlib.Path, tmp_path: pathlib.Path, request_id: str, repo: str
) -> None:
    """受付に無いrequest_idと、受付と異なるtarget_repoのWIへは対応を付けない。  pyfltr: allow-comment"""
    path = _write_awi_file(notes, "entry.md", target_repo=repo, body=_BODY, source="process-wi")
    before = path.read_text(encoding="utf-8")

    assert _run(["entry.md", "--submit-binding", request_id], tmp_path) == 1
    assert path.read_text(encoding="utf-8") == before


def test_body_replacement_after_agent_append_keeps_empty_result_heading(notes: pathlib.Path, tmp_path: pathlib.Path) -> None:
    """エージェント環境の追記が作る空の`## 処理結果`を残したまま、本文を置き換えられる。  pyfltr: allow-comment"""
    path = _write_awi_file(notes, "entry.md", target_repo=_REPO, body=_BODY, source="process-wi")
    draft = tmp_path / "append.md"
    draft.write_text("## 追記: 観測\n\n追記の本文。\n", encoding="utf-8")
    assert _run(["entry.md", "--append", "--body-file", str(draft)], tmp_path) == 0
    _metadata, appended = _metadata_and_body(path)
    assert "## 処理結果\n\n## 追記: 観測" in appended

    replacement = tmp_path / "replace.md"
    replacement.write_text(appended.replace("追記の本文。", "追記の本文を直した。"), encoding="utf-8")
    assert _run(["entry.md", "--body-file", str(replacement)], tmp_path) == 0
    _metadata, replaced = _metadata_and_body(path)
    assert "## 処理結果\n\n## 追記: 観測\n\n追記の本文を直した。" in replaced
