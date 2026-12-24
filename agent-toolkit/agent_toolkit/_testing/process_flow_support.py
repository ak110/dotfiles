"""選定からレーンの統合・採否までを公開CLIでつなぐ通し試験の共通の準備と操作。  pyfltr: allow-comment"""

from __future__ import annotations

import contextlib
import dataclasses
import io
import json
import pathlib
import re
import shlex
import sys
from collections.abc import Callable, Generator
from typing import Any

import pytest

from agent_toolkit import atk
from agent_toolkit._atk import lane_records, lane_treatments
from agent_toolkit._atk.wi import frontmatter, uwi_thread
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


def _answered_uwi(flow: _Flow, answer: str) -> str:
    """ユーザーが答えた質問を、保存先に置く。  pyfltr: allow-comment"""
    name = "20261220-000000-001.md"
    question = uwi_thread.QuestionInput("どちらにしますか？", (uwi_thread.Choice("A"), uwi_thread.Choice("B")), None, None)
    thread = uwi_thread.new_question_thread(question)
    data = {"state": "inbox", "type": "uwi", "target_repo": "github.com/test/repo", "question_type": "choice"}
    path = flow.notes / "2026" / "12" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    body = dataclasses.replace(thread, posts=(*thread.posts, uwi_thread.user_post(answer))).render()
    path.write_text(frontmatter.serialize_frontmatter(data, body), encoding="utf-8")
    git_repository.commit_all(flow.notes, "chore: 回答済みの質問")
    git_repository.run_git(flow.notes, "push", "--quiet")
    return name


def _answer_options(stderr: str, reflected: str) -> list[str]:
    """拒否が示した再実行の形から、担当が1行を書き足した指定を返す。  pyfltr: allow-comment"""
    lines = [line for line in stderr.splitlines() if "atk lane submit --answer-dispositions" in line]
    assert len(lines) == 1, stderr
    options = shlex.split(lines[0][lines[0].index("atk lane submit") :])[3:]
    return [value.replace("<反映箇所と判断の1行>", reflected) for value in options]


def _help_lines(flow: _Flow, *command: str) -> list[str]:
    code, out, err = flow.atk(*command, "--help")
    assert code == 0, err
    return [line.strip() for line in out.splitlines() if line.startswith("  ")]


def _fill(text: str, values: dict[str, str]) -> str:
    return re.sub(r"<[^<>]+>", lambda placeholder: values[placeholder[0]], text)


def _help_example(
    flow: _Flow, command: tuple[str, ...], values: dict[str, str], *, marker: str
) -> tuple[list[str], str | None]:
    """`--help`の実行例を実値で埋めたargvと標準入力を返し、例と実装のずれを実行で検出する。  pyfltr: allow-comment"""
    lines = [line for line in _help_lines(flow, *command) if line.startswith("atk ") and marker in line]
    assert len(lines) == 1, lines
    tokens = [_fill(token, values) if token != "<" else token for token in shlex.split(lines[0])[1:]]
    if "<" not in tokens:
        return tokens, None
    index = tokens.index("<")
    return tokens[:index], pathlib.Path(tokens[index + 1]).read_text(encoding="utf-8")


def _candidates(flow: _Flow, name: str, *, initial: bool = True) -> pathlib.Path:
    path = flow.tmp / f"{name}.jsonl"
    values = {"<対象の作業ツリー>": str(flow.repo)}
    argv, _ = _help_example(flow, ("wi", "list"), values, marker="--selection-candidates")
    if initial:
        argv += ["--snapshot-output", str(flow.tmp / f"{name}-start-set.json")]
    path.write_text(flow.ok(*argv), encoding="utf-8")
    return path


def _stem(flow: _Flow, wi: str) -> str:
    return flow.titles[wi]


def _create_lane(flow: _Flow, lane: str, *wis: str) -> dict[str, Any]:
    """レーンの割当を`wis`の全件にする。既にあるレーンでは、足りないWIを足し、並べなかったWIを外す。  pyfltr: allow-comment"""
    names = [argument for wi in wis for argument in ("--wi", wi)]
    out = flow.ok("lane", "create", "--repo", str(flow.repo), "--base-branch", "main", "--lane", lane, *names)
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
    issue.write_text("値の名前が要求と合わない\n検収: 名前を確かめる", encoding="utf-8")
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
        "名前を要求どおりに直した\n違反を確認した規定: 完成条件の名前\n"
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


def _integrate(
    flow: _Flow, record: dict[str, Any], head: str, *options: str, check: list[str] | None = None, settle: bool = True
) -> tuple[int, dict[str, Any], str]:
    """`options`でWIの扱いなどを渡して統合する。`check`は検証のコマンドで、省くと必ず成功する。  pyfltr: allow-comment"""
    if settle:
        flow.assert_notes_synced()
    code, out, err = flow.atk(
        "lane",
        "submit",
        "--lane",
        record["lane"],
        "--reviewed-head",
        head,
        "--run-verification",
        shlex.join(check or [sys.executable, "-c", "pass"]),
        *options,
    )
    result = json.loads(out) if out.strip() else {}
    if code == 0:
        flow.ok("wi", "commit")
        flow.assert_notes_synced()
        if "report" in result:
            # 応答にない統合の途中経過も試すため、登録に残る状態を合わせて返す。  pyfltr: allow-comment
            result |= json.loads(pathlib.Path(record["record_path"]).read_text(encoding="utf-8"))["integration"]
    return code, result, err


def _ready(flow: _Flow) -> set[str]:
    """選定が始められるWIの名前を返す。  pyfltr: allow-comment"""
    out = flow.ok("wi", "list", "--target-repo", str(flow.repo), "--state=processable", "--selection-candidates")
    rows = [json.loads(line) for line in out.splitlines() if line.startswith("{")]
    return {row["filename"] for row in rows if row.get("ready")}


@contextlib.contextmanager
def _finalization_stopped(monkeypatch: pytest.MonkeyPatch, wi: str) -> Generator[None]:
    """`wi`の状態を変える操作だけを失敗させ、Git統合の後の途中停止を作る。  pyfltr: allow-comment"""
    build = lane_treatments.commands

    def failing(row: lane_treatments.Row, directory: pathlib.Path, note: str) -> list[list[str]]:
        return [[sys.executable, "-c", "raise SystemExit(3)"]] if row["name"] == wi else build(row, directory, note)

    with monkeypatch.context() as patch:
        patch.setattr(lane_treatments, "commands", failing)
        yield


def _state(flow: _Flow, wi: str) -> str:
    out = flow.ok("wi", "show", wi, "--skip-pull")
    match = re.search(r"^state: (\w+)$", out, re.MULTILINE)
    assert match is not None, out
    return match[1]


def _initial_two_lanes(flow: _Flow) -> tuple[str, list[str]]:
    """2レーン分の候補（上限2になる11件）を投入し、lane-01に置く1件とlane-02に置く10件を返す。  pyfltr: allow-comment"""
    return _add_awi(flow, "first"), [_add_awi(flow, f"other{index:02}") for index in range(10)]


def _one_lane(flow: _Flow) -> tuple[str, dict[str, Any], str]:
    """lane-01に1件を割り当て、実装とレビューを済ませた状態を公開操作で作る。  pyfltr: allow-comment"""
    first = _add_awi(flow, "first")
    record = _create_lane(flow, "lane-01", first)
    head = _implement(flow, record, first)
    _review(flow, record, first)
    return first, record, head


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


def _edit_elsewhere(flow: _Flow, name: str, edit: Callable[[dict[str, Any], str], str], *, pull: bool = True) -> None:
    """別の場所のcloneでWIを書き換えて送り、`pull`なら手元へ取り込む。  pyfltr: allow-comment"""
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
    if pull:
        flow.ok("wi", "pull")


def _push_wi_update(other: pathlib.Path, name: str) -> None:
    changed = next(other.glob(f"20??/??/{name}"))
    changed.write_text(changed.read_text() + "\n別の環境からの追記。\n", encoding="utf-8")
    git_repository.run_git(other, "add", ".")
    git_repository.run_git(other, "commit", "-m", "着手後の更新")
    git_repository.run_git(other, "push")
