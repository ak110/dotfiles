import pathlib
import subprocess
from collections.abc import Callable

import pytest

from agent_toolkit import atk
from agent_toolkit._atk.wi import frontmatter, layout
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.wi_bodies import AGENT_AWI_BODY, question_json
from agent_toolkit._testing.wi_mutations_content_support import _edit_body_args
from agent_toolkit.atk_test import _FIXED_DT, _make_subprocess_fake, _setup_notes, _write_awi_file

_PROSE = "{{REVIEW}} と <要約> の未置換を含む行。"
_REJECTED = "未置換のプレースホルダーが残っています"


def _awi(extra: str, *, sections: str = "", source: str | None = "agent") -> str:
    metadata: dict[str, object] = {"source": source} if source is not None else {}
    body = f"\n{AGENT_AWI_BODY}\n\n{extra}\n{sections}"
    return frontmatter.serialize_frontmatter(metadata, body) if metadata else body


@pytest.fixture(name="add")
def _add_fixture(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> Callable[..., int]:
    notes = _setup_notes(tmp_path)
    git_repository.init_repository(notes)
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))

    def add(message: str, *options: str) -> int:
        path = tmp_path / "draft.md"
        path.write_text(message, encoding="utf-8")
        # 質問の入力（JSON）は--question-file、それ以外の原稿は--body-fileで渡す。  pyfltr: allow-comment
        file_option = "--question-file" if message.startswith("{") else "--body-file"
        argv = ["wi", "add", "--target-repo=github.com/example/repo", "--dry-run", *options, file_option, str(path)]
        with pytest.raises(SystemExit) as result:
            atk.main(argv, home=tmp_path, now=_FIXED_DT)
        assert isinstance(result.value.code, int)
        return result.value.code

    return add


def test_add_dry_run_rejects_placeholder_in_prose(add: Callable[..., int], capsys: pytest.CaptureFixture[str]) -> None:
    assert add(_awi(_PROSE)) == 1
    err = capsys.readouterr().err
    assert _REJECTED in err and "{{REVIEW}}" in err and "行目" in err
    assert "コードブロックで囲む" in err


@pytest.mark.parametrize(
    "extra",
    [
        "引用は`{{REVIEW}}`のように書く。",
        "`git log --format={{commit}}`の出力を使う。",
        "```text\n{{REVIEW}} と <要約> の未置換を含む行。\n```",
    ],
)
def test_add_dry_run_accepts_placeholder_in_code(add: Callable[..., int], extra: str) -> None:
    assert add(_awi(extra)) == 0


def test_add_dry_run_accepts_placeholder_in_verbatim_quote_section(add: Callable[..., int]) -> None:
    assert add(_awi("本文の補足。", sections=f"\n## ユーザー指摘の逐語引用\n\n> {_PROSE}\n")) == 0


@pytest.mark.parametrize("extra", ["参照は{{key:missing}}とする。", "参照は`{{key:missing}}`とする。"])
def test_key_references_keep_their_current_resolution(
    add: Callable[..., int], capsys: pytest.CaptureFixture[str], extra: str
) -> None:
    assert add(_awi(extra)) == 1
    err = capsys.readouterr().err
    assert "本文に指定したキーが無い: missing" in err
    assert _REJECTED not in err


@pytest.mark.parametrize(
    ("message", "options"),
    [
        (_awi(_PROSE, source="human"), ()),
        (question_json(_PROSE, body=_PROSE), ("--type=uwi", "--source=agent")),
    ],
)
def test_human_awi_and_uwi_keep_placeholders(add: Callable[..., int], message: str, options: tuple[str, ...]) -> None:
    assert add(message, *options) == 0


def test_batch_rejects_placeholder_in_prose(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    notes = _setup_notes(tmp_path)
    git_repository.init_repository(notes)
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    entry = frontmatter.serialize_frontmatter(
        {"type": "awi", "target_repo": "github.com/example/repo", "source": "agent"}, f"\n{AGENT_AWI_BODY}\n\n{_PROSE}\n"
    )
    batch = tmp_path / "batch.md"
    batch.write_text(f"### 20240101-000000-001.md\n{entry}", encoding="utf-8")

    with pytest.raises(SystemExit) as result:
        atk.main(["wi", "add", "--batch", "--body-file", str(batch)], home=tmp_path, now=_FIXED_DT)

    assert result.value.code == 1
    assert _REJECTED in capsys.readouterr().err
    assert not list(layout.iter_entry_paths(notes))


@pytest.fixture(name="stored")
def _stored_fixture(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    notes = _setup_notes(tmp_path)
    monkeypatch.setenv("AI_AGENT", "1")
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
    return notes


def test_edit_rejects_placeholder_in_replaced_body(
    stored: pathlib.Path, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write_awi_file(stored, "edit.md", body=AGENT_AWI_BODY, source="agent")
    before = path.read_bytes()

    with pytest.raises(SystemExit) as result:
        atk.main(_edit_body_args(tmp_path, "edit.md", f"{AGENT_AWI_BODY}\n\n{_PROSE}"), home=tmp_path)

    assert result.value.code == 1
    assert _REJECTED in capsys.readouterr().err
    assert path.read_bytes() == before


def test_append_judges_only_the_appended_body(
    stored: pathlib.Path, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write_awi_file(stored, "append.md", body=f"{AGENT_AWI_BODY}\n\n保存済みの{{{{TODO}}}}", source="agent")
    before = path.read_bytes()

    with pytest.raises(SystemExit) as rejected:
        atk.main(_edit_body_args(tmp_path, "append.md", _PROSE, append=True), home=tmp_path)
    assert rejected.value.code == 1
    assert "追記する本文に未置換のプレースホルダーが残っています: 1行目の{{REVIEW}}" in capsys.readouterr().err
    assert path.read_bytes() == before

    with pytest.raises(SystemExit) as accepted:
        atk.main(_edit_body_args(tmp_path, "append.md", "問題の無い追記", append=True), home=tmp_path)
    assert accepted.value.code == 0
    assert path.read_text(encoding="utf-8").endswith("問題の無い追記")


def test_key_references_resolve_in_prose_and_code(add: Callable[..., int], tmp_path: pathlib.Path) -> None:
    first = frontmatter.serialize_frontmatter(
        {"key": "A", "needs": ["B"], "source": "agent"}, f"\n{AGENT_AWI_BODY}\n\n地の文{{{{key:B}}}}とコード`{{{{key:B}}}}`。\n"
    )
    second = frontmatter.serialize_frontmatter({"key": "B", "source": "agent"}, f"\n{AGENT_AWI_BODY}\n")
    other = tmp_path / "second.md"
    other.write_text(second, encoding="utf-8")
    assert add(first, "--body-file", str(other)) == 0


def test_append_rejects_appendix_requirement_heading_outside_the_decided_names(
    stored: pathlib.Path, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write_awi_file(stored, "append.md", body=AGENT_AWI_BODY, source="agent")
    before = path.read_bytes()

    with pytest.raises(SystemExit) as rejected:
        atk.main(
            _edit_body_args(tmp_path, "append.md", "## 追記: 足す\n\n### 反映内容3への追加: 理由\n\n- 足す。", append=True),
            home=tmp_path,
        )
    assert rejected.value.code == 1
    error = capsys.readouterr().err
    assert "「## 追記: 足す」の下の「### 反映内容3への追加: 理由」" in error
    assert "### 反映内容と反映先（追加）・### 完成条件（追加）・### ユーザー指摘の逐語引用（追加）" in error
    assert path.read_bytes() == before

    appendix = "## 追記: 足す\n\n### 反映内容と反映先（追加）\n\n3. 足す。\n\n### 原因分析（追加）\n\n- 原因。"
    with pytest.raises(SystemExit) as accepted:
        atk.main(_edit_body_args(tmp_path, "append.md", appendix, append=True), home=tmp_path)
    assert accepted.value.code == 0
    assert path.read_text(encoding="utf-8").endswith("- 原因。")
