import pathlib
import subprocess
from collections.abc import Callable

import pytest

from agent_toolkit import atk
from agent_toolkit._atk.wi import frontmatter
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.wi_bodies import AGENT_AWI_BODY, question_json
from agent_toolkit._testing.wi_mutations_content_support import _edit_body_args
from agent_toolkit.atk_test import _FIXED_DT, _make_subprocess_fake, _setup_notes, _write_awi_file

_PROSE = "{{REVIEW}} と <要約> の未置換を含む行。"
_WARNED = "未置換のプレースホルダーらしい語がある"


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
        file_option = "--question-file" if message.startswith("{") else "--body-file"
        argv = ["wi", "add", "--target-repo=github.com/example/repo", "--dry-run", *options, file_option, str(path)]
        with pytest.raises(SystemExit) as result:
            atk.main(argv, home=tmp_path, now=_FIXED_DT)
        assert isinstance(result.value.code, int)
        return result.value.code

    return add


def test_add_dry_run_warns_once_about_placeholder_in_prose(add: Callable[..., int], capsys: pytest.CaptureFixture[str]) -> None:
    assert add(_awi(_PROSE)) == 0
    err = capsys.readouterr().err
    assert err.count(_WARNED) == 1 and "がある: {{REVIEW}}\n" in err and "投入前なら原稿を" in err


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
    assert add(_awi("本文の補足。", sections=f"\n## ユーザー発言の逐語引用\n\n> {_PROSE}\n")) == 0


@pytest.mark.parametrize("extra", ["参照は{{key:missing}}とする。", "参照は`{{key:missing}}`とする。"])
def test_key_references_keep_their_current_resolution(
    add: Callable[..., int], capsys: pytest.CaptureFixture[str], extra: str
) -> None:
    assert add(_awi(extra)) == 1
    err = capsys.readouterr().err
    assert "本文に指定したキーが無い: missing" in err
    assert _WARNED not in err


@pytest.mark.parametrize(
    ("message", "options"),
    [
        (_awi(_PROSE, source="human"), ()),
        (question_json(_PROSE, body=_PROSE), ("--type=uwi", "--source=agent")),
    ],
)
def test_human_awi_and_uwi_keep_placeholders(add: Callable[..., int], message: str, options: tuple[str, ...]) -> None:
    assert add(message, *options) == 0


@pytest.fixture(name="stored")
def _stored_fixture(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    notes = _setup_notes(tmp_path)
    monkeypatch.setenv("AI_AGENT", "1")
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
    return notes


def test_edit_saves_and_warns_about_placeholder_in_replaced_body(
    stored: pathlib.Path, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write_awi_file(stored, "edit.md", body=AGENT_AWI_BODY, source="agent")

    with pytest.raises(SystemExit) as result:
        atk.main(_edit_body_args(tmp_path, "edit.md", f"{AGENT_AWI_BODY}\n\n{_PROSE}"), home=tmp_path)

    assert result.value.code == 0
    assert capsys.readouterr().err.count(_WARNED) == 1
    assert _PROSE in path.read_text(encoding="utf-8")


def test_append_warns_only_about_the_appended_body(
    stored: pathlib.Path, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write_awi_file(stored, "append.md", body=f"{AGENT_AWI_BODY}\n\n保存済みの{{{{TODO}}}}", source="agent")

    for message, warned in ((_PROSE, True), ("問題の無い追記", False)):
        with pytest.raises(SystemExit) as result:
            atk.main(_edit_body_args(tmp_path, "append.md", message, append=True), home=tmp_path)
        assert result.value.code == 0
        assert (f"追記する本文に{_WARNED}: {{{{REVIEW}}}}" in capsys.readouterr().err) == warned
        assert path.read_text(encoding="utf-8").endswith(message)


def test_key_references_resolve_in_prose_and_code(add: Callable[..., int], tmp_path: pathlib.Path) -> None:
    first = frontmatter.serialize_frontmatter(
        {"key": "A", "needs": ["B"], "source": "agent"}, f"\n{AGENT_AWI_BODY}\n\n地の文{{{{key:B}}}}とコード`{{{{key:B}}}}`。\n"
    )
    second = frontmatter.serialize_frontmatter({"key": "B", "source": "agent"}, f"\n{AGENT_AWI_BODY}\n")
    other = tmp_path / "second.md"
    other.write_text(second, encoding="utf-8")
    assert add(first, "--body-file", str(other)) == 0


def test_append_accepts_any_requirement_heading(stored: pathlib.Path, tmp_path: pathlib.Path) -> None:
    path = _write_awi_file(stored, "append.md", body=AGENT_AWI_BODY, source="agent")
    appendix = "## 追記: 足す\n\n### 反映内容3への追加: 理由\n\n- 足す。"

    with pytest.raises(SystemExit) as accepted:
        atk.main(_edit_body_args(tmp_path, "append.md", appendix, append=True), home=tmp_path)

    assert accepted.value.code == 0
    assert path.read_text(encoding="utf-8").endswith(appendix)


_TEMPORARY = "/home/user/.cache/agent-toolkit/managed-temp/session-1/draft.html"
_EXPIRES = "7日で消える一時領域のパスがある"


@pytest.mark.parametrize(
    ("extra", "path"),
    [
        (f"試作は{_TEMPORARY}を読む。", _TEMPORARY),
        (f"試作は`{_TEMPORARY}`。", _TEMPORARY),
        ("試作は`managed-temp/session-1/dir/`にある。", "managed-temp/session-1/dir"),
        (r"`C:\Users\user\AppData\managed-temp\session-1\draft.html`", r"managed-temp\session-1\draft.html"),
        (f"{_TEMPORARY}を読む。\n\n再び{_TEMPORARY}を読む。", f"{_TEMPORARY}（2か所）"),
        ("一時ファイルはmanaged-tempへ置き、`managed-temp/session-1`を消す。", None),
        (f"```sh\ncat {_TEMPORARY}\n```", None),
        (f"## ユーザー発言の逐語引用\n\n> {_TEMPORARY}を見て", None),
    ],
)
def test_agent_add_warns_about_expiring_paths(
    add: Callable[..., int],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    extra: str,
    path: str | None,
) -> None:
    monkeypatch.setenv("AI_AGENT", "1")
    assert add(_awi("", sections=f"\n{extra}\n")) == 0
    err = capsys.readouterr().err
    assert err.count(_EXPIRES) == (path is not None)
    assert path is None or (path in err and "原稿と同じディレクトリ" in err)


def test_edit_warns_only_about_newly_written_expiring_paths(
    stored: pathlib.Path, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_awi_file(stored, "edit.md", body=f"{AGENT_AWI_BODY}\n\n保存済み: {_TEMPORARY}", source="agent")
    other = _TEMPORARY.replace("draft", "other")
    for message, append in ((f"{AGENT_AWI_BODY}\n\n{_TEMPORARY}と{other}", False), (f"続き: {_TEMPORARY}2", True)):
        with pytest.raises(SystemExit) as result:
            atk.main(_edit_body_args(tmp_path, "edit.md", message, append=append), home=tmp_path)
        assert result.value.code == 0
        (line,) = [line for line in capsys.readouterr().err.splitlines() if _EXPIRES in line]
        assert (f"{_TEMPORARY}2" if append else other) in line and f"{_TEMPORARY}、" not in line
