import json
import pathlib
from collections.abc import Callable

import pytest

from agent_toolkit import atk
from agent_toolkit._atk.wi import add as wi_add
from agent_toolkit._atk.wi import add_cli, frontmatter, layout
from agent_toolkit._testing import git_repository
from agent_toolkit.atk_test import _FIXED_DT, _setup_notes

_NOTE = "登録時に照合しなかった変更:"
_FILES = {
    "docs/guide.md": "手引き\n",
    "src/app.py": "print('app')\n",
    "src/lib/util.py": "VALUE = 1\n",
    "src/libx.py": "VALUE = 2\n",
    "old.md": "旧文書\n",
}


class _Destination:
    def __init__(self, tmp_path: pathlib.Path) -> None:
        self.repo = git_repository.init_repository(
            tmp_path / "repo", initial_branch="main", files=_FILES, commit_message="base"
        )
        self.base = git_repository.git_output(self.repo, "rev-parse", "HEAD")
        git_repository.run_git(self.repo, "remote", "add", "origin", "https://github.com/example/draft-base.git")
        git_repository.run_git(self.repo, "config", "branch.main.remote", "origin")
        git_repository.run_git(self.repo, "config", "branch.main.merge", "refs/heads/main")
        git_repository.run_git(self.repo, "update-ref", "refs/remotes/origin/main", self.base)
        self.upstream = tmp_path / "upstream"
        git_repository.run_git(self.repo, "worktree", "add", "--detach", str(self.upstream), self.base)

    def advance(self, change: Callable[[pathlib.Path], None], message: str = "upstream") -> str:
        change(self.upstream)
        latest = git_repository.commit_all(self.upstream, message)
        git_repository.run_git(self.repo, "update-ref", "refs/remotes/origin/main", latest)
        return latest


def _write(relative: str, content: str = "変更\n") -> Callable[[pathlib.Path], None]:
    def change(root: pathlib.Path) -> None:
        (root / relative).parent.mkdir(parents=True, exist_ok=True)
        (root / relative).write_text(content, encoding="utf-8")

    return change


def _rename(source: str, destination: str) -> Callable[[pathlib.Path], None]:
    def change(root: pathlib.Path) -> None:
        git_repository.run_git(root, "mv", source, destination)

    return change


def _body(reference: str) -> str:
    return f"# 参照した文書を直す\n\n## 反映内容と反映先\n\n{reference}を更新する。\n"


@pytest.fixture(name="destination")
def _destination_fixture(tmp_path: pathlib.Path) -> _Destination:
    git_repository.init_repository(_setup_notes(tmp_path), commit_message="notes")
    return _Destination(tmp_path)


def _add(tmp_path: pathlib.Path, destination: _Destination, *bodies: str, options: tuple[str, ...] = ()) -> int:
    argv = ["wi", "add", "--target-repo", str(destination.repo), "--source", "human"]
    for index, body in enumerate(bodies):
        path = tmp_path / f"body-{index}.md"
        path.write_text(body, encoding="utf-8")
        argv.extend(("--body-file", str(path)))
    with pytest.raises(SystemExit) as status:
        atk.main([*argv, "--draft-base", "main", destination.base, *options], home=tmp_path, now=_FIXED_DT)
    assert isinstance(status.value.code, int)
    return status.value.code


def _saved(tmp_path: pathlib.Path) -> list[str]:
    return [path.read_text(encoding="utf-8") for path in layout.iter_entry_paths(tmp_path / "private-notes")]


def test_equal_basis_is_accepted_without_note(tmp_path, capsys, destination):
    assert _add(tmp_path, destination, _body("`src/app.py`"), options=("--dry-run",)) == 0
    output = capsys.readouterr().out
    assert _NOTE not in output
    assert f"起草の基点: main {destination.base}" in output
    assert _add(tmp_path, destination, _body("`src/app.py`")) == 0
    output = capsys.readouterr().out
    assert _NOTE not in output
    assert f"成功: 1件をinboxへ投入した（起草の基点: main {destination.base}）" in output
    (saved,) = _saved(tmp_path)
    assert f"target_commit: {destination.base}" in saved
    assert _NOTE not in saved


def test_unresolved_upstream_error_identifies_each_requested_basis(tmp_path, capsys, destination):
    later = destination.advance(_write("docs/guide.md"))
    git_repository.run_git(destination.repo, "update-ref", "-d", "refs/remotes/origin/main")
    for oid in (destination.base, later):
        assert _add(tmp_path, destination, _body("`src/app.py`"), options=("--draft-base", "main", oid, "--dry-run")) == 1
        output = capsys.readouterr()
        assert "取得済みの宛先refを解決できない: refs/remotes/origin/main" in output.err
        assert f"起草の基点: main {oid}" in output.err
        assert "成功:" not in output.out
    assert not _saved(tmp_path)


@pytest.mark.parametrize(("changed", "wrong_oid"), [("README.md", False), ("src/app.py", False), ("README.md", True)])
def test_pending_integration_as_basis(tmp_path, capsys, destination, changed, wrong_oid):
    target_tip = destination.advance(_write(changed))
    repo = destination.repo
    git_repository.run_git(repo, "switch", "-c", "integration")
    _write("src/app.py", "統合した変更")(repo)
    integrated = git_repository.commit_all(repo, "unpublished integration")
    git_repository.run_git(repo, "switch", "main")
    basis = target_tip if wrong_oid else integrated
    options = ("--draft-base", "integration", basis)

    assert _add(tmp_path, destination, _body("`src/app.py`"), options=(*options, "--dry-run")) == 0
    preview = capsys.readouterr()
    assert f"起草の基点: integration {basis}" in (preview.err if wrong_oid or changed == "src/app.py" else preview.out)
    if wrong_oid or changed == "src/app.py":
        assert "integration" in preview.err and "警告: 保存時は拒否される" in preview.err
        assert _add(tmp_path, destination, _body("`src/app.py`"), options=options) == 1
        assert not _saved(tmp_path)
    else:
        assert "未取り込み" in preview.out and not preview.err
        assert "共通祖先から" in preview.out
        assert _NOTE not in preview.out
        assert _add(tmp_path, destination, _body("`src/app.py`"), options=options) == 0
        assert f"target_commit: {integrated}" in _saved(tmp_path)[0]


@pytest.mark.parametrize(
    ("reference", "changes"),
    [
        ("`src/app.py`", [_write("docs/guide.md")]),
        ("src の説明は `docs/guide.md`", [_write("src/app.py")]),
        ("`src/lib`と`old.md`", [_write("src/libx.py"), _write("docs/guide.md")]),
        ("src/lib/ と old.md", [_write("docs/guide.md"), _rename("src/app.py", "src/main.py")]),
        ("`rg -n VALUE src/lib`で探し、`src/libx.py`を直す", [_write("src/lib/util.py"), _write("src/app.py")]),
    ],
    ids=["unrelated", "bare-root-directory", "similar-name", "two-commits", "search-scope-directory"],
)
def test_advanced_basis_without_overlap_preserves_body(tmp_path, capsys, destination, reference, changes):
    latest = [destination.advance(change, f"upstream {index}") for index, change in enumerate(changes)][-1]

    assert _add(tmp_path, destination, _body(reference), options=("--dry-run",)) == 0
    preview = capsys.readouterr()
    assert "情報: 起草の基点は取得済みの宛先ref" in preview.out
    assert f"{len(changes)}件のコミット" in preview.out
    assert f"起草の基点: main {destination.base}" in preview.out
    assert latest not in preview.out
    assert _NOTE not in preview.out
    assert not _saved(tmp_path)

    assert _add(tmp_path, destination, _body(reference)) == 0
    output = capsys.readouterr()
    assert "情報: 起草の基点は取得済みの宛先ref" in output.out
    assert f"起草の基点: main {destination.base}" in output.out
    (saved,) = _saved(tmp_path)
    assert f"target_commit: {destination.base}" in saved
    assert latest not in saved
    parsed = frontmatter.parse_frontmatter(saved)
    assert parsed is not None
    assert parsed[1].strip() == _body(reference).strip()


@pytest.mark.parametrize(
    ("reference", "change", "overlapped"),
    [
        ("`src/app.py`", _write("src/app.py"), ["src/app.py"]),
        ("新設する`src/new.py`", _write("src/new.py"), ["src/new.py"]),
        ("`old.md`", _rename("old.md", "docs/old.md"), ["old.md"]),
        ("`docs/old.md`（無いことを確かめた）", _rename("old.md", "docs/old.md"), ["docs/old.md"]),
        ("`rg -n VALUE src/lib`で探し、`src/lib/util.py`を直す", _write("src/lib/util.py"), ["src/lib/util.py"]),
        ("`old.md`", _write("old.md"), ["old.md"]),
    ],
    ids=["modified", "added", "renamed-old", "renamed-new", "named-file-beside-search-scope", "root-file"],
)
def test_advanced_basis_with_overlap_is_rejected(tmp_path, capsys, destination, reference, change, overlapped):
    destination.advance(change)
    for options, code in ((("--dry-run",), 0), ((), 1)):
        assert _add(tmp_path, destination, _body(reference), options=options) == code
        err = capsys.readouterr().err
        assert "原稿の参照するパスを変えた" in err
        assert "1件目の原稿: " + "、".join(overlapped) in err
        assert "重なったファイルを同期先の先端から読み直して原稿を直し" in err
    assert not _saved(tmp_path)


def test_dry_run_extracts_opening_and_warns_on_basis_mismatch(tmp_path, capsys, destination):
    destination.advance(_write("src/app.py"))
    assert _add(tmp_path, destination, _body("`src/app.py`"), options=("--dry-run",)) == 0
    output = capsys.readouterr()
    assert "冒頭本文:" in output.out
    assert "# 参照した文書を直す" in output.out
    assert "警告: 保存時は拒否される: 起草の基点から取得済みの宛先refの先端までの1件のコミットが" in output.err
    assert "警告: 投入前の検証で警告が1件出た（--dry-runのため保存していない）" in output.err
    assert "投入前の検証が成立した" not in output.out
    assert not _saved(tmp_path)


_SCOPED_BODY = (
    "`agent-toolkit:process-wi/references/lanes.md`の手順と`agent-toolkit/skills/process-wi`の入口を、"
    "agent-toolkitとagent-basicsの規範に沿って直す。"
)


def test_broad_directory_mentions_do_not_reject_unrelated_changes(tmp_path, capsys, destination):
    for relative in (
        "agent-toolkit/agent_toolkit/service.py",
        "agent-basics/skills/bugfix/SKILL.md",
        "agent-toolkit/skills/process-wi/references/other.md",
    ):
        destination.advance(_write(relative), relative)
    assert _add(tmp_path, destination, _body(_SCOPED_BODY)) == 0
    assert "原稿の参照するパスと重ならない" in capsys.readouterr().out
    (saved,) = _saved(tmp_path)
    assert _NOTE not in saved
    assert "agent-toolkit/agent_toolkit/service.py" not in saved


@pytest.mark.parametrize(
    ("changed", "overlapped"),
    [
        ("agent-toolkit/skills/process-wi/references/lanes.md", "agent-toolkit/skills/process-wi/references/lanes.md"),
        ("agent-toolkit/skills/process-wi/SKILL.md", "agent-toolkit/skills/process-wi/SKILL.md"),
    ],
    ids=["namespaced-file", "directory-entry"],
)
def test_named_skill_file_and_directory_entry_still_reject(tmp_path, capsys, destination, changed, overlapped):
    destination.advance(_write("agent-toolkit/agent_toolkit/service.py"), "unrelated")
    destination.advance(_write(changed), "named")
    assert _add(tmp_path, destination, _body(_SCOPED_BODY)) == 1
    err = capsys.readouterr().err
    assert f"1件目の原稿: {overlapped}" in err
    assert "service.py" not in err
    assert not _saved(tmp_path)


def test_overlap_is_judged_per_draft(tmp_path, capsys, destination):
    destination.advance(_write("src/app.py"))
    assert _add(tmp_path, destination, _body("`docs/guide.md`"), _body("`src/app.py`")) == 1
    err = capsys.readouterr().err
    assert "2件目の原稿: src/app.py" in err
    assert "1件目の原稿" not in err


def test_body_without_repository_path_is_rejected(tmp_path, capsys, destination):
    destination.advance(_write("docs/guide.md"))
    body = "# 名前だけで参照する\n\n## 反映内容と反映先\n\n`atk wi add`の`refs/remotes/origin/main`と照合する and/or を直す。\n"
    for options, code in ((("--dry-run",), 0), ((), 1)):
        assert _add(tmp_path, destination, body, options=options) == code
        err = capsys.readouterr().err
        assert "1件目の原稿の本文にリポジトリ相対パスが無く" in err
        assert "リポジトリの最上位からのパスで本文に書く" in err
        assert "基点を選び直す" not in err
        assert "重なったファイル" not in err
    assert not _saved(tmp_path)


@pytest.mark.parametrize("reference", ["`src/lib/`", "`src/`と`agent-toolkit/agent_toolkit`の配下"])
def test_body_with_only_directory_mentions_is_rejected(tmp_path, capsys, destination, reference):
    destination.advance(_write("src/lib/util.py"))
    for options, code in ((("--dry-run",), 0), ((), 1)):
        assert _add(tmp_path, destination, _body(reference), options=options) == code
        err = capsys.readouterr().err
        assert "1件目の原稿の本文にリポジトリ相対パスが無く" in err
        assert "原稿の参照するパスを変えた" not in err
    assert not _saved(tmp_path)


@pytest.mark.parametrize("reference", ["`lib/util.py`", "`util.py`", "`lib/`の`util.py`"])
def test_partial_path_is_checked_as_the_only_matching_file(tmp_path, capsys, destination, reference):
    destination.advance(_write("docs/guide.md"))
    for options in (("--dry-run",), ()):
        assert _add(tmp_path, destination, _body(reference), options=options) == 0
        output = capsys.readouterr()
        assert "util.py: src/lib/util.py" in output.out
        assert "リポジトリ相対パスが無く" not in output.err
    assert len(_saved(tmp_path)) == 1

    destination.advance(_write("src/lib/util.py"))
    assert _add(tmp_path, destination, "追記\n\n" + _body(reference)) == 1
    assert "1件目の原稿: src/lib/util.py" in capsys.readouterr().err
    assert len(_saved(tmp_path)) == 1


def test_partial_path_matching_several_files_is_rejected_with_candidates(tmp_path, capsys, destination):
    destination.advance(_write("docs/lib/util.py"))
    for options, code in ((("--dry-run",), 0), ((), 1)):
        assert _add(tmp_path, destination, _body("`lib/util.py`と`libx.py`"), options=options) == code
        err = capsys.readouterr().err
        assert "lib/util.pyに当たるファイルが2件ある: docs/lib/util.py、src/lib/util.py" in err
        assert "リポジトリの最上位からのパスで本文に書く" in err
        assert "基点を選び直す" not in err
    assert not _saved(tmp_path)


def test_basis_not_ancestor_is_rejected(tmp_path, capsys, destination):
    git_repository.run_git(destination.upstream, "checkout", "--quiet", "--orphan", "other")
    destination.advance(_write("docs/guide.md"))
    assert _add(tmp_path, destination, _body("`src/app.py`")) == 1
    err = capsys.readouterr().err
    assert "起草の基点が取得済みの宛先refの祖先でない" in err
    assert "上流があれば取得し" in err
    assert not _saved(tmp_path)


def test_advance_after_dry_run_is_rechecked_on_save(tmp_path, capsys, destination):
    destination.advance(_write("docs/guide.md"))
    assert _add(tmp_path, destination, _body("`src/app.py`"), options=("--dry-run",)) == 0
    capsys.readouterr()
    destination.advance(_write("src/app.py"), "second")
    assert _add(tmp_path, destination, _body("`src/app.py`")) == 1
    err = capsys.readouterr().err
    assert "2件のコミットが、原稿の参照するパスを変えた" in err
    assert "1件目の原稿: src/app.py" in err
    assert not _saved(tmp_path)


_FINDINGS = "## 調査結果と判断根拠"
_COMPLETION = "## 完成条件\n\n1. 文書が直っている。\n"
_QUOTE = "## ユーザー発言の逐語引用\n\n```text\n## 調査結果と判断根拠 はここに置かない\n```\n"
_HEAD = "# 参照した文書を直す\n\nH1直下の説明。\n\n## 反映内容と反映先\n\n`src/app.py`を更新する。\n\n"


@pytest.mark.parametrize(
    "body",
    [
        _HEAD + f"{_FINDINGS}\n\n- 既存の根拠。\n\n" + _COMPLETION + "\n" + _QUOTE,
        _HEAD + _QUOTE,
    ],
    ids=["with-findings", "without-findings"],
)
def test_registration_preserves_findings_and_quote(tmp_path, capsys, destination, body):
    destination.advance(_write("docs/guide.md"))
    assert _add(tmp_path, destination, body, options=("--dry-run",)) == 0
    assert _NOTE not in capsys.readouterr().out
    assert _add(tmp_path, destination, body) == 0
    (saved,) = _saved(tmp_path)
    parsed = frontmatter.parse_frontmatter(saved)
    assert parsed is not None
    assert parsed[1].strip() == body.strip()


@pytest.fixture(name="namespace")
def _namespace(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    (work / "work-contract.md").touch()
    monkeypatch.setattr(wi_add, "resolve_submitter_session", lambda: "draft-test")
    monkeypatch.setattr(add_cli.managed_temp, "find_session_temp", lambda _: work)


@pytest.mark.usefixtures("namespace")
def test_retry_with_only_basis_result_changed_is_not_saved_again(tmp_path, capsys, destination):
    assert _add(tmp_path, destination, _body("`src/app.py`")) == 0
    destination.advance(_write("docs/guide.md"))
    capsys.readouterr()
    assert _add(tmp_path, destination, _body("`src/app.py`")) == 0
    assert "同じ原稿は登録済みのため再登録しなかった" in capsys.readouterr().err
    (saved,) = _saved(tmp_path)
    assert _NOTE not in saved


@pytest.mark.parametrize("explicit_worktree", [False, True])
@pytest.mark.parametrize("unpublished", [False, True])
def test_edit_accepts_updated_basis_in_destination(tmp_path, capsys, destination, monkeypatch, explicit_worktree, unpublished):
    assert _add(tmp_path, destination, _body("src/app.py")) == 0
    (saved,) = layout.iter_entry_paths(tmp_path / "private-notes")
    destination_tip = destination.advance(_write("docs/guide.md"))
    latest = destination_tip
    branch = "main"
    if unpublished:
        branch = "integration"
        git_repository.run_git(destination.repo, "switch", "-c", branch)
        _write("src/app.py", "統合した変更")(destination.repo)
        latest = git_repository.commit_all(destination.repo, "unpublished integration")
        git_repository.run_git(destination.repo, "switch", "main")
        git_repository.run_git(destination.repo, "merge", "--ff-only", destination_tip)
    body_file = tmp_path / "edit.md"
    body_file.write_text(_body("src/app.py"), encoding="utf-8")
    monkeypatch.chdir(destination.repo if not explicit_worktree else tmp_path)
    args = ["wi", "edit", saved.name, "--body-file", str(body_file), "--draft-base", branch, latest]
    if explicit_worktree:
        args += ["--target-repo", str(destination.repo)]
    with pytest.raises(SystemExit) as preview:
        atk.main([*args, "--dry-run"], home=tmp_path, now=_FIXED_DT)
    assert preview.value.code == 0, capsys.readouterr().err
    assert f"target_commit: {destination.base}" in saved.read_text(encoding="utf-8")
    with pytest.raises(SystemExit) as finished:
        atk.main(args, home=tmp_path, now=_FIXED_DT)
    assert finished.value.code == 0, capsys.readouterr().err
    assert f"target_commit: {latest}" in saved.read_text(encoding="utf-8")
    if unpublished:
        capsys.readouterr()
        args = ["wi", "list", "--jsonl", "--with-staleness", "--skip-pull", "--target-repo", str(destination.repo)]
        with pytest.raises(SystemExit) as listed:
            atk.main(args, home=tmp_path, now=_FIXED_DT)
        assert listed.value.code == 0
        row = json.loads(capsys.readouterr().out)
        assert row["filename"] == saved.name
        assert row["staleness"].get("reason") != "history-unavailable"
        assert row["staleness"]["later_commit_count"] == 1


def test_edit_rejects_overlap_and_preserves_old_basis(tmp_path, capsys, destination, monkeypatch):
    assert _add(tmp_path, destination, _body("src/app.py")) == 0
    (saved,) = layout.iter_entry_paths(tmp_path / "private-notes")
    destination.advance(_write("src/app.py"))
    original = saved.read_bytes()
    body_file = tmp_path / "edit.md"
    body_file.write_text(_body("src/app.py"), encoding="utf-8")
    monkeypatch.chdir(destination.repo)
    args = ["wi", "edit", saved.name, "--body-file", str(body_file), "--draft-base", "main", destination.base]
    with pytest.raises(SystemExit) as preview:
        atk.main([*args, "--dry-run"], home=tmp_path, now=_FIXED_DT)
    assert preview.value.code == 0
    assert "保存時は拒否される" in capsys.readouterr().err
    with pytest.raises(SystemExit) as failed:
        atk.main(args, home=tmp_path, now=_FIXED_DT)
    assert failed.value.code == 1
    assert "原稿の参照するパスを変えた" in capsys.readouterr().err
    assert saved.read_bytes() == original


def test_edit_records_basis_for_changed_repo_only_from_new_destination(tmp_path, capsys, destination, monkeypatch):
    assert _add(tmp_path, destination, _body("src/app.py")) == 0
    (saved,) = layout.iter_entry_paths(tmp_path / "private-notes")
    other = _Destination(tmp_path / "other")
    git_repository.run_git(other.repo, "remote", "set-url", "origin", "https://github.com/example/new-destination.git")
    body_file = tmp_path / "edit.md"
    body_file.write_text(
        "---\ntarget_repo: github.com/example/new-destination\n---\n\n" + _body("src/app.py"),
        encoding="utf-8",
    )
    args = ["wi", "edit", saved.name, "--body-file", str(body_file), "--draft-base", "main", other.base]
    original = saved.read_bytes()
    monkeypatch.chdir(destination.repo)
    with pytest.raises(SystemExit) as failure:
        atk.main(args, home=tmp_path, now=_FIXED_DT)
    assert failure.value.code == 1
    assert "編集後のtarget_repoと一致しない" in capsys.readouterr().err
    assert saved.read_bytes() == original
    monkeypatch.chdir(other.repo)
    with pytest.raises(SystemExit) as dry_run:
        atk.main([*args, "--dry-run"], home=tmp_path, now=_FIXED_DT)
    assert dry_run.value.code == 0, capsys.readouterr().err
    assert saved.read_bytes() == original
    with pytest.raises(SystemExit) as success:
        atk.main(args, home=tmp_path, now=_FIXED_DT)
    assert success.value.code == 0, capsys.readouterr().err
    content = saved.read_text(encoding="utf-8")
    assert "target_repo: github.com/example/new-destination" in content
    assert f"target_commit: {other.base}" in content


@pytest.mark.parametrize("form", ["origin/main", "refs/remotes/origin/main"])
def test_fetched_destination_tip_is_accepted_while_local_branch_lags(tmp_path, capsys, destination, form):
    tip = destination.advance(_write("src/app.py"))
    local = git_repository.git_output(destination.repo, "rev-parse", "refs/heads/main")
    options = ("--draft-base", form, tip)
    assert _add(tmp_path, destination, _body("`src/app.py`"), options=(*options, "--dry-run")) == 0
    preview = capsys.readouterr()
    assert not preview.err
    assert _add(tmp_path, destination, _body("`src/app.py`"), options=options) == 0
    assert f"target_commit: {tip}" in _saved(tmp_path)[0]
    assert git_repository.git_output(destination.repo, "rev-parse", "refs/heads/main") == local
    assert git_repository.git_output(destination.repo, "rev-parse", "refs/remotes/origin/main") == tip


def test_fetched_destination_ref_rejects_oid_outside_its_history(tmp_path, capsys, destination):
    destination.advance(_write("docs/guide.md"))
    git_repository.run_git(destination.repo, "switch", "-c", "side")
    _write("src/app.py", "別ブランチ")(destination.repo)
    side = git_repository.commit_all(destination.repo, "side")
    git_repository.run_git(destination.repo, "switch", "main")
    assert _add(tmp_path, destination, _body("`src/app.py`"), options=("--draft-base", "origin/main", side)) == 1
    assert "先端または祖先でない" in capsys.readouterr().err
    assert not _saved(tmp_path)
