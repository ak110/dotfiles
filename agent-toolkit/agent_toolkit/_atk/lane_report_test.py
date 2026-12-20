"""`atk lane report`が形とGitの事実を確かめてから保存し、誤りでは保存しないことを実際のGitで確かめる。  pyfltr: allow-comment"""

from __future__ import annotations

import json
import pathlib
import subprocess
from typing import Any

import jsonschema
import pytest

from agent_toolkit import atk
from agent_toolkit._atk import lane_report
from agent_toolkit._atk.loop import lane_timeline
from agent_toolkit._common import state_paths
from agent_toolkit._testing import git_repository


def _git(repo: pathlib.Path, *argv: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *argv], capture_output=True, text=True, check=True).stdout.strip()


_OUTCOME = {"plans": [], "adopted": [], "rejected": [], "deferred": [], "agent_docs": [], "agent_docs_total": []}


@pytest.fixture(autouse=True)
def _outside_delegation(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    """試験を実行する会話が委譲先でも、報告の通知を実際の委譲元へ保存しない。  pyfltr: allow-comment"""
    for name in ("AGENT_TOOLKIT_OWNER_SESSION", "AGENT_TOOLKIT_DELEGATED_SESSION", "CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path / "state")


@pytest.fixture
def lane(tmp_path: pathlib.Path) -> dict[str, Any]:
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main", commit_message="初期状態")
    _git(repo, "branch", "lane-branch")
    _git(repo, "checkout", "-q", "lane-branch")
    (repo / "calc.py").write_text("def sub(a, b):\n    return a - b\n", encoding="utf-8")
    _git(repo, "add", "calc.py")
    _git(repo, "commit", "-qm", "subを足す")
    _git(repo, "checkout", "-q", "main")
    record = tmp_path / "lanes" / "s" / "lane-01.json"
    record.parent.mkdir(parents=True)
    record.write_text(json.dumps({"lane": "lane-01", "repo": str(repo), "branch": "lane-branch", "base_branch": "main"}))
    return {"repo": repo, "record": record, "head": _git(repo, "rev-parse", "lane-branch"), "tmp": tmp_path}


def _report(lane: dict[str, Any], capsys: pytest.CaptureFixture[str], **fields: Any) -> tuple[int, str, list[pathlib.Path]]:
    body = {
        "lane_id": "lane-01",
        "phase": "plan_ready",
        "head": lane["head"],
        "summary": "計画を作った",
        "merge": True,
        "wis": ["20261207-090000-001.md"],
        **fields,
    }
    source = lane["tmp"] / "report.json"
    source.write_text(json.dumps(body), encoding="utf-8")
    with pytest.raises(SystemExit) as ended:
        atk.main(["lane", "report", "--record", str(lane["record"]), "--file", str(source)])
    output = capsys.readouterr()
    assert isinstance(ended.value.code, int)
    saved = sorted((lane["record"].parent / "reports").glob("*.json"))
    return ended.value.code, output.out + output.err, saved


def test_saves_a_report_whose_head_is_the_lane_tip(lane: dict[str, Any], capsys: pytest.CaptureFixture[str]) -> None:
    code, output, saved = _report(lane, capsys)
    assert code == 0
    assert [json.loads(path.read_text())["phase"] for path in saved] == ["plan_ready"]
    assert pathlib.Path(json.loads(output)["report"]) == saved[0]


@pytest.mark.parametrize("kind", ["conflict", "environment", "question", "other", "context_handoff", "external_wait"])
def test_blocked_report_keeps_its_kind(lane: dict[str, Any], capsys: pytest.CaptureFixture[str], kind: str) -> None:
    blocker = {"kind": kind, "detail": "次の担当へ作業を渡す"}
    code, output, saved = _report(lane, capsys, phase="blocked", blocker=blocker)
    assert code == 0, output
    assert len(saved) == 1
    assert json.loads(saved[0].read_bytes())["blocker"] == blocker
    report = lane_report.read_report(saved[0])
    assert report.blocker is not None and report.blocker.kind == kind


def test_reads_legacy_other_blocked_report(tmp_path: pathlib.Path) -> None:
    report = tmp_path / "legacy-blocked.json"
    report.write_text(
        json.dumps(
            {
                "lane_id": "lane-01",
                "phase": "blocked",
                "head": "a" * 40,
                "summary": "容量の区切りで交代",
                "blocker": {"kind": "other", "detail": "交代のため引き継ぐ"},
            }
        ),
        encoding="utf-8",
    )
    loaded = lane_report.read_report(report)
    assert loaded.blocker is not None and loaded.blocker.kind == "other"


def test_blocked_cli_help_says_when_to_report_each_explicit_wait(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as ended:
        atk.main(["lane", "report", "--help"])
    output = capsys.readouterr().out
    assert ended.value.code == 0
    assert "容量の区切り" in output and "blocker.kindにcontext_handoff" in output
    assert "時間経過を待つ" in output and "blocker.kindにexternal_wait" in output


def test_a_report_saved_inside_a_delegation_notifies_the_owner_once(
    lane: dict[str, Any], capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """担当がturnを続けても報告がオーケストレーターへ届くよう、保存1回につき委譲元への通知を1件作る。  pyfltr: allow-comment"""
    monkeypatch.setenv("AGENT_TOOLKIT_OWNER_SESSION", "root-session")
    monkeypatch.setenv("CODEX_THREAD_ID", "lane-worker")
    code, _, saved = _report(lane, capsys)
    assert code == 0
    notices = sorted((lane["tmp"] / "state").rglob("lane-worker.*.json"))
    assert len(notices) == 1
    body = json.loads(notices[0].read_text(encoding="utf-8"))["body"]
    assert "レーンの報告: lane-01 plan_ready" in body
    assert f"報告: {saved[0].resolve()}" in body
    assert "root-session" in str(notices[0])


def test_a_report_saved_outside_a_delegation_creates_no_notice(
    lane: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    code, _, saved = _report(lane, capsys)
    assert code == 0 and len(saved) == 1
    assert not (lane["tmp"] / "state").exists()


def test_a_failed_notice_keeps_the_saved_report(
    lane: dict[str, Any], capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_OWNER_SESSION", "root-session")
    monkeypatch.setenv("CODEX_THREAD_ID", "lane-worker")

    def fail(*_: Any, **__: Any) -> None:
        raise OSError("書けない")

    monkeypatch.setattr("agent_toolkit._agents_server.notify.save_notification", fail)
    code, output, saved = _report(lane, capsys)
    assert code == 0 and len(saved) == 1
    assert "委譲元への通知を保存できない" in output


@pytest.mark.parametrize(
    ("fields", "reason"),
    [
        ({"head": "0" * 40}, "先端と異なる"),
        ({"lane_id": "lane-02"}, "所有登録のレーン"),
        ({"phase": "integration_ready"}, "reviewが無い"),
        ({"phase": "integrated"}, "integrated_headが無い"),
        ({"phase": "integrated"}, "outcomeが無い"),
        ({"phase": "integration_ready", "merge": None}, "mergeが無い"),
        ({"wis": []}, "wisが空"),
        (
            {"phase": "plan_ready", "outcome": {**_OUTCOME, "agent_docs": ["AGENTS.md"]}},
            "agent_docs_totalがoutcome.agent_docsを含まない",
        ),
        ({"phase": "plan_ready", "extra": 1}, "報告の形が誤り"),
        ({"phase": "blocked", "blocker": {"kind": "unknown_wait", "detail": "待つ"}}, "報告の形が誤り"),
    ],
)
def test_rejects_without_saving(
    lane: dict[str, Any], capsys: pytest.CaptureFixture[str], fields: dict[str, Any], reason: str
) -> None:
    code, output, saved = _report(lane, capsys, **fields)
    assert code == 1
    assert reason in output
    assert saved == []


def test_integrated_requires_the_base_branch_to_contain_the_head_and_a_finalized_integration(
    lane: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    code, output, saved = _report(lane, capsys, phase="integrated", integrated_head=lane["head"])
    assert (code, saved) == (1, [])
    assert "含まない" in output
    _git(lane["repo"], "merge", "-q", "--ff-only", "lane-branch")
    code, output, saved = _report(lane, capsys, phase="integrated", integrated_head=lane["head"])
    assert (code, saved) == (1, [])
    assert "atk lane integrate" in output
    record = json.loads(lane["record"].read_text())
    lane["record"].write_text(json.dumps({**record, "integration": {"phase": "finalized"}}))
    code, _, saved = _report(lane, capsys, phase="integrated", integrated_head=lane["head"], outcome=_OUTCOME)
    assert code == 0
    assert len(saved) == 1
    assert lane_report.read_report(saved[0]).outcome == lane_report.IntegrationOutcome.model_validate_json(json.dumps(_OUTCOME))


def test_schema_says_head_is_the_lane_tip_not_the_reviewed_head(
    lane: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as ended:
        atk.main(["lane", "report", "--record", str(lane["record"]), "--schema"])
    assert ended.value.code == 0
    description = json.loads(capsys.readouterr().out)["properties"]["head"]["description"]
    assert "レーンのbranchの先端" in description and "--reviewed-head" in description


def test_schema_says_agent_docs_total_must_contain_agent_docs() -> None:
    schema = lane_report.LaneReport.model_json_schema()
    description = schema["$defs"]["IntegrationOutcome"]["properties"]["agent_docs_total"]["description"]
    assert "agent_docs" in description and "含まなければ拒否" in description


def test_a_head_left_on_a_detached_worktree_shows_how_to_return_it_to_the_branch(
    lane: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    worktree = lane["tmp"] / "lane-worktree"
    _git(lane["repo"], "worktree", "add", "-q", str(worktree), "lane-branch")
    record = json.loads(lane["record"].read_text())
    lane["record"].write_text(json.dumps({**record, "worktree": str(worktree)}))
    _git(worktree, "checkout", "-q", "--detach")
    (worktree / "calc.py").write_text("def sub(a, b):\n    return a - b - 0\n", encoding="utf-8")
    _git(worktree, "commit", "-qam", "detached HEADの上の修正")
    detached = _git(worktree, "rev-parse", "HEAD")

    code, output, saved = _report(lane, capsys, head=detached)
    assert (code, saved) == (1, [])
    assert "detached HEAD" in output
    assert f"merge --ff-only {detached}" in output

    _git(worktree, "checkout", "-q", "lane-branch")
    _git(worktree, "merge", "-q", "--ff-only", detached)
    code, _, saved = _report(lane, capsys, head=detached)
    assert (code, len(saved)) == (0, 1), "診断の手順で戻すと報告できる"


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        pytest.param(
            {"phase": "integrated", "outcome": {**_OUTCOME, "agent_docs_total": 0}},
            ["outcome.agent_docs_total: Input should be a valid array", "求める形: 文字列の配列"],
            id="agent-docs-total-count",
        ),
        pytest.param(
            {"phase": "integrated", "outcome": "finalized"},
            [*(f"{name}: " for name in _OUTCOME), "deferred: オブジェクト（awi: 文字列、commit: 文字列）の配列"],
            id="outcome-string",
        ),
        pytest.param(
            {"phase": "integrated", "integrated_head": "0" * 40, "summary": ""},
            ["summary: String should have at least 1 character", "outcomeが無い", "agent_docs_total: 文字列の配列"],
            id="shape-and-missing-outcome-together",
        ),
    ],
)
def test_shape_errors_show_the_expected_shape_in_one_rejection(
    lane: dict[str, Any], capsys: pytest.CaptureFixture[str], fields: dict[str, Any], expected: list[str]
) -> None:
    code, output, saved = _report(lane, capsys, **fields)
    assert (code, saved) == (1, [])
    assert all(text in output for text in expected), output


def test_missing_outcome_shows_its_shape_and_the_empty_form(lane: dict[str, Any], capsys: pytest.CaptureFixture[str]) -> None:
    _git(lane["repo"], "merge", "-q", "--ff-only", "lane-branch")
    code, output, _ = _report(lane, capsys, phase="integrated", integrated_head=lane["head"])
    assert code == 1
    assert "outcomeが無い" in output and "agent_docs_total: 文字列の配列" in output
    assert json.dumps({name: [] for name in _OUTCOME}) in output


_MINIMAL = {
    "plan_ready": {"merge": True, "wis": ["20261207-090000-001.md"]},
    "integration_ready": {
        "merge": True,
        "review": {"verdict": "pass", "record": "r", "head": "0" * 40},
        "verification": {"commands": [], "passed": True, "record": "v"},
    },
    "integrated": {"integrated_head": "0" * 40, "outcome": _OUTCOME},
    "blocked": {"blocker": {"kind": "other", "detail": "待つ"}},
}


@pytest.mark.parametrize("phase", list(_MINIMAL))
def test_schema_states_phase_required_fields_and_accepts_reports_built_from_it(phase: str) -> None:
    schema = lane_report.LaneReport.model_json_schema()
    base = {"lane_id": "lane-01", "phase": phase, "head": "0" * 40, "summary": "要約"}
    report = {**base, **_MINIMAL[phase]}
    jsonschema.validate(report, schema)
    assert lane_report.field_problems(lane_report.LaneReport.model_validate_json(json.dumps(report))) == []
    for name in _MINIMAL[phase]:
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate({key: value for key, value in report.items() if key != name}, schema)


_REVIEW = {"verdict": "pass", "record": "/reviews/independent.md", "head": "0" * 40}
_VERIFICATION = {"commands": [["uv", "run", "pytest"]], "passed": True, "record": "/verification/self-check.md"}
_ABSENT = object()


def _published_schema(lane: dict[str, Any], capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
    with pytest.raises(SystemExit) as ended:
        atk.main(["lane", "report", "--record", str(lane["record"]), "--schema"])
    assert ended.value.code == 0
    return json.loads(capsys.readouterr().out)


def test_published_schema_lists_external_wait_as_a_distinct_blocker(
    lane: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    schema = _published_schema(lane, capsys)
    assert set(schema["$defs"]["Blocker"]["properties"]["kind"]["enum"]) == {
        "conflict",
        "environment",
        "question",
        "other",
        "context_handoff",
        "external_wait",
    }


@pytest.mark.parametrize(
    ("merge", "review", "accepted"),
    [
        (False, None, True),
        (False, _ABSENT, False),
        (False, _REVIEW, True),
        (True, None, False),
        (True, _ABSENT, False),
        (True, _REVIEW, True),
    ],
    ids=["no_merge_null", "no_merge_omitted", "no_merge_review", "merge_null", "merge_omitted", "merge_review"],
)
def test_schema_and_save_agree_on_review_by_merge(
    lane: dict[str, Any], capsys: pytest.CaptureFixture[str], merge: bool, review: Any, accepted: bool
) -> None:
    """同じ統合準備の報告を公開スキーマと保存に渡し、reviewの要否がmergeで同じく決まる。  pyfltr: allow-comment

    マージなしで実行レビューが無いレーンは`review: null`で報告し、自己照合を`review.verdict: pass`で代用しない
    （2026-12-11、スキーマは通るのに保存が拒み、自己照合をpassとして入れ直した報告）。マージありは従来どおり拒む。
    キーの省略は書き漏らしと区別できないため、mergeによらず拒む。
    pyfltr: allow-comment
    """
    schema = _published_schema(lane, capsys)
    fields: dict[str, Any] = {"phase": "integration_ready", "merge": merge, "verification": _VERIFICATION}
    if review is not _ABSENT:
        fields["review"] = review
    body = {"lane_id": "lane-01", "head": lane["head"], "summary": "要約", **fields}
    if accepted:
        jsonschema.validate(body, schema)
    else:
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(body, schema)
    code, output, saved = _report(lane, capsys, wis=[], **fields)
    if not accepted:
        assert code == 1 and saved == []
        assert ("reviewが無い" if review is _ABSENT else "reviewがnull（phaseがintegration_readyでmergeがtrue") in output
        # マージありは実行レビューへ戻る根拠と次の操作を示し、マージなしの書き漏らしには示さない。  pyfltr: allow-comment
        guided = "「統合の許可（オーケストレーター）」" in output and "agent-toolkit:exec-reviewで実行レビューを起動" in output
        assert guided is merge
        return
    assert code == 0, output
    stored = json.loads(saved[0].read_text(encoding="utf-8"))
    assert stored["review"] == review
    assert lane_report.read_report(saved[0]).review == (None if review is None else lane_report.ReviewEvidence(**review))


@pytest.mark.parametrize(
    ("review", "expected"),
    [(None, 0), (_REVIEW, None)],
    ids=["self_check_only", "unverified_review"],
)
def test_merge_free_reports_count_independent_reviews_only_from_records(
    lane: dict[str, Any], capsys: pytest.CaptureFixture[str], review: dict[str, Any] | None, expected: int | None
) -> None:
    """マージなしで自己照合だけのレーンはレビュー0回、裏付けの無いレビュー参照は未判定と集計する。  pyfltr: allow-comment

    自己照合の根拠は`verification`だけに置く。レビューを指す報告をマージなしを理由に0回にせず、
    原本や会話の記録で確かめられない参照は確認できた0回と区別する（集計の方式は`lane_review_rounds`）。
    pyfltr: allow-comment
    """
    assert _report(lane, capsys, merge=False)[0] == 0
    code, output, _ = _report(
        lane, capsys, phase="integration_ready", merge=False, review=review, verification=_VERIFICATION, wis=[]
    )
    assert code == 0, output
    timeline = lane_timeline.collect({"lane": "lane-01"}, lane["record"], 0, None, review_sessions=[])
    assert timeline["review_count"] == expected


def test_an_unreadable_report_leaves_the_review_count_undetermined(
    lane: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    """読めない報告がある時は、確認できた0回と区別してレビュー回数を判定しない（None）。  pyfltr: allow-comment"""
    assert _report(lane, capsys, merge=False)[0] == 0
    code, output, saved = _report(
        lane, capsys, phase="integration_ready", merge=False, review=None, verification=_VERIFICATION, wis=[]
    )
    assert code == 0, output
    saved[-1].write_text("{", encoding="utf-8")
    timeline = lane_timeline.collect({"lane": "lane-01"}, lane["record"], 0, None, review_sessions=[])
    assert timeline["review_count"] is None


def test_integrated_omitted_agent_docs_total_is_filled_from_previous_reports(
    lane: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    schema = lane_report.LaneReport.model_json_schema()
    outcome_schema = schema["$defs"]["IntegrationOutcome"]
    assert "agent_docs_total" not in outcome_schema.get("required", [])
    assert "省略時" in outcome_schema["properties"]["agent_docs_total"]["description"]

    _git(lane["repo"], "merge", "-q", "--ff-only", "lane-branch")
    record = json.loads(lane["record"].read_text())
    lane["record"].write_text(json.dumps({**record, "integration": {"phase": "finalized"}}))
    first_outcome = {k: v for k, v in _OUTCOME.items() if k != "agent_docs_total"}
    code, output, saved = _report(
        lane,
        capsys,
        phase="integrated",
        integrated_head=lane["head"],
        outcome={**first_outcome, "agent_docs": ["b.md", "a.md", "a.md"]},
    )
    assert code == 0, output
    first = lane_report.read_report(saved[-1])
    assert first.outcome is not None
    assert first.outcome.agent_docs_total == ("a.md", "b.md")

    code, output, saved = _report(
        lane,
        capsys,
        phase="integrated",
        integrated_head=lane["head"],
        outcome={**first_outcome, "agent_docs": ["c.md", "a.md"]},
    )
    assert code == 0, output
    second = lane_report.read_report(saved[-1])
    assert second.outcome is not None
    assert second.outcome.agent_docs_total == ("a.md", "b.md", "c.md")

    # 明示してagent_docsの要素が欠ける場合は現行どおり拒否する。  pyfltr: allow-comment
    code, output, _ = _report(
        lane,
        capsys,
        phase="integrated",
        integrated_head=lane["head"],
        outcome={**_OUTCOME, "agent_docs": ["d.md"], "agent_docs_total": ["a.md"]},
    )
    assert code == 1
    assert "agent_docs_totalがoutcome.agent_docsを含まない" in output


def test_resume_matches_review_inputs_and_results(
    lane: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    notes = lane["tmp"] / "notes"
    monkeypatch.setattr(lane_report.private_notes, "default_private_notes", lambda: notes)
    wi = notes / "2026/12/20261207-090000-001.md"
    wi.parent.mkdir(parents=True)
    plan, review, proof = (notes / name for name in ("plan", "review", "proof"))
    for file in (wi, plan, review, proof):
        file.write_text(file.name)
    _git(lane["repo"], "checkout", "-q", "lane-branch")
    review.write_text(f"状態: completed\nレビューHEAD: {lane['head']}\n未解決の指摘数: 0", encoding="utf-8")
    record = {"lane": "lane-01", "branch": "lane-branch", "worktree": str(lane["repo"]), "wis": [wi.name]}
    code, _, saved = _report(
        lane,
        capsys,
        phase="integration_ready",
        plan_files=[str(plan)],
        review={"verdict": "pass", "record": str(review), "head": lane["head"]},
        verification={"passed": True, "commands": [["pytest"]], "record": str(proof)},
    )
    assert code == 0
    path = saved[0]
    assert lane_report.reusable_review(path, record)
    for file in (wi, plan, review, proof):
        original = file.read_bytes()
        file.write_text("changed")
        assert not lane_report.reusable_review(path, record)
        file.unlink()
        assert not lane_report.reusable_review(path, record)
        file.write_bytes(original)
    (lane["repo"] / "new").touch()
    assert not lane_report.reusable_review(path, record)
    (lane["repo"] / "new").unlink()
    _git(lane["repo"], "checkout", "-q", "main")
    assert not lane_report.reusable_review(path, record)
    assert lane_report.review_digest(lane_report.read_report(path).model_copy(update={"verification": None})) is None
