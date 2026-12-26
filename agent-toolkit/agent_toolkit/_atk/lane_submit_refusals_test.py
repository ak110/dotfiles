"""断る条件を片方だけに置くと、レビューを終えた後の提出で初めて分かり、レビューからやり直すことになる。
条件は`_judge`へ置いて`_CASES`へ足し、確認の後に変わりうるため本実行だけで断るものは、理由を`_RUN_ONLY`へ書く。
pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import ast
import pathlib
import re
import sys
from collections.abc import Callable

import pytest

from agent_toolkit._atk import lane_integration, lane_merge_queue, lane_push, lane_submit, merge_queue_settings
from agent_toolkit._atk.wi import entries, frontmatter
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.process_flow_support import (
    _add_awi,
    _answered_uwi,
    _create_lane,
    _Flow,
    _implement,
)
from agent_toolkit._testing.process_flow_support import _flow as _flow

_RUN_ONLY: dict[tuple[str, str], tuple[int, str]] = {
    ("lane_submit", "submit"): (1, "事前の確認も同じ行を通る（引数の組）"),
    ("lane_submit", "registration"): (1, "事前の確認も同じ行を通る（対象のレーン）"),
    ("lane_submit", "_submit"): (4, "レビューとの差だけを本実行で断る。ほかの3つは、事前の確認も同じ行を通る"),
    ("lane_push", "_publish"): (2, "検証とCIの結果"),
    ("lane_push", "_send"): (1, "確認の後に変わったブランチの先端"),
    ("lane_push", "_wait_ci"): (4, "CIの結果"),
    ("lane_push", "push"): (
        3,
        "判定の後に変わった先端。作業ツリーの有無は、事前の確認も同じ行を通る。取り込み待ちは、事前の確認は`waiting`で示す",
    ),
    ("lane_push", "_continue"): (1, "確認の後に変わったWIの持ち主と状態。先に`_require_continuable`が同じ判定をする"),
    ("lane_push", "_hand_off"): (2, "CIを待つ間に変わった統合先と回答"),
    ("lane_push", "_return"): (2, "CIを待つ間に変わった先端とWI"),
    ("lane_integration", "integrate"): (2, "稼働中の担当と、判定の後に変わった先端"),
    ("lane_integration", "_check_writers"): (1, "稼働中の担当"),
    ("lane_integration", "_checked"): (1, "本実行が作業ツリーに競合を残して断るものを、事前の確認で示す"),
    ("lane_integration", "_land"): (2, "統合先を取り込んだ先端の検査と検証の結果"),
    ("lane_integration", "_merge_target"): (3, "競合。事前の確認は`_checked`が示す。ほかは確認の後に変わった先端"),
    ("lane_integration", "_prepare_merged"): (1, "準備コマンドの結果"),
    ("lane_integration", "_verify"): (3, "検証の結果。検証の不足は`_judge`が先に断る"),
    ("lane_integration", "_update_target"): (6, "検証の間に変わった先端・統合先・公開担当・WI"),
    ("lane_integration", "_finalize"): (1, "取り込みの後に変わった統合先・割当・回答。先に`_judge`が同じ判定をする"),
}
_REFUSING_CALL = re.compile(r"^_?(?:require|check|assert|validate|verify|guard|accept)(?:_|$)")


def _called(node: ast.AST) -> str | None:
    if isinstance(node, ast.Call):
        return node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", None)
    return None


def _refusals(node: ast.AST) -> list[ast.AST]:
    return [
        found
        for found in ast.walk(node)
        if isinstance(found, ast.Raise) or ((name := _called(found)) is not None and _REFUSING_CALL.match(name))
    ]


def _run_only_refusals(module: str, source: str) -> tuple[dict[tuple[str, str], int], list[str]]:
    functions = {node.name: node for node in ast.parse(source).body if isinstance(node, ast.FunctionDef)}
    judged: set[str] = set()
    pending = ["_judge"] if "_judge" in functions else []
    while pending:
        name = pending.pop()
        judged.add(name)
        used = {node.id for node in ast.walk(functions[name]) if isinstance(node, ast.Name)}
        pending.extend((used & functions.keys()) - judged)
    counts = {
        (module, name): len(found) for name, node in functions.items() if name not in judged and (found := _refusals(node))
    }
    limited = [
        f"{module}.{name}:{branch.lineno}"
        for name in sorted(judged)
        for branch in ast.walk(functions[name])
        if isinstance(branch, ast.If) and "check_only" in ast.unparse(branch.test) and _refusals(branch)
    ]
    return counts, limited


def _source(module: object) -> str:
    path = getattr(module, "__file__", None)
    assert isinstance(path, str)
    return pathlib.Path(path).read_text(encoding="utf-8")


def test_every_refusal_outside_the_shared_judgment_has_a_reason() -> None:
    counts: dict[tuple[str, str], int] = {}
    for name, module in (("lane_submit", lane_submit), ("lane_push", lane_push), ("lane_integration", lane_integration)):
        found, limited = _run_only_refusals(name, _source(module))
        counts |= found
        assert not limited, f"事前の確認で分からない断りが判定にある: {limited}"
    assert counts == {key: count for key, (count, _) in _RUN_ONLY.items()}, (
        "事前の確認の後に変わりうる条件でなければ、断る条件は`_judge`へ置いて`_CASES`へ足す。変わりうるなら`_RUN_ONLY`へ理由を書く"
    )


@pytest.mark.parametrize(
    ("module", "before", "added"),
    [
        (lane_push, "    _continue(record, plan.rows, callers)\n    state", "    raise ValueError('後だけ')\n"),
        (lane_integration, "    path, branch = request.record", "    _require_merge_groups([])\n"),
        (
            lane_integration,
            "    if no_merge:\n        return judged\n",
            "    if not request.check_only:\n        raise ValueError\n",
        ),
    ],
    ids=["raise", "call", "limited"],
)
def test_a_refusal_added_only_to_the_real_run_is_detected(module: object, before: str, added: str) -> None:
    name = getattr(module, "__name__", "").rpartition(".")[2]
    source = _source(module)
    assert source.count(before) == 1
    known = _run_only_refusals(name, source)
    changed = _run_only_refusals(name, source.replace(before, added + before))
    assert changed != known


class _Lane:
    def __init__(self, flow: _Flow, *, pushes: bool) -> None:
        self.flow, self.pushes = flow, pushes
        self.first, self.second = (_add_awi(flow, title) for title in ("first", "second"))
        self.uwi = _answered_uwi(flow, "Bでお願いします")
        self.record = _create_lane(flow, "lane-01", self.first, self.second, self.uwi)
        self.tree = pathlib.Path(self.record["worktree"])
        git_repository.run_git(flow.repo, "update-ref", "refs/remotes/origin/main", "main")
        git_repository.run_git(flow.repo, "config", "branch.main.remote", "origin")
        git_repository.run_git(flow.repo, "config", "branch.main.merge", "refs/heads/main")
        self.precheck: tuple[str, ...] = ()
        _implement(flow, self.record, self.first)

    def commit(self, name: str, message: str, text: str = "変更\n") -> str:
        (self.tree / name).write_text(text, encoding="utf-8")
        return git_repository.commit_all(self.tree, message)

    def advance(self, name: str) -> None:
        (self.flow.repo / name).write_text("統合先\n", encoding="utf-8")
        git_repository.commit_all(self.flow.repo, "feat: 別のレーン")

    def edit(self, wi: str, **values: object) -> None:
        path = entries.entry_path(self.flow.notes, wi)
        data, body = frontmatter.parse_frontmatter(path.read_text(encoding="utf-8")) or ({}, "")
        merged = {key: {**data.get(key, {}), **value} if isinstance(value, dict) else value for key, value in values.items()}
        path.write_text(frontmatter.serialize_frontmatter({**data, **merged}, body), encoding="utf-8")
        git_repository.commit_all(self.flow.notes, "test: WIを変える")

    def submit(self, *options: str) -> tuple[int, str, str]:
        head = git_repository.git_output(self.tree, "rev-parse", "HEAD")
        return self.flow.atk(
            "lane", "submit", "--lane", "lane-01", "--reviewed-head", head, *(["--push"] if self.pushes else []), *options
        )

    def unchangeable(self) -> tuple[str, ...]:
        return (
            pathlib.Path(self.record["record_path"]).read_text(encoding="utf-8"),
            git_repository.git_output(self.tree, "rev-parse", "HEAD"),
            git_repository.git_output(self.flow.repo, "for-each-ref"),
            git_repository.git_output(self.flow.notes, "rev-parse", "HEAD"),
            git_repository.git_output(self.flow.notes, "status", "--porcelain"),
        )


def _nothing(_lane: _Lane) -> None:
    pass


def _hold(lane: _Lane) -> None:
    lane.flow.ok("wi", "hold", lane.second, "--target-repo", str(lane.flow.repo))


def _elsewhere(lane: _Lane) -> None:
    lane.edit(lane.second, owner={"id": "0" * 32, "host": "elsewhere", "session": "another-session"})


def _dirty(lane: _Lane) -> None:
    (lane.tree / "dirty").write_text("未コミット\n", encoding="utf-8")


def _unlabeled(lane: _Lane) -> None:
    lane.commit("extra", "feat: 対応付けの無い実装")


def _malformed(lane: _Lane) -> None:
    lane.commit("extra", f"空行がない\n空行がない\n\nWI: {lane.first}\nCo-Authored-By: テスト用モデル <noreply@example.com>")


def _clash(lane: _Lane) -> None:
    lane.commit("clash", f"feat: 競合する変更\n\nWI: {lane.first}")
    lane.advance("clash")


def _bug_without_prevention(lane: _Lane) -> None:
    lane.edit(lane.first, kind="bug")


def _grouped(lane: _Lane) -> None:
    lane.edit(lane.first, merge_branch="handoff/group")
    outside = _add_awi(lane.flow, "outside")
    lane.edit(outside, merge_branch="handoff/group")


def _failing_precheck(lane: _Lane) -> None:
    lane.precheck = (sys.executable, "-c", "import sys; print('リリースを取り込む'); sys.exit(3)")


def _drop_the_verified_result(lane: _Lane) -> None:
    lane.advance("elsewhere")
    lane.commit("extra", f"feat: 別のWI\n\nWI: {lane.second}")
    options = ("--adopt", lane.first, "--leave", lane.uwi, "--run-verification", f"{sys.executable} -c 'raise SystemExit(3)'")
    code, _, err = lane.submit(*options)
    assert code == 2 and "verification-0" in err, err
    git_repository.run_git(lane.tree, "reset", "--quiet", "--hard", "main")
    lane.commit("extra", f"feat: 別のWI\n\nWI: {lane.second}")


_KEEP = ("--continue", "{second}", "--leave", "{uwi}")
_BOTH = (True, False)
_CASES: list[tuple[str, tuple[bool, ...], Callable[[_Lane], None], tuple[str, ...], str]] = [
    ("held-continue", (True,), _hold, _KEEP, "このレーンで続けられない"),
    ("continue-elsewhere", _BOTH, _elsewhere, _KEEP, "elsewhere"),
    ("dirty", _BOTH, _dirty, _KEEP, "未コミット"),
    ("unlabeled", _BOTH, _unlabeled, ("--leave", "{uwi}"), "付け忘れと見分けられない"),
    ("malformed", _BOTH, _malformed, _KEEP, "書式に誤りがある"),
    ("conflict", _BOTH, _clash, _KEEP, "clash"),
    ("unread-answer", _BOTH, _nothing, ("--continue", "{second}", "--adopt", "{uwi}"), "Bでお願いします"),
    ("unassigned", _BOTH, _nothing, ("--adopt", "20261023-000000-077"), "割当に無いWI"),
    ("unknown-commit", _BOTH, _nothing, ("--adopt", "{first}=0123456"), "コミットを解決できない"),
    ("unknown-upstream", _BOTH, _nothing, ("--return", "{first}=20261023-000000-077"), "待つWIのファイルが見つからない"),
    ("reject-without-reason", _BOTH, _nothing, ("--reject", "{first}"), "不採用には理由が要る"),
    ("leave-with-commit", _BOTH, _nothing, ("--leave", "{first}"), "扱わないWIのコミットが取り込みの範囲にある"),
    ("no-prevention", (True,), _bug_without_prevention, _KEEP, "不具合の記録の行がない"),
    ("precheck", (True,), _failing_precheck, _KEEP, "リリースを取り込む"),
    ("verification-of-a-branch", (True,), _nothing, ("--run-verification", "true"), "--run-verificationの検証は実行されない"),
    ("group", (False,), _grouped, _KEEP, "同じmerge_branchの未終了のWIが不足"),
    (
        "missing-verification",
        (False,),
        lambda lane: lane.advance("elsewhere"),
        (*_KEEP, "--run-verification"),
        "統合先の取り込みの後に動かす検証がない",
    ),
    ("dropped-result", (False,), _drop_the_verified_result, (), "採用するWIの成果を前回検証したHEAD"),
]


@pytest.mark.usefixtures("own_process_tree")
@pytest.mark.cpu_limit(4.0, reason="実Gitのレーンを作り、事前の確認と本実行の両方を断らせる。")
@pytest.mark.parametrize(
    ("pushes", "prepare", "options", "expected"),
    [
        pytest.param(pushes, prepare, options, expected, id=f"{name}-{'branch' if pushes else 'direct'}")
        for name, routes, prepare, options, expected in _CASES
        for pushes in routes
    ],
)
def test_check_only_refuses_for_the_same_reason_as_the_real_run(
    flow: _Flow,
    monkeypatch: pytest.MonkeyPatch,
    pushes: bool,
    prepare: Callable[[_Lane], None],
    options: tuple[str, ...],
    expected: str,
) -> None:
    lane = _Lane(flow, pushes=pushes)
    prepare(lane)
    if pushes:
        config = merge_queue_settings.Settings([sys.executable, "-c", ""], "guide.md", lane.precheck)
        monkeypatch.setattr(lane_merge_queue, "settings", lambda _tree, _commit: config)
        monkeypatch.setattr(
            lane_push,
            "published_base",
            lambda _tree, base: git_repository.git_output(flow.repo, "rev-parse", f"refs/heads/{base}"),
        )
    monkeypatch.setenv("AI_AGENT", "1")
    options = tuple(option.format(first=lane.first, second=lane.second, uwi=lane.uwi) for option in options)
    before = lane.unchangeable()

    checked, _, refused = lane.submit(*options, "--check-only")
    assert lane.unchangeable() == before
    code, _, stopped = lane.submit(*options)

    assert checked == 2 and expected in refused, refused
    assert code == 2 and expected in stopped, stopped
