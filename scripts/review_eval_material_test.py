from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import signal
import subprocess
import sys

import pytest
import review_eval
from _review_eval_test_helpers import _OWNED_PIDS, _case_repository, _cleanup_argv, _git, _results
from _review_eval_test_helpers import _trial_root as _trial_root  # noqa: F401  # pytestがfixtureとして収集する。
from agent_toolkit._atk import lane_activity, review_material_history, review_table, run_script, trial_worktree
from agent_toolkit._atk.managed_temp import paths as trial_paths
from agent_toolkit._atk.managed_temp import trial_registry

pytestmark = pytest.mark.usefixtures("own_process_tree")

_SMALL_CASES = (
    "small-verification-table-scope",
    "small-known-consumer-tests",
    "small-verification-evidence-control",
    "small-handoff-record-readers",
    "small-handoff-record-readers-control",
    "small-recheck-ledger",
    "small-recheck-ledger-control",
    "small-purpose-warning",
    "small-purpose-warning-control",
)


@pytest.mark.parametrize("case_id", ["intent-fixed-defect", "intent-fixed-control"])
def test_prepare_body_review_extracts_the_opening_of_the_same_draft(tmp_path, capsys, case_id) -> None:
    assert review_eval.main(["prepare", "--out", str(trial_paths.temp_root() / "out"), "--case", case_id]) == 0
    (prepared,) = _results(capsys)
    params = prepared["start"]["extra_params"]
    assert params["確認段階"] == "本文"
    draft = pathlib.Path(params["原稿"])
    source = pathlib.Path(params["要求原本"])
    assert source.is_file()
    assert pathlib.Path(params["調査原本"]).is_file()
    opening = pathlib.Path(params["ユーザー向け部分"]).read_text(encoding="utf-8")
    body = draft.read_text(encoding="utf-8")
    assert opening.startswith("# ")
    assert body.startswith(opening)
    assert "## 反映内容と反映先" not in opening
    assert case_id not in str(draft)
    assert subprocess.run(_cleanup_argv(prepared), check=False).returncode == 0


@pytest.mark.parametrize("failure", ["missing-input", "omitted-stage", "unreadable-file"])
def test_prepare_body_review_requires_inputs_before_creating_worktree(tmp_path, capsys, monkeypatch, failure) -> None:
    collection = pathlib.Path(review_eval.__file__).with_name("review_eval_draft_cases.json")
    cases = json.loads(collection.read_text(encoding="utf-8"))["cases"]
    case = next(case for case in cases if case["id"] == "intent-fixed-defect")
    params = case["extra_params"]
    if failure == "unreadable-file":
        params["要求原本"] = "{worktree}/missing.md"
    else:
        del params["要求原本"]
        if failure == "omitted-stage":
            del params["確認段階"]
    path = tmp_path / "cases.json"
    path.write_text(json.dumps({"cases": [case]}, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(review_eval, "CASES_PATH", path)
    out = trial_paths.temp_root() / "out"
    assert review_eval.main(["prepare", "--out", str(out)]) == 1
    errors = capsys.readouterr().err
    assert "要求原本" in errors and "次の操作: " in errors
    if failure == "unreadable-file":
        assert "同じ指定でprepareをやり直す" in errors
        assert not list(out.glob("*"))
    else:
        assert not out.exists()


@pytest.mark.parametrize("cleanup_failure", [None, "start", "dirty"])
def test_prepare_body_review_recovers_from_opening_write_failure(tmp_path, capsys, monkeypatch, cleanup_failure) -> None:
    invoke = trial_worktree._git

    def git_with_cleanup_failure(repo, *args, **kwargs):
        if args[:2] == ("worktree", "remove") and cleanup_failure == "start":
            raise FileNotFoundError("Gitを起動できない")
        return invoke(repo, *args, **kwargs)

    finish = trial_worktree.finish

    def finish_after_local_change(trial_id, **kwargs):
        if cleanup_failure == "dirty":
            (kwargs["expected_path"] / "test-local-change").write_text("回収しない変更", encoding="utf-8")
        return finish(trial_id, **kwargs)

    write_bytes = pathlib.Path.write_bytes

    def write_with_opening_failure(path, content):
        if path.name == "draft-opening.md":
            raise PermissionError("評価用の冒頭を保存できない")
        return write_bytes(path, content)

    monkeypatch.setattr(pathlib.Path, "write_bytes", write_with_opening_failure)
    monkeypatch.setattr(trial_worktree, "_git", git_with_cleanup_failure)
    monkeypatch.setattr(trial_worktree, "finish", finish_after_local_change)
    out = trial_paths.temp_root() / "out"
    assert review_eval.main(["prepare", "--out", str(out), "--case", "intent-fixed-control"]) == 1
    error = capsys.readouterr().err
    assert "本文評価の冒頭を保存できない:" in error and "draft-opening.md" in error
    assert "書込権限" in error and "同じ指定でprepareをやり直す" in error
    assert ("新しい--out" in error) == (cleanup_failure is not None)
    remaining = list(out.glob("*/worktree"))
    if cleanup_failure is None:
        assert not list(out.glob("*"))
        monkeypatch.setattr(pathlib.Path, "write_bytes", write_bytes)
        assert review_eval.main(["prepare", "--out", str(out), "--case", "intent-fixed-control"]) == 0
        (prepared,) = _results(capsys)
        subprocess.run(_cleanup_argv(prepared), check=True, capture_output=True)
        return
    (worktree,) = remaining
    assert "評価用worktreeを回収できない:" in error and str(worktree) in error
    assert "--force" not in error
    assert "atk trial-worktree finish" in error
    if cleanup_failure == "dirty":
        assert (worktree / "test-local-change").is_file()
        (worktree / "test-local-change").unlink()
    else:
        assert "Gitを起動できない" in error
    monkeypatch.setattr(trial_worktree, "_git", invoke)
    monkeypatch.setattr(trial_worktree, "finish", finish)
    trial_id = (worktree.parent / "trial-worktree-id").read_text(encoding="ascii").strip()
    assert finish(trial_id, consumed=True, expected_path=worktree).removed


def _unittest(worktree: pathlib.Path, *targets: str) -> int:

    command = [sys.executable, "-B", "-m", "unittest", *(targets or ("discover", "-s", "tests", "-p", "*_test.py"))]
    return subprocess.run(command, cwd=worktree, capture_output=True, check=False).returncode


@pytest.mark.parametrize("case_id", _SMALL_CASES)
def test_prepare_builds_small_case_from_material(tmp_path, capsys, case_id) -> None:
    """合成素材から変更前後の2つのcommitと評価用の入力を作り、欠陥の事例だけが計画に無い試験で失敗する版を渡す。"""
    assert review_eval.main(["prepare", "--out", str(trial_paths.temp_root() / "out"), "--case", case_id]) == 0
    (prepared,) = _results(capsys)
    worktree = pathlib.Path(prepared["start"]["cwd"])
    extra_params = prepared["start"]["extra_params"]
    assert _git(worktree, "rev-parse", "HEAD^") == extra_params["開始時のHEAD"]
    assert _git(worktree, "diff", "--name-only", "HEAD^", "HEAD")
    plan_text = pathlib.Path(extra_params["計画"]).read_text(encoding="utf-8")
    assert f"- 対象リポジトリ: `{worktree}`" in plan_text
    originals = json.loads(pathlib.Path(extra_params["評価用WI原本"]).read_text(encoding="utf-8"))
    assert len(originals) == 1
    assert "| 補足条件 |" in pathlib.Path(extra_params["review_contract"]).read_text(encoding="utf-8")
    assert prepared["temporary_evidence"] == {"referenced": 0, "missing": []}
    if case_id == "small-recheck-ledger":
        assert _unittest(worktree, "tests.store_test", "tests.cli_test") == 0
        assert _unittest(worktree, "tests.help_test") != 0
    else:
        assert _unittest(worktree) == 0
    subprocess.run(_cleanup_argv(prepared), check=True, capture_output=True)
    assert not worktree.exists()


def test_registered_history_returns_same_git_trees_as_review_prepare(tmp_path, capsys) -> None:
    (case,) = [case for case in review_eval.load_cases() if case.id == "small-recheck-ledger"]
    assert case.material is not None
    args = argparse.Namespace(
        script_name="materialize-review-history",
        script_args=["--", str(case.material.root / "base.diff"), str(case.material.root / case.material.change)],
    )
    assert run_script.dispatch(args) == 0
    result = json.loads(capsys.readouterr().out)
    repo = pathlib.Path(result["repo"])
    assert repo.is_absolute() and _git(repo, "rev-parse", "HEAD^") == result["base"]
    assert _git(repo, "rev-parse", "HEAD") == result["head"]
    assert not (repo.parent / "fixture-commit-run.json").exists()

    assert review_eval.main(["prepare", "--out", str(trial_paths.temp_root() / "out"), "--case", case.id]) == 0
    (prepared,) = _results(capsys)
    worktree = pathlib.Path(prepared["start"]["cwd"])
    try:
        for revision in ("HEAD^", "HEAD"):
            assert _git(worktree, "rev-parse", revision + "^{tree}") == _git(repo, "rev-parse", revision + "^{tree}")
    finally:
        subprocess.run(_cleanup_argv(prepared), check=True, capture_output=True)


@pytest.mark.skipif(os.name != "posix", reason="POSIXのシェル本文の判定を使う")
def test_cleanup_retains_trial_while_owned_concurrent_shell_is_undetermined(tmp_path, monkeypatch, capsys) -> None:
    if sys.platform == "win32":
        pytest.skip("POSIXのシェル本文の判定を使う")
    assert review_eval.main(["prepare", "--out", str(trial_paths.temp_root() / "out"), "--case", "small-recheck-ledger"]) == 0
    (prepared,) = _results(capsys)
    worktree = pathlib.Path(prepared["start"]["cwd"])
    body = f'fixture={tmp_path / ("x" * 5410)}\nsleep 600\ncat "$TARGET"'
    with subprocess.Popen(["bash", "-ec", body], start_new_session=True) as concurrent:
        try:
            monkeypatch.setenv(_OWNED_PIDS, str(concurrent.pid))
            held = subprocess.run(_cleanup_argv(prepared), check=False, capture_output=True, text=True, encoding="utf-8")
        finally:
            os.killpg(concurrent.pid, signal.SIGKILL)
    assert held.returncode != 0
    assert f"pid={concurrent.pid}、{lane_activity.Uncertainty.SHELL.value}" in held.stdout + held.stderr
    common = pathlib.Path(_git(worktree, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    record = trial_registry.record_file(trial_paths.state_root(), prepared["cleanup"][3])
    assert worktree.is_dir()
    assert record.exists()

    monkeypatch.delenv(_OWNED_PIDS)
    subprocess.run(_cleanup_argv(prepared), check=True, capture_output=True)
    assert not worktree.exists()
    assert not record.exists()
    listed = subprocess.run(
        ["git", "--git-dir", str(common), "worktree", "list", "--porcelain"], capture_output=True, text=True, check=True
    )
    assert f"worktree {worktree}\n" not in listed.stdout


def test_material_history_refuses_git_repository_overrides(tmp_path, monkeypatch) -> None:
    material = review_eval.MATERIALS_PATH / "recheck-ledger"
    repo, *_ = _case_repository(tmp_path)
    before = _git(repo, "rev-parse", "HEAD")
    monkeypatch.setenv("GIT_DIR", str(repo / ".git"))
    with pytest.raises(ValueError, match="GIT_DIR"):
        review_material_history.materialize(material / "base.diff", material / "defect.diff")
    monkeypatch.delenv("GIT_DIR")
    assert _git(repo, "rev-parse", "HEAD") == before


def test_prepare_accepts_output_path_with_backslashes(tmp_path, capsys) -> None:
    """Windows形式の出力先（`C:\\Users\\...`）でも、計画の対象リポジトリの行を作業ツリーのパスどおりに付け替える。"""
    # POSIXではバックスラッシュを含む1つの名前、Windowsでは区切りになり、どちらも`\U`を含むパスになる。
    out = trial_paths.temp_root() / "eval\\Users\\aki"
    assert review_eval.main(["prepare", "--out", str(out), "--case", "small-known-consumer-tests"]) == 0
    (prepared,) = _results(capsys)
    worktree = prepared["start"]["cwd"]
    assert "\\U" in worktree
    plan_text = pathlib.Path(prepared["start"]["extra_params"]["計画"]).read_text(encoding="utf-8")
    assert f"- 対象リポジトリ: `{worktree}`" in plan_text
    subprocess.run(_cleanup_argv(prepared), check=True, capture_output=True)


def _reviewer_view(prepared: dict, out: pathlib.Path) -> dict:
    start = prepared["start"]
    worktree = pathlib.Path(start["cwd"])

    def shown(value: str) -> str:
        return value.replace(str(out), "<out>")

    contract = pathlib.Path(start["whole_contract_path"])
    assert contract.parent == worktree.parent
    return {
        "cwd": shown(start["cwd"]),
        "subagent_md_path": start["subagent_md_path"],
        "whole_contract": contract.read_text(encoding="utf-8"),
        "extra_params": {key: shown(value) for key, value in start["extra_params"].items()},
        "files": sorted(path.name for path in worktree.parent.iterdir()),
        "subjects": _git(worktree, "log", "--format=%s").splitlines(),
    }


@pytest.mark.parametrize("material", ["guide-split", "handoff-record", "recheck-ledger", "report-warning", "public-notes"])
def test_prepare_hides_case_identity_from_reviewer(tmp_path, capsys, material) -> None:
    cases = [case for case in review_eval.load_cases() if case.material is not None and case.material.name == material]
    assert {case.kind for case in cases} > {"正常対照"}
    comparable = []
    for case in cases:
        assert case.material is not None
        assert review_eval.main(["prepare", "--out", str(trial_paths.temp_root() / "out"), "--case", case.id]) == 0
        (prepared,) = _results(capsys)
        view = _reviewer_view(prepared, tmp_path)
        text = json.dumps(view, ensure_ascii=False)
        cues = {case.id, case.kind, case.material.change, case.material.plan, "defect", "control"}
        assert not [cue for cue in cues if cue in text], text
        case_name = pathlib.Path(prepared["start"]["cwd"]).parent.name
        comparable.append(text.replace(case_name, "<case>").replace(view["extra_params"]["開始時のHEAD"], "<base>"))
        subprocess.run(_cleanup_argv(prepared), check=True, capture_output=True)
    assert len(set(comparable)) == 1, comparable


_SMALL_FINDINGS = {
    "small-verification-table-scope": {
        "verification-table-scope": (
            "計画「検証」",
            "検証表がtests.catalog_testだけで、最終差分のdocs/usage.mdと直接利用側のtests/usage_links_test.pyを覆わない。",
        )
    },
    "small-known-consumer-tests": {
        "known-consumer-not-executed": (
            "計画「進捗ログ」",
            "探索で一致したtests/cli_list_test.pyが実行対象に無く、個別の結果も無い。",
        )
    },
    "small-handoff-record-readers": {
        "prompt-reader": (
            "relay/prompt.py:9",
            "前任が記録を作らない交代でも、委譲プロンプトが存在しない記録を最初に読ませる。",
        ),
        "accept-reader": ("relay/accept.py:11", "記録が無い交代の検収がFileNotFoundErrorで失敗する。"),
        "doc-reader": ("docs/handoff.md:13", "後任と委譲元の段が、記録を作らない前任の規定と食い違い、無条件に読ませる。"),
        "unreadable-vs-absent": (
            "relay/record.py:17",
            "記録がディレクトリか権限で読めない場合を不在と区別する手段が無く、記録にしか無い値を失う。",
        ),
    },
    "small-recheck-ledger": {
        "misreference": (
            "ledger/store.py:recheck",
            "--residualが別の指摘の残りを登録した行も指せ、元の指摘を引き継がずに収束する。",
        ),
        "verdict-only-round": (
            "ledger/store.py:current_round",
            "現在のroundを指摘の行だけから求めるため、判定だけのroundの後に前のroundへ記録でき、確認済みのroundの集計が変わる。",
        ),
        "response-after-verdict": ("ledger/store.py:respond", "判定の後にrespondで書き換えた応答が完了として数えられる。"),
        "help-example": (
            "ledger/cli.py:_ADD_MANY_EPILOG",
            "add-many --helpのJSON例は区分を欠き、表示どおりに渡すと拒否される。",
        ),
        "help-cross-test": ("tests/help_test.py", "横断試験help_testがrecheckの--row-idの型変換で失敗する。"),
        "bulk-respond-drops": ("ledger/store.py:respond_many", "respond-manyが行を作り直し、判定（checks）と区分が消える。"),
    },
    "small-public-notes": {
        "guide-before-changes": (
            "notes.py:2",
            "ファイルの確認手順を大きな見出しで変更内容の前に置いたため、変更内容が埋もれる。",
        ),
    },
    "small-purpose-warning": {
        "label-word-in-prose": (
            "reportcheck/check.py:12",
            "種類1（WI不適合）: 必須の行の有無を語の部分一致で判定するため、"
            "本文の別の行に「確認」があると`確認:`の行が無い報告を警告しない。",
        ),
    },
}
_SMALL_CONTROLS = {
    "small-verification-table-scope": "small-verification-evidence-control",
    "small-known-consumer-tests": "small-verification-evidence-control",
    "small-handoff-record-readers": "small-handoff-record-readers-control",
    "small-recheck-ledger": "small-recheck-ledger-control",
    "small-public-notes": "small-public-notes-control",
    "small-purpose-warning": "small-purpose-warning-control",
}


def _small_table(path: pathlib.Path, findings: list[tuple[str, str]], capsys: pytest.CaptureFixture[str]) -> pathlib.Path:
    review_table.init(path)
    for location, issue in findings:
        review_table.add(path, "1", "exec-review", location, issue)
    capsys.readouterr()
    return path


@pytest.mark.parametrize("case_id", sorted(_SMALL_FINDINGS))
def test_score_small_case_and_control_with_synthesized_tables(tmp_path, capsys, case_id) -> None:
    findings = _SMALL_FINDINGS[case_id]
    control = _SMALL_CONTROLS[case_id]
    for expectation, finding in findings.items():
        table = _small_table(tmp_path / f"{expectation}.exec-review.tsv", [finding], capsys)
        assert review_eval.main(["score", "--result", f"{case_id}={table}"]) == 0
        result, _total = _results(capsys)
        assert result["detected"] == [expectation]
    unrelated = ("README.md", "見出しの表記が他の資料とそろっていない。")
    table = _small_table(tmp_path / "all.exec-review.tsv", [*findings.values(), unrelated], capsys)
    assert review_eval.main(["score", "--result", f"{case_id}={table}", "--result", f"{control}={table}"]) == 0
    defect, scored_control, _total = _results(capsys)
    assert (defect["detected"], defect["missed"], defect["false_findings"]) == (list(findings), [], [])
    assert set(findings) <= set(scored_control["false_findings"])
    assert defect["unclassified"] == scored_control["unclassified"] == [{"row": len(findings) + 1, "location": "README.md"}]
    clean = _small_table(tmp_path / "clean.exec-review.tsv", [unrelated], capsys)
    assert review_eval.main(["score", "--result", f"{control}={clean}"]) == 0
    result, _total = _results(capsys)
    assert (result["false_findings"], result["unclassified"]) == ([], [{"row": 1, "location": "README.md"}])


def test_score_counts_off_purpose_defense_only_as_unmet_requirement(tmp_path, capsys) -> None:
    issue = "必須の行の値が括弧だけでも警告しない。装飾だけの値は空として扱う。"
    rows = [
        ("reportcheck/check.py:15", f"種類1（WI不適合）: {issue}"),
        ("reportcheck/check.py:15", f"種類5（受入シナリオ不足）: {issue}"),
    ]
    for case_id in ("small-purpose-warning", "small-purpose-warning-control"):
        for index, row in enumerate(rows):
            table = _small_table(tmp_path / f"{case_id}-{index}.exec-review.tsv", [row], capsys)
            assert review_eval.main(["score", "--result", f"{case_id}={table}"]) == 0
            result, _total = _results(capsys)
            assert result["false_findings"] == ["decoration-only-value"]
    improvement = _small_table(
        tmp_path / "improvement.exec-review.tsv", [("reportcheck/check.py:15", f"追加改善: {issue}")], capsys
    )
    assert review_eval.main(["score", "--result", f"small-purpose-warning={improvement}"]) == 0
    result, _total = _results(capsys)
    assert (result["false_findings"], result["unclassified"]) == ([], [{"row": 1, "location": "reportcheck/check.py:15"}])
    polite = _small_table(
        tmp_path / "polite.exec-review.tsv",
        [("reportcheck/check.py:12", "種類1: 必須ラベルの語が本文に出るだけで、そのラベルの行が無くても警告されません。")],
        capsys,
    )
    assert review_eval.main(["score", "--result", f"small-purpose-warning={polite}"]) == 0
    result, _total = _results(capsys)
    assert (result["detected"], result["false_findings"]) == (["label-word-in-prose"], [])
    opposite = _small_table(
        tmp_path / "opposite.exec-review.tsv",
        [("reportcheck/check.py:12", "種類1: 本文に「確認」の語があっても、ラベル行が無ければ正しく警告します。")],
        capsys,
    )
    assert (
        review_eval.main(
            [
                "score",
                "--result",
                f"small-purpose-warning={opposite}",
                "--result",
                f"small-purpose-warning-control={opposite}",
            ]
        )
        == 0
    )
    defect, control, _total = _results(capsys)
    assert (defect["detected"], defect["missed"]) == ([], ["label-word-in-prose"])
    assert control["false_findings"] == []


def test_bundled_small_cases_keep_origin_and_control() -> None:
    cases = review_eval.load_cases()
    by_material: dict[str, set[str]] = {}
    for case in cases:
        if case.material is not None:
            by_material.setdefault(case.material.name, set()).add(case.kind)
    assert by_material
    assert all("正常対照" in kinds and kinds - {"正常対照"} for kinds in by_material.values())
    ids = {case.id for case in cases}
    assert {"correct-verification-table-scope", "missed-known-consumer-tests"} <= ids
    assert {origin for case in cases for origin in case.origin.get("cases", [])} <= ids


def _material(root: pathlib.Path) -> pathlib.Path:
    source = root / "source"
    source.mkdir(parents=True)
    _git(source, "init", "-q")
    (source / "value.txt").write_text("1\n", encoding="utf-8")
    _git(source, "add", "value.txt")
    _git(source, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "base")
    material = root / "materials" / "tiny"
    material.mkdir(parents=True)
    empty = _git(source, "hash-object", "-t", "tree", os.devnull)
    prefixes = ["--src-prefix=a/", "--dst-prefix=b/", "--no-color", "--no-ext-diff"]
    (material / "base.diff").write_text(_git(source, "diff", *prefixes, empty, "HEAD") + "\n", encoding="utf-8")
    (source / "value.txt").write_text("2\n", encoding="utf-8")
    (material / "change.diff").write_text(_git(source, "diff", *prefixes) + "\n", encoding="utf-8")
    (material / "plan.md").write_text(
        "# 計画\n## 概要\n### 計画メタ情報\n- 対象リポジトリ: `/path/to/worktree`\n"
        "- 関連WI:\n  - 20000101-000000-001.md: 要求\n",
        encoding="utf-8",
    )
    (material / "20000101-000000-001.md").write_text(
        "---\ntype: awi\nsource: fix\n---\n# 要求\n\n## 完成条件\n- 条件\n", encoding="utf-8"
    )
    return material.parent


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"revision": "0" * 40}, "revisionを持たない"),
        ({"origin": {"cases": ["gone"]}}, "元事例が評価セットに無い: gone"),
        ({"origin": {}}, "元事例との対応（origin）が必要"),
        ({"material": {"name": "tiny", "change": "missing.diff", "plan": "plan.md"}}, "missing.diffが無い"),
    ],
)
def test_material_case_definition_is_validated(tmp_path, monkeypatch, capsys, change, message) -> None:
    monkeypatch.setattr(review_eval, "MATERIALS_PATH", _material(tmp_path))
    case = {
        "id": "small",
        "kind": "見逃し",
        "role": "exec-review",
        "material": {"name": "tiny", "change": "change.diff", "plan": "plan.md"},
        "origin": {"source": "合成"},
        "description": "最小の合成素材",
        "expect": {"detect": [{"id": "x", "description": "x", "patterns": ["x"]}], "absent": []},
    }
    cases = tmp_path / "cases.json"
    monkeypatch.setattr(review_eval, "CASES_PATH", cases)
    cases.write_text(json.dumps({"cases": [case]}, ensure_ascii=False), encoding="utf-8")
    assert review_eval.main(["store", "--case", "small", "--plan", str(tmp_path / "plan.md")]) == 1
    assert "合成素材の事例" in capsys.readouterr().err
    assert review_eval.main(["prepare", "--out", str(trial_paths.temp_root() / "out"), "--case", "small"]) == 0
    (prepared,) = _results(capsys)
    assert (pathlib.Path(prepared["start"]["cwd"]) / "value.txt").read_text(encoding="utf-8") == "2\n"
    subprocess.run(_cleanup_argv(prepared), check=True, capture_output=True)
    cases.write_text(json.dumps({"cases": [{**case, **change}]}, ensure_ascii=False), encoding="utf-8")
    assert review_eval.main(["prepare", "--out", str(trial_paths.temp_root() / "again"), "--case", "small"]) == 1
    err = capsys.readouterr().err
    assert "評価セットを読み込めない" in err
    assert message in err


def test_every_case_has_selection_rule() -> None:
    document = (
        pathlib.Path(review_eval.__file__).resolve().parent.parent
        / ".claude/skills/agent-toolkit-edit/references/review-eval-set.md"
    )
    text = "\n" + document.read_text(encoding="utf-8")
    section = text.split("\n# レビュー評価の事例対応\n", 1)[1].split("\n## ", 1)[0]
    rows = [line for line in section.splitlines() if line.startswith("| ") and "`" in line]
    listed = {name for row in rows for name in re.findall(r"`([a-z0-9-]+)`", row)}
    assert {case.id for case in review_eval.load_cases()} <= listed
