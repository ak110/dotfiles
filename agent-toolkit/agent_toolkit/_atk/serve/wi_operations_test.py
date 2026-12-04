"""`Operations`の確認状態の同期失敗で返す案内文のテスト。"""

import datetime
import json
import pathlib
import subprocess

import pytest

from agent_toolkit import atk
from agent_toolkit._atk import config
from agent_toolkit._atk.config_repositories import BranchSettings
from agent_toolkit._atk.serve import wi_operations
from agent_toolkit._atk.wi import add, branches, entries, frontmatter, listing, readiness, sync
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.wi_entry_files import write_awi, write_uwi


def test_uwi_dependency_blocked_refreshes_without_changing_awi(tmp_path: pathlib.Path) -> None:
    write_uwi(tmp_path, "answer.md")
    path = write_awi(tmp_path, "awi.md", depends_on=("answer.md", "ordinary.md"))
    write_awi(tmp_path, "ordinary.md")
    write_awi(tmp_path, "held.md", state="hold")
    original = path.read_bytes()
    operations = wi_operations.Operations(tmp_path)
    filters = {"type": "all", "status": "active"}

    before, _warnings = operations.entries_with_warnings(filters)
    assert {item["filename"]: item["blocked"] for item in before} == {
        "answer.md": False,
        "awi.md": True,
        "held.md": False,
        "ordinary.md": False,
    }
    assert {item["filename"]: item["state"] for item in before}["awi.md"] == "inbox"

    write_uwi(tmp_path, "answer.md", answer="回答済み")
    after, _warnings = operations.entries_with_warnings(filters)
    assert not any(item["waiting_for_answer"] for item in after)
    assert next(item for item in after if item["filename"] == "awi.md")["blocked"] is True
    assert path.read_bytes() == original


@pytest.mark.parametrize("legacy", [False, True])
def test_uwi_dependency_blocked_supports_legacy(tmp_path: pathlib.Path, legacy: bool) -> None:
    write_uwi(tmp_path, "answer.md")
    if legacy:
        write_awi(
            tmp_path,
            "awi.md",
            legacy_dependency="    kind: external-user\n    condition: 回答後\n    uwi_filename: answer.md",
        )
    else:
        write_awi(tmp_path, "awi.md", depends_on=("answer.md",))
    rows, _warnings = wi_operations.Operations(tmp_path).entries_with_warnings({"type": "awi", "status": "active"})
    assert [(item["filename"], item["blocked"]) for item in rows] == [("awi.md", True)]
    assert rows[0]["waiting_for_answer"] is True


def test_web_and_cli_agree_on_readiness_from_one_index(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = "github.com/example/repo"
    write_awi(tmp_path, "wait-awi.md", depends_on=("prerequisite.md",))
    write_awi(tmp_path, "wait-uwi.md", depends_on=("question.md",))
    write_awi(tmp_path, "completed-dependency.md", depends_on=("completed.md",))
    write_awi(tmp_path, "plain.md")
    write_awi(tmp_path, "prerequisite.md")
    write_awi(tmp_path, "completed.md", state="adopted")
    write_awi(tmp_path, "outside.md", target_repo="github.com/example/other")
    write_uwi(tmp_path, "question.md")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(tmp_path))
    monkeypatch.setattr(branches, "registry", lambda: {repo: BranchSettings(("develop",), "develop", {})})
    operations = wi_operations.Operations(tmp_path)
    mark_changed = operations.track_index_changes()
    filters = {"type": "awi", "status": "inbox", "target_repo": repo, "target_branch": "develop"}

    def web_rows() -> dict[str, dict[str, object]]:
        with monkeypatch.context() as context:
            context.setattr(subprocess, "run", _unexpected_subprocess)
            context.setattr(listing.background_sync, "prepare_read", _unexpected_subprocess)
            rows, warnings = operations.entries_with_warnings(filters)
        assert not warnings
        return {str(row["filename"]): row for row in rows}

    def compare(rows: dict[str, dict[str, object]]) -> None:
        with pytest.raises(SystemExit) as result:
            atk.main(
                [
                    "wi",
                    "list",
                    "--jsonl",
                    "--skip-pull",
                    "--type=awi",
                    "--status=inbox",
                    f"--target-repo={repo}",
                    "--target-branch=develop",
                ],
                home=tmp_path,
            )
        assert result.value.code == 0
        cli = {row["filename"]: row for line in capsys.readouterr().out.splitlines() if (row := json.loads(line))}
        assert {name: (row["ready"], row["blocked_reason"]) for name, row in rows.items()} == {
            name: (row["ready"], row["blocked_reason"]) for name, row in cli.items()
        }

    before = web_rows()
    compare(before)
    assert {name for name, row in before.items() if row["ready"]} == {"completed-dependency.md", "plain.md", "prerequisite.md"}
    assert before["wait-awi.md"]["waiting_for_answer"] is False
    assert before["wait-uwi.md"]["waiting_for_answer"] is True
    write_awi(tmp_path, "prerequisite.md", state="adopted")
    write_uwi(tmp_path, "question.md", state="adopted", answer="回答済み")
    mark_changed()
    after = web_rows()
    compare(after)
    assert set(after) == {"completed-dependency.md", "plain.md", "wait-awi.md", "wait-uwi.md"}
    assert all(row["ready"] and not row["blocked"] and not row["waiting_for_answer"] for row in after.values())


@pytest.mark.parametrize("registry_readable", [True, False])
def test_web_and_cli_keep_dependency_reasons_when_branch_cannot_be_confirmed(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    registry_readable: bool,
) -> None:
    repo = "github.com/example/repo"
    write_awi(tmp_path, "prerequisite.md")
    write_uwi(tmp_path, "question.md")
    dependencies = {
        "explicit-only.md": (),
        "wait-awi.md": ("prerequisite.md",),
        "wait-uwi.md": ("question.md",),
        "wait-explicit.md": ("explicit-only.md",),
        "missing.md": ("unknown.md",),
    }
    for filename, targets in dependencies.items():
        path = write_awi(tmp_path, filename, depends_on=targets)
        body = path.read_text(encoding="utf-8").replace("type: awi\n", "type: awi\ntarget_branch: work\n", 1)
        path.write_text(body, encoding="utf-8")

    def branch_settings() -> dict[str, BranchSettings]:
        if not registry_readable:
            raise ValueError("invalid registry")
        return {}

    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(tmp_path))
    monkeypatch.setattr(config, "repository_branch_settings", branch_settings)
    web, _warnings = wi_operations.Operations(tmp_path).entries_with_warnings({"type": "awi", "status": "inbox"})
    with pytest.raises(SystemExit) as result:
        atk.main(["wi", "list", "--jsonl", "--skip-pull", f"--target-repo={repo}"], home=tmp_path)
    assert result.value.code == 0
    cli = {row["filename"]: row for line in capsys.readouterr().out.splitlines() if (row := json.loads(line))}
    reasons = {
        "explicit-only.md": None,
        "wait-awi.md": "dependency-unmet-internal",
        "wait-uwi.md": "dependency-unmet-external",
        "wait-explicit.md": "dependency-unmet-external",
        "missing.md": "missing-dependency",
    }
    assert {name: cli[name]["blocked_reason"] for name in reasons} == reasons
    assert {row["filename"]: row["blocked_reason"] for row in web if row["filename"] in reasons} == reasons
    assert all(not cli[name]["ready"] for name in reasons)
    assert {row["filename"] for row in web if row["blocked"] and not row["ready"]} == set(reasons)
    assert {row["filename"] for row in web if row["waiting_for_answer"]} == {"wait-uwi.md"}
    snapshot = tuple(entries.iter_entries(tmp_path, ("inbox",), repo))
    result = readiness.calculate_readiness(tmp_path, repo, snapshot=snapshot, branch_settings=branches.registry())
    assert {record[0].name for record in listing.selection_candidates(snapshot, result)} == {"prerequisite.md"}


def _unexpected_subprocess(*args: object, **kwargs: object) -> None:
    pytest.fail(f"Web一覧がプロセスや同期を起動した: {args!r} {kwargs!r}")


def test_readiness_resolves_legacy_repositories_only_for_comparisons(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = "github.com/example/repo"
    first = tmp_path / "first-legacy-repo"
    second = tmp_path / "second-legacy-repo"
    first.mkdir()
    second.mkdir()
    write_awi(tmp_path, "legacy-a.md", target_repo=str(first))
    write_awi(tmp_path, "legacy-b.md", target_repo=str(first))
    write_awi(tmp_path, "legacy-other.md", target_repo=str(second), depends_on=("legacy-a.md",))
    resolved: list[str] = []

    def resolve(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        assert cmd[3:] == ["remote", "get-url", "origin"]
        resolved.append(cmd[2])
        return subprocess.CompletedProcess(cmd, 0, stdout=f"https://{repo}.git\n")

    monkeypatch.setattr(subprocess, "run", resolve)
    operations = wi_operations.Operations(tmp_path)
    rows, warnings = operations.entries_with_warnings({})
    assert not warnings
    assert {item["filename"] for item in rows if item["ready"]} == {"legacy-a.md", "legacy-b.md"}
    assert not resolved
    for value in (repo, str(first)):
        rows, warnings = operations.entries_with_warnings({"target_repo": value})
        assert not warnings
        assert len(rows) == 3
        assert sorted(resolved) == sorted(map(str, (first, second)))
        resolved.clear()

    write_awi(tmp_path, "delivered.md", state="adopted", target_repo=str(first))
    write_awi(
        tmp_path,
        "after-delivery.md",
        target_repo=str(second),
        legacy_dependency=(
            f"    kind: external-repo-entry\n    filenames: [delivered.md]\n    target_repo: {json.dumps(str(first))}"
        ),
    )
    rows, warnings = operations.entries_with_warnings({})
    assert not warnings
    assert any(item["filename"] == "after-delivery.md" and item["ready"] for item in rows)
    assert resolved == [str(first)]


@pytest.mark.parametrize("has_short_name", [False, True])
def test_non_string_targets_do_not_break_display_name_resolution(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, has_short_name: bool
) -> None:
    repo = "github.com/example/project"
    normal = write_awi(tmp_path, "normal.md", target_repo=f"https://{repo}.git")
    original = normal.read_text(encoding="utf-8")
    bodies = ("[legacy, malformed]", "{invalid: value}", "123", "null")
    for index, literal in enumerate(bodies):
        entry = write_awi(tmp_path, f"legacy-{index}.md")
        entry.write_text(original.replace(f"https://{repo}.git", literal), encoding="utf-8")
    monkeypatch.setattr(wi_operations.Operations, "repository_short_names", lambda _: {repo: "作業"} if has_short_name else {})
    operations = wi_operations.Operations(tmp_path)
    records, warnings = operations.entries_with_warnings({"status": "active"})
    assert not warnings
    assert {item["filename"] for item in records} == {"normal.md", *(f"legacy-{i}.md" for i in range(len(bodies)))}
    named = {item["filename"]: item["target_repo_name"] for item in records if "target_repo_name" in item}
    assert named == ({"normal.md": "作業"} if has_short_name else {})
    assert normal.read_text(encoding="utf-8") == original


def test_legacy_confirmation_is_preserved_without_a_special_operation(tmp_path: pathlib.Path) -> None:
    path = write_awi(tmp_path, "legacy.md")
    content = path.read_text(encoding="utf-8").replace("type: awi\n", "type: awi\nconfirmation: required\n")
    path.write_text(content, encoding="utf-8")
    operations = wi_operations.Operations(tmp_path)
    rows, warnings = operations.entries_with_warnings({"type": "awi", "status": "active"})
    assert not warnings
    assert "confirmation" not in rows[0]
    assert path.read_text(encoding="utf-8") == content
    assert not hasattr(operations, "set_confirmation")


def test_web_add_preserves_literal_cli_draft_reference(tmp_path: pathlib.Path) -> None:
    git_repository.init_repository(tmp_path)
    literal = "説明の例: {{key:EXAMPLE}}"
    (name,) = wi_operations.Operations(tmp_path).add(
        [f"# 原稿キーの使い方\n\n{literal}"], entry_type="awi", target_repo="github.com/example/repo"
    )
    assert literal in entries.entry_path(tmp_path, name).read_text(encoding="utf-8")


def test_web_add_preserves_legacy_proposal_deduplication(tmp_path: pathlib.Path) -> None:
    git_repository.init_repository(tmp_path)
    operations = wi_operations.Operations(tmp_path)
    metadata = "---\nproposal_id: project/P1\n---\n\n"
    (name,) = operations.add([metadata + "# 最初の提案\n\n最初の本文"], entry_type="awi", target_repo="github.com/example/repo")
    assert not operations.add([metadata + "# 別の本文を同じIDで再送"], entry_type="awi", target_repo="github.com/example/repo")
    assert [path.name for path in entries.iter_entry_paths(tmp_path)] == [name]
    assert "最初の本文" in entries.entry_path(tmp_path, name).read_text(encoding="utf-8")


@pytest.mark.usefixtures("leaf_git_commands")
@pytest.mark.cpu_limit(
    1.0,
    reason=("実Gitの状態・履歴を使う結合境界。修正前Linux4並列全件計測の所有CPU最大0.361秒。"),
)
@pytest.mark.parametrize("operation", ["add", "batch", "edit", "answer", "important", "transition"])
@pytest.mark.parametrize("commit_fails", [False, True])
def test_storage_saves_locally_and_preserves_commit_failure(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
    commit_fails: bool,
) -> None:
    """画面の各保存操作はremoteへ接続せず、commit失敗でも書込済み内容を保持する。"""
    notes = git_repository.init_repository(tmp_path / "notes", commit_message="初期状態")
    filename = add.add_entries(
        notes,
        messages=["質問しますか？" if operation == "answer" else "元の要求"],
        target_repo="github.com/example/repo",
        source=None,
        now=datetime.datetime(2026, 11, 8, 12),
        entry_type="uwi" if operation == "answer" else "awi",
        question_type="yes-no" if operation == "answer" else None,
    )[0]
    path = entries.entry_path(notes, filename)
    original = path.read_text(encoding="utf-8")
    before_commit = git_repository.git_output(notes, "rev-parse", "HEAD")
    operations = wi_operations.Operations(notes)

    def unexpected_sync(*_args: object, **_kwargs: object) -> None:
        pytest.fail("画面の保存はremote同期を行わない")

    def fail_commit(*_args: object, **_kwargs: object) -> None:
        raise subprocess.CalledProcessError(1, ["git", "commit"])

    monkeypatch.setattr(sync, "pull", unexpected_sync)
    monkeypatch.setattr(sync, "push_pending_commits", unexpected_sync)
    if commit_fails:
        monkeypatch.setattr(sync, "commit_and_push", fail_commit)

    def save() -> None:
        if operation == "add":
            operations.add(["追加した要求"], entry_type="awi", target_repo="github.com/example/repo")
        elif operation == "batch":
            operations.add_batch(f"### imported.md\n{original}")
        elif operation == "edit":
            operations.edit("inbox", filename, original.replace("元の要求", "更新した要求"), original)
        elif operation == "answer":
            operations.answer_uwi(filename, "はい", original)
        elif operation == "important":
            operations.important(filename, True, original)
        else:
            operations.transition("hold", [filename])

    if commit_fails:
        with pytest.raises(subprocess.CalledProcessError):
            save()
        assert git_repository.git_output(notes, "rev-parse", "HEAD") == before_commit
        assert git_repository.git_output(notes, "status", "--porcelain")
    else:
        save()
        assert git_repository.git_output(notes, "rev-parse", "HEAD") != before_commit
        assert not git_repository.git_output(notes, "status", "--porcelain")
    saved = path.read_text(encoding="utf-8")
    if operation == "add":
        assert any("追加した要求" in entry.read_text(encoding="utf-8") for entry in notes.rglob("*.md"))
    elif operation == "batch":
        assert entries.entry_path(notes, "imported.md").read_text(encoding="utf-8") == original
    elif operation == "edit":
        assert "更新した要求" in saved
    elif operation == "answer":
        assert saved.endswith("\nはい\n")
    elif operation == "important":
        parsed = frontmatter.parse_frontmatter(saved)
        assert parsed is not None and parsed[0]["important"] is True
    else:
        assert entries.entry_state_of(path) == "hold"


def test_importance_no_change_and_conflict_preserve_saved_entry(tmp_path: pathlib.Path) -> None:
    """重要フラグの無変更と競合は本文とcommitを更新しない。"""
    notes = git_repository.init_repository(tmp_path / "notes", commit_message="初期状態")
    path = write_awi(notes, "entry.md")
    git_repository.commit_all(notes, "要求を保存")
    original = path.read_text(encoding="utf-8")
    operations = wi_operations.Operations(notes)
    before = git_repository.git_output(notes, "rev-parse", "HEAD")
    assert not operations.important(path.name, False, original)
    with pytest.raises(RuntimeError, match="他プロセス"):
        operations.important(path.name, True, original + "別の内容")
    assert path.read_text(encoding="utf-8") == original
    assert git_repository.git_output(notes, "rev-parse", "HEAD") == before
