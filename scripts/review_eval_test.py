from __future__ import annotations

import json
import pathlib
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import review_eval
from _review_eval_test_helpers import _case_repository, _cleanup, _git, _results
from _review_eval_test_helpers import _trial_root as _trial_root  # noqa: F401  # pytestがフィクスチャとして収集する。
from agent_toolkit._agents_server import agent_operations
from agent_toolkit._atk import review_table
from agent_toolkit._atk.managed_temp import paths as trial_paths
from agent_toolkit._common import task_documents
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._plan import locations
from agent_toolkit._testing import manager_conversation

pytestmark = pytest.mark.usefixtures("own_process_tree")


def _write_cases(path: pathlib.Path) -> pathlib.Path:
    path.write_text(
        json.dumps(
            {
                "cases": [
                    {
                        "id": "missed",
                        "kind": "見逃し",
                        "role": "exec-review",
                        "repo": "target",
                        "plan": "plans/2026/10/01-0000_case",
                        "revision": "0000000000000000000000000000000000000000",
                        "description": "見逃し事例",
                        "expect": {
                            "detect": [{"id": "policy", "description": "方針違反", "patterns": ["本文.{0,10}配送", "方針"]}],
                            "absent": [{"id": "noise", "description": "誤指摘", "patterns": ["バックスラッシュ"]}],
                        },
                    }
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return path


def _table(path: pathlib.Path, issues: list[str]) -> pathlib.Path:
    review_table.init(path)
    for index, issue in enumerate(issues):
        review_table.add(path, "1", "exec-review", f"file{index}.py", issue)
    return path


def _prepared_table(path: pathlib.Path, issues: list[str], capsys: pytest.CaptureFixture[str]) -> pathlib.Path:
    _table(path, issues)
    capsys.readouterr()
    return path


def test_score_counts_detected_false_and_unclassified(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(review_eval, "CASES_PATH", _write_cases(tmp_path / "cases.json"))
    table = _prepared_table(
        tmp_path / "case.exec-review.tsv",
        ["フックが本文を追加コンテキストへ配送しており方針に反する", "バックスラッシュの戻り先", "無関係な指摘"],
        capsys,
    )

    assert review_eval.main(["score", "--result", f"missed={table}"]) == 0
    result, total = _results(capsys)
    assert result["detected"] == ["policy"]
    assert result["missed"] == []
    assert result["false_findings"] == ["noise"]
    assert result["unclassified"] == [{"row": 3, "location": "file2.py"}]
    assert total == {"total": {"detected": 1, "missed": 0, "false_findings": 1, "unclassified": 1}}
    assert json.loads(table.with_suffix(".score.json").read_text(encoding="utf-8")) == result


def test_score_retains_worktree_prepared_with_legacy_directory_name(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(review_eval, "CASES_PATH", _write_cases(tmp_path / "cases.json"))
    legacy = tmp_path / "missed"
    worktree = legacy / "worktree"
    worktree.mkdir(parents=True)
    table = _prepared_table(legacy / "case.exec-review.tsv", [], capsys)

    assert review_eval.main(["score", "--result", f"missed={table}"]) == 0
    captured = capsys.readouterr()
    assert str(worktree) in captured.err
    assert "git worktree list" in captured.err
    assert worktree.is_dir()


def test_score_reports_missed_when_patterns_match_different_rows(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(review_eval, "CASES_PATH", _write_cases(tmp_path / "cases.json"))
    table = _prepared_table(tmp_path / "case.exec-review.tsv", ["本文を配送する", "方針の確認"], capsys)

    assert review_eval.main(["score", "--result", f"missed={table}"]) == 0
    result, total = _results(capsys)
    assert result["missed"] == ["policy"]
    assert total["total"]["unclassified"] == 2


def test_score_rejects_unknown_case(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(review_eval, "CASES_PATH", _write_cases(tmp_path / "cases.json"))
    table = _prepared_table(tmp_path / "case.exec-review.tsv", [], capsys)

    assert review_eval.main(["score", "--result", f"other={table}"]) == 1
    assert "評価セットに無い事例ID: other" in capsys.readouterr().err


@pytest.mark.parametrize("missing", [True, False])
def test_score_rejects_unreadable_or_malformed_table(tmp_path, monkeypatch, capsys, missing) -> None:
    monkeypatch.setattr(review_eval, "CASES_PATH", _write_cases(tmp_path / "cases.json"))
    table = tmp_path / "case.exec-review.tsv"
    if not missing:
        table.write_text('1\t"exec-review"\t"a"\t"b"\t"詳細"\t""\t""\n', encoding="utf-8")

    assert review_eval.main(["score", "--result", f"missed={table}"]) == 1
    assert (str(table) if missing else "列番号 1") in capsys.readouterr().err
    assert not table.with_suffix(".score.json").exists()


def test_load_cases_rejects_missing_fields(tmp_path, monkeypatch, capsys) -> None:
    cases = tmp_path / "cases.json"
    cases.write_text('{"cases": [{"id": "x"}]}', encoding="utf-8")
    monkeypatch.setattr(review_eval, "CASES_PATH", cases)

    assert review_eval.main(["score", "--result", f"x={tmp_path / 'none.tsv'}"]) == 1
    assert str(cases) in capsys.readouterr().err


def _save_notes(notes: pathlib.Path, cases: pathlib.Path) -> str:
    _git(notes, "init", "-q")
    _git(notes, "add", ".")
    _git(notes, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "saved")
    revision = _git(notes, "rev-parse", "HEAD")
    data = json.loads(cases.read_text(encoding="utf-8"))
    data["cases"][0]["revision"] = revision
    cases.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return revision


def test_prepare_rebuilds_worktree_and_launch_values(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(review_eval, "CASES_PATH", _write_cases(tmp_path / "cases.json"))
    repo, base, old, new = _case_repository(tmp_path)
    notes = tmp_path / "notes"
    plan_dir = notes / "plans/2026/10"
    plan_dir.mkdir(parents=True)
    (plan_dir / "01-0000_case.md").write_text("# 計画\n## 概要\n### 計画メタ情報\n- 関連WI: なし\n", encoding="utf-8")
    (plan_dir / "01-0000_case.wi-commits.jsonl").write_text(
        f'{{"commits":["{old}"],"awi":["x.md"]}}\n{{"rewrite":{{"{old}":"{new}"}}}}\n', encoding="utf-8"
    )
    out = trial_paths.temp_root() / "out"

    _save_notes(notes, review_eval.CASES_PATH)

    assert review_eval.main(["prepare", "--out", str(out), "--repo", f"target={repo}", "--private-notes", str(notes)]) == 0
    (prepared,) = _results(capsys)
    worktree = pathlib.Path(prepared["start"]["cwd"])
    assert _git(worktree, "rev-parse", "HEAD") == new
    assert prepared["start"]["params"]["開始時のHEAD"] == _git(repo, "rev-parse", f"{new}^")
    assert prepared["start"]["params"]["開始時のHEAD"] == old
    assert pathlib.Path(prepared["start"]["params"]["検証結果のファイル"]).read_text(encoding="utf-8").startswith("# 計画\n")
    assert prepared["table"].endswith("01-0000_case.exec-review.tsv")
    assert prepared["start"]["role"] == "exec-review"
    assert base != old
    assert "--force" not in prepared["cleanup"]
    (worktree / "unsaved.txt").write_text("未保存成果", encoding="utf-8")
    assert _cleanup(prepared) != 0
    assert (worktree / "unsaved.txt").exists()
    (worktree / "unsaved.txt").unlink()
    table = _prepared_table(pathlib.Path(prepared["table"]), [], capsys)
    assert review_eval.main(["score", "--result", f"missed={table}", "--retain-worktree"]) == 0
    assert worktree.exists()
    capsys.readouterr()
    monkeypatch.setattr(review_eval, "_cleanup_retained_environment", lambda _path: pytest.fail("全回収時の重複走査"))
    assert review_eval.main(["score", "--result", f"missed={table}"]) == 0
    assert not worktree.exists()
    assert table.with_suffix(".score.json").exists()


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
@pytest.mark.asyncio
@pytest.mark.usefixtures("agents_server_isolation")
async def test_prepare_passes_saved_wi_originals_accepted_by_launch_preflight(tmp_path, monkeypatch, capsys, newline) -> None:
    monkeypatch.setattr(review_eval, "CASES_PATH", _write_cases(tmp_path / "cases.json"))
    repo, _base, old, new = _case_repository(tmp_path)
    notes = tmp_path / "notes"
    entries = notes / "2026" / "10"
    entries.mkdir(parents=True)
    head = "---\ntype: awi\nsource: fix\nstate: done\ntarget_repo: github.com/ak110/dotfiles\n---\n"
    (entries / "20261001-000000-001.md").write_text(
        head + "# 新形式の要求\n\n目的の段落。\n\n## 完成条件\n\n- 条件A\n",
        encoding="utf-8",
        newline=newline,
    )
    (entries / "20261001-000000-002.md").write_text(head + "# 旧形式\n## 実現性\n可能\n## 完成条件\n- 条件\n", encoding="utf-8")
    (entries / "20261001-000000-003.md").write_text(
        head + "# 旧形式\n## 適用範囲\n範囲\n## 完成条件\n- 条件\n", encoding="utf-8"
    )
    (entries / "20261001-000000-004.md").write_text(
        head.replace("source: fix\n", "") + "# 人間由来\n## 完成条件\n- 条件\n", encoding="utf-8"
    )
    (entries / "20261001-000000-005.md").write_text(
        head.replace("source: fix\n", "") + "# 原文形式\n\n原文を照合する。\n", encoding="utf-8"
    )
    plan_dir = notes / "plans/2026/10"
    plan_dir.mkdir(parents=True)
    (plan_dir / "01-0000_case.md").write_text(
        "# 計画\n## 概要\n### 計画メタ情報\n- 関連WI:\n"
        "  - 20261001-000000-001.md: 新形式\n  - 20261001-000000-002.md: 旧形式\n"
        "  - 20261001-000000-003.md: 旧形式\n  - 20261001-000000-004.md: 人間由来\n  - 20261001-000000-005.md: 原文形式\n",
        encoding="utf-8",
    )
    (plan_dir / "01-0000_case.wi-commits.jsonl").write_text(
        f'{{"commits":["{old}","{new}"],"awi":["x.md"]}}\n', encoding="utf-8"
    )
    original_wi = entries / "20261001-000000-001.md"
    original_bytes = original_wi.read_bytes()
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    sender = AsyncMock(return_value={"session_id": "review", "status": "running", "label": "担当"})
    manager = SimpleNamespace(
        start=sender, launcher_record_context=lambda: {"status": "unresolved"}, launcher_session_id=lambda: None
    )
    manager_conversation.use(monkeypatch, manager)
    whole = tmp_path / "work-contract.md"
    whole.write_text("目的: 評価用生成から公開startへの入力を検証する。\n", encoding="utf-8")
    params = {
        "レビュー基準": "WI",
        "WI記録": "20261001-000000-001.md",
        "開始時のHEAD": old,
        "引き継ぎ記録先": "/x/handoff.md（新規）",
    }
    without_originals = await agent_operations.start(
        str(tmp_path), role="exec-review", params=params, whole_contract_path=str(whole)
    )
    assert without_originals["session_id"] == "review"
    sender.assert_awaited_once()
    sender.reset_mock()

    out = trial_paths.temp_root() / "out"
    _save_notes(notes, review_eval.CASES_PATH)
    assert review_eval.main(["prepare", "--out", str(out), "--repo", f"target={repo}", "--private-notes", str(notes)]) == 0
    (prepared,) = _results(capsys)
    extra_params = prepared["start"]["params"]
    originals = json.loads(pathlib.Path(extra_params["評価用WIの一覧"]).read_text(encoding="utf-8"))
    assert set(originals) == {f"20261001-000000-00{n}.md" for n in range(1, 6)}
    assert pathlib.Path(originals["20261001-000000-001.md"]).read_bytes() == original_bytes
    saved_text = pathlib.Path(originals["20261001-000000-001.md"]).read_text(encoding="utf-8")
    (entries / "20261001-000000-001.md").write_text(
        head + "# 後日の要求\n## 完成条件\n- 新条件1\n- 新条件2\n- 新条件3\n", encoding="utf-8"
    )
    (plan_dir / "01-0000_case.md").write_text("# 後日の計画\n", encoding="utf-8")
    (plan_dir / "01-0000_case.wi-commits.jsonl").write_text("後日の不正な記録\n", encoding="utf-8")
    repeated = trial_paths.temp_root() / "repeated"
    assert review_eval.main(["prepare", "--out", str(repeated), "--repo", f"target={repo}", "--private-notes", str(notes)]) == 0
    (again,) = _results(capsys)
    assert (
        pathlib.Path(again["start"]["params"]["検証結果のファイル"]).read_bytes()
        == pathlib.Path(extra_params["検証結果のファイル"]).read_bytes()
    )
    assert (
        pathlib.Path(again["start"]["cwd"]).parent.joinpath("wi-commits.jsonl").read_bytes()
        == pathlib.Path(prepared["start"]["cwd"]).parent.joinpath("wi-commits.jsonl").read_bytes()
    )
    again_originals = json.loads(pathlib.Path(again["start"]["params"]["評価用WIの一覧"]).read_text(encoding="utf-8"))
    assert pathlib.Path(again_originals["20261001-000000-001.md"]).read_text(encoding="utf-8") == saved_text
    assert prepared["table"] != again["table"]
    try:
        for attempt in (prepared, again):
            response = await agent_operations.start(**attempt["start"])
            assert response["session_id"] == "review"
            sender.assert_awaited_once()
            delivered = task_documents.task_prompt_inputs(sender.await_args_list[0].args[1])
            sender.reset_mock()
            table = pathlib.Path(delivered["評価用レビュー指摘管理表"])
            assert table.parent == pathlib.Path(attempt["start"]["cwd"]).parent
            score = ["score", "--result", f"missed={attempt['table']}", "--retain-worktree"]
            assert review_eval.main(score) == 1
            assert str(table) in capsys.readouterr().err
            if attempt is prepared:
                review_table.add(table, "1", "exec-review", "file.py", "本文の配送が方針に反する")
            else:
                review_table.init(table)
            capsys.readouterr()
            assert review_eval.main(score) == 0
            result, _ = _results(capsys)
            assert result["detected"] == (["policy"] if attempt is prepared else [])
            assert not result["unclassified"]
        for directory in locations.PLAN_DIRECTORIES:
            assert not list(locations.working_lists_root(None, directory).glob("*.exec-review.tsv"))
        pathlib.Path(originals["20261001-000000-001.md"]).unlink()
        with pytest.raises(ActionableError, match="評価用WIの一覧"):
            await agent_operations.start(**prepared["start"])
        sender.assert_not_awaited()
    finally:
        assert _cleanup(again) == 0
        assert _cleanup(prepared) == 0


def test_prepare_uses_case_extra_params_for_other_roles(tmp_path, monkeypatch, capsys) -> None:
    cases = tmp_path / "cases.json"
    data = json.loads(_write_cases(cases).read_text(encoding="utf-8"))
    data["cases"][0]["role"] = "wi-draft-review"
    data["cases"][0]["params"] = {"確認段階": "方針", "計画": "{plan}", "起点": "{base}", "記録": "{case_dir}/handoff.md"}
    cases.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(review_eval, "CASES_PATH", cases)
    repo, _base, old, new = _case_repository(tmp_path)
    notes = tmp_path / "notes"
    plan_dir = notes / "plans/2026/10"
    plan_dir.mkdir(parents=True)
    (plan_dir / "01-0000_case.md").write_text("# 計画\n", encoding="utf-8")
    (plan_dir / "01-0000_case.wi-commits.jsonl").write_text(f'{{"commits":["{new}"],"awi":["x.md"]}}\n', encoding="utf-8")

    out = trial_paths.temp_root() / "out"
    _save_notes(notes, cases)
    assert review_eval.main(["prepare", "--out", str(out), "--repo", f"target={repo}", "--private-notes", str(notes)]) == 0
    (prepared,) = _results(capsys)
    assert prepared["start"]["role"] == "wi-draft-review"
    case_dir = pathlib.Path(prepared["start"]["cwd"]).parent
    assert case_dir.parent == out
    assert prepared["start"]["params"] == {
        "確認段階": "方針",
        "計画": str(case_dir / "01-0000_case.md"),
        "起点": old,
        "記録": f"{case_dir}/handoff.md",
    }
    assert _cleanup(prepared) == 0


def test_bundled_cases_load_and_compile() -> None:
    cases = review_eval.load_cases()
    assert {case.kind for case in cases} >= {"見逃し", "正しい指摘", "誤指摘"}
    assert all(case.detect or case.absent for case in cases)


@pytest.mark.parametrize("defect", ["revision", "wi-revision", "missing-plan", "missing-wi"])
def test_prepare_rejects_missing_saved_input(tmp_path, monkeypatch, capsys, defect) -> None:
    cases = _write_cases(tmp_path / "cases.json")
    monkeypatch.setattr(review_eval, "CASES_PATH", cases)
    repo, _base, _old, new = _case_repository(tmp_path)
    notes = tmp_path / "notes"
    plan = notes / "plans/2026/10/01-0000_case.md"
    plan.parent.mkdir(parents=True)
    name = "20261001-000000-001.md"
    plan.write_text(f"# 計画\n## 概要\n### 計画メタ情報\n- 関連WI:\n  - {name}: 要求\n", encoding="utf-8")
    plan.with_suffix(".wi-commits.jsonl").write_text(f'{{"commits":["{new}"]}}\n', encoding="utf-8")
    wi = notes / name
    wi.write_text("---\ntype: awi\nsource: fix\n---\n# 要求\n\n目的。\n\n## 完成条件\n- 条件\n", encoding="utf-8")
    if defect == "missing-plan":
        plan.unlink()
    if defect == "missing-wi":
        wi.unlink()
    _save_notes(notes, cases)
    if defect == "revision":
        data = json.loads(cases.read_text(encoding="utf-8"))
        data["cases"][0]["revision"] = "HEAD"
        cases.write_text(json.dumps(data), encoding="utf-8")
    if defect == "wi-revision":
        data = json.loads(cases.read_text(encoding="utf-8"))
        data["cases"][0]["wi_revisions"] = {name: "f" * 40}
        cases.write_text(json.dumps(data), encoding="utf-8")
    out = trial_paths.temp_root() / "out"
    assert review_eval.main(["prepare", "--out", str(out), "--repo", f"target={repo}", "--private-notes", str(notes)]) == 1
    captured = capsys.readouterr()
    assert not captured.out
    if defect == "wi-revision":
        assert name in captured.err
        assert str(notes) in captured.err
        assert "f" * 40 in captured.err
        assert "--private-notes" in captured.err
        assert "wi_revisions" in captured.err
        assert "--repo <名前>" not in captured.err
    else:
        assert "revision" in captured.err
    assert not list(out.glob("*/worktree"))


def test_store_then_prepare_uses_saved_plan(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(review_eval, "CASES_PATH", _write_cases(tmp_path / "cases.json"))
    repo, _base, old, new = _case_repository(tmp_path)
    notes = tmp_path / "notes"
    entries = notes / "2026" / "10"
    entries.mkdir(parents=True)
    (entries / "20261001-000000-001.md").write_text(
        "---\ntype: awi\nsource: fix\nstate: done\ntarget_repo: github.com/ak110/dotfiles\n---\n"
        "# 要求\n\n目的。\n\n## 反映内容と反映先\n\n1. 同じ読取の再実行は採らない。\n\n## 完成条件\n\n- 条件A\n\n"
        "## 方式見直し\n\n成功した読取の再取得を採用する。\n",
        encoding="utf-8",
    )
    missing_evidence = "/home/u/.cache/agent-toolkit/managed-temp/session-a/verify.stdout"
    plan_dir = notes / "plans/2026/10"
    plan_dir.mkdir(parents=True)
    (plan_dir / "01-0000_case.md").write_text(
        "# 計画\n## 概要\n### 計画メタ情報\n- 対象リポジトリ: `/original/worktree`\n- 関連WI:\n"
        "  - 20261001-000000-001.md: 要求\n## 進捗ログ\n"
        "| 日時 | 完了した工程 | 結果・特記事項 |\n| --- | --- | --- |\n"
        f"| 1 | 検証 | 出力は{missing_evidence}。指摘1を採用した。 |\n",
        encoding="utf-8",
    )
    (plan_dir / "01-0000_case.wi-commits.jsonl").write_text(
        f'{{"commits":["{old}","{new}"],"awi":["20261001-000000-001.md"]}}\n', encoding="utf-8"
    )
    _save_notes(notes, review_eval.CASES_PATH)
    _git(notes, "config", "user.name", "t")
    _git(notes, "config", "user.email", "t@example.com")
    arguments = ["--repo", f"target={repo}", "--private-notes", str(notes)]

    assert review_eval.main(["prepare", "--out", str(trial_paths.temp_root() / "generated"), *arguments]) == 0
    (generated,) = _results(capsys)
    assert generated["temporary_evidence"] == {"referenced": 1, "missing": [missing_evidence]}
    evaluation_plan = tmp_path / "evaluation-plan.md"
    evaluation_plan.write_text(
        "# 評価用の計画\n## 概要\n### 計画メタ情報\n- 対象リポジトリ: `/saved/elsewhere/worktree`\n- 関連WI:\n"
        "  - 20261001-000000-001.md: 要求\n## 進捗ログ\n"
        "| 日時 | 完了した工程 | 結果・特記事項 |\n| --- | --- | --- |\n| 1 | 保存版の確認 | 実機証拠は欠測として扱う。 |\n",
        encoding="utf-8",
    )
    assert (
        review_eval.main(
            [
                "store",
                "--case",
                "missed",
                "--plan",
                str(evaluation_plan),
                "--private-notes",
                str(notes),
            ]
        )
        == 0
    )
    (stored,) = _results(capsys)
    assert stored["fixtures"]["revision"] == _git(notes, "rev-parse", "HEAD")
    data = json.loads(review_eval.CASES_PATH.read_text(encoding="utf-8"))
    data["cases"][0]["fixtures"] = stored["fixtures"]
    review_eval.CASES_PATH.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    assert review_eval.main(["prepare", "--out", str(trial_paths.temp_root() / "saved"), *arguments]) == 0
    (saved,) = _results(capsys)
    plan_text = pathlib.Path(saved["start"]["params"]["検証結果のファイル"]).read_text(encoding="utf-8")
    assert f"- 対象リポジトリ: `{saved['start']['cwd']}`" in plan_text
    assert "実機証拠は欠測として扱う" in plan_text and "指摘1を採用した" not in plan_text
    assert saved["temporary_evidence"] == {"referenced": 0, "missing": []}
    for prepared in (generated, saved):
        assert _cleanup(prepared) == 0


@pytest.mark.parametrize("issues", [[], ["本文配送の方針違反\n  根拠を親指摘へ含める"], ["本文の問題", "配送の方針違反"]])
@pytest.mark.parametrize("unit", ["", "件"])
@pytest.mark.parametrize("reports", [False, True])
def test_score_draft_review_cli(tmp_path, monkeypatch, capsys, issues, unit, reports) -> None:
    cases = _write_cases(tmp_path / "cases.json")
    data = json.loads(cases.read_text(encoding="utf-8"))
    data["cases"][0]["role"] = "wi-draft-review"
    cases.write_text(json.dumps(data), encoding="utf-8")
    monkeypatch.setattr(review_eval, "CASES_PATH", cases)
    result = tmp_path / "result.md"
    result.write_text(
        f"判定: {'修正要' if issues else '合格'}\n確認段階: 方針\n対象資料: /plan.md\n"
        f"未解決指摘: {len(issues)}{unit}\n指摘:\n"
        + "\n".join(f"- {issue}" for issue in issues or ["なし"])
        + "\n確認した要求と根拠: 原要求と観測\n"
        + (
            "気付いた改善点: 本文配送の方針に関する読込費用\n"
            "気付いた改善点: 二つ目の読込費用\n"
            "- 気付いた改善点: 箇条書きの追加報告\n"
            "- 気付いた改善点: 二つ目の箇条書き報告\n"
            if reports
            else ""
        ),
        encoding="utf-8",
    )
    assert review_eval.main(["score", "--result", f"missed={result}"]) == 0
    scored = _results(capsys)[0]
    assert scored["detected"] == (["policy"] if len(issues) == 1 else [])
    assert result.with_suffix(".score.json").is_file()


@pytest.mark.parametrize("change", ["count", "decision", "required", "empty", "body"])
def test_score_draft_review_rejects_invalid_contract(tmp_path, monkeypatch, capsys, change) -> None:
    cases = _write_cases(tmp_path / "cases.json")
    data = json.loads(cases.read_text(encoding="utf-8"))
    data["cases"][0]["role"] = "wi-draft-review"
    cases.write_text(json.dumps(data), encoding="utf-8")
    monkeypatch.setattr(review_eval, "CASES_PATH", cases)
    text = "判定: 合格\n確認段階: 方針\n対象資料: /plan.md\n未解決指摘: 0\n指摘:\n- なし\n確認した要求と根拠: 原要求\n"
    replacements = {
        "count": ("未解決指摘: 0", "未解決指摘: 1"),
        "decision": ("合格", "修正要"),
        "required": ("対象資料: /plan.md\n", ""),
        "empty": ("- なし\n", ""),
        "body": ("方針", "本文"),
    }
    result = tmp_path / "result.md"
    result.write_text(text.replace(*replacements[change]), encoding="utf-8")
    assert review_eval.main(["score", "--result", f"missed={result}"]) == 1
    assert "不正" in capsys.readouterr().err
    assert not result.with_suffix(".score.json").exists()
