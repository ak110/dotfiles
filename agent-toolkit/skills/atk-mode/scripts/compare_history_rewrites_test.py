# pylint: disable=useless-import-alias  # pytestのfixtureを試験モジュールの名前空間へ登録するため。

import json
import os
import pathlib
import subprocess

import pytest
from agent_toolkit._testing.history_compare_support import _commit, _compare, _git
from agent_toolkit._testing.history_compare_support import _repo as _repo

# 手順書`history-rewrite.md`がautosquashに指示する、`<base>`を除くGitの引数。
AUTOSQUASH_ARGUMENTS = ("-c", "submodule.recurse=false", "-c", "rebase.updateRefs=false", "rebase", "-i", "--autosquash")


def _autosquash(repo: pathlib.Path, base: str) -> None:
    """手順書と同じ引数で、編集を素通しする`GIT_SEQUENCE_EDITOR`のautosquashを実行する。"""
    _git(repo, "config", "rebase.updateRefs", "true")
    _git(repo, "branch", "retained", "HEAD~1")
    retained = _git(repo, "rev-parse", "refs/heads/retained")
    tree = _git(repo, "rev-parse", "HEAD^{tree}")
    subprocess.run(
        ["git", "-C", str(repo), *AUTOSQUASH_ARGUMENTS, base],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        env={**os.environ, "GIT_SEQUENCE_EDITOR": ":", "GIT_EDITOR": "true"},
        timeout=30,
    )
    assert _git(repo, "rev-parse", "refs/heads/retained") == retained
    assert _git(repo, "rev-parse", "HEAD^{tree}") == tree
    subjects = _git(repo, "log", "--format=%s", f"{base}..HEAD").splitlines()
    assert not any(subject.startswith(("fixup! ", "squash! ", "amend! ")) for subject in subjects)


@pytest.mark.parametrize("violation", ["tree", "count", "control", "patch", "ambiguous", "outside"])
@pytest.mark.cpu_limit(
    2.0,
    reason=(
        "最小の実commit系列でtree/親/OID対応を比較し、履歴の改変" + "と対応漏れを検出する。同群Linux CI所有CPU最大0.406秒。"
    ),
)
def test_autosquash_rejects_each_independent_violation(
    repo: pathlib.Path, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], violation: str
) -> None:
    base = _git(repo, "rev-parse", "HEAD")
    subject = "同じ件名" if violation == "ambiguous" else "一つ目"
    first = _commit(repo, "first.txt", "一", subject)
    second_subject = subject if violation == "ambiguous" else "二つ目"
    _commit(repo, "second.txt", "二", second_subject)
    target = base if violation == "outside" else subject if violation == "ambiguous" else first
    old_head = _commit(repo, "first.txt", "一修正", f"fixup! {target}")
    _git(repo, "checkout", "-b", "invalid", base)
    if violation in {"count", "patch"}:
        (repo / "second.txt").write_text("二", encoding="utf-8")
        _git(repo, "add", "--", "second.txt")
    _commit(repo, "first.txt", "一途中" if violation == "patch" else "一修正", subject)
    if violation != "count":
        if violation == "patch":
            _commit(repo, "first.txt", "一修正", second_subject)
        else:
            _commit(
                repo,
                "second.txt",
                "害" if violation == "tree" else "二",
                "fixup! 残存" if violation == "control" else second_subject,
            )
    output = tmp_path / "invalid.json"
    assert _compare(repo, output, "autosquash", (base, old_head, base, _git(repo, "rev-parse", "HEAD"))) != 0
    assert not output.exists()
    expected = {
        "tree": "tree",
        "count": "新件数",
        "control": "制御件名",
        "patch": "変更内容",
        "ambiguous": "一意",
        "outside": "一意",
    }[violation]
    assert expected in capsys.readouterr().err


@pytest.mark.cpu_limit(
    2.0,
    reason=(
        "最小の実commit系列でtree/親/OID対応を比較し、履歴の改変" + "と対応漏れを検出する。同群Linux CI所有CPU最大0.406秒。"
    ),
)
def test_autosquash_accepts_fixup_near_untouched_change(repo: pathlib.Path, tmp_path: pathlib.Path) -> None:
    base = _commit(repo, "content.txt", "a\nb\nc\nd\ne\n", "準備")
    target = _commit(repo, "content.txt", "A\nb\nc\nd\ne\n", "対象")
    unchanged = _commit(repo, "content.txt", "A\nB\nc\nd\ne\n", "近傍の変更")
    old_head = _commit(repo, "content.txt", "AA\nB\nc\nd\ne\n", "fixup! 対象")
    _git(repo, "checkout", "-b", "rewritten", base)
    rewritten_target = _commit(repo, "content.txt", "AA\nb\nc\nd\ne\n", "対象")
    new_head = _commit(repo, "content.txt", "AA\nB\nc\nd\ne\n", "近傍の変更")
    output = tmp_path / "autosquash.json"
    assert _compare(repo, output, "autosquash", (base, old_head, base, new_head)) == 0
    assert json.loads(output.read_text(encoding="utf-8")) == {
        target: rewritten_target,
        unchanged: new_head,
        old_head: rewritten_target,
    }


@pytest.mark.cpu_limit(
    2.0,
    reason=(
        "最小の実commit系列でtree/親/OID対応を比較し、履歴の改変" + "と対応漏れを検出する。同群Linux CI所有CPU最大0.406秒。"
    ),
)
def test_autosquash_accepts_conflict_resolved_later_change(repo: pathlib.Path, tmp_path: pathlib.Path) -> None:
    """fixup競合の解消後も、後続commitの変更内容を保つ系列を受理する。"""
    base = _commit(repo, "content.txt", "before\ntarget\nlater\nafter\n", "準備")
    target = _commit(repo, "content.txt", "before\ntarget-old\nlater\nafter\n", "対象")
    later = _commit(repo, "content.txt", "before\ntarget-old\nLATER\nafter\n", "後続の変更")
    old_head = _commit(repo, "content.txt", "before\ntarget-fixed\nLATER\nafter\n", "fixup! 対象")
    _git(repo, "checkout", "-b", "resolved", base)
    rewritten_target = _commit(repo, "content.txt", "before\ntarget-fixed\nlater\nafter\n", "対象")
    new_head = _commit(repo, "content.txt", "before\ntarget-fixed\nLATER\nafter\n", "後続の変更")
    output = tmp_path / "resolved-autosquash.json"
    assert _compare(repo, output, "autosquash", (base, old_head, base, new_head)) == 0
    assert json.loads(output.read_text(encoding="utf-8")) == {
        target: rewritten_target,
        later: new_head,
        old_head: rewritten_target,
    }


@pytest.mark.cpu_limit(
    2.0,
    reason=(
        "最小の実commit系列でtree/親/OID対応を比較し、履歴の改変" + "と対応漏れを検出する。同群Linux CI所有CPU最大0.406秒。"
    ),
)
def test_amend_mapping_is_saved_as_one_pair(
    repo: pathlib.Path, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base = _git(repo, "rev-parse", "HEAD")
    old_head = _commit(repo, "first.txt", "一", "一つ目")
    (repo / "first.txt").write_text("一改訂", encoding="utf-8")
    _git(repo, "add", "--", "first.txt")
    _git(repo, "commit", "--amend", "--no-verify", "--no-edit")
    new_head = _git(repo, "rev-parse", "HEAD")
    mapping = tmp_path / "amend.json"
    assert _compare(repo, mapping, "amend", (base, old_head, base, new_head)) == 0
    assert json.loads(mapping.read_text(encoding="utf-8")) == {old_head: new_head}
    capsys.readouterr()


@pytest.fixture
def amended_merge(repo: pathlib.Path) -> tuple[str, str, str, str, str]:
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-b", "topic")
    topic = _commit(repo, "topic.txt", "枝", "枝の作業")
    _git(repo, "checkout", "main")
    _git(repo, "merge", "--no-ff", "--no-edit", "topic")
    old = _git(repo, "rev-parse", "HEAD")
    (repo / "topic.txt").write_text("改訂", encoding="utf-8")
    _git(repo, "add", "--", "topic.txt")
    staged = _git(repo, "write-tree")
    _git(repo, "commit", "--amend", "--no-verify", "--no-edit")
    return base, topic, old, _git(repo, "rev-parse", "HEAD"), staged


def test_amend_of_merge_preserves_parent_order_and_matches_pre_amend_tree(
    repo: pathlib.Path, tmp_path: pathlib.Path, amended_merge: tuple[str, str, str, str, str]
) -> None:
    base, _, old, new, staged = amended_merge
    assert _git(repo, "rev-parse", f"{old}^{{tree}}") != staged
    output = tmp_path / "merge-amend.json"
    assert _compare(repo, output, "amend", (base, old, base, new), "--expected-tree", staged) == 0
    assert json.loads(output.read_text(encoding="utf-8")) == {old: new}


@pytest.mark.parametrize(
    ("violation", "diagnostic"),
    [
        ("parent", "親が順序も含めて一致しません"),
        ("first-parent-order", "第1親"),
        ("remaining-parent-order", "親が順序も含めて一致しません"),
        ("base", "第1親"),
        ("tree", "一致しません"),
        ("missing-tree", "amend後の値で代用せず"),
    ],
)
def test_merge_amend_rejects_each_unverified_input(
    repo: pathlib.Path,
    tmp_path: pathlib.Path,
    amended_merge: tuple[str, str, str, str, str],
    capsys: pytest.CaptureFixture[str],
    violation: str,
    diagnostic: str,
) -> None:
    base, topic, old, new, staged = amended_merge
    expected_tree = ["--expected-tree", staged]
    if violation == "parent":
        new = _git(repo, "commit-tree", staged, "-p", base, "-p", old, "-m", "異なる親")
    elif violation == "first-parent-order":
        new = _git(repo, "commit-tree", staged, "-p", topic, "-p", base, "-m", "入れ替え")
    elif violation == "remaining-parent-order":
        extra = _git(repo, "commit-tree", staged, "-p", base, "-m", "第3親")
        old = _git(repo, "commit-tree", staged, "-p", base, "-p", topic, "-p", extra, "-m", "元の順序")
        new = _git(repo, "commit-tree", staged, "-p", base, "-p", extra, "-p", topic, "-m", "異なる順序")
    elif violation == "base":
        base = topic
    elif violation == "tree":
        expected_tree = ["--expected-tree", _git(repo, "rev-parse", f"{old}^{{tree}}")]
    else:
        expected_tree = []
    output = tmp_path / "merge-amend.json"
    assert _compare(repo, output, "amend", (base, old, base, new), *expected_tree) == 1
    assert not output.exists()
    assert diagnostic in capsys.readouterr().err


@pytest.mark.parametrize("operation", ["rebase", "autosquash"])
def test_series_operations_still_reject_merge_commits(
    repo: pathlib.Path,
    tmp_path: pathlib.Path,
    amended_merge: tuple[str, str, str, str, str],
    operation: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    base, _, old, new, _ = amended_merge
    output = tmp_path / "merge-series.json"
    assert _compare(repo, output, operation, (base, old, base, new)) == 1
    assert not output.exists()
    assert "単一親系列ではありません" in capsys.readouterr().err


@pytest.mark.parametrize("violation", ["base", "count", "same"])
@pytest.mark.cpu_limit(
    2.0,
    reason=(
        "最小の実commit系列でtree/親/OID対応を比較し、履歴の改変" + "と対応漏れを検出する。同群Linux CI所有CPU最大0.406秒。"
    ),
)
def test_amend_rejects_invalid_series(
    repo: pathlib.Path, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], violation: str
) -> None:
    base = _git(repo, "rev-parse", "HEAD")
    old_head = _commit(repo, "first.txt", "一", "一つ目")
    if violation == "base":
        _git(repo, "checkout", "-b", "moved", base)
        new_base = _commit(repo, "upstream.txt", "上流", "上流")
        new_head = _commit(repo, "first.txt", "一改訂", "一つ目")
    elif violation == "count":
        new_base = base
        new_head = _commit(repo, "second.txt", "二", "二つ目")
    else:
        new_base, new_head = base, old_head
    output = tmp_path / "amend.json"
    assert _compare(repo, output, "amend", (base, old_head, new_base, new_head)) != 0
    assert not output.exists()
    error = capsys.readouterr().err
    assert {"base": "base", "count": "1件", "same": "同じOID"}[violation] in error
    assert "次の操作:" in error and "--old-head" in error.split("次の操作:", 1)[1]


@pytest.mark.cpu_limit(
    2.0,
    reason=(
        "最小の実commit系列でtree/親/OID対応を比較し、履歴の改変" + "と対応漏れを検出する。同群Linux CI所有CPU最大0.406秒。"
    ),
)
def test_autosquash_cli_validates_invariants_and_many_to_one_mapping(
    repo: pathlib.Path, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base = _git(repo, "rev-parse", "HEAD")
    first = _commit(repo, "first.txt", "一", "一つ目")
    second = _commit(repo, "second.txt", "二", "二つ目")
    untouched = _commit(repo, "untouched.txt", "三", "三つ目")
    fix_first = _commit(repo, "first.txt", "一修正", f"fixup! {first}")
    old_head = _commit(repo, "second.txt", "二修正", "fixup! 二つ目")
    control = tmp_path / "control.json"
    assert _compare(repo, control, "autosquash", (base, old_head, base, old_head)) != 0
    _autosquash(repo, base)
    series = _git(repo, "rev-list", "--reverse", f"{base}..HEAD").splitlines()
    output = tmp_path / "valid.json"
    assert _compare(repo, output, "autosquash", (base, old_head, base, series[-1])) == 0
    mapping = json.loads(output.read_text(encoding="utf-8"))
    assert mapping == {first: series[0], second: series[1], untouched: series[2], fix_first: series[0], old_head: series[1]}
    wrong_tree = _commit(repo, "extra.txt", "害", "余分")
    invalid = tmp_path / "invalid.json"
    assert _compare(repo, invalid, "autosquash", (base, old_head, base, wrong_tree)) != 0
    assert not control.exists() and not invalid.exists()
    assert "次の操作:" in capsys.readouterr().err
