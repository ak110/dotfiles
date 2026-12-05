# pylint: disable=useless-import-alias  # pytestのfixtureを試験モジュールの名前空間へ登録するため。

import collections.abc
import contextlib
import io
import pathlib
import subprocess
import typing

import check_plan_file
import pytest
import yaml
from agent_toolkit._plan import structure as _plan_format
from agent_toolkit._testing import plan_fixture as _plan_fixture
from agent_toolkit._testing.plan_file_check_support import _RESUMED_AWI, _RESUMED_DECISION, _run_plan_cli
from agent_toolkit._testing.plan_file_check_support import fixture_repo as fixture_repo
from agent_toolkit._testing.plugin_environment_support import prepare_plugin_environment

_SET_AWIS = ("20260831-000000-101.md", "20260831-000000-102.md", "20260831-000000-103.md")


@pytest.mark.parametrize(
    ("case", "diagnostic"),
    [
        ("prior", ""),
        ("legacy-month", ""),
        ("saved-plans", ""),
        ("saved-lists", ""),
        ("new", "余剰="),
        ("duplicate", "計画間で関連WIが重複"),
        ("unplanned", "余剰="),
        ("absent", "余剰="),
        ("foreign-lane", "余剰="),
        ("foreign-worktree", "先行計画の対象リポジトリが異なる"),
        ("missing", "欠落="),
        ("added", "--added-wi"),
    ],
)
def test_cli_keeps_planned_resume_in_prior_only(repo, monkeypatch, case, diagnostic):
    work_dir, _base = repo
    new_wi = _SET_AWIS[0]
    resume = _write_set_plan(work_dir, "resume.md", _RESUMED_AWI)
    saved_reference = {
        "legacy-month": "2026/10/01-0100_resume.md",
        "saved-plans": "plans/2026/10/01-0100_resume.md",
        "saved-lists": "wi-processing-lists/2026/10/01-0100_resume.md",
    }.get(case)
    if saved_reference is not None:
        stored = work_dir / "private-notes" / (f"plans/{saved_reference}" if case == "legacy-month" else saved_reference)
        stored.parent.mkdir(parents=True)
        stored.write_bytes(resume.read_bytes())
    prior = _write_set_plan(work_dir, "prior.md", _RESUMED_AWI)
    if case == "foreign-worktree":
        prior_body = prior.read_text(encoding="utf-8")
        prior.write_text(prior_body.replace(str(work_dir), str(work_dir / "other")), encoding="utf-8")
    new = work_dir / "new.md"
    names = (new_wi, _RESUMED_AWI) if case in {"new", "added"} else (new_wi,)
    new.write_text(
        _plan_fixture.eight_section_plan(repo=work_dir, related_wi=tuple((name, "要求") for name in names)).replace(
            _plan_fixture.WI_FILES[0][0], new_wi
        ),
        encoding="utf-8",
    )
    extra_wis = _SET_AWIS[1:2] if case == "missing" else ()
    resume_value = (
        "反映後の観測だけが残る（再開記録: AWI本文、計画: 計画なし）"
        if case == "unplanned"
        else str(work_dir / "absent.md")
        if case == "absent"
        else f"反映後の観測だけが残る（再開記録: AWI本文、計画: {saved_reference}）"
        if saved_reference is not None
        else str(resume)
    )
    decisions = _set_decisions(new_wi, *extra_wis)
    decisions.append(
        {"WI": _RESUMED_AWI, "レーン": "lane-02" if case == "foreign-lane" else "lane-01", "再開位置": resume_value}
    )
    args = ["--prior-plan", str(prior)]
    if case == "duplicate":
        args.extend(("--prior-plan", str(resume)))
    if case == "added":
        args.extend(("--added-wi", _RESUMED_AWI))
    code, error = _run_set_cli(work_dir, monkeypatch, [new], decisions, *args)
    assert code == bool(diagnostic), error
    assert diagnostic in error
    if diagnostic == "余剰=":
        assert f"余剰=['{_RESUMED_AWI}']" in error
    if case in {"prior", "duplicate", "foreign-worktree", "missing"}:
        assert f"余剰=['{_RESUMED_AWI}']" not in error


def _write_set_plan(work_dir: pathlib.Path, name: str, awi: str, *, padding: int = 0) -> pathlib.Path:
    content = _plan_fixture.eight_section_plan(repo=work_dir.resolve(), related_wi=((awi, "分割した要求"),)).replace(
        _plan_fixture.WI_FILES[0][0], awi
    )
    if padding:
        content = content.replace("対象の公開契約を更新する。", "\n".join(["対象の公開契約を更新する。"] * padding), 1)
    path = work_dir / name
    path.write_text(content, encoding="utf-8")
    return path


def _run_set_cli(
    work_dir: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    plans: typing.Sequence[pathlib.Path],
    decisions: list[dict[str, str]],
    *extra: str,
) -> tuple[int, str]:
    wi_names = {*_SET_AWIS, _RESUMED_AWI, "20260831-000000-104.md"}
    return _run_plan_cli(work_dir, monkeypatch, plans, decisions, wi_names, *extra)


def _set_decisions(*names: str) -> list[dict[str, str]]:
    return [{"awi": name, "lane": "lane-01"} for name in names]


def _run_cli(
    work_dir: pathlib.Path, monkeypatch: pytest.MonkeyPatch, plans: list[pathlib.Path], *extra: str
) -> tuple[int, str]:
    _write_related_wis(work_dir)
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(work_dir / "private-notes"))
    stderr = io.StringIO()
    with contextlib.redirect_stderr(stderr):
        try:
            code = check_plan_file.main(["--work-dir", str(work_dir), *extra, *(str(p) for p in plans)])
        except SystemExit as exited:
            code = int(exited.code or 0)
    return code, stderr.getvalue()


def _write_related_wis(work_dir: pathlib.Path) -> pathlib.Path:
    queue = work_dir / "private-notes"
    inbox = queue / "inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    names: set[str] = set()
    for plan in work_dir.glob("*.md"):
        metadata, _errors = _plan_format.parse_plan_metadata(plan.read_text(encoding="utf-8"))
        if metadata is not None:
            names.update(name for name, _summary in metadata.related_wi)
    for name in names:
        (inbox / name).write_text("# 要求\n\n本文。\n", encoding="utf-8")
    return queue


def _run_plan_launcher(
    work_dir: pathlib.Path,
    plans: list[pathlib.Path],
    host_environ: collections.abc.Callable[[], dict[str, str]],
    *extra: str,
) -> subprocess.CompletedProcess[str]:
    queue = _write_related_wis(work_dir)
    env = host_environ()
    env["AGENT_TOOLKIT_PRIVATE_NOTES"] = str(queue)
    env["AGENT_TOOLKIT_RUNTIME_DATA"] = str(work_dir / "runtime")

    env.pop("UV_FROZEN", None)
    root = pathlib.Path(check_plan_file.__file__).resolve().parents[3]
    prepare_plugin_environment(root, env)
    launcher = root / "scripts" / "atk"
    return subprocess.run(
        [str(launcher), "run-script", "plan-check", "--", "--work-dir", str(work_dir), *extra, *(str(p) for p in plans)],
        cwd=work_dir,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=60,
    )


_EXPECTED_SET = tuple(f"20261018-000000-{index:03}.md" for index in range(1, 100))


def _write_expected_set_plan(work_dir: pathlib.Path, actual: tuple[str, ...]) -> pathlib.Path:
    path = _write_set_plan(work_dir, "expected.md", actual[0])
    content = _plan_fixture.eight_section_plan(repo=work_dir.resolve(), related_wi=tuple((name, "要求") for name in actual))
    path.write_text(content.replace(_plan_fixture.WI_FILES[0][0], actual[0]), encoding="utf-8")
    return path


def _expected_args(names: tuple[str, ...]) -> list[str]:
    return [arg for name in names for arg in ("--expected-wi", name)]


@pytest.mark.parametrize("case", ["complete", "missing", "extra"])
@pytest.mark.cpu_limit(1.5, reason="99件のWI集合と欠落/余剰を公開CLIへ渡し、全件の照合を検証する。")
def test_cli_checks_expected_wi_set(repo: tuple[pathlib.Path, str], monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    work_dir, _base = repo
    extra = "20261018-000000-100.md"
    actual = _EXPECTED_SET[:5] if case == "missing" else (*_EXPECTED_SET, extra) if case == "extra" else _EXPECTED_SET
    path = _write_expected_set_plan(work_dir, actual)
    code, stderr = _run_cli(work_dir, monkeypatch, [path], *_expected_args(_EXPECTED_SET))
    assert code == (0 if case == "complete" else 1), stderr
    if case == "missing":
        assert all(name in stderr for name in _EXPECTED_SET[5:]), stderr
        assert "欠落=" in stderr
    elif case == "extra":
        assert f"余剰=['{extra}']" in stderr


@pytest.mark.cpu_limit(
    3.0,
    reason="実配布のatkランチャーが準備したruntimeでplan-checkを起動し、引数・標準エラー・終了コードの受け渡しを検証する。",
)
def test_distributed_launcher_runs_plan_check(
    repo: tuple[pathlib.Path, str], host_environ: collections.abc.Callable[[], dict[str, str]]
) -> None:
    work_dir, _base = repo
    path = _write_expected_set_plan(work_dir, _EXPECTED_SET[:5])
    result = _run_plan_launcher(work_dir, [path], host_environ, *_expected_args(_EXPECTED_SET))
    assert result.returncode == 1, result.stderr
    assert "欠落=" in result.stderr
    assert all(name in result.stderr for name in _EXPECTED_SET[5:]), result.stderr


def test_cli_expected_wi_tracks_explicit_addition(repo: tuple[pathlib.Path, str], monkeypatch: pytest.MonkeyPatch) -> None:
    work_dir, _base = repo
    first, second, added = _SET_AWIS
    plans = [_write_set_plan(work_dir, "first.md", first), _write_set_plan(work_dir, "second.md", second)]
    args = ["--expected-wi", first, "--expected-wi", second]
    assert _run_cli(work_dir, monkeypatch, plans, *args)[0] == 0
    args.extend(["--expected-wi", added])
    code, stderr = _run_cli(work_dir, monkeypatch, plans, *args)
    assert code == 1, stderr
    assert added in stderr
    plans.append(_write_set_plan(work_dir, "added.md", added))
    code, stderr = _run_cli(work_dir, monkeypatch, plans, *args)
    assert code == 0, stderr


@pytest.mark.parametrize("case", ["match", "missing", "extra", "resumed", "prior", "multiple"])
def test_cli_preserves_lane_selection_with_expected_wi_extension(
    repo: tuple[pathlib.Path, str], monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    work_dir, _base = repo
    first, second, third = _SET_AWIS
    plan = _write_set_plan(work_dir, "first.md", first)
    plans = [plan]
    decisions = _set_decisions(first)
    extra_args: list[str] = []
    if case == "missing":
        decisions.extend(_set_decisions(second))
    elif case == "extra":
        decisions = _set_decisions(second)
    elif case == "resumed":
        decisions.append({"awi": second, "lane": "lane-01", "再開位置": "既存計画から再開"})
    elif case in {"prior", "multiple"}:
        other = _write_set_plan(work_dir, "second.md", second)
        decisions.extend(_set_decisions(second))
        if case == "prior":
            extra_args = ["--prior-plan", str(other)]
        else:
            plans.append(other)
    decisions.append({"awi": third, "lane": "lane-02"})
    selection = work_dir / "selection.yaml"
    selection.write_text(yaml.safe_dump({"decisions": decisions}), encoding="utf-8")
    code, stderr = _run_cli(work_dir, monkeypatch, plans, "--selection-file", str(selection), "--lane", "lane-01", *extra_args)
    assert code == (1 if case in {"missing", "extra"} else 0), stderr
    if case in {"missing", "extra"}:
        assert second in stderr


@pytest.mark.parametrize("case", ["invalid", "combined", "duplicate-expected", "duplicate-related"])
def test_cli_expected_wi_reports_invalid_or_duplicate_input(
    repo: tuple[pathlib.Path, str], monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    work_dir, _base = repo
    name = _SET_AWIS[0]
    plan = _write_set_plan(work_dir, "first.md", name)
    args = ["--expected-wi", "../invalid.md" if case == "invalid" else name]
    if case == "combined":
        selection = work_dir / "selection.yaml"
        selection.write_text(yaml.safe_dump({"decisions": _set_decisions(name)}), encoding="utf-8")
        args.extend(["--selection-file", str(selection), "--lane", "lane-01"])
    elif case == "duplicate-expected":
        args.extend(["--expected-wi", name])
    elif case == "duplicate-related":
        duplicate = _write_set_plan(work_dir, "duplicate.md", name)
        args.extend(["--prior-plan", str(duplicate)])
    code, stderr = _run_cli(work_dir, monkeypatch, [plan], *args)
    assert code == (2 if case in {"invalid", "combined"} else 1), stderr
    assert ("invalid.md" if case == "invalid" else "--expected-wi" if case == "combined" else "重複") in stderr


@pytest.mark.cpu_limit(
    2.0,
    reason=("実Gitの基準版と最小の2/3計画を公開検査へ渡し、集合と由来を確認す" + "る。同群Linux CI所有CPU最大0.442秒。"),
)
def test_cli_checks_initial_plan_set_once(repo: tuple[pathlib.Path, str], monkeypatch: pytest.MonkeyPatch) -> None:
    """初回に分割した3計画を1回の公開CLIで確かめ、各計画の構造とレーンのWI集合が一致すれば成功する。

    先行計画の逐次指定ではまだ確かめていない後続計画のWIが集合に入らず途中の計画で失敗するため、集合を1回で受け取る。
    """
    work_dir, _base = repo
    plans = [_write_set_plan(work_dir, f"plan-{index}.md", awi) for index, awi in enumerate(_SET_AWIS)]
    code, stderr = _run_set_cli(work_dir, monkeypatch, plans, _set_decisions(*_SET_AWIS))
    assert code == 0, stderr
    assert not stderr


@pytest.mark.parametrize(
    ("case", "expected_fragments"),
    [
        ("broken-structure", ("plan-1.md: ",)),
        ("missing-wi", ("欠落=['20260831-000000-104.md']",)),
        ("extra-wi", ("余剰=['20260831-000000-103.md']",)),
        ("duplicate-wi", ("計画間で関連WIが重複する", "20260831-000000-101.md")),
        ("missing-reason", ("plan-2.md: 人間由来行の根拠がない",)),
    ],
)
@pytest.mark.cpu_limit(
    2.0,
    reason=("実Gitの基準版と最小の2/3計画を公開検査へ渡し、集合と由来を確認す" + "る。同群Linux CI所有CPU最大0.442秒。"),
)
def test_cli_plan_set_reports_failing_plan_or_wi(
    repo: tuple[pathlib.Path, str],
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    expected_fragments: tuple[str, ...],
) -> None:
    """集合の任意の1計画の構造不備と、WIの不足・余分・計画間の重複・根拠の欠落を、原因の計画かWIを示して失敗にする。"""
    work_dir, _base = repo
    awis: list[str] = list(_SET_AWIS)
    selected: list[str] = list(_SET_AWIS)
    if case == "duplicate-wi":
        awis[2] = awis[0]
        selected = selected[:2]
    plans = [_write_set_plan(work_dir, f"plan-{index}.md", awi) for index, awi in enumerate(awis)]
    if case == "broken-structure":
        text = plans[1].read_text(encoding="utf-8")
        plans[1].write_text(text.replace(f"## {_plan_format.PLAN_H2_TERMINATION}\n", "", 1), encoding="utf-8")
    elif case == "missing-wi":
        selected.append("20260831-000000-104.md")
    elif case == "extra-wi":
        selected = selected[:2]
    elif case == "missing-reason":
        text = plans[2].read_text(encoding="utf-8")
        plans[2].write_text(text.replace(_plan_fixture.WI_ACTION_REASON, "-", 1), encoding="utf-8")
    code, stderr = _run_set_cli(work_dir, monkeypatch, plans, _set_decisions(*selected))
    assert code == 1, stderr
    for fragment in expected_fragments:
        assert fragment in stderr, stderr


@pytest.mark.cpu_limit(
    2.0,
    reason=("実Gitの基準版と最小の2/3計画を公開検査へ渡し、集合と由来を確認す" + "る。同群Linux CI所有CPU最大0.442秒。"),
)
def test_cli_plan_set_excludes_resumed_and_includes_prior_plan(
    repo: tuple[pathlib.Path, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    work_dir, _base = repo
    prior = _write_set_plan(work_dir, "prior.md", _SET_AWIS[0])
    plans = [_write_set_plan(work_dir, f"plan-{index}.md", awi) for index, awi in enumerate(_SET_AWIS[1:])]
    decisions = [*_set_decisions(*_SET_AWIS), _RESUMED_DECISION]
    code, stderr = _run_set_cli(work_dir, monkeypatch, plans, decisions, "--prior-plan", str(prior))
    assert code == 0, stderr
    assert not stderr


@pytest.mark.cpu_limit(
    2.0,
    reason=("実Gitの基準版と最小の2/3計画を公開検査へ渡し、集合と由来を確認す" + "る。同群Linux CI所有CPU最大0.442秒。"),
)
def test_cli_plan_set_rejects_duplicate_paths(repo: tuple[pathlib.Path, str], monkeypatch: pytest.MonkeyPatch) -> None:
    work_dir, _base = repo
    plans = [_write_set_plan(work_dir, f"plan-{index}.md", awi) for index, awi in enumerate(_SET_AWIS[:2])]
    code, stderr = _run_set_cli(work_dir, monkeypatch, [*plans, plans[0]], _set_decisions(*_SET_AWIS[:2]))
    assert code == 2, stderr
    code, stderr = _run_set_cli(work_dir, monkeypatch, plans, _set_decisions(*_SET_AWIS[:2]), "--prior-plan", str(plans[1]))
    assert code == 2, stderr


@pytest.mark.cpu_limit(
    1.5,
    reason="計画2件の実Markdown検査をCLIで2回通し、全計画を合わせた規範パスの受理と欠落拒否を検証する（Linux CI CPU0.595秒）。",
)
def test_cli_plan_set_accepts_agent_rule_path_in_any_plan(
    repo: tuple[pathlib.Path, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """返却予定のエージェント向け文書は、その文書を変更する計画にだけあれば受理し、どの計画にも無ければ失敗にする。"""
    work_dir, _base = repo
    plans = [_write_set_plan(work_dir, f"plan-{index}.md", awi) for index, awi in enumerate(_SET_AWIS[:2])]
    documented = "agent-basics/skills/search/SKILL.md"
    text = plans[1].read_text(encoding="utf-8")
    plans[1].write_text(text.replace("対象の公開契約を更新する。", f"`{documented}`を更新する。", 1), encoding="utf-8")
    decisions = _set_decisions(*_SET_AWIS[:2])
    code, stderr = _run_set_cli(work_dir, monkeypatch, plans, decisions, "--agent-rule-path", documented)
    assert code == 0, stderr
    missing = "agent-toolkit/skills/" + "absent-skill/SKILL.md"
    code, stderr = _run_set_cli(work_dir, monkeypatch, plans, decisions, "--agent-rule-path", missing)
    assert code == 1, stderr
    assert f"どの計画の本文にもない: {missing}" in stderr


@pytest.mark.parametrize(("total_lines", "warned"), [(1200, False), (1201, True)])
@pytest.mark.cpu_limit(
    2.75,
    reason=("計画2件を1200/1201行境界で検査し、計画集合と個別の助言境界を同時に確認する（Linux CI CPU合計最大1.222秒）。"),
)
def test_cli_plan_set_keeps_line_warning_boundary_per_plan(
    repo: tuple[pathlib.Path, str], monkeypatch: pytest.MonkeyPatch, total_lines: int, warned: bool
) -> None:
    work_dir, _base = repo
    base_lines = len(_write_set_plan(work_dir, "probe.md", _SET_AWIS[0]).read_text(encoding="utf-8").splitlines())
    (work_dir / "probe.md").unlink()
    plans = [
        _write_set_plan(work_dir, "plan-0.md", _SET_AWIS[0], padding=total_lines - base_lines + 1),
        _write_set_plan(work_dir, "plan-1.md", _SET_AWIS[1]),
    ]
    assert len(plans[0].read_text(encoding="utf-8").splitlines()) == total_lines
    code, stderr = _run_set_cli(work_dir, monkeypatch, plans, _set_decisions(*_SET_AWIS[:2]))
    assert code == 0, stderr
    assert (f"[warn] {plans[0]}: 計画の行数が閾値を超えている" in stderr) is warned, stderr
    assert str(plans[1]) not in stderr


__all__ = ["fixture_repo"]


def test_plan_set_accepts_integrated_wi_only_in_prior_plan(
    repo: tuple[pathlib.Path, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    work_dir, _base = repo
    integrated, first, second = _SET_AWIS
    prior = _write_set_plan(work_dir, "prior.md", integrated)
    plans = [_write_set_plan(work_dir, f"current-{i}.md", wi) for i, wi in enumerate((first, second))]
    decisions = _set_decisions(integrated, first, second)
    decisions[0]["統合状態"] = "統合済み"
    decisions.append(_RESUMED_DECISION.copy())
    before = prior.read_bytes()
    args = ("--prior-plan", str(prior))
    code, stderr = _run_set_cli(work_dir, monkeypatch, plans, decisions, *args)
    assert code == 0, stderr
    duplicate = _write_set_plan(work_dir, "duplicate.md", integrated)
    code, stderr = _run_set_cli(work_dir, monkeypatch, [*plans, duplicate], decisions, *args)
    assert code != 0 and "計画間で関連WIが重複する" in stderr and "余剰=" in stderr
    code, stderr = _run_set_cli(work_dir, monkeypatch, [plans[0]], decisions, *args)
    assert code != 0 and f"欠落=['{second}']" in stderr
    decisions[0]["lane"] = "lane-02"
    code, stderr = _run_set_cli(work_dir, monkeypatch, plans, decisions, *args)
    assert code != 0 and f"余剰=['{integrated}']" in stderr
    assert prior.read_bytes() == before
