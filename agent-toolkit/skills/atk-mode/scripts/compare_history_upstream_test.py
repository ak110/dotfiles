# pylint: disable=useless-import-alias  # pytestのfixtureを試験モジュールの名前空間へ登録するため。
"""履歴比較で上流に存在する変更の保持を検証する。"""

import json
import pathlib

import pytest
from agent_toolkit._testing.history_compare_support import _commit, _commit_files, _compare, _git
from agent_toolkit._testing.history_compare_support import _repo as _repo


@pytest.mark.parametrize("upstream_text", ["依存変更\n", "別変更\n", "依存変更 \n"])
def test_rebase_keeps_mapping_for_dependency_already_upstream(
    repo: pathlib.Path, tmp_path: pathlib.Path, upstream_text: str
) -> None:
    base = _git(repo, "rev-parse", "HEAD")
    dependency = _commit(repo, "dependency.txt", "依存変更\n", "依存更新")
    old_head = _commit(repo, "implementation.txt", "実装\n", "実装")
    _git(repo, "checkout", "-b", "upstream", base)
    new_base = _commit(repo, "dependency.txt", upstream_text, "上流の依存更新")
    new_head = _commit(repo, "implementation.txt", "実装\n", "実装")
    output = tmp_path / "dependency-map.json"

    result = _compare(repo, output, "rebase", (base, old_head, new_base, new_head))

    if upstream_text == "依存変更\n":
        assert result == 0
        assert json.loads(output.read_text()) == {dependency: new_base, old_head: new_head}
    else:
        assert result == 1
        assert not output.exists()


@pytest.mark.parametrize("upstream_text", ["依存変更\n", "依存変更 \n"])
def test_rebase_all_commits_already_upstream(repo: pathlib.Path, tmp_path: pathlib.Path, upstream_text: str) -> None:
    base = _git(repo, "rev-parse", "HEAD")
    old_head = _commit(repo, "dependency.txt", "依存変更\n", "依存更新")
    _git(repo, "checkout", "-b", "upstream", base)
    new_base = _commit(repo, "dependency.txt", upstream_text, "上流の依存更新")
    output = tmp_path / "all-upstream-map.json"

    result = _compare(repo, output, "rebase", (base, old_head, new_base, new_base))

    if upstream_text == "依存変更\n":
        assert result == 0
        assert json.loads(output.read_text(encoding="utf-8")) == {old_head: new_base}
    else:
        assert result == 1
        assert not output.exists()


@pytest.mark.parametrize("loss", ["revert", "merge-discard"])
def test_rebase_rejects_upstream_dependency_not_retained_at_base(repo: pathlib.Path, tmp_path: pathlib.Path, loss: str) -> None:
    base = _git(repo, "rev-parse", "HEAD")
    _commit(repo, "dependency.txt", "依存変更\n", "依存更新")
    old_head = _commit(repo, "implementation.txt", "実装\n", "実装")
    _git(repo, "checkout", "-b", "upstream", base)
    dependency = _commit(repo, "dependency.txt", "依存変更\n", "上流の依存更新")
    if loss == "revert":
        _git(repo, "revert", "--no-edit", dependency)
    else:
        _git(repo, "checkout", "-b", "integration", base)
        _git(repo, "merge", "--no-ff", "-s", "ours", "upstream", "-m", "依存変更を不採用とする統合")
    new_base = _git(repo, "rev-parse", "HEAD")
    new_head = _commit(repo, "implementation.txt", "実装\n", "実装")
    output = tmp_path / "lost-dependency-map.json"

    assert _compare(repo, output, "rebase", (base, old_head, new_base, new_head)) == 1
    assert not output.exists()


def test_rebase_rejects_ambiguous_upstream_mapping(repo: pathlib.Path, tmp_path: pathlib.Path) -> None:
    base = _git(repo, "rev-parse", "HEAD")
    old_head = _commit(repo, "dependency.txt", "依存変更\n", "依存更新")
    _git(repo, "checkout", "-b", "upstream", base)
    first = _commit(repo, "dependency.txt", "依存変更\n", "最初の追加")
    _git(repo, "revert", "--no-edit", first)
    new_base = _commit(repo, "dependency.txt", "依存変更\n", "再追加")
    output = tmp_path / "ambiguous-map.json"
    assert _compare(repo, output, "rebase", (base, old_head, new_base, new_base)) == 1
    assert not output.exists()


_SHARED_LINES = [f"行{index}" for index in range(1, 13)]


def _omitted_upstream_series(
    repo: pathlib.Path, later_edit: str, all_skipped: bool
) -> tuple[tuple[str, str, str, str], str, str]:
    before = _SHARED_LINES
    changed = ["行1を変更", *before[1:]]
    base = _commit(repo, "shared.txt", "".join(f"{line}\n" for line in before), "準備")
    omitted = _commit(repo, "shared.txt", "".join(f"{line}\n" for line in changed), "対象変更")
    old_head = omitted if all_skipped else _commit(repo, "feature.txt", "成果\n", "実装")
    _git(repo, "checkout", "-b", "upstream", base)
    upstream = _commit(repo, "shared.txt", "".join(f"{line}\n" for line in changed), "上流対象変更")
    edited = list(changed)
    if later_edit == "other-path":
        new_base = _commit(repo, "unrelated.txt", "独立編集\n", "独立した後続編集")
    elif later_edit == "revert-and-context":
        _git(repo, "revert", "--no-edit", upstream)
        reverted = list(before)
        reverted[1] = "後続編集"
        new_base = _commit(repo, "shared.txt", "".join(f"{line}\n" for line in reverted), "取消し後の文脈編集")
    else:
        index = {"same-path-far": 11, "same-path-context": 1, "same-path-overlap": 0}[later_edit]
        edited[index] = "後続編集"
        new_base = _commit(repo, "shared.txt", "".join(f"{line}\n" for line in edited), "後続編集")
    new_head = new_base if all_skipped else _commit(repo, "feature.txt", "成果\n", "実装")
    return (base, old_head, new_base, new_head), omitted, upstream


@pytest.mark.parametrize(
    ("later_edit", "accepted"),
    [
        ("other-path", True),
        ("same-path-far", True),
        ("same-path-context", False),
        ("same-path-overlap", False),
        ("revert-and-context", False),
    ],
)
@pytest.mark.parametrize("all_skipped", [False, True])
def test_upstream_retention_judges_omitted_change_itself(
    repo: pathlib.Path, tmp_path: pathlib.Path, later_edit: str, all_skipped: bool, accepted: bool
) -> None:
    bases, omitted, upstream = _omitted_upstream_series(repo, later_edit, all_skipped)
    output = tmp_path / "retention-map.json"
    code = _compare(repo, output, "rebase", bases)
    if accepted:
        assert code == 0
        expected = {omitted: upstream}
        if not all_skipped:
            expected[bases[1]] = bases[3]
        assert json.loads(output.read_text(encoding="utf-8")) == expected
    else:
        assert code == 1
        assert not output.exists()


@pytest.mark.parametrize("later_edit", ["same-path-context", "same-path-overlap"])
@pytest.mark.parametrize("all_skipped", [False, True])
def test_upstream_rewrite_is_accepted_only_when_resolved_conflict_names_it(
    repo: pathlib.Path, tmp_path: pathlib.Path, later_edit: str, all_skipped: bool
) -> None:
    bases, omitted, upstream = _omitted_upstream_series(repo, later_edit, all_skipped)
    output = tmp_path / "rewrite-map.json"
    assert _compare(repo, output, "rebase", bases, "--resolved-conflict", omitted) == 0
    expected = {omitted: upstream}
    if not all_skipped:
        expected[bases[1]] = bases[3]
    assert json.loads(output.read_text(encoding="utf-8")) == expected


def test_upstream_rewrite_acknowledgement_rejects_exclude_path(
    repo: pathlib.Path, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    shared = "".join(f"{line}\n" for line in _SHARED_LINES)
    changed = "".join(f"{line}\n" for line in ["行1を変更", *_SHARED_LINES[1:]])
    base = _commit_files(repo, {"shared.txt": shared, "extra.txt": "元\n"}, "準備")
    omitted = _commit_files(repo, {"shared.txt": changed, "extra.txt": "変更\n"}, "対象変更")
    _git(repo, "checkout", "-b", "upstream", base)
    _commit_files(repo, {"shared.txt": changed, "extra.txt": "変更\n"}, "上流対象変更")
    rewritten = "".join(f"{line}\n" for line in ["後続編集", *_SHARED_LINES[1:]])
    new_base = _commit(repo, "shared.txt", rewritten, "後続編集")
    output = tmp_path / "rewrite-exclude-map.json"
    capsys.readouterr()
    code = _compare(
        repo,
        output,
        "rebase",
        (base, omitted, new_base, new_base),
        "--resolved-conflict",
        omitted,
        "--exclude-path",
        omitted,
        "extra.txt",
    )
    assert code == 1
    assert "併用できません" in capsys.readouterr().err
    assert not output.exists()


def test_upstream_rewrite_acknowledgement_does_not_accept_plain_revert(repo: pathlib.Path, tmp_path: pathlib.Path) -> None:
    base = _commit(repo, "shared.txt", "".join(f"{line}\n" for line in _SHARED_LINES), "準備")
    changed = "".join(f"{line}\n" for line in ["行1を変更", *_SHARED_LINES[1:]])
    omitted = _commit(repo, "shared.txt", changed, "対象変更")
    old_head = _commit(repo, "feature.txt", "成果\n", "実装")
    _git(repo, "checkout", "-b", "upstream", base)
    upstream = _commit(repo, "shared.txt", changed, "上流対象変更")
    _git(repo, "revert", "--no-edit", upstream)
    new_base = _git(repo, "rev-parse", "HEAD")
    new_head = _commit(repo, "feature.txt", "成果\n", "実装")
    output = tmp_path / "revert-map.json"
    assert _compare(repo, output, "rebase", (base, old_head, new_base, new_head), "--resolved-conflict", omitted) == 1
    assert not output.exists()


def test_upstream_retention_ignores_diff_prefix_configuration(repo: pathlib.Path, tmp_path: pathlib.Path) -> None:
    _git(repo, "config", "diff.noprefix", "true")
    base = _commit(repo, "shared.txt", "".join(f"{line}\n" for line in _SHARED_LINES), "準備")
    changed = "".join(f"{line}\n" for line in ["行1を変更", *_SHARED_LINES[1:]])
    omitted = _commit(repo, "shared.txt", changed, "対象変更")
    _git(repo, "checkout", "-b", "upstream", base)
    upstream = _commit(repo, "shared.txt", changed, "上流対象変更")
    output = tmp_path / "noprefix-map.json"
    assert _compare(repo, output, "rebase", (base, omitted, upstream, upstream)) == 0
    assert json.loads(output.read_text(encoding="utf-8")) == {omitted: upstream}
