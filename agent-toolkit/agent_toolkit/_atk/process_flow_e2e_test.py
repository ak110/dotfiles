"""選定からレーンの統合・採否・次回の選定までを、公開CLIだけでつないで通す。

前の段のコマンドが作った出力（候補原本、選定YAML、所有登録、レビュー表、WIの状態）をそのまま次の段へ渡し、
段どうしの受け渡しの食い違いを統合の前に検出する。段ごとの分岐の網羅は各モジュールの試験が持つ。
2026-12-01に巡回を止めた事例を回帰の入力にし、未修正の事例は担当のAWIが直すまで`xfail(strict=True)`で置く。
WIの背景同期は個別の試験で扱い、この通し試験では公開CLIの明示同期で送り先を更新する。
実Gitとシェルスクリプトの起動を含むため、CIのLinuxのpytestジョブで実行する（Windowsの試験ジョブは`windows`マーカーだけを選ぶ）。
pyfltr: allow-comment
"""

from __future__ import annotations

import dataclasses
import io
import json
import pathlib
import re
import shlex
import sys
import threading
from typing import Any

import pytest
import yaml

from agent_toolkit import atk
from agent_toolkit._atk import lane_integration, lane_integration_input, lane_records, output_file
from agent_toolkit._atk.wi import sync
from agent_toolkit._git import command as git_command
from agent_toolkit._plan import locations
from agent_toolkit._testing import git_repository, wi_entry_files

# 実Gitとprivate-notesの送信、統合の子プロセスを段ごとに動かすため、既定の10秒では-n 2の並列で足りない。  pyfltr: allow-comment
pytestmark = pytest.mark.timeout(120)


@dataclasses.dataclass
class _Flow:
    tmp: pathlib.Path
    repo: pathlib.Path
    notes: pathlib.Path
    capsys: pytest.CaptureFixture[str]
    titles: dict[str, str] = dataclasses.field(default_factory=dict)

    def atk(self, *argv: str) -> tuple[int, str, str]:
        self.capsys.readouterr()
        with pytest.raises(SystemExit) as ended:
            atk.main(list(argv))
        output = self.capsys.readouterr()
        code = ended.value.code
        return (code if isinstance(code, int) else 1), output.out, output.err

    def atk_with_stdin(self, stdin: str, *argv: str) -> tuple[int, str, str]:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(sys, "stdin", io.StringIO(stdin))
            return self.atk(*argv)

    def ok(self, *argv: str) -> str:
        code, out, err = self.atk(*argv)
        assert code == 0, f"{argv}: {out}{err}"
        return out

    def assert_notes_synced(self) -> None:
        local = git_repository.git_output(self.notes, "rev-parse", "HEAD")
        assert local == git_repository.git_output(self.tmp / "notes-remote.git", "rev-parse", "main")


@pytest.fixture(name="flow")
def _flow(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> _Flow:
    remote = git_repository.init_bare_repository(tmp_path / "notes-remote.git")
    notes = git_repository.init_repository(tmp_path / "notes", initial_branch="main", origin=str(remote), commit_message="init")
    git_repository.run_git(notes, "push", "--quiet", "--set-upstream", "origin", "main")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    monkeypatch.setenv(lane_records.SESSION_ENV, "flow-owner")
    # 処理中の項目を変えられるのは、着手のリースを控えた会話に限る。  # pyfltr: allow-comment
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "flow-owner")
    repo = git_repository.init_repository(
        tmp_path / "repo", initial_branch="main", files={"src/model.py": "x = 1\n"}, commit_message="基点"
    )
    git_repository.run_git(repo, "remote", "add", "origin", "https://github.com/test/repo.git")
    git_repository.run_git(repo, "config", "remote.origin.skipFetchAll", "true")
    return _Flow(tmp_path, repo, notes, capsys)


def _add_awi(flow: _Flow, title: str) -> str:
    body = flow.tmp / f"{title}.md"
    body.write_text(
        f"# {title}\n\n`src/{title}.py`を新設する。\n\n## 反映内容と反映先\n\n`src/{title}.py`を新設する。\n\n"
        f"## 完成条件\n\n- `src/{title}.py`がある\n",
        encoding="utf-8",
    )
    out = flow.ok("wi", "add", "--body-file", str(body), "--source", "agent", "--target-repo", str(flow.repo))
    match = re.search(r"(\d{8}-\d{6}-\d{3}\.md)", out)
    assert match is not None, out
    flow.titles[match[1]] = title
    return match[1]


def _help_lines(flow: _Flow, *command: str) -> list[str]:
    code, out, err = flow.atk(*command, "--help")
    assert code == 0, err
    return [line.strip() for line in out.splitlines() if line.startswith("  ")]


def _fill(text: str, values: dict[str, str]) -> str:
    return re.sub(r"<[^<>]+>", lambda placeholder: values[placeholder[0]], text)


def _help_example(
    flow: _Flow, command: tuple[str, ...], values: dict[str, str], *, marker: str, without: str | None = None
) -> tuple[list[str], str | None]:
    """`--help`の実行例を実値で埋めたargvと標準入力を返し、例と実装のずれを実行で検出する。  pyfltr: allow-comment"""
    lines = [
        line
        for line in _help_lines(flow, *command)
        if line.startswith("atk ") and marker in line and (without is None or without not in line)
    ]
    assert len(lines) == 1, lines
    tokens = [_fill(token, values) if token != "<" else token for token in shlex.split(lines[0])[1:]]
    if "<" not in tokens:
        return tokens, None
    index = tokens.index("<")
    return tokens[:index], pathlib.Path(tokens[index + 1]).read_text(encoding="utf-8")


def _candidates(flow: _Flow, name: str, *, initial: bool = True) -> pathlib.Path:
    path = flow.tmp / f"{name}.jsonl"
    values = {
        "<対象worktreeの絶対パス>": str(flow.repo),
        "<開始時集合JSONの絶対パス>": str(flow.tmp / f"{name}-start-set.json"),
    }
    marker, without = ("--snapshot-output", None) if initial else ("--selection-candidates", "--snapshot-output")
    argv, _ = _help_example(flow, ("wi", "list"), values, marker=marker, without=without)
    path.write_text(flow.ok(*argv), encoding="utf-8")
    return path


def _judgment(flow: _Flow, name: str, assignments: dict[str, str]) -> pathlib.Path:
    """選定担当の意味判断（割当）だけを書く。

    鮮度・N・上限などは後段のCLIが候補原本から確定する。  pyfltr: allow-comment
    """
    document = {"選定": [{"WI": wi, "レーン": lane} for wi, lane in assignments.items()]}
    path = flow.tmp / f"{name}.yaml"
    path.write_text(yaml.safe_dump(document, allow_unicode=True), encoding="utf-8")
    return path


def _stem(flow: _Flow, wi: str) -> str:
    return flow.titles[wi]


_PICK_WI_CHECK = ("run-script", "pick-wi-check", "--")


def _generate(flow: _Flow, assignments: dict[str, str], *, start: bool = True) -> tuple[pathlib.Path, str]:
    candidates = _candidates(flow, "initial")
    selection = flow.tmp / "pick-wi.yaml"
    judgment = _judgment(flow, "judgment", assignments)
    values = {
        "<判断入力YAMLの絶対パス>": str(judgment),
        "<候補JSONLの絶対パス>": str(candidates),
        "<選定原本の保存先の絶対パス>": str(selection),
        "<対象worktreeの絶対パス>": str(flow.repo),
    }
    argv, _ = _help_example(flow, _PICK_WI_CHECK, values, marker="--generate")
    out = flow.ok(*argv)
    if start:
        flow.ok("wi", "start-processing", *assignments, "--target-repo", str(flow.repo))
    return selection, out


def _merge(
    flow: _Flow, selection: pathlib.Path, assignments: dict[str, str], name: str, *, limit: bool = True, start: bool = True
) -> tuple[int, str, str]:
    """`pick-wi-check --merge -`の形で、追加の意味判断を標準入力から渡す。

    `limit`では、巡回の統括が明示したWIだけを足す起動と同じく、追加するWIを`--wi`で限定する。
    pyfltr: allow-comment
    """
    candidates = _candidates(flow, name, initial=False)
    judgment = _judgment(flow, name, assignments)
    if start:
        flow.ok("wi", "start-processing", *assignments, "--target-repo", str(flow.repo))
    values = {
        "<選定原本の絶対パス>": str(selection),
        "<取り直した候補JSONLの絶対パス>": str(candidates),
        "<対象worktreeの絶対パス>": str(flow.repo),
        "<追加の判断入力YAMLの絶対パス>": str(judgment),
    }
    argv, stdin = _help_example(flow, _PICK_WI_CHECK, values, marker="--merge -")
    assert stdin is not None
    return flow.atk_with_stdin(stdin, *argv, *(argument for wi in assignments for argument in ("--wi", wi) if limit))


def _create_lane(flow: _Flow, selection: pathlib.Path, lane: str) -> dict[str, Any]:
    out = flow.ok(
        "lane", "create", "--repo", str(flow.repo), "--base-branch", "main", "--lane", lane, "--selection-file", str(selection)
    )
    record = json.loads(out)
    assert record["ready"]
    return record


def _implement(flow: _Flow, record: dict[str, Any], wi: str) -> str:
    worktree = pathlib.Path(record["worktree"])
    (worktree / "src" / f"{_stem(flow, wi)}.py").write_text("VALUE = 1\n", encoding="utf-8")
    git_repository.run_git(worktree, "add", "-A")
    git_repository.run_git(worktree, "commit", "--quiet", "-m", f"feat: {_stem(flow, wi)}\n\nWI: {wi}")
    return git_repository.git_output(worktree, "rev-parse", "HEAD")


def _review(flow: _Flow, record: dict[str, Any], wi: str) -> pathlib.Path:
    """計画なしの直接実装の実行レビュー表を、レビュー担当とレビューイーの公開操作で記録する。  pyfltr: allow-comment"""
    initial = record["initial_head"][:12]
    table = locations.working_plans_root() / f"wi-{initial}-{pathlib.Path(wi).stem}.exec-review.tsv"
    flow.ok("review-table", "init", str(table))
    location = flow.tmp / "location.txt"
    location.write_text(f"src/{_stem(flow, wi)}.py", encoding="utf-8")
    issue = flow.tmp / "issue.txt"
    issue.write_text("値の名前が要求と合わない\n類似見直し完了件数: 0\n検収: 名前を確かめる", encoding="utf-8")
    flow.ok(
        "review-table",
        "add",
        str(table),
        "--round=1",
        "--track=exec-review",
        "--level=実装",
        "--location-file",
        str(location),
        "--issue-file",
        str(issue),
    )
    shown = flow.ok("review-table", "show", str(table))
    row_id = re.search(r"^(\w+)\t\"1\"\t\"exec-review\"", shown, re.MULTILINE)
    assert row_id is not None, shown
    response = flow.tmp / "response.txt"
    response.write_text(
        "名前を要求どおりに直した\n違反を確認した規定: 完成条件の名前\n類似見直し完了件数: 0\n"
        "採用する修正範囲: 値の名前\n採用しない修正方針: なし\n検収結果: 名前を確かめた",
        encoding="utf-8",
    )
    decision = flow.tmp / "decision.txt"
    decision.write_text(
        "採否: 採用\n判定対象: 元の要件・完成条件の未達\n発生条件と頻度: 常に\n最大の影響: 要求と名前が一致しない\n"
        "処置量: 1行\n比較の根拠: 影響が処置量より大きい\n同一論点の前回行: なし",
        encoding="utf-8",
    )
    # 採否を先に記録し、検収の後に応答を記録する（未応答の指摘で両方を同時に渡すと拒否される）。  pyfltr: allow-comment
    flow.ok("review-table", "respond", str(table), "--row-id", row_id[1], "--decision-file", str(decision))
    flow.ok("review-table", "respond", str(table), "--row-id", row_id[1], "--response-file", str(response))
    return table


def _adopt(flow: _Flow, wi: str, commit: str, atk_argv: list[str] | None = None, *, revision: str | None = None) -> list[str]:
    arguments = [
        "wi",
        "adopt",
        wi,
        "--target-repo",
        str(flow.repo),
        "--note=通しの試験で統合を検収した",
        "--commit",
        commit,
    ]
    arguments.extend(["--skip-push"] if revision is None else ["--expect-revision", revision])
    return [*atk_argv, *arguments] if atk_argv is not None else lane_integration_input.atk_script(*arguments)


def _manifest(flow: _Flow, wis: list[dict[str, Any]], **extra: Any) -> pathlib.Path:
    path = flow.tmp / "integration.json"
    path.write_text(
        json.dumps({"plans": [], "wis": wis, "verification": [[sys.executable, "-c", "pass"]], **extra}), encoding="utf-8"
    )
    return path


def _integrate(
    flow: _Flow, record: dict[str, Any], head: str, manifest: pathlib.Path, *extra: str, settle: bool = True
) -> tuple[int, dict[str, Any], str]:
    if settle:
        flow.assert_notes_synced()
    code, out, err = flow.atk(
        "lane",
        "integrate",
        "--record",
        record["record_path"],
        "--reviewed-head",
        head,
        "--manifest",
        str(manifest),
        "--session-id",
        record["session_id"],
        *extra,
    )
    if code == 0:
        flow.ok("wi", "commit")
        flow.assert_notes_synced()
    return code, json.loads(out) if out.strip() else {}, err


def _state(flow: _Flow, wi: str) -> str:
    out = flow.ok("wi", "show", wi, "--skip-pull")
    match = re.search(r"^state: (\w+)$", out, re.MULTILINE)
    assert match is not None, out
    return match[1]


def _rows(selection: pathlib.Path) -> dict[str, dict[str, Any]]:
    return {row["WI"]: row for row in yaml.safe_load(selection.read_text(encoding="utf-8"))["選定"]}


def _initial_two_lanes(flow: _Flow) -> tuple[str, list[str], pathlib.Path]:
    """lane-01に1件、lane-02に10件を割り当て、上限B=2の初回選定を公開操作で作る。  pyfltr: allow-comment"""
    first = _add_awi(flow, "first")
    others = [_add_awi(flow, f"other{index:02}") for index in range(10)]
    selection, out = _generate(flow, {first: "lane-01", **dict.fromkeys(others, "lane-02")})
    assert "N=11、上限B=2" in out
    return first, others, selection


@pytest.mark.cpu_limit(
    2.0, reason="WI投入から選定・レーン・統合・採否・追加の選定までを公開CLIで通す。Linuxの所有CPUの観測は0.95秒。"
)
def test_selection_lane_integration_and_next_selection(flow: _Flow) -> None:
    first, others, selection = _initial_two_lanes(flow)
    record = _create_lane(flow, selection, "lane-01")
    assert record["selection"]["lane_wis"] == [first]
    head = _implement(flow, record, first)
    _review(flow, record, first)

    # 統合先が前進した場合: 他レーンの先行統合をmergeして検証し、最終化でWIを採用する。  pyfltr: allow-comment
    (flow.repo / "README.md").write_text("先行統合\n", encoding="utf-8")
    git_repository.commit_all(flow.repo, "他レーンの先行統合")
    manifest = _manifest(flow, [{"name": first, "commands": [_adopt(flow, first, head)]}])
    code, result, err = _integrate(flow, record, head, manifest)
    assert code == 0, err
    assert result["phase"] == "finalized"
    assert (flow.repo / "src" / "first.py").is_file() and (flow.repo / "README.md").is_file()
    assert _rows(selection)[first]["統合状態"] == "統合済み"
    assert _state(flow, first) == "adopted"

    # 20261201-153138-001: 統合を終えたlane-01へ次のWIを合流させる。  pyfltr: allow-comment
    # 稼働中のlane-02と合わせて上限Bに達していても止めない。  pyfltr: allow-comment
    third = _add_awi(flow, "third")
    code, out, err = _merge(flow, selection, {third: "lane-01"}, "addition")
    assert code == 0, out + err
    assert _rows(selection)[third]["レーン"] == "lane-01"
    assert set(others) <= set(_rows(selection))


@pytest.mark.cpu_limit(1.0, reason="選定の公開入口とUWI・元AWIの終了を通す。Linuxの所有CPUの観測は0.59秒。")
@pytest.mark.parametrize("finalization", ["lane", "manual"])
def test_answered_uwi_allocation_gap_is_visible_until_closed(
    flow: _Flow, finalization: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, selection, record, head = _one_lane(flow)
    follow = _add_awi(flow, "follow")
    uwi = "20261201-012345-001.md"
    unanswered = "20261201-012345-002.md"
    for name, answer in ((uwi, "反映する。"), (unanswered, "")):
        wi_entry_files.entry_path(flow.notes, name, state="inbox").write_text(
            "---\ntype: uwi\nstate: inbox\ntarget_repo: github.com/test/repo\n---\n"
            f"\n## 質問\n\n確認事項\n\n## 回答\n\n{answer}\n",
            encoding="utf-8",
        )
    git_repository.commit_all(flow.notes, "確認項目")
    git_repository.run_git(flow.notes, "push", "origin", "main")
    preflight = ("run-script", "pick-wi-check", "--", str(selection), "--work-dir", str(flow.repo))
    baseline = selection.read_bytes()
    notes_head = git_repository.git_output(flow.notes, "rev-parse", "HEAD")
    out = flow.ok(*preflight, "--unassigned-ready")
    records = {row["wi"]: row for row in json.loads(out)["unassigned"]}
    assert records[uwi]["type"] == "uwi" and "回答済みUWI" in records[uwi]["next_action"]
    assert unanswered not in records
    candidates = _candidates(flow, "answer-gap", initial=False)
    judgment = _judgment(flow, "answer-gap", {follow: "lane-01"}).read_text(encoding="utf-8")
    addition = (*preflight, "--merge", "-", "--candidate-file", str(candidates))
    for malformed in ("選定: [", "選定: @不正"):
        for mode in (("--unassigned-ready",), ("--output", str(selection))):
            code, out, err = flow.atk_with_stdin(malformed, *addition, *mode)
            assert code == 2 and not out and "判断YAMLの構文が不正:" in err, out + err
            assert "次の操作: コマンドへ渡した判断YAMLの構文を直し、同じコマンドを再実行する" in err
            assert "Traceback" not in err
    malformed_file, generation_output = (flow.tmp / name for name in ("malformed.yaml", "generated.yaml"))
    malformed_file.write_text("選定: [", encoding="utf-8")
    code, out, err = flow.atk(
        "run-script",
        "pick-wi-check",
        "--",
        str(malformed_file),
        "--generate",
        "--work-dir",
        str(flow.repo),
        "--candidate-file",
        str(candidates),
        "--output",
        str(generation_output),
    )
    assert code == 2 and not out and not generation_output.exists(), out + err
    assert "判断YAMLの構文が不正:" in err and "line 1" in err
    assert "次の操作: コマンドへ渡した判断YAMLの構文を直し、同じコマンドを再実行する" in err
    code, out, err = flow.atk_with_stdin(judgment, *addition, "--unassigned-ready")
    assert code == 0, err
    assert [row["wi"] for row in json.loads(out)["unassigned"]] == [uwi]
    code, out, err = flow.atk_with_stdin(judgment, *addition, "--unassigned-ready", "--wi", follow)
    assert code == 0 and json.loads(out)["unassigned"] == [], err
    code, _, err = flow.atk_with_stdin(judgment, *addition, "--output", str(selection))
    assert code == 2 and f"{uwi}: 着手できる候補に割当がない" in err
    assert selection.read_bytes() == baseline and _state(flow, uwi) == "inbox"
    assert _state(flow, unanswered) == "inbox"
    assert git_repository.git_output(flow.notes, "rev-parse", "HEAD") == notes_head

    flow.ok("wi", "start-processing", uwi, "--target-repo", str(flow.repo))
    ending = ("wi", "adopt", uwi, "--target-repo", str(flow.repo), "--note", "確認の回答を元の作業に反映した。")
    code, _, err = flow.atk(*ending, "--expect-revision", "1" * 40)
    assert code != 0 and "更新版" in err
    assert _state(flow, uwi) == _state(flow, first) == "processing"
    assert _rows(selection)[first].get("統合状態") != "統合済み"
    with monkeypatch.context() as patch:
        patch.setenv("AI_AGENT", "1")
        code, _, err = flow.atk(*ending)
        assert code == 1 and uwi in err and "--answer-dispositions" in err
        assert _state(flow, uwi) == "processing"
        disposition = json.dumps({uwi: {"reason": "今回の確認だけに適用する"}}, ensure_ascii=False)
        flow.ok(*ending, "--answer-dispositions", disposition)
    assert _state(flow, uwi) == "adopted"
    saved = flow.ok("wi", "show", uwi, "--skip-pull")
    assert saved.count("確認の回答を元の作業に反映した。") == 1
    assert "回答を保存対象外とした理由: 今回の確認だけに適用する" in saved
    if finalization == "lane":
        flow.ok("wi", "commit")
        manifest = _manifest(flow, [{"name": first, "commands": [_adopt(flow, first, head)]}])
        code, result, err = _integrate(flow, record, head, manifest)
        assert code == 0 and result["phase"] == "finalized", err
    else:
        git_repository.run_git(flow.repo, "merge", "--ff-only", head)
        flow.ok("wi", "adopt", first, "--target-repo", str(flow.repo), "--commit", head, "--note", "統合済み")
    assert _state(flow, first) == "adopted"
    code, _, err = _merge(flow, selection, {follow: "lane-01"}, "answer-closed", limit=False, start=False)
    assert code == 0, err
    assert _rows(selection)[follow]["レーン"] == "lane-01"


def _one_lane(flow: _Flow) -> tuple[str, pathlib.Path, dict[str, Any], str]:
    """lane-01に1件を割り当て、実装とレビューを済ませた状態を公開操作で作る。  pyfltr: allow-comment"""
    first = _add_awi(flow, "first")
    selection, _ = _generate(flow, {first: "lane-01"})
    record = _create_lane(flow, selection, "lane-01")
    head = _implement(flow, record, first)
    _review(flow, record, first)
    return first, selection, record, head


def test_lane_preflight_reports_independent_manifest_issues(flow: _Flow) -> None:
    wi, _, record, head = _one_lane(flow)
    _advance_target(flow)
    manifest = _manifest(
        flow,
        [{"name": wi, "commands": [_adopt(flow, wi, head)]}],
        plans=[{"name": "saved.md", "commands": []}],
        verification=[],
        verification_timeout=-1,
    )
    notes_head = git_repository.git_output(flow.notes, "rev-parse", "HEAD")
    target_head = git_repository.git_output(flow.repo, "rev-parse", "HEAD")
    code, out, err = _integrate(flow, record, head, manifest)
    assert code != 0 and not out
    for field in ("verification_timeout", "保存済み計画の所在をsaved", "merge後の検証argvがmanifestに無い"):
        assert field in err
    assert git_repository.git_output(flow.notes, "rev-parse", "HEAD") == notes_head
    assert git_repository.git_output(flow.repo, "rev-parse", "HEAD") == target_head


@pytest.mark.parametrize("example", ["saved-plan-and-adopt", "deferred"])
def test_integration_manifest_examples_from_help_are_accepted(flow: _Flow, example: str) -> None:
    """`atk lane integrate --help`のmanifestの例を実値で埋め、そのまま統合と最終化を通す。  pyfltr: allow-comment"""
    first, selection, record, head = _one_lane(flow)
    examples = [line for line in _help_lines(flow, "lane", "integrate") if line.startswith('{"plans"')]
    assert len(examples) == 2, examples
    saved = flow.tmp / "plan.md"
    saved.write_text("# 保存済み計画\n", encoding="utf-8")
    values = {
        "<計画ファイル名>": saved.name,
        "<保存済み計画の絶対パス>": str(saved),
        "<WIファイル名>": first,
        "<対象リポジトリの絶対パス>": str(flow.repo),
        "<レビュー済みHEAD>": head,
        "<採用の根拠>": "ヘルプの例で統合を検収した",
    }
    commands = {("<検証コマンド>", "<引数>"): [sys.executable, "-c", "pass"]}

    def concrete(value: Any) -> Any:
        if isinstance(value, dict):
            return {key: concrete(item) for key, item in value.items()}
        if isinstance(value, list) and all(isinstance(item, str) for item in value) and tuple(value) in commands:
            return commands[tuple(value)]
        if isinstance(value, list) and value[:1] == ["atk"]:
            return lane_integration_input.atk_script(*concrete(value[1:]))
        if isinstance(value, list):
            return [concrete(item) for item in value]
        return _fill(value, values) if isinstance(value, str) else value

    manifest = flow.tmp / "integration.json"
    document = concrete(json.loads(examples[["saved-plan-and-adopt", "deferred"].index(example)]))
    manifest.write_text(json.dumps(document), encoding="utf-8")
    code, result, err = _integrate(flow, record, head, manifest)
    assert code == 0 and result["phase"] == "finalized", err
    assert _rows(selection)[first]["統合状態"] == "統合済み"
    assert _state(flow, first) == ("adopted" if example == "saved-plan-and-adopt" else "processing")


def _advance_target(flow: _Flow) -> None:
    (flow.repo / "README.md").write_text("先行統合\n", encoding="utf-8")
    git_repository.commit_all(flow.repo, "他レーンの先行統合")


@pytest.mark.cpu_limit(2.0, reason="選定・統合・延期adopt・追加の選定を公開CLIで通す。Linuxの所有CPUの観測は0.90秒。")
def test_deferred_adopt_does_not_block_next_selection(flow: _Flow) -> None:
    first, others, selection = _initial_two_lanes(flow)
    record = _create_lane(flow, selection, "lane-01")
    head = _implement(flow, record, first)
    _review(flow, record, first)
    # 公開後の観測まで採否を延期する: 終了操作を持たず、処置済みとして統合する。  pyfltr: allow-comment
    manifest = _manifest(flow, [{"name": first, "commands": []}], processed_wis=[first])
    code, result, err = _integrate(flow, record, head, manifest)
    assert code == 0 and result["phase"] == "finalized", err
    assert _rows(selection)[first]["統合状態"] == "統合済み"
    assert _state(flow, first) == "processing"

    # 常駐の巡回が処理可能な候補を全て取り直して追加する（--wiで限定しない）。  pyfltr: allow-comment
    third = _add_awi(flow, "third")
    code, out, err = _merge(flow, selection, {third: "lane-02"}, "addition", limit=False)
    assert code == 0, out + err
    assert _rows(selection)[third]["レーン"] == "lane-02"
    assert set(others) <= set(_rows(selection))


@pytest.mark.cpu_limit(2.0, reason="統合の中断と世代交代の後の再開を公開CLIで通す。")
def test_integration_resumes_after_generation_change(flow: _Flow) -> None:
    first, selection, record, head = _one_lane(flow)
    # レーン担当が配布物の`<plugin root>/scripts/atk`で終了の操作を組む。この配布物は世代交代で消える。  pyfltr: allow-comment
    generation = flow.tmp / "generation-old"
    launcher = generation / "scripts" / "atk"
    launcher.parent.mkdir(parents=True)
    launcher.write_text(
        "#!/bin/sh\nexec " + " ".join(f"'{part}'" for part in lane_integration_input.atk_script()) + ' "$@"\n',
        encoding="utf-8",
    )
    launcher.chmod(0o755)
    # Git統合の後、最終化の途中で統合が止まる（計画の保存の失敗を代わりに使う）。  pyfltr: allow-comment
    resumed = flow.tmp / "resumed"
    plan_step = [
        sys.executable,
        "-c",
        "import pathlib,sys; sys.exit(0 if pathlib.Path(sys.argv[1]).exists() else 3)",
        str(resumed),
    ]
    manifest = _manifest(flow, [{"name": first, "commands": [_adopt(flow, first, head, [str(launcher)])]}])
    value = json.loads(manifest.read_text(encoding="utf-8"))
    value["plans"] = [{"name": "plan.md", "commands": [plan_step]}]
    manifest.write_text(json.dumps(value), encoding="utf-8")
    code, _, err = _integrate(flow, record, head, manifest)
    assert code != 0, err
    assert git_repository.git_output(flow.repo, "rev-parse", "HEAD") == head

    for path in sorted(generation.rglob("*"), reverse=True):
        path.rmdir() if path.is_dir() else path.unlink()
    generation.rmdir()
    resumed.touch()
    code, result, err = _integrate(flow, record, head, manifest)
    assert code == 0 and result["phase"] == "finalized", err
    assert _state(flow, first) == "adopted"
    assert _rows(selection)[first]["統合状態"] == "統合済み"


@pytest.mark.cpu_limit(2.0, reason="一時的なロックの下での統合を公開CLIで通す。")
def test_integration_waits_for_transient_packed_refs_lock(flow: _Flow) -> None:
    first, selection, record, head = _one_lane(flow)
    manifest = _manifest(flow, [{"name": first, "commands": [_adopt(flow, first, head)]}])
    common = pathlib.Path(git_repository.git_output(flow.repo, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    lock = common / "packed-refs.lock"
    lock.touch()
    # 他のworktreeの`git pack-refs`などが短い間だけ持つロックを模し、統合の開始後に消す。  pyfltr: allow-comment
    release = threading.Timer(1.5, lock.unlink)
    release.start()
    try:
        code, result, err = _integrate(flow, record, head, manifest)
    finally:
        release.join()
    assert code == 0 and result["phase"] == "finalized", err
    assert _rows(selection)[first]["統合状態"] == "統合済み"


@pytest.mark.cpu_limit(2.0, reason="統合先branchを別のworktreeに持つリポジトリでの統合を公開CLIで通す。")
def test_integration_uses_worktree_with_target_branch(flow: _Flow) -> None:
    first, selection, record, head = _one_lane(flow)
    # 主checkoutは作業用のbranchへ移り、統合先のmainは別のworktreeにある。  pyfltr: allow-comment
    git_repository.run_git(flow.repo, "switch", "--quiet", "-c", "work")
    target = flow.tmp / "main-worktree"
    git_repository.run_git(flow.repo, "worktree", "add", "--quiet", str(target), "main")
    manifest = _manifest(flow, [{"name": first, "commands": [_adopt(flow, first, head)]}])
    code, result, err = _integrate(flow, record, head, manifest)
    assert code == 0 and result["phase"] == "finalized", err
    assert (target / "src" / "first.py").is_file()
    assert _rows(selection)[first]["統合状態"] == "統合済み"


@pytest.mark.cpu_limit(2.0, reason="検証の失敗・候補の作り直し・再レビュー・再開を公開CLIで通す。")
def test_restart_review_accepts_candidate_without_previous_merge(flow: _Flow) -> None:
    first, selection, record, head = _one_lane(flow)
    _advance_target(flow)
    ready = flow.tmp / "verification-ready"
    check = [sys.executable, "-c", "import pathlib,sys; sys.exit(0 if pathlib.Path(sys.argv[1]).exists() else 3)", str(ready)]
    manifest = _manifest(flow, [{"name": first, "commands": [_adopt(flow, first, head)]}], verification=[check])
    code, _, err = _integrate(flow, record, head, manifest)
    assert code != 0 and "verification-0" in err, err
    worktree = pathlib.Path(record["worktree"])
    merged = git_repository.git_output(worktree, "rev-parse", "HEAD")
    assert merged != head

    # 候補を作り直す: 前回のmergeを外し、レビューした成果だけのHEADへ戻して再レビューする。  pyfltr: allow-comment
    git_repository.run_git(worktree, "reset", "--quiet", "--hard", head)
    ready.touch()
    code, result, err = _integrate(flow, record, head, manifest, "--restart-review")
    assert code == 0 and result["phase"] == "finalized", err
    # 統合先に入るcommitと、最終化で処置したWIの対応が保たれる。  pyfltr: allow-comment
    assert git_repository.run_git(flow.repo, "merge-base", "--is-ancestor", head, "HEAD").returncode == 0
    assert (flow.repo / "README.md").is_file() and (flow.repo / "src" / "first.py").is_file()
    assert _state(flow, first) == "adopted"
    assert f"対応commit: {head[:7]}" in flow.ok("wi", "show", first, "--skip-pull")


@pytest.mark.cpu_limit(2.0, reason="複数WIの候補から1件の成果を外す再レビューと、最終化の対応を公開CLIで通す。")
def test_restart_review_drops_one_wi_from_multi_wi_candidate(flow: _Flow) -> None:
    first = _add_awi(flow, "first")
    second = _add_awi(flow, "second")
    selection, _ = _generate(flow, {first: "lane-01", second: "lane-01"})
    record = _create_lane(flow, selection, "lane-01")
    kept = _implement(flow, record, first)
    _review(flow, record, first)
    head = _implement(flow, record, second)
    _review(flow, record, second)
    _advance_target(flow)
    ready = flow.tmp / "verification-ready"
    check = [sys.executable, "-c", "import pathlib,sys; sys.exit(0 if pathlib.Path(sys.argv[1]).exists() else 3)", str(ready)]
    both = [
        {"name": first, "commands": [_adopt(flow, first, kept)]},
        {"name": second, "commands": [_adopt(flow, second, head)]},
    ]
    code, _, err = _integrate(flow, record, head, _manifest(flow, both, verification=[check]))
    assert code != 0 and "verification-0" in err, err
    worktree = pathlib.Path(record["worktree"])
    # 候補を作り直す: secondの成果を外し、firstだけのHEADへ戻して再レビューする。  pyfltr: allow-comment
    git_repository.run_git(worktree, "reset", "--quiet", "--hard", kept)
    ready.touch()
    code, _, err = _integrate(flow, record, kept, _manifest(flow, both, verification=[check]), "--restart-review")
    assert code != 0 and second in err and "--restart-review" in err, err
    assert not (flow.repo / "src" / f"{_stem(flow, first)}.py").exists()
    only_first: list[dict[str, Any]] = [
        {"name": first, "commands": [_adopt(flow, first, kept)]},
        {"name": second, "commands": []},
    ]
    manifest = _manifest(flow, only_first, verification=[check], processed_wis=[first])
    code, result, err = _integrate(flow, record, kept, manifest, "--restart-review")
    assert code == 0 and result["phase"] == "finalized", err
    # 統合先に入るのはfirstの成果だけで、最終化で採用したのもfirstだけである。  pyfltr: allow-comment
    assert (flow.repo / "src" / f"{_stem(flow, first)}.py").is_file()
    assert not (flow.repo / "src" / f"{_stem(flow, second)}.py").exists()
    assert _state(flow, first) == "adopted" and _state(flow, second) == "processing"


@pytest.mark.cpu_limit(2.0, reason="他レーンによる先行統合の後のマージなしの統合を公開CLIで通す。")
def test_no_merge_after_other_lane_integrated_previous_work(flow: _Flow) -> None:
    first = _add_awi(flow, "first")
    second = _add_awi(flow, "second")
    selection, _ = _generate(flow, {first: "lane-01", second: "lane-01"})
    record = _create_lane(flow, selection, "lane-01")
    reviewed = _implement(flow, record, first)
    _review(flow, record, first)
    worktree = pathlib.Path(record["worktree"])
    # 合成候補を統合した別のレーンが、このレーンの前回分を統合先へ入れた。  pyfltr: allow-comment
    git_repository.run_git(flow.repo, "merge", "--quiet", "--ff-only", reviewed)
    _advance_target(flow)
    git_repository.run_git(worktree, "merge", "--quiet", "--ff-only", "main")
    current = git_repository.git_output(worktree, "rev-parse", "HEAD")
    assert current != reviewed

    manifest = _manifest(
        flow,
        [
            {"name": first, "commands": [_adopt(flow, first, reviewed)]},
            {"name": second, "commands": [], "no_merge": True},
        ],
    )
    unrelated = git_repository.commit_all(flow.repo, "レビューしていない変更")
    code, _, err = _integrate(flow, record, unrelated, manifest, "--no-merge")
    assert code != 0, "レビューしていないHEADの記録は止める"
    code, result, err = _integrate(flow, record, reviewed, manifest, "--no-merge")
    assert code == 0 and result["phase"] == "finalized", err
    stored = json.loads(pathlib.Path(record["record_path"]).read_text(encoding="utf-8"))
    assert stored["integration"]["input"]["reviewed_head"] == reviewed
    assert _state(flow, first) == "adopted"


def test_dry_run_reports_opening_when_draft_base_is_stale(flow: _Flow) -> None:
    base = git_repository.git_output(flow.repo, "rev-parse", "HEAD")
    (flow.repo / "src" / "model.py").write_text("x = 2\n", encoding="utf-8")
    git_repository.commit_all(flow.repo, "基点より後の変更")
    body = flow.tmp / "draft.md"
    body.write_text(
        "# 下書きの題\n\n冒頭の説明。\n\n## 反映内容と反映先\n\n`src/model.py`を変更する。\n\n## 完成条件\n\n- 変わる\n",
        encoding="utf-8",
    )
    code, out, err = flow.atk(
        "wi",
        "add",
        "--dry-run",
        "--body-file",
        str(body),
        "--source",
        "agent",
        "--target-repo",
        str(flow.repo),
        "--draft-base",
        "main",
        base,
    )
    # 基点の食い違いは警告と原因で示し、投入前レビューに要る冒頭の抽出は出す。  pyfltr: allow-comment
    assert "# 下書きの題" in out, out + err
    assert "src/model.py" in out + err


def _other_notes(flow: _Flow) -> pathlib.Path:
    other = flow.tmp / "second-host"
    git_repository.run_git(flow.tmp, "clone", str(flow.tmp / "notes-remote.git"), str(other))
    git_repository.run_git(other, "config", "user.email", "test@example.test")
    git_repository.run_git(other, "config", "user.name", "Test")
    return other


def _push_wi_update(other: pathlib.Path, name: str) -> None:
    changed = next(other.glob(f"20??/??/{name}"))
    changed.write_text(changed.read_text() + "\n別の環境からの追記。\n", encoding="utf-8")
    git_repository.run_git(other, "add", ".")
    git_repository.run_git(other, "commit", "-m", "着手後の更新")
    git_repository.run_git(other, "push")


def test_assignment_does_not_start_work_and_adoption_uses_current_revision(
    flow: _Flow, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = _add_awi(flow, "first")
    second = _add_awi(flow, "second")
    selection, _ = _generate(flow, {first: "lane-01", second: "lane-01"}, start=False)
    third = _add_awi(flow, "third")
    code, _, err = _merge(flow, selection, {third: "lane-01"}, "add", start=False)
    assert code == 0, err
    unassigned = flow.ok(
        "run-script", "pick-wi-check", "--", str(selection), "--unassigned-ready", "--work-dir", str(flow.repo)
    )
    assert all(name not in unassigned for name in (first, second, third))
    assert all(
        yaml.safe_load(next(flow.notes.glob(f"20??/??/{name}")).read_text().split("---", 2)[1])["state"] == "inbox"
        for name in (first, second, third)
    )
    flow.ok("wi", "commit")
    flow.assert_notes_synced()
    first_path = next(flow.notes.glob(f"20??/??/{first}"))
    first_path.write_text(first_path.read_text() + "\n着手前の追記。\n", encoding="utf-8")
    git_repository.run_git(flow.notes, "add", ".")
    git_repository.run_git(flow.notes, "commit", "-m", "着手前の更新")
    git_repository.run_git(flow.notes, "push")
    for key in ("GIT_AUTHOR_DATE", "GIT_COMMITTER_DATE"):
        monkeypatch.setenv(key, "2026-10-23T07:00:00Z")
    flow.ok("wi", "start-processing", first, "--target-repo", str(flow.repo))
    captured = json.loads(flow.ok("wi", "show", first, "--with-revision"))
    assert "着手前の追記。" in captured["body"] and "state: processing" in captured["body"]
    revision = captured["revision"]
    run = git_command.run

    def only_metadata(args, cwd=None, **kwargs):
        assert cwd != flow.notes or args[0] != "show", args
        return run(args, cwd, **kwargs)

    with monkeypatch.context() as unchanged:
        unchanged.setattr(git_command, "run", only_metadata)
        assert json.loads(flow.ok("wi", "show", first, "--revision-only", "--expect-revision", revision)) == {
            "wi": first,
            "revision": revision,
        }
    first_path.write_text(captured["body"] + "\n未保存の追記。\n", encoding="utf-8")
    code, out, err = flow.atk("wi", "show", first, "--revision-only", "--expect-revision", revision)
    assert code != 0 and not out and "未保存の更新" in err
    git_repository.run_git(flow.notes, "restore", "--", str(first_path))

    record = _create_lane(flow, selection, "lane-01")
    base = git_repository.git_output(flow.repo, "rev-parse", "HEAD")
    head = _implement(flow, record, first)
    wis = [{"name": name, "commands": []} for name in (first, second, third)]
    manifest = _manifest(flow, wis, processed_wis=[first], wi_revisions={first: revision})
    with monkeypatch.context() as interrupted:
        interrupted.setattr(lane_integration, "_update_target", lambda *_: {"expected": base, "actual": base})
        code, state, err = _integrate(flow, record, head, manifest)
    key = "wi-revisions"
    assert code == 1 and state["results"][key]["child_exit_code"] == 0, err

    other = _other_notes(flow)
    _push_wi_update(other, first)
    assert git_repository.git_output(other, "show", "-s", "--format=%ct", revision) == git_repository.git_output(
        other, "show", "-s", "--format=%ct", "HEAD"
    )
    code, state, err = _integrate(flow, record, head, manifest, settle=False)
    assert code == 2 and state["failed_step"] == key, err
    assert git_repository.git_output(flow.repo, "rev-parse", "HEAD") == base
    code, _, err = flow.atk("wi", "show", first, "--revision-only", "--expect-revision", revision)
    assert code != 0 and "着手後にWIが更新された" in err
    code, _, err = flow.atk("wi", "adopt", first, "--expect-revision", revision, "--target-repo", str(flow.repo))
    assert code != 0 and "着手後に更新された" in err
    updated = json.loads(flow.ok("wi", "show", first, "--with-revision"))
    assert updated["revision"] != revision and "別の環境からの追記。" in updated["body"]
    wis[0]["commands"] = [_adopt(flow, first, head, revision=updated["revision"])]
    manifest = _manifest(flow, wis, processed_wis=[first], wi_revisions={first: updated["revision"]})
    code, state, err = _integrate(flow, record, head, manifest, "--restart-review")
    assert code == 0 and state["phase"] == "finalized", err
    assert git_repository.git_output(flow.repo, "rev-parse", "HEAD") == head
    assert "[adopted]" in flow.ok("wi", "show", first)
    for name in (second, third):
        assert "[inbox]" in flow.ok("wi", "show", name)


def test_agent_wi_revision_output_is_json_and_normal_show_still_saves(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    first, second = (_add_awi(flow, title) for title in ("long", "short"))
    flow.ok("wi", "commit")
    path = next(flow.notes.glob(f"20??/??/{first}"))
    path.write_text(
        path.read_text(encoding="utf-8") + "\n" + "長い本文を検証する。\n" * 2400 + "\n## ユーザーコメント\n",
        encoding="utf-8",
    )
    git_repository.run_git(flow.notes, "add", str(path))
    git_repository.run_git(flow.notes, "commit", "-m", "fixture")
    git_repository.run_git(flow.notes, "push")

    ordinary = flow.ok("wi", "show", first, "--with-revision")
    assert len(ordinary.encode("utf-8")) > output_file.AUTO_SAVE_THRESHOLD_BYTES
    expected = json.loads(ordinary)
    monkeypatch.setenv("AI_AGENT", "1")
    code, machine_output, err = flow.atk("wi", "show", first, "--with-revision", "--type=all")
    assert code == 0 and not err, err
    assert json.loads(machine_output) == expected
    revision = expected["revision"]
    assert json.loads(flow.ok("wi", "show", first, "--revision-only", "--expect-revision", revision)) == {
        "wi": first,
        "revision": revision,
    }
    for flags in (("--type=awi",), ("--skip-pull",)):
        code, out, err = flow.atk("wi", "show", first, "--with-revision", *flags)
        assert code != 0 and not out and flags[0].partition("=")[0] in err
    code, out, err = flow.atk("wi", "show", first, "--with-revision", "--target-repo", str(flow.repo), "--skip-pull")
    assert code != 0 and not out and "--target-repo" in err and "--skip-pull" in err
    assert "atk wi show <ファイル名> --with-revision" in err
    assert json.loads(flow.ok("wi", "show", first, "--with-revision")) == expected
    code, out, err = flow.atk("wi", "show", first, "--revision-only", "--expect-revision", "0" * len(revision))
    assert code != 0 and not out and "着手後にWIが更新された" in err

    assert "# short" in flow.ok("wi", "show", second)
    saved = flow.ok("wi", "show", first)
    assert "保存先:" in saved and "ユーザーコメント" in saved
    assert "長い本文を検証する。" not in saved
    second_revision = json.loads(flow.ok("wi", "show", second, "--revision-only"))["revision"]
    revisions = {first: revision, second: second_revision}
    batch_expected = {"revisions": revisions}
    monkeypatch.setattr(output_file, "AUTO_SAVE_THRESHOLD_BYTES", 128)
    assert len(json.dumps(batch_expected).encode("utf-8")) > output_file.AUTO_SAVE_THRESHOLD_BYTES
    assert json.loads(flow.ok("wi", "show", "--expect-revisions", json.dumps(revisions))) == batch_expected


@pytest.mark.parametrize("new_update", [True, False])
def test_integration_checks_all_wis_against_the_same_sync(
    flow: _Flow, monkeypatch: pytest.MonkeyPatch, new_update: bool
) -> None:
    first, second = (_add_awi(flow, title) for title in ("first", "second"))
    selection, _ = _generate(flow, {first: "lane-01", second: "lane-01"})
    revisions = {wi: json.loads(flow.ok("wi", "show", wi, "--revision-only"))["revision"] for wi in (first, second)}
    flow.ok("wi", "commit")
    flow.assert_notes_synced()
    other = _other_notes(flow)
    record = _create_lane(flow, selection, "lane-01")
    base = git_repository.git_output(flow.repo, "rev-parse", "HEAD")
    first_commit = _implement(flow, record, first)
    head = _implement(flow, record, second)
    wis = [
        {"name": wi, "commands": [_adopt(flow, wi, commit, revision=revisions[wi])]}
        for wi, commit in ((first, first_commit), (second, head))
    ]
    manifest = _manifest(flow, wis, wi_revisions=revisions)
    execute = lane_integration_input.integration_command

    def update_before_last_fetch(record, state, key, *args, **kwargs):
        if new_update and key in {"wi-revisions", f"wi-revision:{second}"}:
            _push_wi_update(other, first)
        return execute(record, state, key, *args, **kwargs)

    monkeypatch.setattr(lane_integration_input, "integration_command", update_before_last_fetch)
    code, state, err = _integrate(flow, record, head, manifest, settle=False)
    if new_update:
        assert code == 2 and state["failed_step"] == "wi-revisions", err
        assert git_repository.git_output(flow.repo, "rev-parse", "HEAD") == base
        assert git_repository.git_output(flow.notes, "rev-parse", "HEAD") == git_repository.git_output(
            other, "rev-parse", "HEAD"
        )
        observed = pathlib.Path(state["results"]["wi-revisions"]["stderr_path"]).read_text(encoding="utf-8")
        assert first in observed and second not in observed
    else:
        assert code == 0 and state["phase"] == "finalized", err
        assert git_repository.git_output(flow.repo, "rev-parse", "HEAD") == head
        checked = pathlib.Path(state["results"]["wi-revisions"]["stdout_path"]).read_text(encoding="utf-8")
        assert json.loads(checked) == {"revisions": revisions}


def test_direct_merge_checks_revision_before_taking_only_the_started_wi(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    first, second = (_add_awi(flow, title) for title in ("first", "second"))
    _generate(flow, {first: "lane-01", second: "lane-01"}, start=False)
    flow.ok("wi", "commit")
    flow.assert_notes_synced()
    other = _other_notes(flow)
    _push_wi_update(other, first)
    flow.ok("wi", "start-processing", first, "--target-repo", str(flow.repo))
    captured = json.loads(flow.ok("wi", "show", first, "--with-revision"))
    assert "別の環境からの追記。" in captured["body"]
    detail = flow.tmp / "detail.md"
    detail.write_text(captured["body"].split("---", 2)[2].lstrip() + "\n詳細化した経路。\n", encoding="utf-8")
    flow.ok("wi", "edit", first, "--target-repo", str(flow.repo), "--body-file", str(detail), "--detail")
    saved = json.loads(flow.ok("wi", "show", first, "--with-revision"))
    assert saved["revision"] != captured["revision"]
    assert "詳細化した経路。" in saved["body"] and "別の環境からの追記。" in saved["body"]
    flow.ok("wi", "commit")
    assert _state(flow, second) == "inbox"
    base = git_repository.git_output(flow.repo, "rev-parse", "HEAD")
    git_repository.run_git(flow.repo, "switch", "-c", "work")
    head = _implement(flow, {"worktree": str(flow.repo)}, first)
    git_repository.run_git(flow.repo, "switch", "main")
    other_revision = json.loads(flow.ok("wi", "show", second, "--revision-only"))["revision"]
    git_repository.run_git(other, "pull", "--ff-only")
    _push_wi_update(other, first)

    code, out, err = flow.atk("wi", "show", "--expect-revisions", json.dumps({first: saved["revision"]}))
    assert code != 0 and not out and first in err and "着手後にWIが更新された" in err
    assert git_repository.git_output(flow.repo, "rev-parse", "HEAD") == base
    updated = json.loads(flow.ok("wi", "show", first, "--with-revision"))
    assert updated["body"].count("別の環境からの追記。") == 2
    revisions = {first: updated["revision"]}
    run = git_command.run

    def only_metadata(args, cwd=None, **kwargs):
        assert cwd != flow.notes or args[0] != "show", args
        return run(args, cwd, **kwargs)

    with monkeypatch.context() as unchanged:
        unchanged.setattr(git_command, "run", only_metadata)
        assert json.loads(flow.ok("wi", "show", "--expect-revisions", json.dumps(revisions))) == {"revisions": revisions}
    git_repository.run_git(flow.repo, "merge", "--ff-only", head)
    flow.ok("wi", "adopt", first, "--expect-revision", updated["revision"], "--target-repo", str(flow.repo), "--commit", head)
    assert _state(flow, first) == "adopted" and _state(flow, second) == "inbox"
    assert json.loads(flow.ok("wi", "show", second, "--revision-only"))["revision"] == other_revision
    flow.ok("wi", "start-processing", second, "--target-repo", str(flow.repo))
    assert "[processing]" in flow.ok("wi", "show", second)
    assert "[adopted]" in flow.ok("wi", "show", first)


@pytest.mark.parametrize("same_wi", [True, False])
def test_versioned_adoption_checks_update_between_commit_and_push(
    flow: _Flow, monkeypatch: pytest.MonkeyPatch, same_wi: bool
) -> None:
    name = _add_awi(flow, "first")
    update = name if same_wi else _add_awi(flow, "second")
    flow.ok("wi", "start-processing", name, "--target-repo", str(flow.repo))
    captured = json.loads(flow.ok("wi", "show", name, "--with-revision"))
    other = _other_notes(flow)
    run = sync.run_git
    updated = False

    def interleave(args: list[str], cwd: pathlib.Path, *, forward_error_output: bool = True) -> None:
        nonlocal updated
        if args == ["push"] and cwd == flow.notes and not forward_error_output and not updated:
            entry = next(flow.notes.glob(f"20??/??/{name}"))
            if "state: adopted" in entry.read_text():
                _push_wi_update(other, update)
                updated = True
        run(args, cwd, forward_error_output=forward_error_output)

    with monkeypatch.context() as racing:
        racing.setattr(sync, "run_git", interleave)
        code, _, err = flow.atk("wi", "adopt", name, "--expect-revision", captured["revision"], "--target-repo", str(flow.repo))
    assert updated
    if same_wi:
        assert code != 0 and "着手後に更新された" in err
    else:
        assert code == 0, err
    current = json.loads(flow.ok("wi", "show", update, "--with-revision"))
    assert "別の環境からの追記。" in current["body"]
    assert _state(flow, name) == ("processing" if same_wi else "adopted")
