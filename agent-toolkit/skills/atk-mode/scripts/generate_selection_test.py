"""公開された選定操作で定型欄を生成して保存し、不正入力の拒否と追加時の履歴保持を確かめる。"""

from __future__ import annotations

import argparse
import collections.abc
import json
import os
import pathlib
import re
import subprocess
import sys
from typing import Any

import pytest
import yaml
from agent_toolkit._atk import run_script
from agent_toolkit._atk.wi.layout import entry_path, entry_state_of
from agent_toolkit._plan import selection as _selection
from agent_toolkit._testing import git_repository
from check_selection_loading import load_inline_addition
from selection_contract import complete_detail_requirements, detail_requirement


def _dispatch(*args: str) -> int:
    return run_script.dispatch(argparse.Namespace(script_name="pick-wi-check", script_args=["--", *args]))


@pytest.fixture(name="environment")
def _environment(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> tuple[pathlib.Path, pathlib.Path]:
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src/model.py").write_text("pass\n", encoding="utf-8")
    git_repository.init_repository(repo, origin="https://github.com/test/repo.git")
    notes = tmp_path / "notes"
    (notes / "2026" / "10").mkdir(parents=True)
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    return repo, notes


def _wi(notes: pathlib.Path, name: str, dependencies: list[str] | None = None) -> None:
    header = yaml.safe_dump(
        {"type": "awi", "state": "processing", "target_repo": "github.com/test/repo", "depends_on": dependencies or []}
    )
    (notes / "2026" / "10" / name).write_text(
        f"---\n{header}---\n# 要求\n\n## 反映内容と反映先\n\n`src/model.py`を変更する\n",
        encoding="utf-8",
    )


def _inputs(
    tmp_path: pathlib.Path, names: list[str], *, edges: list[dict[str, Any]] | None = None
) -> tuple[pathlib.Path, pathlib.Path]:
    facts = tmp_path / "candidates.jsonl"
    # wi listの公開JSON Linesが持つfilenameとstalenessの形を使う。
    facts.write_text(
        "".join(
            json.dumps({"filename": name, "staleness": {"status": "current", "later_commit_count": index}}) + "\n"
            for index, name in enumerate(names)
        ),
        encoding="utf-8",
    )
    judgments = tmp_path / "judgments.yaml"
    document: dict[str, Any] = {
        "選定": [{"WI": name, "レーン": "lane-01", "書込対象": ["src/model.py"]} for name in names],
        "見込みの補正": {"係数": 1, "参照した記録": [], "除外した記録": []},
        "レーンの所要時間": [
            {
                "レーン": "lane-01",
                "実装秒数": 100,
                "統合秒数": 10,
                "補正前の実装秒数": 100,
                "補正前の統合秒数": 10,
                "根拠": "同じ変更定義を同じレーンで処理する",
            }
        ]
        if names
        else [],
        "結合条件": edges or [],
    }
    judgments.write_text(yaml.safe_dump(document, allow_unicode=True), encoding="utf-8")
    return facts, judgments


def _merge_args(
    tmp_path: pathlib.Path,
    repo: pathlib.Path,
    output: pathlib.Path,
    facts: pathlib.Path,
    addition: pathlib.Path,
    wi: str,
) -> list[str]:
    """同じ既存レーンへ合流する公開操作の入力を組み立てる。"""
    mapping = tmp_path / "mapping.json"
    mapping.write_text(json.dumps({"lane-01": "lane-01"}), encoding="utf-8")
    return [
        str(output),
        "--merge",
        str(addition),
        "--candidate-file",
        str(facts),
        "--lane-map",
        str(mapping),
        "--output",
        str(output),
        "--work-dir",
        str(repo),
        "--body-wi",
        wi,
    ]


@pytest.mark.parametrize("kind", ["書込重複", "依存", "再開計画"])
def test_public_generation_uses_candidate_facts_and_typed_edges_once(
    environment: tuple[pathlib.Path, pathlib.Path],
    tmp_path: pathlib.Path,
    kind: str,
) -> None:
    repo, notes = environment
    names = ["first.md", "second.md"]
    _wi(notes, names[0])
    _wi(notes, names[1], [names[0]])
    evidence = (
        {"定義1": ["modelの変更"], "定義2": ["modelの変更"], "段階比較": "同段階で同じ定義を処理する"}
        if kind == "書込重複"
        else {"依存元": names[1]}
        if kind == "依存"
        else {}
    )
    facts, judgments = _inputs(tmp_path, names, edges=[{"WI1": names[0], "WI2": names[1], "種別": kind, "根拠": evidence}])
    if kind == "再開計画":
        value = yaml.safe_load(judgments.read_text(encoding="utf-8"))
        for index, item in enumerate(value["選定"]):
            item["再開位置"] = f"/absolute/plans/shared.md 工程{index}から再開"
        judgments.write_text(yaml.safe_dump(value, allow_unicode=True), encoding="utf-8")
    output = tmp_path / "selection.yaml"
    assert _dispatch(str(judgments), "--candidate-file", str(facts), "--output", str(output), "--work-dir", str(repo)) == 0
    saved = yaml.safe_load(output.read_text(encoding="utf-8"))
    assert [item["鮮度"]["later_commit_count"] for item in saved["選定"]] == [0, 1]
    assert all(item["詳細化要否"] == "詳細化あり" for item in saved["選定"])
    assert all("担当モデル" not in item for item in saved["選定"])
    initial = saved["初回配分"]
    assert initial["候補WI"] == names and initial["レーン割当"] == dict.fromkeys(names, "lane-01")
    assert initial["不可分成分"][0]["WI"] == names
    generated = initial["不可分成分"][0]["結合条件"][0]["根拠"]
    if kind == "書込重複":
        # パスと段階は選定が所有するため、根拠は意味判断の3欄だけを持つ。
        assert set(generated) == {"定義1", "定義2", "段階比較"}
    elif kind == "依存":
        assert generated["depends_on"] == [names[0]] and generated["リポジトリ1"] == "github.com/test/repo"
    else:
        assert generated["計画1"] == generated["計画2"] == "/absolute/plans/shared.md"


def test_generateddetail_requirement_uses_source_mark_and_wi_type() -> None:
    for source in ("add-awi-by-user", "process-user-comments", "implement", "user"):
        assert detail_requirement({"type": "awi", "source": source}) == "詳細化なし"
        assert detail_requirement({"type": "uwi", "source": source}) == "詳細化なし"
    assert detail_requirement({"type": "awi", "source": "human"}) == "詳細化あり"
    assert detail_requirement({"type": "awi"}) == "詳細化あり"
    assert detail_requirement({"type": "awi", "source": "human", "detailed": True}) == "詳細化なし"
    assert detail_requirement({"type": "uwi"}) == "詳細化なし"


def test_public_generation_empty_candidates_and_failure_preserve_destination(
    environment: tuple[pathlib.Path, pathlib.Path],
    tmp_path: pathlib.Path,
) -> None:
    repo, _notes = environment
    facts, judgments = _inputs(tmp_path, [])
    output = tmp_path / "selection.yaml"
    assert _dispatch(str(judgments), "--candidate-file", str(facts), "--output", str(output), "--work-dir", str(repo)) == 0
    empty = output.read_bytes()
    saved = yaml.safe_load(empty)
    assert saved["初回配分"] == {"候補WI": [], "レーン割当": {}, "不可分成分": []}
    # 意味判断の欠落は推測で埋めず、成功済み保存先を変更しない。
    judgments.write_text("選定: [{}]\nレーンの所要時間: []\n", encoding="utf-8")
    assert _dispatch(str(judgments), "--candidate-file", str(facts), "--output", str(output), "--work-dir", str(repo)) == 2
    assert output.read_bytes() == empty


def test_public_generation_checks_repository_before_saving(
    environment: tuple[pathlib.Path, pathlib.Path],
    tmp_path: pathlib.Path,
) -> None:
    """生成経路でも移転前の保存値を拒否し、所属修正後に同じ候補を保存できる。"""
    repo, notes = environment
    _wi(notes, "first.md")
    facts, judgments = _inputs(tmp_path, ["first.md"])
    git_repository.run_git(repo, "remote", "set-url", "origin", "https://moved.example/team/project.git")
    output = tmp_path / "selection.yaml"
    output.write_text("既存の保存物", encoding="utf-8")
    args = [str(judgments), "--candidate-file", str(facts), "--output", str(output), "--work-dir", str(repo)]
    assert _dispatch(*args) == 1
    assert output.read_text(encoding="utf-8") == "既存の保存物"
    source = entry_path(notes, "first.md")
    source.write_text(
        source.read_text(encoding="utf-8").replace("github.com/test/repo", "moved.example/team/project"),
        encoding="utf-8",
    )
    assert _dispatch(*args) == 0
    assert yaml.safe_load(output.read_text(encoding="utf-8"))["選定"][0]["WI"] == "first.md"


@pytest.mark.parametrize("old_address", ["old.example/team/project", "github.com/test/old-name"])
def test_repository_migration_cli_edit_list_start_and_show(
    environment: tuple[pathlib.Path, pathlib.Path],
    tmp_path: pathlib.Path,
    old_address: str,
    host_environ: collections.abc.Callable[[], dict[str, str]],
) -> None:
    """隔離した実CLIで旧住所の未取得から編集・一覧・処理開始・完成条件取得まで進む。"""
    repo, notes = environment
    git_repository.commit_all(repo, "対象の初期状態")
    filename = "20261013-101220-001.md"
    body = (
        f"---\ntype: awi\nstate: inbox\ntarget_repo: {old_address}\ntarget_commit: "
        + git_repository.git_output(repo, "rev-parse", "HEAD")
        + f"\n---\n\n# 住所移転のテストコード\n\n操作先: {old_address}\n\n"
        "## 反映内容と反映先\n\n`src/model.py`を変更する。\n\n"
        "## 完成条件\n\n- 保存した結果を取得できる。\n"
    )
    source = entry_path(notes, filename)
    source.write_text(body, encoding="utf-8")
    git_repository.init_repository(notes, commit_message="旧住所の要求")
    child_env = host_environ()
    # CLIが読むホーム・状態・設定はpytestの隔離値を保ち、実行器のPATHだけホスト値を使う。
    for name in (
        "HOME",
        "USERPROFILE",
        "XDG_CONFIG_HOME",
        "XDG_CACHE_HOME",
        "XDG_DATA_HOME",
        "XDG_STATE_HOME",
        "LOCALAPPDATA",
        "APPDATA",
    ):
        if name in os.environ:
            child_env[name] = os.environ[name]
        else:
            child_env.pop(name, None)
    child_env["AGENT_TOOLKIT_PRIVATE_NOTES"] = str(notes)

    def cli(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "agent_toolkit.atk", *args],
            cwd=repo,
            env=child_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
            check=False,
        )

    def listed() -> list[dict[str, Any]]:
        result = cli("wi", "list", "--target-repo", str(repo), "--skip-pull", "--jsonl")
        assert result.returncode == 0, result.stderr
        return [json.loads(line) for line in result.stdout.splitlines() if line.strip()]

    assert not listed()
    draft = tmp_path / "migrated.md"
    draft.write_text(body.replace(old_address, "github.com/test/repo"), encoding="utf-8")
    edited = cli("wi", "edit", filename, "--target-repo", old_address, "--body-file", str(draft))
    assert edited.returncode == 0, edited.stderr
    assert "target_commit:" not in source.read_text(encoding="utf-8")
    assert old_address not in source.read_text(encoding="utf-8")
    assert [row["filename"] for row in listed()] == [filename]
    started = cli("wi", "start-processing", filename, "--target-repo", str(repo))
    assert started.returncode == 0, started.stderr
    assert source.is_file() and entry_state_of(source) == "processing"
    shown = cli("wi", "show", filename, "--skip-pull")
    assert shown.returncode == 0, shown.stderr
    assert "保存した結果を取得できる。" in shown.stdout


def test_generated_addition_saves_once_and_preserves_initial_allocation(
    environment: tuple[pathlib.Path, pathlib.Path],
    tmp_path: pathlib.Path,
) -> None:
    repo, notes = environment
    _wi(notes, "first.md")
    facts, judgments = _inputs(tmp_path, ["first.md"])
    output = tmp_path / "selection.yaml"
    assert _dispatch(str(judgments), "--candidate-file", str(facts), "--output", str(output), "--work-dir", str(repo)) == 0
    initial = yaml.safe_load(output.read_text(encoding="utf-8"))["初回配分"]
    _wi(notes, "second.md")
    facts, addition = _inputs(tmp_path, ["second.md"])
    assert _dispatch(*_merge_args(tmp_path, repo, output, facts, addition, "second.md")) == 0
    saved = yaml.safe_load(output.read_text(encoding="utf-8"))
    assert saved["初回配分"] == initial and saved["追加WI"] == ["second.md"]
    assert [item["WI"] for item in saved["選定"]] == ["first.md", "second.md"]


@pytest.mark.parametrize("exclude", [False, True])
def test_generated_addition_requires_a_decision_for_internal_dependency_wait(
    environment: tuple[pathlib.Path, pathlib.Path],
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    exclude: bool,
) -> None:
    repo, notes = environment
    _wi(notes, "first.md")
    facts, judgments = _inputs(tmp_path, ["first.md"])
    output = tmp_path / "selection.yaml"
    assert _dispatch(str(judgments), "--candidate-file", str(facts), "--output", str(output), "--work-dir", str(repo)) == 0
    before = output.read_bytes()
    _wi(notes, "second.md")
    facts, addition = _inputs(tmp_path, ["second.md"])
    omitted = {
        "filename": "dependent.md",
        "state": "inbox",
        "ready": False,
        "blocked_reason": "dependency-unmet-internal",
        "staleness": {"status": "current"},
    }
    facts.write_text(facts.read_text(encoding="utf-8") + json.dumps(omitted) + "\n", encoding="utf-8")
    if exclude:
        document = yaml.safe_load(addition.read_text(encoding="utf-8"))
        document["除外候補"] = ["dependent.md"]
        addition.write_text(yaml.safe_dump(document, allow_unicode=True), encoding="utf-8")
    result = _dispatch(*_merge_args(tmp_path, repo, output, facts, addition, "second.md"))
    if exclude:
        assert result == 0
        assert yaml.safe_load(output.read_text(encoding="utf-8"))["追加WI"] == ["second.md"]
    else:
        assert result != 0
        assert "処理可能な候補が選定にない: dependent.md" in capsys.readouterr().err
        assert output.read_bytes() == before


def _set_candidate_rows(path: pathlib.Path, rows: list[dict[str, object]]) -> None:
    path.write_text(
        "".join(json.dumps({"staleness": {"status": "current"}, **row}) + "\n" for row in rows),
        encoding="utf-8",
    )


def test_exclusion_confirmation_binds_initial_and_addition_to_full_candidates(
    environment: tuple[pathlib.Path, pathlib.Path],
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, notes = environment
    first, second = "first.md", "second.md"
    for name in (first, second):
        _wi(notes, name)
    omitted = [f"20261127-004056-{index:03}.md" for index in range(40)]
    rows: list[dict[str, object]] = [{"filename": name, "state": "inbox", "ready": True} for name in omitted]
    rows.append({"filename": "external.md", "state": "inbox", "ready": False, "blocked_reason": "dependency-unmet"})
    output = tmp_path / "selection.yaml"
    records = []
    for name in (first, second):
        facts, judgments = _inputs(tmp_path, [name])
        document = yaml.safe_load(judgments.read_text(encoding="utf-8"))
        assigned: list[dict[str, object]] = [{"filename": first, "state": "processing"}] if name == second else []
        candidates: list[dict[str, object]] = [{"filename": name}, *rows, *assigned]
        _set_candidate_rows(facts, candidates)
        args = (
            _merge_args(tmp_path, repo, output, facts, judgments, second)
            if name == second
            else [str(judgments), "--candidate-file", str(facts), "--output", str(output), "--work-dir", str(repo)]
        )
        prior = output.read_bytes() if output.exists() else None
        assert _dispatch(*args) != 0
        diagnostic = capsys.readouterr().err
        assert "処理可能な候補が選定にない" in diagnostic
        assert all(excluded in diagnostic for excluded in omitted)
        assert "external.md" not in diagnostic and first not in diagnostic
        token = re.search(r"照合値 ([a-f0-9]{64})", diagnostic)
        assert token is not None
        confirmation = {"照合値": token[1], "理由": "今回の期限に間に合わない", "例外": {"external.md": "依存待ち"}}
        document["除外確認"] = confirmation
        judgments.write_text(yaml.safe_dump(document, allow_unicode=True), encoding="utf-8")
        assert _dispatch(*args) != 0
        assert "今回除くWI" in capsys.readouterr().err
        confirmation["例外"] = {omitted[0]: "別の巡回で行う"}
        judgments.write_text(yaml.safe_dump(document, allow_unicode=True), encoding="utf-8")
        _set_candidate_rows(facts, [*candidates, {"filename": "new.md", "ready": True}])
        assert _dispatch(*args) != 0
        assert "new.md" in capsys.readouterr().err
        assert output.read_bytes() == prior if prior is not None else not output.exists()
        _set_candidate_rows(facts, list(reversed(candidates)))
        assert _dispatch(*args) == 0
        records.append({**confirmation, "WI": omitted})
        assert yaml.safe_load(output.read_text(encoding="utf-8"))["除外記録"] == records
        old_input = yaml.safe_dump({"除外候補": omitted}, allow_unicode=True).encode()
        new_input = yaml.safe_dump({"除外確認": confirmation}, allow_unicode=True).encode()
        assert len(new_input.splitlines()) < len(old_input.splitlines())
        assert len(new_input) < len(old_input)
    assert records[0]["照合値"] != records[1]["照合値"]


def test_inline_addition_without_candidate_file_cannot_confirm_exclusions(tmp_path: pathlib.Path) -> None:
    judgments = "選定: [{WI: second.md}]\n除外確認: {照合値: 以前の値, 理由: 今回は扱わない}\n"
    with pytest.raises(ValueError, match="候補全体を --candidate-file"):
        load_inline_addition(judgments, {}, tmp_path, None)


@pytest.mark.parametrize("staged", [False, True])
@pytest.mark.parametrize("phase_correction", [False, True])
def test_minimal_selection_generation_merge_and_integration(
    environment: tuple[pathlib.Path, pathlib.Path],
    tmp_path: pathlib.Path,
    staged: bool,
    phase_correction: bool,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """非書込の未列挙と必要最小限の重なり記録で、生成・合流・統合状態を保存する。"""
    repo, notes = environment
    reference = repo / "AGENTS.md"
    reference.write_text("# 参照規範\n", encoding="utf-8")
    (repo / "pyproject.toml").write_text(
        '[[tool.agent-toolkit.pick-wi-check.norm-spec]]\nname = "規範"\npaths = ["AGENTS.md"]\n'
        'require-text = ["規範変更時の必須記載"]\n',
        encoding="utf-8",
    )
    names = ["first.md", "second.md", *(f"planned-{index}.md" for index in range(9))]
    for name in names:
        _wi(notes, name)
        source = entry_path(notes, name)
        source.write_text(source.read_text(encoding="utf-8") + "`AGENTS.md`を参照する。\n", encoding="utf-8")
    facts, judgments = _inputs(tmp_path, names)
    data = yaml.safe_load(judgments.read_text(encoding="utf-8"))
    for row in data["選定"][1:]:
        row["レーン"] = "lane-02"
    data["レーンの所要時間"].append({**data["レーンの所要時間"][0], "レーン": "lane-02"})
    if phase_correction:
        data["見込みの補正"] = {
            "実装係数": 2,
            "統合係数": 3,
            "共有待ち秒数": 20,
            "共有待ちの算定": "実測",
            "参照した記録": ["plans/phase.jsonl"],
            "除外した記録": [],
        }
        for row in data["レーンの所要時間"]:
            row.update({"実装秒数": 200, "統合秒数": 30})
    if staged:
        data["レーンの所要時間"][1].update({"段階": 2, "先行レーン": ["lane-01"]})
    else:
        data["レーン間の重なり"] = [
            {
                "レーン1": "lane-01",
                "レーン2": "lane-02",
                "共通パス": "src/model.py",
                "レーン1の定義": ["入力"],
                "レーン2の定義": ["表示"],
                "判定": "交わらない",
            }
        ]
    judgments.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    output = tmp_path / "selection.yaml"
    assert _dispatch(str(judgments), "--candidate-file", str(facts), "--output", str(output), "--work-dir", str(repo)) == 0
    generated_report = capsys.readouterr().out
    if phase_correction:
        assert f"履歴の局所見込み秒数: {480 if staged else 280}（共有待ち秒数 20を1回含む、全工程は未確認）" in generated_report
    else:
        assert "全体の完了見込み秒数:" not in generated_report
    with capsys.disabled():
        print(generated_report, end="")
    saved = yaml.safe_load(output.read_text(encoding="utf-8"))
    assert "全体の完了見込み秒数" not in saved
    initial = saved["初回配分"]
    assert all("書き込まない反映先" not in item for item in saved["選定"])
    assert bool(saved.get("レーン間の重なり")) != staged
    assert _dispatch(str(output), "--work-dir", str(repo)) == 0
    assert _dispatch(str(output), "--mark-integrated", "lane-01", "--output", str(output), "--work-dir", str(repo)) == 0
    _wi(notes, "added.md")
    facts, addition = _inputs(tmp_path, ["added.md"])
    added = yaml.safe_load(addition.read_text(encoding="utf-8"))
    if phase_correction:
        added["見込みの補正"] = {**data["見込みの補正"], "共有待ち秒数": 25}
        added["レーンの所要時間"][0].update({"実装秒数": 200, "統合秒数": 30})
    if not staged:
        # lane-01へ合流するadded.mdとlane-02のsecond.mdの組は、既存の記録が判定していないため追加側へ記録する。
        added["レーン間の重なり"] = [{**data["レーン間の重なり"][0], "レーン1の定義": ["追加の入力"]}]
    addition.write_text(yaml.safe_dump(added, allow_unicode=True), encoding="utf-8")
    assert _dispatch(*_merge_args(tmp_path, repo, output, facts, addition, "added.md")) == 0
    merged_report = capsys.readouterr().out
    if phase_correction:
        assert f"履歴の局所見込み秒数: {715 if staged else 515}（共有待ち秒数 25を1回含む、全工程は未確認）" in merged_report
    with capsys.disabled():
        print(merged_report, end="")
    saved = yaml.safe_load(output.read_text(encoding="utf-8"))
    assert saved["初回配分"] == initial and saved["追加WI"] == ["added.md"]
    assert saved["選定"][0]["統合状態"] == "統合済み"
    assert "統合状態" not in saved["選定"][-1]
    assert saved["レーンの所要時間"][0]["統合状態"] == "未統合"
    if phase_correction:
        assert saved["見込みの補正"] == {**data["見込みの補正"], "共有待ち秒数": 25}
        merged = saved["レーンの所要時間"][0]
        assert (merged["補正前の実装秒数"], merged["実装秒数"]) == (200, 400)
        assert (merged["補正前の統合秒数"], merged["統合秒数"]) == (20, 60)
    assert (
        _dispatch(
            str(output),
            "--mark-integrated",
            "lane-01",
            "--mark-integrated",
            "lane-02",
            "--output",
            str(output),
            "--work-dir",
            str(repo),
        )
        == 0
    )
    assert all(row["統合状態"] == "統合済み" for row in yaml.safe_load(output.read_text(encoding="utf-8"))["レーンの所要時間"])


@pytest.mark.parametrize(
    "field,value,expected",
    [
        ("実装係数", True, 2),
        ("統合係数", False, 2),
        ("実装係数", 0, 2),
        ("統合係数", -1, 2),
        ("実装係数", float("inf"), 2),
        ("統合係数", float("nan"), 2),
        ("共有待ち秒数", True, 2),
        ("共有待ち秒数", -1, 2),
        ("共有待ち秒数", float("inf"), 2),
        ("共有待ち秒数", float("nan"), 2),
        ("共有待ち秒数", "20", 2),
        ("係数", 1, 2),
        ("実装係数", 2, 1),
        ("統合係数", 2, 1),
    ],
)
def test_public_phase_correction_rejects_invalid_input_without_saving(
    environment: tuple[pathlib.Path, pathlib.Path],
    tmp_path: pathlib.Path,
    field: str,
    value: object,
    expected: int,
) -> None:
    """新形式の型違反と工程別の積の不一致は、初回保存先を変更しない。"""
    repo, notes = environment
    _wi(notes, "first.md")
    facts, judgments = _inputs(tmp_path, ["first.md"])
    data = yaml.safe_load(judgments.read_text(encoding="utf-8"))
    data["見込みの補正"] = {
        "実装係数": 1,
        "統合係数": 1,
        "共有待ち秒数": 0,
        "共有待ちの算定": "実測",
        "参照した記録": ["plans/phase.jsonl"],
        "除外した記録": [],
        field: value,
    }
    judgments.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    output = tmp_path / "selection.yaml"
    output.write_bytes(b"preserved\n")
    assert (
        _dispatch(str(judgments), "--candidate-file", str(facts), "--output", str(output), "--work-dir", str(repo)) == expected
    )
    assert output.read_bytes() == b"preserved\n"


def test_public_phase_correction_total_overflow_preserves_destination(
    environment: tuple[pathlib.Path, pathlib.Path],
    tmp_path: pathlib.Path,
) -> None:
    """個々の有限値の合計が非有限になっても保存前に拒否する。"""
    repo, notes = environment
    _wi(notes, "first.md")
    facts, judgments = _inputs(tmp_path, ["first.md"])
    data = yaml.safe_load(judgments.read_text(encoding="utf-8"))
    data["見込みの補正"] = {
        "実装係数": 1,
        "統合係数": 1,
        "共有待ち秒数": 20,
        "共有待ちの算定": "推定",
        "参照した記録": [],
        "除外した記録": [],
    }
    data["段階案の完了見込み秒数"] = "成立する段階案なし"
    data["レーンの所要時間"][0].update({key: 1e308 for key in ("実装秒数", "統合秒数", "補正前の実装秒数", "補正前の統合秒数")})
    judgments.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    output = tmp_path / "selection.yaml"
    output.write_bytes(b"preserved\n")
    assert _dispatch(str(judgments), "--candidate-file", str(facts), "--output", str(output), "--work-dir", str(repo)) == 1
    assert output.read_bytes() == b"preserved\n"


def test_public_phase_correction_preserves_excluded_incomplete_history(
    environment: tuple[pathlib.Path, pathlib.Path],
    tmp_path: pathlib.Path,
) -> None:
    """未分離の総経過と未計測の待ちは、工程別実測へ置き換えず除外理由と待ちの推定を保存する。"""
    repo, notes = environment
    _wi(notes, "first.md")
    facts, judgments = _inputs(tmp_path, ["first.md"])
    data = yaml.safe_load(judgments.read_text(encoding="utf-8"))
    correction = {
        "実装係数": 1,
        "統合係数": 1,
        "共有待ち秒数": 600,
        "共有待ちの算定": "推定",
        "参照した記録": [],
        "除外した記録": [{"記録": "plans/legacy.jsonl", "理由": "総経過のみで工程別区間と共有待ちが未計測"}],
    }
    data["見込みの補正"] = correction
    judgments.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    output = tmp_path / "selection.yaml"
    assert _dispatch(str(judgments), "--candidate-file", str(facts), "--output", str(output), "--work-dir", str(repo)) == 0
    assert yaml.safe_load(output.read_text(encoding="utf-8"))["見込みの補正"] == correction
    assert _dispatch(str(output), "--work-dir", str(repo)) == 0


@pytest.mark.parametrize("case", ["実装係数", "統合係数", "旧形式", "共有待ち欠落", "参照欠落"])
def test_public_phase_correction_merge_rejects_mismatch_and_preserves_destination(
    environment: tuple[pathlib.Path, pathlib.Path],
    tmp_path: pathlib.Path,
    case: str,
) -> None:
    """同じ公開生成から合流し、形式・係数・根拠の不整合で既存保存物を保全する。"""
    repo, notes = environment
    _wi(notes, "first.md")
    facts, judgments = _inputs(tmp_path, ["first.md"])
    data = yaml.safe_load(judgments.read_text(encoding="utf-8"))
    correction = {
        "実装係数": 1,
        "統合係数": 1,
        "共有待ち秒数": 20,
        "共有待ちの算定": "推定",
        "参照した記録": [],
        "除外した記録": [],
    }
    data["見込みの補正"] = correction
    judgments.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    output = tmp_path / "selection.yaml"
    assert _dispatch(str(judgments), "--candidate-file", str(facts), "--output", str(output), "--work-dir", str(repo)) == 0
    before = output.read_bytes()
    _wi(notes, "second.md")
    facts, addition = _inputs(tmp_path, ["second.md"])
    data = yaml.safe_load(addition.read_text(encoding="utf-8"))
    data["見込みの補正"] = correction.copy()
    if case in ("実装係数", "統合係数"):
        data["見込みの補正"][case] = 2
        data["見込みの補正"]["参照した記録"] = ["plans/phase.jsonl"]
        data["レーンの所要時間"][0]["実装秒数" if case == "実装係数" else "統合秒数"] *= 2
    elif case == "旧形式":
        data["見込みの補正"] = {"係数": 1, "参照した記録": [], "除外した記録": []}
    elif case == "共有待ち欠落":
        del data["見込みの補正"]["共有待ち秒数"]
    else:
        # 積は正しくても参照なしの非1係数は受理しない。
        data["見込みの補正"]["実装係数"] = 2
        data["レーンの所要時間"][0]["実装秒数"] = 200
        saved = yaml.safe_load(before)
        saved["見込みの補正"].update({"実装係数": 2, "参照した記録": ["plans/phase.jsonl"]})
        saved["レーンの所要時間"][0]["実装秒数"] = 200
        output.write_text(yaml.safe_dump(saved, allow_unicode=True), encoding="utf-8")
        before = output.read_bytes()
    addition.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    added_before = addition.read_bytes()
    assert _dispatch(*_merge_args(tmp_path, repo, output, facts, addition, "second.md")) == 2
    assert output.read_bytes() == before and addition.read_bytes() == added_before


def test_public_generation_saves_long_single_stage_without_legacy_comparison(environment, tmp_path, capsys):
    repo, notes = environment
    _wi(notes, "first.md")
    facts, judgments = _inputs(tmp_path, ["first.md"])
    data = yaml.safe_load(judgments.read_bytes())
    data["レーンの所要時間"][0].update({"実装秒数": 6001, "補正前の実装秒数": 6001})
    judgments.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    selection = tmp_path / "selection.yaml"
    assert (
        _dispatch(str(judgments), "--candidate-file", str(facts), "--output", str(selection), "--work-dir", str(repo)) == 0
    ), capsys.readouterr().err
    assert "段階案の完了見込み秒数" not in yaml.safe_load(selection.read_bytes())


def test_legacy_plan_requirement_is_recomputed_from_metadata() -> None:
    legacy: dict[str, Any] = {
        "選定": [
            {"WI": "uwi.md", "計画要否": "計画あり"},
            {"WI": "user.md", "計画要否": "計画あり"},
            {"WI": "other.md", "計画要否": "計画なし"},
            {"WI": "explicit.md", "詳細化要否": "詳細化あり"},
        ]
    }
    metadata = {
        "uwi.md": {"type": "uwi"},
        "user.md": {"type": "awi", "source": "user"},
        "other.md": {"type": "awi", "source": "human"},
    }
    decisions = _selection.decisions(legacy) or []
    assert all(isinstance(item, dict) and "計画要否" not in item for item in decisions)
    assert all(isinstance(item, dict) and "詳細化要否" not in item for item in decisions[:3])
    complete_detail_requirements(legacy, lambda name: metadata[name])
    assert {item["WI"]: item["詳細化要否"] for item in legacy["選定"]} == {
        "uwi.md": "詳細化なし",
        "user.md": "詳細化なし",
        "other.md": "詳細化あり",
        "explicit.md": "詳細化あり",
    }
