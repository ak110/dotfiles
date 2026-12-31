import contextlib
import pathlib
import subprocess

import filelock
import pytest

from agent_toolkit import atk
from agent_toolkit._atk.wi import add as add_module
from agent_toolkit._atk.wi import frontmatter, uwi_thread
from agent_toolkit._atk.wi import sync as _wi_sync
from agent_toolkit._atk.wi.constants import WI_TYPE_UWI
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._testing.git_fakes import _FIXED_HEAD_COMMIT
from agent_toolkit._testing.wi_add_support import _invoke_add_body_file, _prepare_notes
from agent_toolkit._testing.wi_add_support import _isolate_managed_temp as _isolate_managed_temp
from agent_toolkit._testing.wi_bodies import AGENT_AWI_BODY as _AGENT_AWI_BODY
from agent_toolkit._testing.wi_bodies import AGENT_AWI_SECTIONS as _AGENT_AWI_SECTIONS
from agent_toolkit._testing.wi_sync_stub import disable_git_sync
from agent_toolkit.atk_test import _FIXED_DT, _setup_notes


@pytest.mark.parametrize("count", [1, 2])
def test_cli_add_does_not_output_body_verification_details(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    count: int,
) -> None:
    _setup_notes(tmp_path)
    messages = [
        '1件目。"引用"を含む。\n\n## 見出し\n\n複数行。',
        "2件目。\n\n```text\n字下げしない本文\n```",
    ][:count]
    body_paths: list[str] = []
    for index, message in enumerate(messages):
        body_path = tmp_path / f"body-{index}.md"
        body_path.write_text(message, encoding="utf-8")
        body_paths.extend(("--body-file", str(body_path)))
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, 0, "", ""))

    with pytest.raises(SystemExit) as exc_info:
        atk.main(
            ["wi", "add", "--target-repo", "github.com/example/repo", *body_paths],
            home=tmp_path,
            now=_FIXED_DT,
        )

    assert exc_info.value.code == 0
    output = capsys.readouterr().out
    assert "body_match" not in output
    assert "saved_body" not in output
    assert all(message not in output for message in messages)


@pytest.mark.parametrize("target_commit", [_FIXED_HEAD_COMMIT, "a" * 64])
def test_flat_add_operation_records_matching_target_commit(
    target_commit: str,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes = tmp_path / "private-notes"
    (notes / "2024" / "01").mkdir(parents=True)
    disable_git_sync(monkeypatch)

    generated = add_module.add_entries(
        notes,
        messages=["本文1", "---\ntarget_repo: github.com/example/repo\n---\n\n本文2"],
        target_repo="github.com/example/repo",
        target_commit=target_commit,
        source=None,
        now=_FIXED_DT,
    )

    for filename in generated:
        content = (notes / "2024" / "01" / filename).read_text(encoding="utf-8")
        assert f"target_commit: {target_commit}" in content


def test_flat_add_operation_omits_commit_for_frontmatter_repo_override(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes = tmp_path / "private-notes"
    (notes / "2024" / "01").mkdir(parents=True)
    disable_git_sync(monkeypatch)
    message = "---\ntarget_repo: github.com/other/repo\n---\n\n本文"

    generated = add_module.add_entries(
        notes,
        messages=[message],
        target_repo="github.com/example/repo",
        target_commit=_FIXED_HEAD_COMMIT,
        source=None,
        now=_FIXED_DT,
    )

    content = (notes / "2024" / "01" / generated[0]).read_text(encoding="utf-8")
    assert "target_repo: github.com/other/repo" in content
    assert "target_commit:" not in content


def test_flat_add_operation_rejects_input_target_commit(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes = tmp_path / "private-notes"
    (notes / "2024" / "01").mkdir(parents=True)
    disable_git_sync(monkeypatch)
    message = f"---\ntarget_commit: {'f' * 40}\n---\n\n本文"

    with pytest.raises(WebInputError, match="target_commit"):
        add_module.add_entries(
            notes,
            messages=[message],
            target_repo="github.com/example/repo",
            target_commit=_FIXED_HEAD_COMMIT,
            source=None,
            now=_FIXED_DT,
        )
    assert not list(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))


@pytest.mark.parametrize("invalid_commit", ["abc123", "g" * 40, "a" * 41])
def test_flat_add_operation_rejects_non_full_oid(
    invalid_commit: str,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes = tmp_path / "private-notes"
    monkeypatch.setattr(_wi_sync, "repo_lock", lambda *_args, **_kwargs: contextlib.nullcontext())

    with pytest.raises(WebInputError, match="解決済み"):
        add_module.add_entries(
            notes,
            messages=["本文"],
            target_repo="github.com/example/repo",
            target_commit=invalid_commit,
            source=None,
            now=_FIXED_DT,
        )


def test_flat_add_operation_normalizes_frontmatter_target_repo(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    notes = tmp_path / "private-notes"
    (notes / "2024" / "01").mkdir(parents=True)
    disable_git_sync(monkeypatch)

    message = f"---\ntarget_repo: GitHub.com/Example/Repo\nsource: test\n---\n\n{_AGENT_AWI_BODY}"
    generated = add_module.add_entries(
        notes,
        messages=[message],
        target_repo="github.com/example/repo",
        source=None,
        now=_FIXED_DT,
    )
    content = (notes / "2024" / "01" / generated[0]).read_text(encoding="utf-8")

    assert "target_repo: github.com/example/repo" in content

    assert "GitHub.com/Example/Repo" not in content


def test_flat_add_operation_carries_over_unknown_frontmatter_keys(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    notes = tmp_path / "private-notes"
    (notes / "2024" / "01").mkdir(parents=True)
    disable_git_sync(monkeypatch)

    message = (
        "---\ntarget_repo: github.com/example/repo.git\nsource: alert-monitor\n"
        f"alert_keys: github-run:1\n---\n\n{_AGENT_AWI_BODY}"
    )
    generated = add_module.add_entries(
        notes,
        messages=[message],
        target_repo="github.com/example/repo",
        source=None,
        now=_FIXED_DT,
    )
    content = (notes / "2024" / "01" / generated[0]).read_text(encoding="utf-8")

    assert "alert_keys: github-run:1" in content

    assert "target_repo: github.com/example/repo" in content
    assert "github.com/example/repo.git" not in content
    assert content.index("source: alert-monitor") < content.index("alert_keys: github-run:1")


def test_flat_add_operation_preserves_nonreserved_frontmatter_for_cross_repository_transfer(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes = tmp_path / "private-notes"
    (notes / "2024" / "01").mkdir(parents=True)
    disable_git_sync(monkeypatch)
    message = (
        f"---\ntarget_repo: github.com/target/repo\nsource: alert-monitor\nalert_keys: github-run:1\n---\n\n{_AGENT_AWI_BODY}"
    )

    generated = add_module.add_entries(
        notes,
        messages=[message],
        target_repo="github.com/target/repo",
        source=None,
        now=_FIXED_DT,
    )

    parsed = frontmatter.parse_frontmatter((notes / "2024" / "01" / generated[0]).read_text(encoding="utf-8"))
    assert parsed is not None
    data, body = parsed
    assert data["target_repo"] == "github.com/target/repo"
    assert data["source"] == "alert-monitor"
    assert data["alert_keys"] == "github-run:1"
    assert body.strip() == _AGENT_AWI_BODY


def test_flat_add_operation_rejects_input_queue_schedule(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes = tmp_path / "private-notes"
    (notes / "2024" / "01").mkdir(parents=True)
    disable_git_sync(monkeypatch)
    message = (
        "---\ntarget_repo: github.com/example/repo\nqueue_schedule:\n  type: normal\nalert_keys: github-run:1\n---\n\n本文\n"
    )

    with pytest.raises(WebInputError, match="queue_schedule") as error:
        add_module.add_entries(
            notes,
            messages=[message],
            target_repo="github.com/example/repo",
            source=None,
            now=_FIXED_DT,
        )
    assert "--batch" in error.value.next_action
    assert not list(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))


def test_cli_add_accepts_matching_default_awi_type(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _invoke_add_body_file(monkeypatch, tmp_path, "---\ntype: awi\n---\n\n# 確認\n\n本文")
    [saved] = (tmp_path / "private-notes").glob("*/*/*.md")
    assert saved.read_text(encoding="utf-8").splitlines().count("type: awi") == 1


@pytest.mark.parametrize(
    ("reserved_key", "reserved_value"),
    [
        ("type", "awi"),
        ("state", "processing"),
        ("scope", "agent"),
        ("question_type", "yes-no"),
        ("choices", "A,B"),
        ("depends_on", "[]"),
        ("repair_target", "broken.md"),
        ("repair_kind", "frontmatter"),
        ("cooldown_until", "2026-08-15T00:00:00+00:00"),
        ("reservation", "forged"),
        ("reservation_companion", "forged"),
        ("target_commit_history", "forged"),
        ("submitter_session", "forged-session"),
        ("user_rating", "good 2026-12-31T20:00:00+09:00"),
        ("plan_file", "$(atk config get private_notes)/plans/2026/09/forged.md"),
    ],
)
@pytest.mark.parametrize("entry_type", ["awi", "uwi"])
def test_flat_add_operation_rejects_reserved_metadata_atomically(
    reserved_key: str,
    reserved_value: str,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    entry_type: str,
) -> None:
    notes = tmp_path / "private-notes"
    (notes / "2024" / "01").mkdir(parents=True)
    disable_git_sync(monkeypatch)
    if reserved_key == "scope" and entry_type == WI_TYPE_UWI:
        reserved_value = '""'
    if reserved_key == "type" and entry_type == "awi":
        reserved_value = "uwi"
    message = (
        f"---\ntarget_repo: github.com/example/repo\n{reserved_key}: {reserved_value}\nalert_keys: github-run:1\n---\n\n本文\n"
    )

    for messages in ([message, "正常本文"], ["正常本文", message]):
        with pytest.raises(WebInputError, match=reserved_key) as error:
            add_module.add_entries(
                notes,
                messages=messages,
                target_repo="github.com/example/repo",
                source=None,
                now=_FIXED_DT,
                entry_type=entry_type,
                question_type="post-approval" if entry_type == WI_TYPE_UWI else None,
            )
        if reserved_key == "type":
            assert f"{entry_type.upper()}のtypeが本文frontmatterとCLIで一致しません" in error.value.reason
        assert error.value.next_action
        assert not list(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))


def test_add_reports_body_mismatch_when_saved_body_is_altered(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes = tmp_path / "private-notes"
    (notes / "2024" / "01").mkdir(parents=True)
    disable_git_sync(monkeypatch)
    original_read = add_module.read_saved_entry_details  # noqa: SLF001
    captured: dict[str, str] = {}

    def read_after_alteration(path: pathlib.Path, *, expected_body: str) -> dict[str, object | None]:
        captured["expected"] = expected_body
        path.write_text(expected_body.replace("本文", "改文", 1), encoding="utf-8")
        return original_read(path, expected_body=expected_body)

    monkeypatch.setattr(add_module, "read_saved_entry_details", read_after_alteration)
    saved_details: dict[str, dict[str, object | None]] = {}

    with pytest.raises(add_module.WebInputError) as exc_info:
        add_module.add_entries(
            notes,
            messages=[_AGENT_AWI_BODY],
            target_repo="github.com/example/repo",
            source="test",
            now=_FIXED_DT,
            saved_details=saved_details,
        )

    position = captured["expected"].index("本文") + 1
    message = str(exc_info.value)
    assert f"最初の差異: {position}文字目" in message
    assert "送信元本文:" in message
    assert "保存本文:" in message


def test_add_reports_body_match_for_trailing_newline_difference_only(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes = tmp_path / "private-notes"
    (notes / "2024" / "01").mkdir(parents=True)
    disable_git_sync(monkeypatch)
    original_read = add_module.read_saved_entry_details  # noqa: SLF001

    def read_without_trailing_newline(path: pathlib.Path, *, expected_body: str) -> dict[str, object | None]:
        path.write_text(expected_body.removesuffix("\n"), encoding="utf-8")
        return original_read(path, expected_body=expected_body)

    monkeypatch.setattr(add_module, "read_saved_entry_details", read_without_trailing_newline)
    saved_details: dict[str, dict[str, object | None]] = {}

    generated = add_module.add_entries(
        notes,
        messages=[_AGENT_AWI_BODY],
        target_repo="github.com/example/repo",
        source="test",
        now=_FIXED_DT,
        saved_details=saved_details,
    )

    assert (notes / "2024" / "01" / generated[0]).exists()


@pytest.mark.parametrize("input_kind", ["position", "body-file"])
def test_add_reports_body_match_for_crlf_inputs(
    input_kind: str,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes = _prepare_notes(tmp_path, monkeypatch)
    message = _AGENT_AWI_BODY.replace("\n", "\r\n")
    messages: list[str]
    if input_kind == "body-file":
        body_path = tmp_path / "body.md"
        body_path.write_bytes(message.encode())
        messages = add_module.read_body_files([str(body_path)])
    else:
        messages = [message]
    saved_details: dict[str, dict[str, object | None]] = {}

    generated = add_module.add_entries(
        notes,
        messages=messages,
        target_repo="github.com/example/repo",
        source="test",
        now=_FIXED_DT,
        saved_details=saved_details,
    )

    saved = (notes / "2024" / "01" / generated[0]).read_bytes()
    assert b"\r" not in saved
    assert (notes / "2024" / "01" / generated[0]).exists()


def test_cli_add_outputs_source_and_extra_frontmatter(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    message = f"---\ncustom_key: 値\n---\n# 題名\n\n投入本文\n\n{_AGENT_AWI_SECTIONS}"
    _invoke_add_body_file(monkeypatch, tmp_path, message, "--source", "test-source")
    output = capsys.readouterr().out
    assert "    source: test-source\n" in output
    assert '    extra_frontmatter: {"custom_key": "値"}\n' in output


def test_cli_add_outputs_missing_source_and_extra_frontmatter_as_none(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _invoke_add_body_file(monkeypatch, tmp_path, "投入本文")
    output = capsys.readouterr().out
    assert "    source: なし\n" in output
    assert "    extra_frontmatter: なし\n" in output


def test_uwi_uses_the_scope_in_the_body_when_the_option_is_omitted(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    notes = tmp_path / "private-notes"
    disable_git_sync(monkeypatch)
    [filename] = add_module.add_entries(
        notes,
        messages=["---\nscope: review\n---\n\nどちらを選ぶか。"],
        target_repo="github.com/example/repo",
        source=None,
        now=_FIXED_DT,
        entry_type=WI_TYPE_UWI,
        question_type="choice",
        choices="第一案, 第二案",
    )
    [saved] = notes.rglob(filename)
    parsed = frontmatter.parse_frontmatter(saved.read_text(encoding="utf-8"))
    assert parsed is not None and parsed[0]["scope"] == "review"


@pytest.mark.parametrize("question_type", ["choice", "yes-no"])
def test_uwi_accepts_matching_metadata_and_rejects_conflicts(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    question_type: str,
) -> None:
    notes = tmp_path / "private-notes"
    disable_git_sync(monkeypatch)
    message = "---\ntype: uwi\nscope: review\nquestion_type: choice\nchoices: [第一案, 第二案]\n---\n\nどちらを選ぶか。"
    if question_type != "choice":
        with pytest.raises(WebInputError, match="question_type"):
            add_module.add_entries(
                notes,
                messages=[message],
                target_repo="github.com/example/repo",
                source=None,
                now=_FIXED_DT,
                entry_type=WI_TYPE_UWI,
                scope="review",
                question_type=question_type,
                choices="第一案,第二案",
            )
        assert not list(notes.rglob("*.md"))
    else:
        [filename] = add_module.add_entries(
            notes,
            messages=[message],
            target_repo="github.com/example/repo",
            source=None,
            now=_FIXED_DT,
            entry_type=WI_TYPE_UWI,
            scope="review",
            question_type=question_type,
            choices="第一案, 第二案",
        )
        [saved] = notes.rglob(filename)
        parsed = frontmatter.parse_frontmatter(saved.read_text(encoding="utf-8"))
        assert parsed is not None and "choices" not in parsed[0]
        (post,) = uwi_thread.parse(parsed[1]).posts
        assert [choice.label for choice in post.choices] == ["第一案", "第二案"]


def test_add_saved_details_are_read_while_repo_lock_is_held(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    notes = _prepare_notes(tmp_path, monkeypatch)
    monkeypatch.undo()
    monkeypatch.setattr(_wi_sync, "pull", lambda _path: None)
    monkeypatch.setattr(_wi_sync, "commit_and_push", lambda *_args, **_kwargs: None)
    lock_path = _wi_sync.repo_lock_path(notes)
    held_during_saved_reads: list[bool] = []
    original_read_bytes = pathlib.Path.read_bytes

    def read_bytes(path: pathlib.Path) -> bytes:
        if path.parent == notes / "2024" / "01" and path.suffix == ".md":
            probe = filelock.FileLock(lock_path)
            try:
                probe.acquire(timeout=0)
            except filelock.Timeout:
                held_during_saved_reads.append(True)
            else:
                probe.release()
                held_during_saved_reads.append(False)
        return original_read_bytes(path)

    monkeypatch.setattr(pathlib.Path, "read_bytes", read_bytes)
    saved_details: dict[str, dict[str, object | None]] = {}

    add_module.add_entries(
        notes,
        messages=[_AGENT_AWI_BODY],
        target_repo="github.com/example/repo",
        source="test",
        now=_FIXED_DT,
        saved_details=saved_details,
    )

    assert saved_details
    assert held_during_saved_reads
    assert all(held_during_saved_reads)


@pytest.mark.parametrize("kind", ["", "kind: defect", "kind: bug", "kind: feature"])
def test_kind_warning_does_not_prevent_registration(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], kind: str
) -> None:
    _invoke_add_body_file(monkeypatch, tmp_path, f"---\n{kind}\n---\n\n{_AGENT_AWI_BODY}")
    result = capsys.readouterr()
    warnings = [line for line in result.err.splitlines() if line.startswith("警告: AWIのkind")]
    assert "警告: AWIのkind" not in result.out
    if kind in ("", "kind: defect"):
        assert len(warnings) == 1
        assert warnings[0].startswith("警告: AWIのkindが未指定か不正。")
        assert warnings[0].endswith(".mdを未分類として保存した")
        assert "次の操作: 起草時に要望はkind: feature、不具合はkind: bugを指定する" in result.err
    else:
        assert warnings == []


@pytest.mark.parametrize(
    ("header", "options", "expected"),
    [
        ("kind: bug\npriority: low\n", [], ("bug", "low")),
        ("", ["--priority", "low", "--kind", "bug"], ("bug", "low")),
        ("kind: bug\n", ["--kind", "bug", "--priority", "high"], ("bug", "high")),
        ("kind: feature\n", ["--kind", "bug"], None),
        ("priority: high\n", ["--priority", "low"], None),
    ],
)
def test_classification_options_equal_the_frontmatter(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    header: str,
    options: list[str],
    expected: tuple[str, str] | None,
) -> None:
    notes = _setup_notes(tmp_path)
    disable_git_sync(monkeypatch)
    draft = tmp_path / "draft.md"
    draft.write_text(f"---\n{header}---\n\n{_AGENT_AWI_BODY}" if header else _AGENT_AWI_BODY, encoding="utf-8")
    with pytest.raises(SystemExit) as ended:
        atk.main(
            ["wi", "add", "--target-repo", "github.com/example/repo", "--body-file", str(draft), *options],
            home=tmp_path,
            now=_FIXED_DT,
        )
    saved = [frontmatter.parse_frontmatter(path.read_text(encoding="utf-8")) for path in notes.rglob("2*.md")]
    if expected is None:
        assert ended.value.code == 1 and not saved
        return
    [parsed] = saved
    assert ended.value.code == 0 and parsed is not None
    assert (parsed[0]["kind"], parsed[0]["priority"]) == expected
