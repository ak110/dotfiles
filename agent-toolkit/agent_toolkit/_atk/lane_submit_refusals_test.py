"""断る条件を片方だけに置くと、レビューを終えた後の提出で初めて分かり、レビューからやり直すことになる。
条件は`lane_judgment.py`の一覧へ置いて`_CASES`へ足し、確認の後に変わりうるため本実行だけで断るものは、理由を`_RUN_ONLY`へ書く。
pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import ast
import dataclasses
import json
import pathlib
import re
import shlex
import sys
from collections.abc import Callable

import pytest

from agent_toolkit._atk import (
    lane_integration,
    lane_judgment,
    lane_merge_queue,
    lane_push,
    lane_records,
    lane_submit,
    merge_queue_settings,
)
from agent_toolkit._atk.wi import entries, frontmatter, partial_record, uwi_thread
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.lane_integration_support import _running
from agent_toolkit._testing.process_flow_support import (
    _add_awi,
    _answer_options,
    _answered_uwi,
    _create_lane,
    _edit_elsewhere,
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
        4,
        "稼働中の担当と、判定の後に変わった先端。作業ツリーの有無は、事前の確認も同じ行を通る。"
        "取り込み待ちは、事前の確認は`waiting`で示す",
    ),
    ("lane_push", "_continue"): (
        2,
        "事前の`require_continuable`の後に変わったレーンの割当とWIの持ち主・状態を再確認し、失敗時は返却記録を戻して再送出する",
    ),
    ("lane_push", "_hand_off"): (2, "CIを待つ間に変わった統合先と回答"),
    ("lane_push", "_return"): (2, "CIを待つ間に変わった先端とWI"),
    ("lane_integration", "integrate"): (
        3,
        "稼働中の担当と、判定の後に変わった先端。判定の一覧は事前の確認も同じ行で断り、"
        "競合だけは本実行が作業ツリーに残して断る",
    ),
    ("lane_judgment", "require_no_writers"): (1, "稼働中の担当"),
    ("lane_integration", "_land"): (2, "統合先を取り込んだ先端の検査と検証の結果"),
    ("lane_integration", "_merge_target"): (3, "競合。事前の確認は判定の一覧が示す。ほかは確認の後に変わった先端"),
    ("lane_integration", "_prepare_merged"): (1, "準備コマンドの結果"),
    ("lane_integration", "_verify"): (3, "検証の結果。検証の不足は`_judge`が先に断る"),
    ("lane_integration", "_update_target"): (7, "検証の間に変わった先端・統合先・公開担当・WI"),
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
    pending = [name for name in functions if name == "_judge"]
    if module == "lane_judgment":
        # 一覧の関数は`judge`が呼び、残りは2つの渡し方の`_judge`が呼ぶ。 pyfltr: allow-comment(判断の理由)
        pending = [name for name in functions if name != "require_no_writers"]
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
    for module in (lane_submit, lane_push, lane_integration, lane_judgment):
        name = module.__name__.rpartition(".")[2]
        found, limited = _run_only_refusals(name, _source(module))
        counts |= found
        assert not limited, f"事前の確認で分からない断りが判定にある: {limited}"
    assert counts == {key: count for key, (count, _) in _RUN_ONLY.items()}, (
        "事前の確認の後に変わりうる条件でなければ、断る条件は`lane_judgment.py`の一覧へ置いて`_CASES`へ足す。変わりうるなら`_RUN_ONLY`へ理由を書く"
    )


@pytest.mark.parametrize(
    ("module", "before", "added"),
    [
        (lane_push, "    _continue(record, plan.rows, callers)\n    state", "    raise ValueError('後だけ')\n"),
        (lane_integration, "    path, branch = request.record", "    lane_judgment.require_merge_groups([])\n"),
        (
            lane_judgment,
            "    if (unlabeled := decided.decision.unlabeled) is None:\n",
            "    if not decided.subject.check_only:\n        raise ValueError\n",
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


def _submitted(
    lane: _Lane, monkeypatch: pytest.MonkeyPatch, *options: str, pushes: bool, check_only: bool = True
) -> tuple[int, str, str]:
    lane.pushes = pushes
    repo = lane.flow.repo
    with monkeypatch.context() as patch:
        if pushes:
            config = merge_queue_settings.Settings([sys.executable, "-c", ""], "guide.md")
            patch.setattr(lane_merge_queue, "settings", lambda _tree, _commit: config)
        patch.setattr(
            lane_push, "published_base", lambda _tree, base: git_repository.git_output(repo, "rev-parse", f"refs/heads/{base}")
        )
        filled = [option.format(first=lane.first, second=lane.second, uwi=lane.uwi) for option in options]
        return lane.submit(*filled, *(["--check-only"] if check_only else []))


def _shown(code: int, stderr: str) -> tuple[int, list[str], str]:
    """比べる基点の名前とコミット、検証の設定がない直接の取り込みにだけ出る検証の範囲は、渡し方で違ってよい。 pyfltr: allow-comment(判断の理由)"""
    treatments = [line for line in stderr.splitlines() if line.startswith("情報: 2")]
    problems = stderr.partition("失敗: ")[2].partition("次の操作: ")[0]
    problems = problems.replace(f"。{lane_judgment.VERIFICATION_SCOPE}", "")
    return code, treatments, re.sub(r"(?:origin/)?main(?:の[0-9a-f]{10})?", "<基点>", problems)


def _killed(lane: _Lane, monkeypatch: pytest.MonkeyPatch, *options: str) -> None:
    """渡し先を変える直前に止まった記録を、両方の渡し方で残す。 pyfltr: allow-comment(判断の理由)"""

    def stop(*_args: object) -> None:
        raise OSError("強制終了")

    for pushes, module, name in ((True, lane_push, "_publish"), (False, lane_integration, "_update_target")):
        with monkeypatch.context() as patch:
            patch.setattr(module, name, stop)
            code, _, err = _submitted(lane, monkeypatch, *options, pushes=pushes, check_only=False)
        assert code == 2 and "強制終了" in err, err


def _killed_with_choices(lane: _Lane, monkeypatch: pytest.MonkeyPatch) -> None:
    _killed(lane, monkeypatch, *_KEEP, "--note", "{first}=採用の根拠")


def _killed_then_answer_rewritten(lane: _Lane, monkeypatch: pytest.MonkeyPatch) -> None:
    options = ("--continue", "{second}", "--adopt", "{uwi}")
    answered = _answer_options(_submitted(lane, monkeypatch, *options, pushes=False)[2], "src/first.py")
    _killed(lane, monkeypatch, *options, *(value.replace("{", "{{").replace("}", "}}") for value in answered))

    def rewrite(_data: dict[str, object], body: str) -> str:
        thread = uwi_thread.parse(body)
        return dataclasses.replace(thread, posts=(*thread.posts, uwi_thread.user_post("やはりCにします"))).render()

    _edit_elsewhere(lane.flow, lane.uwi, rewrite)


def _already_landed(lane: _Lane) -> None:
    git_repository.run_git(lane.flow.repo, "merge", "--quiet", "--ff-only", str(lane.record["branch"]))


def _queued_elsewhere(lane: _Lane) -> None:
    other = _add_awi(lane.flow, "other")
    lane.commit("other", f"feat: 別のレーン\n\nWI: {other}")


def _commit_outside(lane: _Lane) -> str:
    other = _add_awi(lane.flow, "other")
    lane.flow.ok("wi", "start-processing", other, "--target-repo", str(lane.flow.repo))
    lane.commit("other", f"feat: 元のWIの一部\n\nWI: {other}（一部）")
    return other


def _processing_outside(lane: _Lane) -> None:
    _commit_outside(lane)


def _recorded_outside(lane: _Lane) -> None:
    _record_partial(lane, _commit_outside(lane))


def _record_partial(lane: _Lane, other: str) -> None:
    head = git_repository.git_output(lane.tree, "rev-parse", "HEAD")
    draft = lane.flow.tmp / "partial.md"
    draft.write_text(partial_record.body(head), encoding="utf-8")
    lane.flow.ok("wi", "edit", other, "--target-repo", str(lane.flow.repo), "--append", "--body-file", str(draft))


def _missing_outside(lane: _Lane) -> None:
    lane.commit("other", "feat: 名前の誤記\n\nWI: 20261023-000000-077.md")


_SAME: list[tuple[str, Callable[[_Lane], None], tuple[str, ...], str]] = [
    ("plain", _nothing, _KEEP, ""),
    ("note-only", _nothing, (*_KEEP, "--note", "{first}=採用の根拠"), ""),
    ("note-without-commits", _nothing, ("--note", "{second}=根拠", "--leave", "{uwi}"), "メモは採用か不採用にするWIにだけ"),
    ("malformed", _malformed, _KEEP, "書式に誤りがある"),
    ("advanced", lambda lane: lane.advance("elsewhere"), _KEEP, ""),
    ("conflict", _clash, _KEEP, "- clash"),
    ("landed", _already_landed, _KEEP, ""),
    ("unlabeled", _unlabeled, ("--leave", "{uwi}", "--adopt", "{second}"), "付け忘れと見分けられない"),
    ("idle-commit", _queued_elsewhere, _KEEP, "着手していないか、このレーンの割当から外れたWI"),
    ("processing-outside", _processing_outside, _KEEP, "次の本文を`atk wi edit <WI> --append"),
    ("recorded-outside", _recorded_outside, _KEEP, ""),
    ("missing-outside", _missing_outside, _KEEP, "ファイルなしのWIは、`atk wi pull`で取得する"),
    ("dirty", _dirty, _KEEP, "未コミット"),
    ("elsewhere", _elsewhere, _KEEP, "elsewhere"),
    ("unread-answer", _nothing, ("--continue", "{second}", "--adopt", "{uwi}"), "Bでお願いします"),
]


@pytest.mark.usefixtures("own_process_tree")
@pytest.mark.cpu_limit(4.0, reason="実Gitのレーンを作り、同じ状態を2つの渡し方の事前の確認へ渡す。")
@pytest.mark.parametrize(("prepare", "options", "expected"), [pytest.param(*case, id=name) for name, *case in _SAME])
def test_both_routes_show_the_same_treatments_and_problems(
    flow: _Flow,
    monkeypatch: pytest.MonkeyPatch,
    prepare: Callable[[_Lane], None],
    options: tuple[str, ...],
    expected: str,
) -> None:
    lane = _Lane(flow, pushes=False)
    prepare(lane)
    monkeypatch.setenv("AI_AGENT", "1")
    direct, branch = (_submitted(lane, monkeypatch, *options, pushes=pushes) for pushes in (False, True))
    assert _shown(direct[0], direct[2]) == _shown(branch[0], branch[2])
    for code, out, err in (direct, branch):
        if not code:
            assert all(line not in err for line in json.loads(out)["treatments"])
    assert direct[0] == (2 if expected else 0) and expected in direct[2], direct[2]


@pytest.mark.usefixtures("own_process_tree")
@pytest.mark.cpu_limit(6.0, reason="実Gitのレーンで、2つの渡し方を途中で止めてから、両方の事前の確認へ渡す。")
@pytest.mark.parametrize(
    ("stop", "expected"),
    [
        pytest.param(_killed_with_choices, "", id="choices"),
        pytest.param(_killed_then_answer_rewritten, "やはりCにします", id="answer-rewritten"),
    ],
)
def test_both_routes_take_over_the_choices_of_a_killed_submit(
    flow: _Flow, monkeypatch: pytest.MonkeyPatch, stop: Callable[[_Lane, pytest.MonkeyPatch], None], expected: str
) -> None:
    lane = _Lane(flow, pushes=False)
    monkeypatch.setenv("AI_AGENT", "1")
    stop(lane, monkeypatch)
    direct, branch = (_submitted(lane, monkeypatch, pushes=pushes) for pushes in (False, True))
    assert _shown(direct[0], direct[2]) == _shown(branch[0], branch[2])
    assert direct[0] == (2 if expected else 0) and expected in direct[2], direct[2]


@pytest.mark.usefixtures("own_process_tree")
@pytest.mark.cpu_limit(6.0, reason="実Gitのレーンで、稼働中の担当がいる時の本実行を、合意の前と後で動かす。")
@pytest.mark.parametrize("pushes", _BOTH, ids=["branch", "direct"])
def test_a_running_writer_stops_both_routes_until_agreed(flow: _Flow, monkeypatch: pytest.MonkeyPatch, pushes: bool) -> None:
    lane = _Lane(flow, pushes=pushes)
    _running("other-writer", lane.tree, role="exec")
    _running("reader", lane.tree, kind="explore")
    before = lane.unchangeable()
    assert _submitted(lane, monkeypatch, *_KEEP, pushes=pushes)[0] == 0
    monkeypatch.setattr(lane_push, "_send", lambda *_args: None)
    monkeypatch.setattr(lane_push, "_remote_head", lambda tree, _ref: git_repository.git_output(tree, "rev-parse", "HEAD"))

    code, _, err = _submitted(lane, monkeypatch, *_KEEP, pushes=pushes, check_only=False)
    assert code == 2 and "ほかの担当が1件稼働中" in err and "\n- other-writer" in err, err
    assert "`--writer-session <ID>`" in err.partition("次の操作: ")[2], err
    assert lane.unchangeable() == before

    agreed = ("--writer-session", "other-writer")
    code, out, err = _submitted(lane, monkeypatch, *_KEEP, *agreed, pushes=pushes, check_only=False)
    assert code == 0 and '"bypass_warnings"' not in out, err


def _killed_then_return_done_elsewhere(lane: _Lane, monkeypatch: pytest.MonkeyPatch) -> None:
    _killed(lane, monkeypatch, "--return", "{second}", "--leave", "{uwi}")
    lane.flow.ok("wi", "return-to-inbox", lane.second, "--target-repo", str(lane.flow.repo))


@pytest.mark.usefixtures("own_process_tree")
@pytest.mark.cpu_limit(6.0, reason="実Gitのレーンで2つの渡し方を途中で止め、WIを戻してから、両方の事前の確認へ渡す。")
def test_a_saved_return_that_is_already_done_does_not_stop_the_rerun(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    lane = _Lane(flow, pushes=False)
    _killed_then_return_done_elsewhere(lane, monkeypatch)
    for pushes in _BOTH:
        code, out, err = _submitted(lane, monkeypatch, pushes=pushes)
        assert code == 0 and f"{lane.second}: 手を付けていない" in out, err


@pytest.mark.usefixtures("own_process_tree")
@pytest.mark.cpu_limit(6.0, reason="実Gitのレーンで、手放したWIを別のレーンへ割り当て、両方の事前の確認と本実行へ渡す。")
@pytest.mark.parametrize("pushes", _BOTH, ids=["branch", "direct"])
@pytest.mark.parametrize("again", [False, True], ids=["other-lane", "same-lane"])
def test_a_wi_returned_by_the_lane_is_judged_only_after_it_is_assigned_again(
    flow: _Flow, monkeypatch: pytest.MonkeyPatch, pushes: bool, again: bool
) -> None:
    lane = _Lane(flow, pushes=pushes)
    monkeypatch.setattr(lane_push, "_send", lambda *_args: None)
    monkeypatch.setattr(lane_push, "_remote_head", lambda tree, _ref: git_repository.git_output(tree, "rev-parse", "HEAD"))
    code, _, err = _submitted(lane, monkeypatch, "--return", "{second}", "--continue", "{uwi}", pushes=pushes, check_only=False)
    assert code == 0, err
    if pushes:
        git_repository.run_git(flow.repo, "merge", "--quiet", "--ff-only", str(lane.record["branch"]))
        flow.ok("wi", "adopt", lane.first, "--target-repo", str(flow.repo))
    third = _add_awi(flow, "third")
    monkeypatch.setattr(lane_records, "lane_limit", lambda *_args, **_kwargs: 2)
    if again:
        flow.ok("wi", "start-processing", lane.second, "--target-repo", str(flow.repo))
        _create_lane(flow, "lane-01", lane.first, lane.second, lane.uwi, third)
    else:
        flow.ok("wi", "start-processing", third, "--target-repo", str(flow.repo))
        path = pathlib.Path(lane.record["record_path"])
        saved = json.loads(path.read_text(encoding="utf-8"))
        path.write_text(json.dumps(saved | {"wis": [*saved["wis"], third]}), encoding="utf-8")
        _create_lane(flow, "lane-02", lane.second)
    _implement(flow, lane.record, third)
    keep = ("--continue", "{uwi}")

    shown = [_submitted(lane, monkeypatch, *keep, *(["--leave", "{second}"] if again else []), pushes=p) for p in _BOTH]
    assert [code for code, _, _ in shown] == [0, 0], "\n".join(err for _, _, err in shown)
    assert json.loads(shown[0][1])["treatments"] == json.loads(shown[1][1])["treatments"]
    assert (lane.second in shown[0][1]) is again
    if again:
        return
    for option in ("--leave", "--adopt"):
        for route in _BOTH:
            code, _, err = _submitted(lane, monkeypatch, *keep, option, "{second}", pushes=route)
            assert code == 2 and "割当に無いWI" in err, err
    code, _, err = _submitted(lane, monkeypatch, *keep, pushes=pushes, check_only=False)
    assert code == 0, err
    assert "state: processing" in entries.entry_path(flow.notes, lane.second).read_text(encoding="utf-8")


@pytest.mark.usefixtures("own_process_tree")
@pytest.mark.cpu_limit(4.0, reason="実Gitのレーンで、所有と書式の両方が誤る状態を2つの渡し方へ渡す。")
@pytest.mark.parametrize("waiting", [False, True], ids=["first", "previous-waits"])
def test_an_ownership_mistake_does_not_hide_the_others(flow: _Flow, monkeypatch: pytest.MonkeyPatch, waiting: bool) -> None:
    lane = _Lane(flow, pushes=True)
    if waiting:
        monkeypatch.setattr(lane_push, "_send", lambda *_args: None)
        monkeypatch.setattr(lane_push, "_remote_head", lambda tree, _ref: git_repository.git_output(tree, "rev-parse", "HEAD"))
        code, _, err = _submitted(lane, monkeypatch, *_KEEP, pushes=True, check_only=False)
        assert code == 0, err
    _elsewhere(lane)
    _malformed(lane)
    for pushes in (True,) if waiting else _BOTH:
        code, _, err = _submitted(lane, monkeypatch, *([] if waiting else _KEEP), pushes=pushes)
        assert code == 2 and "elsewhere" in err and "書式に誤りがある" in err, err
        items = re.findall(r"(?m)^(\d+)\. ", err)
        assert items == [str(number) for number in range(1, len(items) + 1)] and f"理由が{len(items)}件ある" in err, err
        assert err.count("同じ`atk lane submit`を再実行する") == 1, err
        assert f"--leave {lane.second}" not in err and f"{lane.second}: 割当にあるが" not in err, err


def _follow(lane: _Lane, monkeypatch: pytest.MonkeyPatch, err: str) -> None:
    """断りが示すコマンドを、レーンの作業ツリーの中で、示された順に実行する。 pyfltr: allow-comment(判断の理由)"""
    commands = re.findall(r"(?m)^ +((?:atk|git) .*)$|`(atk lane create [^`]*)`", err)
    assert commands, err
    monkeypatch.chdir(lane.tree)
    for command, *arguments in (shlex.split(listed or inline) for listed, inline in commands):
        if command == "atk":
            lane.flow.ok(*arguments)
        else:
            git_repository.run_git(lane.tree, *arguments)


@pytest.mark.usefixtures("own_process_tree")
@pytest.mark.cpu_limit(8.0, reason="実Gitのレーンで一度渡した後、断りが示すコマンドを順に実行する。")
@pytest.mark.parametrize("pushes", _BOTH, ids=["branch", "direct"])
def test_the_shown_commands_assign_a_returned_wi_again_without_releasing_the_others(
    flow: _Flow, monkeypatch: pytest.MonkeyPatch, pushes: bool
) -> None:
    lane = _Lane(flow, pushes=pushes)
    monkeypatch.setattr(lane_push, "_send", lambda *_args: None)
    monkeypatch.setattr(lane_push, "_remote_head", lambda tree, _ref: git_repository.git_output(tree, "rev-parse", "HEAD"))
    keep = ("--continue", "{uwi}")
    code, _, err = _submitted(lane, monkeypatch, "--return", "{second}", *keep, pushes=pushes, check_only=False)
    assert code == 0, err
    if pushes:
        git_repository.run_git(flow.repo, "merge", "--quiet", "--ff-only", str(lane.record["branch"]))
        flow.ok("wi", "adopt", lane.first, "--target-repo", str(flow.repo))
    head = lane.commit("again", f"feat: 手放したWI\n\nWI: {lane.second}")
    code, _, err = _submitted(lane, monkeypatch, *keep, pushes=pushes)
    assert code == 2 and "渡すWIがない" not in err, err

    _follow(lane, monkeypatch, err)

    assert git_repository.git_output(lane.tree, "rev-parse", "HEAD") == head
    code, out, err = _submitted(lane, monkeypatch, *keep, pushes=pushes)
    assert code == 0 and f"{lane.second}: 採用" in out and f"{lane.uwi}: 続ける" in out, err


def _accept_pushes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lane_push, "_send", lambda *_args: None)
    monkeypatch.setattr(lane_push, "_remote_head", lambda tree, _ref: git_repository.git_output(tree, "rev-parse", "HEAD"))


@pytest.mark.usefixtures("own_process_tree")
@pytest.mark.cpu_limit(8.0, reason="実Gitのレーンで、割当にないWIのコミットだけの断りを案内どおりに解き、本実行で渡す。")
@pytest.mark.parametrize("recorded", [False, True], ids=["unrecorded", "recorded"])
@pytest.mark.parametrize("way", ["assign", "together", "held"])
def test_commits_only_of_an_unassigned_wi_go_out_as_shown(
    flow: _Flow, monkeypatch: pytest.MonkeyPatch, recorded: bool, way: str
) -> None:
    lane = _Lane(flow, pushes=True)
    _accept_pushes(monkeypatch)
    git_repository.run_git(lane.tree, "reset", "--quiet", "--hard", "main")
    other = _commit_outside(lane)
    if recorded:
        _record_partial(lane, other)
    if way == "held":
        lane.edit(other, owner={"id": "0" * 32, "session": "another-session"})
    keep = ("--continue", "{first}", *_KEEP)
    for forced in ((), _FORCED):
        code, _, err = _submitted(lane, monkeypatch, *keep, *forced, pushes=True)
        assert code == 2 and "次のコミットだけでは、ブランチを受け取る担当に届かない" in err, err
        assert err.count(f"- {other}") == 1 and "atk wi edit" not in err, err
        assert ("atk lane create" in err) is (way != "held"), err
    if way == "held":
        assert "別の会話（会話another-session" in err, err
        return
    if way == "assign":
        assert f"`--adopt {other}`" in err, err
        _follow(lane, monkeypatch, err)
        code, _, err = _submitted(lane, monkeypatch, *keep, "--adopt", other, pushes=True, check_only=False)
    else:
        _implement(flow, lane.record, lane.first)
        code, _, err = _submitted(lane, monkeypatch, *_KEEP, pushes=True, check_only=False)
        assert (code == 0) is recorded and ("atk wi edit" in err) is not recorded, err
        if not recorded:
            _record_partial(lane, other)
            code, _, err = _submitted(lane, monkeypatch, *_KEEP, pushes=True, check_only=False)
    assert code == 0, err


@pytest.mark.usefixtures("own_process_tree")
@pytest.mark.cpu_limit(6.0, reason="実Gitのレーンで、ファイルのないWIの断りを両方の渡し方で出し、誤記を直して通す。")
@pytest.mark.parametrize("pushes", _BOTH, ids=["branch", "direct"])
def test_a_missing_wi_is_never_told_to_be_recorded(flow: _Flow, monkeypatch: pytest.MonkeyPatch, pushes: bool) -> None:
    lane = _Lane(flow, pushes=pushes)
    _missing_outside(lane)
    for forced in ((), _FORCED) if pushes else ((),):
        code, _, err = _submitted(lane, monkeypatch, *_KEEP, *forced, pushes=pushes)
        assert code == 2 and "ファイルのないWI" in err and "`atk wi pull`" in err and "誤記" in err, err
        assert "atk wi edit" not in err and ("`--force`でも通せない" in err) is bool(forced), err
    git_repository.run_git(lane.tree, "commit", "--quiet", "--amend", "-m", f"feat: 誤記の訂正\n\nWI: {lane.first}")
    code, _, err = _submitted(lane, monkeypatch, *_KEEP, pushes=pushes)
    assert code == 0, err


@pytest.mark.usefixtures("own_process_tree")
@pytest.mark.cpu_limit(8.0, reason="実Gitのレーンで、割当になく終わったWIのコミットを渡そうとする。")
@pytest.mark.parametrize("ending", ["reject", "adopt"])
def test_a_finished_unassigned_wi_is_never_told_to_be_recorded(
    flow: _Flow, monkeypatch: pytest.MonkeyPatch, ending: str
) -> None:
    lane = _Lane(flow, pushes=True)
    other = _commit_outside(lane)
    flow.ok("wi", ending, other, "--note=確かめた", "--target-repo", str(flow.repo))
    code, _, err = _submitted(lane, monkeypatch, *_KEEP, pushes=True)
    assert code == 2 and other in err and "除いて再レビューする" in err and "atk wi edit" not in err, err
    assert ("入るまで待つ" in err) is (ending == "adopt"), err

    _processing_outside(lane)
    code, _, err = _submitted(lane, monkeypatch, *_KEEP, pushes=True)
    assert code == 2 and "atk wi edit" in err, err


@pytest.mark.usefixtures("own_process_tree")
@pytest.mark.cpu_limit(8.0, reason="実Gitのレーンで、手放したWIを`--force`で渡そうとした断りを案内どおりに解く。")
def test_a_returned_wi_refused_despite_force_shows_how_to_assign_it(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    lane = _Lane(flow, pushes=True)
    _accept_pushes(monkeypatch)
    keep = ("--continue", "{uwi}")
    code, _, err = _submitted(lane, monkeypatch, "--return", "{second}", *keep, pushes=True, check_only=False)
    assert code == 0, err
    git_repository.run_git(flow.repo, "merge", "--quiet", "--ff-only", str(lane.record["branch"]))
    flow.ok("wi", "adopt", lane.first, "--target-repo", str(flow.repo))
    third = _add_awi(flow, "third")
    flow.ok("wi", "start-processing", third, "--target-repo", str(flow.repo))
    _create_lane(flow, "lane-01", lane.first, lane.uwi, third)
    lane.commit("again", f"feat: 手放したWI\n\nWI: {lane.second}")
    lane.commit("third", f"feat: 続き\n\nWI: {third}")
    code, _, err = _submitted(lane, monkeypatch, *keep, *_FORCED, pushes=True)
    assert code == 2 and "`--force`でも通せない" in err and "このレーンの割当から外れたWI" in err, err

    _follow(lane, monkeypatch, err)

    code, _, err = _submitted(lane, monkeypatch, *keep, pushes=True, check_only=False)
    assert code == 0, err


def _states(lane: _Lane, *names: str) -> list[str]:
    texts = (entries.entry_path(lane.flow.notes, name).read_text(encoding="utf-8") for name in names)
    return [str((frontmatter.parse_frontmatter(text) or ({}, ""))[0]["state"]) for text in texts]


def _returned_to_another_lane(lane: _Lane, monkeypatch: pytest.MonkeyPatch, *, landed: bool) -> dict[str, object]:
    """手放したWIを、同じ会話の別のレーンが処理中にする。 pyfltr: allow-comment(判断の理由)"""
    flow = lane.flow
    monkeypatch.setattr(lane_push, "_send", lambda *_args: None)
    monkeypatch.setattr(lane_push, "_remote_head", lambda tree, _ref: git_repository.git_output(tree, "rev-parse", "HEAD"))
    options = ("--return", "{second}", "--continue", "{uwi}")
    code, _, err = _submitted(lane, monkeypatch, *options, pushes=lane.pushes, check_only=False)
    assert code == 0, err
    if lane.pushes and landed:
        git_repository.run_git(flow.repo, "merge", "--quiet", "--ff-only", str(lane.record["branch"]))
        flow.ok("wi", "adopt", lane.first, "--target-repo", str(flow.repo))
    monkeypatch.setattr(lane_records, "lane_limit", lambda *_args, **_kwargs: 2)
    other = _create_lane(flow, "lane-02", lane.second)
    assert _states(lane, lane.second) == ["processing"]
    return other


@pytest.mark.usefixtures("own_process_tree")
@pytest.mark.cpu_limit(10.0, reason="実Gitの2つのレーンで、断りが示すコマンドを順に実行する。")
@pytest.mark.parametrize(
    ("pushes", "landed"), [(False, True), (True, True), (True, False)], ids=["direct", "branch", "branch-waiting"]
)
@pytest.mark.parametrize("elsewhere", [False, True], ids=["new-wi", "owned-elsewhere"])
def test_the_shown_commands_leave_the_wis_of_another_lane_alone(
    flow: _Flow, monkeypatch: pytest.MonkeyPatch, pushes: bool, landed: bool, elsewhere: bool
) -> None:
    lane = _Lane(flow, pushes=pushes)
    other = _returned_to_another_lane(lane, monkeypatch, landed=landed)
    third = _add_awi(flow, "third")
    if elsewhere:
        lane.edit(lane.uwi, owner={"id": "0" * 32, "host": "elsewhere", "session": "another-session"})
    else:
        lane.commit("third", f"feat: 着手していないWI\n\nWI: {third}")
    head = git_repository.git_output(lane.tree, "rev-parse", "HEAD")
    before = pathlib.Path(str(other["record_path"])).read_text(encoding="utf-8")
    first = _states(lane, lane.first)
    options = () if elsewhere else ("--continue", "{uwi}")
    code, _, err = _submitted(lane, monkeypatch, *options, pushes=pushes)
    assert code == 2 and lane.second not in err, err

    _follow(lane, monkeypatch, err)

    assert _states(lane, lane.second, lane.uwi) == ["processing", "processing"]
    assert _states(lane, lane.first) == first
    assert pathlib.Path(str(other["record_path"])).read_text(encoding="utf-8") == before
    assert git_repository.git_output(lane.tree, "rev-parse", "HEAD") == head
    saved = json.loads(pathlib.Path(lane.record["record_path"]).read_text(encoding="utf-8"))["wis"]
    assert saved == sorted([lane.first] if elsewhere else [lane.first, lane.uwi, third])
    code, _, err = _submitted(lane, monkeypatch, *options, pushes=pushes)
    if elsewhere and pushes and landed:
        assert "渡す変更も、終えるWIもない" in err, err
    elif landed:
        assert code == 0, err
    else:
        assert "割当" not in err and "着手していない" not in err, err


@pytest.mark.usefixtures("own_process_tree")
@pytest.mark.cpu_limit(8.0, reason="実Gitのレーンで、別の会話が持つWIを割当から外すコマンドを、作業ツリーの中で実行する。")
@pytest.mark.parametrize("pushes", _BOTH, ids=["branch", "direct"])
@pytest.mark.parametrize("unlabeled", [False, True], ids=["owned", "unlabeled"])
def test_a_wi_of_a_local_conversation_leaves_by_the_shown_command(
    flow: _Flow, monkeypatch: pytest.MonkeyPatch, pushes: bool, unlabeled: bool
) -> None:
    lane = _Lane(flow, pushes=pushes)
    lane.edit(lane.second, owner={"id": "0" * 32, "session": "another-session"})
    if unlabeled:
        _unlabeled(lane)
    code, _, err = _submitted(lane, monkeypatch, *(() if unlabeled else ("--leave", "{uwi}")), pushes=pushes)
    assert code == 2 and "--force --reason" in err, err
    problems = err.partition("失敗: ")[2]
    assert problems.count(lane.second) == 1, "外すWIは、所有の誤りだけに出る"
    assert problems.count("--continue") == (1 if unlabeled else 0), err

    _follow(lane, monkeypatch, err)

    assert _states(lane, lane.second) == ["processing"]
    code, _, err = _submitted(lane, monkeypatch, "--continue", "{uwi}", pushes=pushes)
    assert code == 0, err


def _queued_by_integrator(lane: _Lane, monkeypatch: pytest.MonkeyPatch, session: str | None) -> None:
    """渡した変更が統合先に入り、取り込み担当が採否を終えていない状態にする。 pyfltr: allow-comment(判断の理由)"""
    flow = lane.flow
    monkeypatch.setattr(lane_push, "_send", lambda *_args: None)
    monkeypatch.setattr(lane_push, "_remote_head", lambda tree, _ref: git_repository.git_output(tree, "rev-parse", "HEAD"))
    code, _, err = _submitted(lane, monkeypatch, *_KEEP, pushes=True, check_only=False)
    assert code == 0, err
    flow.ok("wi", "start-processing", lane.first, "--target-repo", str(flow.repo))
    if session is not None:
        lane.edit(lane.first, owner={"id": "0" * 32, "session": session})
    git_repository.run_git(flow.repo, "merge", "--quiet", "--ff-only", str(lane.record["branch"]))
    lane.commit("second", f"feat: 続き\n\nWI: {lane.second}")


@pytest.mark.usefixtures("own_process_tree")
@pytest.mark.cpu_limit(8.0, reason="実Gitのレーンで一度渡し、取り込み担当が採否を終える前に続きを渡す。")
@pytest.mark.parametrize("session", ["integrator", None], ids=["another-conversation", "same-conversation"])
@pytest.mark.parametrize("options", [(), ("--leave",), ("--return",), ("--adopt",)], ids=["plain", "leave", "return", "adopt"])
def test_a_landed_wi_is_left_to_the_integrator(
    flow: _Flow, monkeypatch: pytest.MonkeyPatch, session: str | None, options: tuple[str, ...]
) -> None:
    lane = _Lane(flow, pushes=True)
    _queued_by_integrator(lane, monkeypatch, session)
    before = entries.entry_path(flow.notes, lane.first).read_text(encoding="utf-8")
    chosen = tuple(value for option in options for value in (option, "{first}"))
    for check_only in (True, False):
        code, out, err = _submitted(lane, monkeypatch, "--adopt", "{second}", *chosen, pushes=True, check_only=check_only)
        if options:
            assert code == 2 and "採否は取り込み担当が終える" in err and err.count(f"{lane.first}: ") == 1, err
        else:
            assert code == 0 and lane.first not in out + err, err
        assert entries.entry_path(flow.notes, lane.first).read_text(encoding="utf-8") == before
    if options:
        return
    assert "merge_branch: " in entries.entry_path(flow.notes, lane.second).read_text(encoding="utf-8")

    git_repository.run_git(flow.repo, "merge", "--quiet", "--ff-only", str(lane.record["branch"]))
    third = _add_awi(flow, "third")
    added = _create_lane(flow, "lane-01", lane.first, lane.second, lane.uwi, third)
    assert not added["dropped_wis"]
    lane.commit("third", f"feat: さらに続き\n\nWI: {third}")
    # 記録に残る最後の受け渡しより前に渡したWIも、取り込み担当に任せる。 pyfltr: allow-comment(判断の理由)
    code, out, err = _submitted(lane, monkeypatch, "--leave", "{uwi}", pushes=True)
    assert code == 0 and lane.first not in out + err, err
    code, _, err = _submitted(lane, monkeypatch, "--leave", "{uwi}", "--return", "{first}", pushes=True)
    assert code == 2 and "採否は取り込み担当が終える" in err, err
    assert entries.entry_path(flow.notes, lane.first).read_text(encoding="utf-8") == before


_FORCED = ("--force", "--reason", "確認済み")


def _handed(lane: _Lane, monkeypatch: pytest.MonkeyPatch, holder: str, *, landed: bool) -> None:
    """最初のWIをブランチで渡し、取り込み担当の状態を`holder`にする。 pyfltr: allow-comment(判断の理由)"""
    flow = lane.flow
    monkeypatch.setattr(lane_push, "_send", lambda *_args: None)
    monkeypatch.setattr(lane_push, "_remote_head", lambda tree, _ref: git_repository.git_output(tree, "rev-parse", "HEAD"))
    code, _, err = _submitted(lane, monkeypatch, *_KEEP, pushes=True, check_only=False)
    assert code == 0, err
    if landed:
        git_repository.run_git(flow.repo, "merge", "--quiet", "--ff-only", str(lane.record["branch"]))
    if holder in {"same", "another"}:
        flow.ok("wi", "start-processing", lane.first, "--target-repo", str(flow.repo))
    if holder == "another":
        lane.edit(lane.first, owner={"id": "0" * 32, "session": "integrator"})
    if holder == "adopted":
        flow.ok("wi", "adopt", lane.first, "--target-repo", str(flow.repo))


@pytest.mark.usefixtures("own_process_tree")
@pytest.mark.cpu_limit(8.0, reason="実Gitのレーンで一度渡し、統合先に入る前に、直接とブランチの両方の本実行を試みる。")
@pytest.mark.parametrize("holder", ["inbox", "same", "another"])
def test_a_change_waiting_in_the_queue_goes_out_only_by_its_integrator(
    flow: _Flow, monkeypatch: pytest.MonkeyPatch, holder: str
) -> None:
    lane = _Lane(flow, pushes=True)
    _handed(lane, monkeypatch, holder, landed=False)
    before = lane.unchangeable()
    for forced in ((), _FORCED):
        for check_only in (True, False):
            code, _, err = _submitted(lane, monkeypatch, *forced, pushes=False, check_only=check_only)
            assert code == 2 and "取り込みを待つ変更（handoff/lane-01-" in err and "それまで待つ" in err, err
            assert err.count(f"{lane.first}: ") == 1, err
    assert lane.unchangeable() == before
    lane.commit("more", f"feat: 足した変更\n\nWI: {lane.first}")
    lane.commit("second", f"feat: 続き\n\nWI: {lane.second}")
    before = lane.unchangeable()
    code, _, err = _submitted(lane, monkeypatch, *_FORCED, pushes=True, check_only=False)
    assert code == 2 and "それまで待つ" in err, err
    assert lane.unchangeable() == before


@pytest.mark.usefixtures("own_process_tree")
@pytest.mark.cpu_limit(10.0, reason="実Gitのレーンで一度渡した後に足したコミットを、断りの案内どおりに直して渡す。")
@pytest.mark.parametrize("holder", ["inbox", "same", "another", "adopted"])
@pytest.mark.parametrize("relabel", [True, False], ids=["new-awi", "with-another-awi"])
def test_commits_added_after_the_change_landed_go_out_as_shown(
    flow: _Flow, monkeypatch: pytest.MonkeyPatch, holder: str, relabel: bool
) -> None:
    lane = _Lane(flow, pushes=True)
    _handed(lane, monkeypatch, holder, landed=True)
    text = entries.entry_path(flow.notes, lane.first).read_text(encoding="utf-8")
    if not relabel:
        lane.commit("second", f"feat: 続き\n\nWI: {lane.second}")
    lane.commit("more", f"feat: 足した変更\n\nWI: {lane.first}")
    keep = ("--continue", "{second}") if relabel else ()
    before = lane.unchangeable()
    for options in ((), ("--adopt", "{first}"), _FORCED):
        code, _, err = _submitted(lane, monkeypatch, *keep, *options, pushes=True, check_only=options != _FORCED)
        assert code == 2 and "続きのAWIを起票し" in err and "それまで待つ" not in err, err
        assert "--adopt" not in err and ("扱いの指定は外す" in err) is ("--adopt" in options), err
    assert lane.unchangeable() == before

    message, sent = "feat: 足した変更", lane.second
    if relabel:
        sent = _add_awi(flow, "third")
        shown = re.search(r"`(atk lane create [^`]*)`", err)
        assert shown is not None, err
        flow.ok(*shlex.split(shown[1].replace("<AWI>", sent))[1:])
        message += f"\n\nWI: {sent}"
    git_repository.run_git(lane.tree, "commit", "--quiet", "--amend", "-m", message)
    code, _, err = _submitted(lane, monkeypatch, *keep, "--leave", "{uwi}", pushes=True, check_only=False)
    assert code == 0, err
    assert "merge_branch: " in entries.entry_path(flow.notes, sent).read_text(encoding="utf-8")
    assert entries.entry_path(flow.notes, lane.first).read_text(encoding="utf-8") == text


@pytest.mark.usefixtures("own_process_tree")
@pytest.mark.cpu_limit(6.0, reason="実Gitのレーンで、コミットした後に不採用で終わったWIを渡そうとする。")
def test_commits_of_a_rejected_wi_are_only_to_be_dropped(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    lane = _Lane(flow, pushes=True)
    flow.ok("wi", "reject", lane.first, "--note=行わない", "--target-repo", str(flow.repo))
    for options in ((), ("--adopt", "{first}")):
        code, _, err = _submitted(lane, monkeypatch, *_KEEP, *options, pushes=True)
        assert code == 2 and "不採用で終わったWIのコミットがブランチにある。そのコミットを除いて再レビューする" in err, err
        assert "起票" not in err and "--adopt" not in err and "atk lane create" not in err, err


@pytest.mark.usefixtures("own_process_tree")
@pytest.mark.cpu_limit(6.0, reason="実Gitのレーンで、手放したWIを別の会話が処理中にして提出する。")
def test_the_holder_of_a_returned_wi_is_shown_once(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    lane = _Lane(flow, pushes=False)
    code, _, err = _submitted(lane, monkeypatch, "--return", "{second}", "--continue", "{uwi}", pushes=False, check_only=False)
    assert code == 0, err
    flow.ok("wi", "start-processing", lane.second, "--target-repo", str(flow.repo))
    lane.edit(lane.second, owner={"id": "0" * 32, "session": "another-session"})
    lane.commit("again", f"feat: 手放したWI\n\nWI: {lane.second}")
    code, _, err = _submitted(lane, monkeypatch, "--continue", "{uwi}", pushes=False)
    assert code == 2 and f"{lane.second}: 別の会話（会話another-session、場所" in err and err.count(lane.second) == 1, err


@pytest.mark.usefixtures("own_process_tree")
@pytest.mark.parametrize("pushes", _BOTH, ids=["branch", "direct"])
def test_check_only_groups_finished_wis_and_prints_treatments_once(
    flow: _Flow, monkeypatch: pytest.MonkeyPatch, pushes: bool
) -> None:
    lane = _Lane(flow, pushes=pushes)
    third = _add_awi(flow, "third")
    _create_lane(flow, "lane-01", lane.first, lane.second, lane.uwi, third)
    lane.edit(lane.second, state="adopted")
    lane.edit(lane.uwi, state="rejected")
    done = "終了済み: " + "、".join(sorted((lane.second, lane.uwi)))

    code, out, err = _submitted(lane, monkeypatch, "--continue", third, pushes=pushes)
    assert code == 0, err
    lines = json.loads(out)["treatments"]
    assert len(lines) == 3 and done in lines
    assert any(line.startswith(f"{lane.first}: 採用（") for line in lines)
    assert any(line.startswith(f"{third}: 続ける（指定") for line in lines)
    assert all(line not in err for line in lines)

    code, _, err = _submitted(lane, monkeypatch, "--reject", f"{lane.second}=不要", pushes=pushes)
    assert code == 2 and done in err and f"{third}: 手を付けていない" in err, err
