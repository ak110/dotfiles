import hashlib
import json
import pathlib

import pytest
from agent_toolkit._atk import plans
from agent_toolkit._testing import git_repository, plan_fixture
from agent_toolkit._testing.plan_file_check_support import _run_plan_cli
from agent_toolkit._testing.plan_file_check_support import fixture_repo as fixture_repo  # noqa: F401
from agent_toolkit._testing.plans_support import _isolate_state_directory  # noqa: F401

_NEW_WI = plan_fixture.WI_FILES[0][0]
_OBSERVED = "20260831-000000-011.md"
_ADOPTED = "20260831-000000-012.md"


@pytest.mark.usefixtures("_isolate_state_directory")
@pytest.mark.parametrize(
    ("case", "diagnostic"),
    [
        ("approved", ""),
        ("archived-approval", ""),
        ("missing", _ADOPTED),
        ("missing-review", "独立検収の原本がない"),
        ("reviewer-in-rows", "独立検収"),
        ("blank-reviewer", "独立検収"),
        ("not-approved", "独立検収"),
        ("only-plan-approved", "独立検収"),
        ("review-other-wi", "独立検収"),
        ("review-other-pair", "独立検収"),
        ("wrong-wi", "引継ぎの先後関係"),
        ("wrong-version", "保存版"),
        ("wrong-location", "保存版"),
        ("reversed", "引継ぎの先後関係"),
        ("later-snapshot", "作成した保存版"),
        ("foreign-lane", "レーンが一致しない"),
        ("foreign-tree", "対象リポジトリが異なる"),
        ("new-overlap", "計画間で関連WIが重複"),
        ("new-missing", "欠落="),
    ],
)
def test_cli_checks_frozen_prior_handoffs(
    repo: tuple[pathlib.Path, str], monkeypatch: pytest.MonkeyPatch, case: str, diagnostic: str
) -> None:
    worktree, _base = repo
    notes = git_repository.init_repository(worktree / "private-notes")
    saved = notes / "plans" / "2026" / "08"
    saved.mkdir(parents=True)
    priors = [saved / f"31-{hour}_process-wi_レーン01.md" for hour in ("0100", "0200")]
    refs = []
    for index, path in enumerate(priors):
        tree = worktree / "other" if index == 0 and case == "foreign-tree" else worktree
        path.write_text(
            plan_fixture.eight_section_plan(repo=tree, related_wi=((_OBSERVED, "観測"), (_ADOPTED, "実装"))),
            encoding="utf-8",
        )
        refs.append({"plan": path.relative_to(notes).as_posix(), "revision": git_repository.commit_all(notes, path.name)})
    current = worktree / "31-0300_process-wi_レーン01.md"
    related = ((_NEW_WI, "追加"), (_OBSERVED, "重複")) if case == "new-overlap" else ((_NEW_WI, "追加"),)
    current.write_text(plan_fixture.eight_section_plan(repo=worktree, related_wi=related), encoding="utf-8")
    rows = [{"wi": name, "before": refs[0], "after": refs[1]} for name in (_OBSERVED, _ADOPTED)]
    if case == "missing":
        rows.pop()
    if case == "wrong-wi":
        rows[1]["wi"] = "20260831-000000-099.md"
    if case == "wrong-version":
        rows[1]["after"] = {**refs[1], "revision": refs[0]["revision"]}
    if case == "wrong-location":
        copy = worktree / priors[1].name
        copy.write_bytes(priors[1].read_bytes())
        priors[1] = copy
    if case == "reversed":
        rows[1]["before"], rows[1]["after"] = rows[1]["after"], rows[1]["before"]
    if case == "later-snapshot":
        git_repository.run_git(notes, "commit", "--allow-empty", "-m", "計画を変更しない後続commit")
        late = git_repository.git_output(notes, "rev-parse", "HEAD")
        for row in rows:
            row["before"], row["after"] = refs[1], {**refs[0], "revision": late}
        priors.reverse()
    attachment = current
    home = worktree / "plan-fixture-home"
    if case == "archived-approval":
        attachment = plans.checkout_plan(notes, str(priors[1]), home=home)[0]
    attachment.with_suffix(".prior-handoffs.json").write_text(
        json.dumps({"lane": "lane-02" if case == "foreign-lane" else "lane-01", "handoffs": rows}), encoding="utf-8"
    )
    review = [{**row, "scope": "plan-handoff", "decision": "approved"} for row in rows]
    if case == "not-approved":
        review[1]["decision"] = "unconfirmed"
    if case == "only-plan-approved":
        review[1]["scope"] = "plan"
    if case == "review-other-wi":
        review[1]["wi"] = "20260831-000000-099.md"
    if case == "review-other-pair":
        review[1]["after"] = refs[0]
    if case != "missing-review":
        review_document: dict[str, object] = {"lane": "lane-01", "reviewer": "独立担当", "handoffs": review}
        if case == "reviewer-in-rows":
            review_document.pop("reviewer")
            for row in review:
                row["reviewer"] = "独立担当"
        if case == "blank-reviewer":
            review_document["reviewer"] = "  "
        attachment.with_suffix(".prior-handoff-review.json").write_text(json.dumps(review_document), encoding="utf-8")
    extra = [value for prior in priors for value in ("--prior-plan", str(prior))]
    decisions = [
        {"WI": _OBSERVED, "レーン": "lane-01", "再開位置": str(priors[1])},
        {"WI": _ADOPTED, "レーン": "lane-01", "統合状態": "統合済み"},
        {"WI": _NEW_WI, "レーン": "lane-01"},
    ]
    if case == "archived-approval":
        plans.commit_plan(notes, str(attachment), home=home, skip_push=True)
        recovered = plans.checkout_plan(notes, str(priors[1]), home=home)
        assert len(recovered) == 3
        assert recovered[0].read_bytes() == priors[1].read_bytes()
        created = git_repository.git_output(notes, "log", "--diff-filter=A", "--format=%H", "--", refs[1]["plan"])
        assert created == refs[1]["revision"]
    if case == "new-missing":
        decisions.append({"WI": "20260831-000000-098.md", "レーン": "lane-01"})

    code, stderr = _run_plan_cli(worktree, monkeypatch, [current], decisions, (_NEW_WI,), *extra)

    assert code == bool(diagnostic), stderr
    assert diagnostic in stderr


@pytest.mark.usefixtures("_isolate_state_directory")
@pytest.mark.parametrize("case", ("approved", "unreopened", "missing-review", "changed-body", "wrong-destination"))
def test_compensating_plan_is_checked_before_and_after_saving(
    repo: tuple[pathlib.Path, str], monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    worktree, _base = repo
    notes = git_repository.init_repository(worktree / "private-notes")
    home = worktree / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    working = home / ".claude" / "plans"
    working.mkdir(parents=True)
    old = notes / "plans" / "2026" / "08" / "30-0100_process-wi_レーン01.md"
    old.parent.mkdir(parents=True)
    old.write_text(plan_fixture.eight_section_plan(repo=worktree, related_wi=((_ADOPTED, "実装"),)), encoding="utf-8")
    old_ref = {"plan": old.relative_to(notes).as_posix(), "revision": git_repository.commit_all(notes, old.name)}
    current = working / "31-0200_process-wi_レーン01.md"
    current_text = plan_fixture.eight_section_plan(repo=worktree, related_wi=((_ADOPTED, "補足"),))
    current.write_text(current_text.replace(_NEW_WI, _ADOPTED), encoding="utf-8")
    current.with_suffix(".created.json").write_text('{"date":"2026-08-31"}', encoding="utf-8")
    after = ("plans/2026/09/" if case == "wrong-destination" else "plans/2026/08/") + current.name
    row = {
        "wi": _ADOPTED,
        "before": old_ref,
        "after": {"plan": after, "sha256": hashlib.sha256(current.read_bytes().replace(b"\r\n", b"\n")).hexdigest()},
    }
    proofs = current.with_suffix(".prior-handoffs.json")
    approval = current.with_suffix(".prior-handoff-review.json")
    proofs.write_text(json.dumps({"lane": "lane-01", "handoffs": [row]}), encoding="utf-8")
    if case != "missing-review":
        reviewed = {**row, "scope": "plan-handoff", "decision": "approved"}
        approval.write_text(json.dumps({"lane": "lane-01", "reviewer": "独立担当", "handoffs": [reviewed]}), encoding="utf-8")
    if case == "changed-body":
        current.write_text(current.read_text(encoding="utf-8").replace("補足", "変更"), encoding="utf-8")
    decision = {"WI": _ADOPTED, "レーン": "lane-01", "再開位置": "なし"}
    if case == "unreopened":
        decision["統合状態"] = "統合済み"
    args = ("--prior-plan", str(old), "--starting-wi", _ADOPTED)
    code, stderr = _run_plan_cli(worktree, monkeypatch, [current], [decision], (_ADOPTED,), *args)
    if case != "approved":
        assert code == 1, stderr
        expected = {
            "unreopened": "新規計画の対象ではない",
            "missing-review": "独立検収の原本がない",
            "changed-body": "保存予定先または本文と一致しない",
            "wrong-destination": "保存予定先または本文と一致しない",
        }
        assert expected[case] in stderr
        assert not (notes / after).exists()
        return
    assert code == 0, stderr
    saved_data = {path.name: path.read_bytes() for path in (current, proofs, approval)}
    plans.commit_plan(notes, str(current), home=home, skip_push=True)
    saved = notes / after
    read_back = plans.checkout_plan(notes, str(saved), home=home)
    assert {path.name: path.read_bytes() for path in read_back} == saved_data

    fresh = worktree / "31-0300_process-wi_レーン01.md"
    fresh.write_text(plan_fixture.eight_section_plan(repo=worktree, related_wi=((_NEW_WI, "別件"),)), encoding="utf-8")
    decision["統合状態"] = "統合済み"
    decisions = [decision, {"WI": _NEW_WI, "レーン": "lane-01"}]
    code, stderr = _run_plan_cli(
        worktree,
        monkeypatch,
        [fresh],
        decisions,
        (_ADOPTED, _NEW_WI),
        "--prior-plan",
        str(old),
        "--prior-plan",
        str(saved),
        "--starting-wi",
        _NEW_WI,
    )
    assert code == 0, stderr
