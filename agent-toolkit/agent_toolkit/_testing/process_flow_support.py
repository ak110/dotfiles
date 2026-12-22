"""選定からレーンの統合・採否までを公開CLIでつなぐ通し試験の共通の準備と操作。  pyfltr: allow-comment"""

from __future__ import annotations

import dataclasses
import io
import json
import pathlib
import re
import shlex
import sys
from collections.abc import Callable
from typing import Any

import pytest
import yaml

from agent_toolkit import atk
from agent_toolkit._atk import lane_integration_steps, lane_records
from agent_toolkit._atk.wi import frontmatter
from agent_toolkit._plan import locations
from agent_toolkit._testing import git_repository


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
    marker, without = ("--snapshot-output", None) if initial else ("--selection-candidates --target-repo", "--snapshot-output")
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

    `limit`では、巡回のオーケストレーターが明示したWIだけを足す起動と同じく、追加するWIを`--wi`で限定する。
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


def _adopt(
    flow: _Flow, wi: str, commit: str, atk_argv: list[str] | None = None, *, legacy_revision: str | None = None
) -> list[str]:
    """採否のargvを作る。`legacy_revision`は撤去した版の照合を付ける旧い手順のargvを再現する。  pyfltr: allow-comment"""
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
    arguments.extend(["--skip-push"] if legacy_revision is None else ["--expect-revision", legacy_revision])
    return [*atk_argv, *arguments] if atk_argv is not None else lane_integration_steps.atk_script(*arguments)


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
        "--run-verification",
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


def _one_lane(flow: _Flow) -> tuple[str, pathlib.Path, dict[str, Any], str]:
    """lane-01に1件を割り当て、実装とレビューを済ませた状態を公開操作で作る。  pyfltr: allow-comment"""
    first = _add_awi(flow, "first")
    selection, _ = _generate(flow, {first: "lane-01"})
    record = _create_lane(flow, selection, "lane-01")
    head = _implement(flow, record, first)
    _review(flow, record, first)
    return first, selection, record, head


def _advance_target(flow: _Flow) -> None:
    (flow.repo / "README.md").write_text("先行統合\n", encoding="utf-8")
    git_repository.commit_all(flow.repo, "他レーンの先行統合")


def _other_notes(flow: _Flow) -> pathlib.Path:
    other = flow.tmp / "second-host"
    git_repository.run_git(flow.tmp, "clone", str(flow.tmp / "notes-remote.git"), str(other))
    git_repository.run_git(other, "config", "user.email", "test@example.test")
    git_repository.run_git(other, "config", "user.name", "Test")
    return other


def _claim(data: dict[str, Any], body: str) -> str:
    """別の場所のprocess-loopが着手した状態にする。  pyfltr: allow-comment"""
    data["state"] = "processing"
    data["owner"] = {
        "id": "remote",
        "host": "another-host",
        "user": "another",
        "system": "Linux",
        "kind": "process_loop",
        "session": "remote",
        "acquired": "2026-12-22T01:00:00+00:00",
    }
    return body


def _edit_elsewhere(flow: _Flow, name: str, edit: Callable[[dict[str, Any], str], str]) -> None:
    """別の場所のcloneでWIを書き換えて送り、手元へ取り込む。  pyfltr: allow-comment"""
    other = flow.tmp / "second-host"
    if not other.exists():
        _other_notes(flow)
    git_repository.run_git(other, "pull", "--quiet")
    path = next(other.glob(f"20??/??/{name}"))
    parsed = frontmatter.parse_frontmatter(path.read_text(encoding="utf-8"))
    assert parsed is not None
    data, body = parsed
    body = edit(data, body)
    path.write_text(frontmatter.serialize_frontmatter(data, body), encoding="utf-8")
    git_repository.commit_all(other, "chore: 別の場所の更新")
    git_repository.run_git(other, "push", "--quiet")
    flow.ok("wi", "pull")


def _push_wi_update(other: pathlib.Path, name: str) -> None:
    changed = next(other.glob(f"20??/??/{name}"))
    changed.write_text(changed.read_text() + "\n別の環境からの追記。\n", encoding="utf-8")
    git_repository.run_git(other, "add", ".")
    git_repository.run_git(other, "commit", "-m", "着手後の更新")
    git_repository.run_git(other, "push")
