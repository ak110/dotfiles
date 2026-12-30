import datetime
import json
import pathlib
import subprocess

import pytest

from agent_toolkit import atk
from agent_toolkit._atk import config
from agent_toolkit._atk.config_repositories import BranchSettings
from agent_toolkit._atk.loop import queue_progress
from agent_toolkit._atk.serve import wi_operations
from agent_toolkit._atk.wi import (
    add,
    branches,
    entries,
    frontmatter,
    listing,
    listing_candidates,
    readiness,
    sync,
    uwi_thread,
    web_input,
)
from agent_toolkit._atk.wi import constants as wi_constants
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.process_loop_snapshot_support import configure_repository
from agent_toolkit._testing.wi_bodies import question_json
from agent_toolkit._testing.wi_entry_files import entry_path, write_awi, write_uwi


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

    def web_rows() -> dict[str, wi_operations.ListEntry]:
        with monkeypatch.context() as context:
            context.setattr(subprocess, "run", _unexpected_subprocess)
            context.setattr(listing.background_sync, "prepare_read", _unexpected_subprocess)
            rows, warnings = operations.entries_with_warnings(filters)
        assert not warnings
        return {str(row["filename"]): row for row in rows}

    def compare(rows: dict[str, wi_operations.ListEntry]) -> None:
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
    mark_changed(())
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
    snapshot = tuple(entries.iter_entries(tmp_path, ("inbox",), repo, archive_states=()))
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


_APPENDED_LAYOUT = (
    "# 題名\n\n## 反映内容と反映先\n\n変更\n\n## 完成条件\n\n- 条件\n\n"
    "## 処理結果\n\n- 経過\n\n## 原因分析\n\n- 原因: 実装誤り\n\n### ユーザー発言の逐語引用\n\n> {{原文}}\n"
)


@pytest.mark.usefixtures("leaf_git_commands")
@pytest.mark.parametrize(
    "edited_body",
    ["本文だけ直す", "必須節", "H1", "空の節"],
)
def test_web_edit_accepts_any_layout_of_agent_awi(tmp_path: pathlib.Path, edited_body: str) -> None:
    notes = git_repository.init_repository(tmp_path / "notes", commit_message="初期状態")
    path = entries.entry_path(notes, "20261214-151508-001.md")
    path.parent.mkdir(parents=True, exist_ok=True)
    original = (
        "---\ntarget_repo: github.com/example/repo\ntype: awi\nstate: inbox\nsource: intervene\n---\n\n" + _APPENDED_LAYOUT
    )
    path.write_text(original, encoding="utf-8")
    edited = original.replace("変更\n", "変更した本文\n")
    edited = {
        "本文だけ直す": edited,
        "必須節": edited.replace("## 反映内容と反映先\n\n変更した本文\n\n", ""),
        "H1": edited.replace("# 題名\n\n", ""),
        "空の節": edited.replace("- 条件\n\n", ""),
    }[edited_body]
    assert wi_operations.Operations(notes).edit("inbox", path.name, edited, original)
    assert path.read_text(encoding="utf-8") == edited


@pytest.mark.usefixtures("leaf_git_commands")
@pytest.mark.cpu_limit(
    1.0,
    reason=("実Gitの状態・履歴を使う結合境界。修正前Linux4並列全件計測の所有CPU最大0.361秒。"),
)
@pytest.mark.parametrize("operation", ["add", "batch", "edit", "answer", "transition"])
@pytest.mark.parametrize("commit_fails", [False, True])
def test_storage_saves_locally_and_preserves_commit_failure(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
    commit_fails: bool,
) -> None:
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
        pytest.fail("画面の保存はリモート同期を行わない")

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
        last = uwi_thread.parse(uwi_thread.body_of(saved)).posts[-1]
        assert (last.author, last.body) == (uwi_thread.AUTHOR_USER, "はい")
    else:
        assert entries.entry_state_of(path) == "hold"


def test_counts_follow_selection_across_repositories(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = "github.com/example/repo"
    configure_repository(tmp_path.parent / f"{tmp_path.name}-repos", monkeypatch, repo)
    write_awi(tmp_path, "first.md")
    write_awi(tmp_path, "second.md", depends_on=("first.md",))
    write_awi(tmp_path, "outside.md", target_repo="github.com/example/other")
    write_awi(tmp_path, "started.md", state="processing")
    write_uwi(tmp_path, "question.md")
    write_uwi(tmp_path, "answered.md", answer="はい")
    write_awi(tmp_path, "waiting.md", depends_on=("question.md",))
    write_awi(tmp_path, "cool.md", cooldown_until="2099-01-01T00:00:00Z")
    write_awi(tmp_path, "both.md", cooldown_until="2099-01-01T00:00:00Z", depends_on=("question.md",))
    merge = write_awi(tmp_path, "merge.md")
    merge.write_text(merge.read_text(encoding="utf-8").replace("type: awi", "type: awi\nmerge_branch: topic"), encoding="utf-8")
    operations = wi_operations.Operations(tmp_path)
    for target in (None, repo):
        filters = {"type": "all", "status": "active"}
        if target:
            filters["target_repo"] = target
        rows, warnings = operations.entries_with_warnings(filters)
        assert not warnings
        selected = listing_candidates.selection_candidates(
            tuple(entries.iter_entries(tmp_path, ["inbox", "processing"], target, archive_states=())),
            readiness.calculate_readiness(tmp_path, target),
        )
        assert {entry[0].name for entry in selected} == {
            "first.md",
            "second.md",
            "started.md",
            "answered.md",
            "merge.md",
            *([] if target else ["outside.md"]),
        }
        assert queue_progress.state_counts(rows) == {
            "unstarted": 4 if target else 5,
            "waiting": 3,
            "processing": 1,
        }


def test_undecided_awi_is_added_from_the_web_and_moved_to_a_chosen_repository(tmp_path: pathlib.Path) -> None:
    git_repository.init_repository(tmp_path)
    git_repository.commit_all(tmp_path, "empty")
    operations = wi_operations.Operations(tmp_path)
    (name,) = operations.add(["色を直して。並び順も。"], entry_type="awi", target_repo=wi_constants.UNDECIDED_REPO)
    with pytest.raises(web_input.MissingTargetRepoError):
        operations.add(["尋ねる"], entry_type="uwi", target_repo=wi_constants.UNDECIDED_REPO, question_type="yes-no")
    before = operations.detail("inbox", name)["content"]
    changed = before.replace("type: awi\n", "type: awi\ntarget_commit: 0123\n")
    assert operations.edit("inbox", name, changed.replace("type: awi", "type: awi\nsource: user"), before)
    changed = operations.detail("inbox", name)["content"]
    assert "source:" not in changed and "target_commit" in changed
    assert operations.change_settings("inbox", name, {"target_repo": "github.com/example/other"}, changed)
    after = operations.detail("inbox", name)
    assert after["target_repo"] == "github.com/example/other"
    assert "色を直して。並び順も。" in after["content"]
    assert "target_commit" not in after["content"]
    with pytest.raises(RuntimeError, match="他プロセス"):
        operations.change_settings("inbox", name, {"target_repo": "github.com/example/late"}, changed)


def test_priority_web_filter_sort_and_guarded_edit(tmp_path: pathlib.Path) -> None:
    git_repository.init_repository(tmp_path)
    minor = write_awi(tmp_path, "z-minor.md")
    original_minor = minor.read_text(encoding="utf-8")
    minor.write_text(
        original_minor.replace("type: awi\n", "type: awi\nsource: glatasks\nkind: feature\n"),
        encoding="utf-8",
    )
    normal = write_awi(tmp_path, "a-regular.md")
    normal_before = normal.read_bytes()
    original = minor.read_text(encoding="utf-8")
    git_repository.commit_all(tmp_path, "queue")
    operations = wi_operations.Operations(tmp_path)

    assert operations.change_settings("inbox", minor.name, {"priority": "low"}, original)
    marked = minor.read_text(encoding="utf-8")
    with pytest.raises(RuntimeError, match="他プロセス"):
        operations.change_settings("inbox", minor.name, {"priority": "normal"}, original)
    assert minor.read_text(encoding="utf-8") == marked

    rows, _warnings = operations.entries_with_warnings({"status": "active"})
    assert [row["filename"] for row in rows] == [minor.name, normal.name]
    assert "priority" not in rows[1]
    assert rows[0]["priority"] == "low"
    assert rows[0]["ready"] is True
    selected, _warnings = operations.entries_with_warnings({"status": "active", "priority": "low"})
    assert [row["filename"] for row in selected] == [minor.name]
    assert operations.detail("inbox", minor.name)["priority"] == "low"

    assert operations.change_settings("inbox", minor.name, {"priority": "normal"}, marked)
    assert "priority" not in operations.detail("inbox", minor.name)
    selected_after, _warnings = operations.entries_with_warnings({"status": "active", "priority": "low"})
    assert selected_after == []
    assert normal.read_bytes() == normal_before
    assert minor.read_text(encoding="utf-8") == original


def test_confirm_plan_is_toggled_only_on_the_content_the_user_saw(tmp_path: pathlib.Path) -> None:
    git_repository.init_repository(tmp_path)
    path = write_awi(tmp_path, "plan.md")
    git_repository.commit_all(tmp_path, "queue")
    operations = wi_operations.Operations(tmp_path)
    original = path.read_text(encoding="utf-8")

    assert operations.change_settings("inbox", path.name, {"confirm_plan": True}, original)
    marked = operations.detail("inbox", path.name)
    assert marked["confirm_plan"] is True
    with pytest.raises(RuntimeError, match="他プロセス"):
        operations.change_settings("inbox", path.name, {"confirm_plan": False}, original)
    with pytest.raises(web_input.WebInputError):
        operations.change_settings("processing", path.name, {"confirm_plan": False}, marked["content"])
    assert path.read_text(encoding="utf-8") == marked["content"]

    assert operations.change_settings("inbox", path.name, {"priority": "low"}, marked["content"])
    both = operations.detail("inbox", path.name)["content"]
    assert "\nconfirm_plan: true\n" in both
    assert operations.change_settings("inbox", path.name, {"confirm_plan": False, "priority": "normal"}, both)
    assert path.read_text(encoding="utf-8") == original


def test_index_marks_dependent_low_awi_as_startable_together(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    configure_repository(tmp_path.parent / f"{tmp_path.name}-repos", monkeypatch, "github.com/example/repo")
    leaf = write_awi(tmp_path, "leaf.md")
    middle = write_awi(tmp_path, "middle.md", depends_on=("leaf.md",))
    for marked in (leaf, middle):
        text = marked.read_text(encoding="utf-8")
        marked.write_text(text.replace("type: awi\n", "type: awi\npriority: low\n"), encoding="utf-8")
    write_awi(tmp_path, "ordinary.md")
    operations = wi_operations.Operations(tmp_path)
    rows, _warnings = operations.entries_with_warnings({"status": "processable"})
    result = {row["filename"]: row for row in rows}
    assert result["leaf.md"]["ready"] is True
    assert result["middle.md"]["division"] == listing_candidates.TOGETHER
    assert result["middle.md"]["blocked_reason"] == "dependency-unmet-internal"
    assert {name for name, row in result.items() if row["startable_together"]} == {"middle.md"}

    leaf.write_text(leaf.read_text(encoding="utf-8").replace("state: inbox\n", "state: processing\n"), encoding="utf-8")
    rows, _warnings = operations.entries_with_warnings({"status": "processable"})
    assert not any(row["startable_together"] for row in rows)


def test_active_entries_expose_only_actionable_agent_questions(tmp_path):
    question, _, _ = uwi_thread.question_input_from_json(question_json("進めますか？", ("はい", "いいえ")))
    first = uwi_thread.new_question_thread(question)
    answered = first.with_posts(
        [*first.posts, uwi_thread.user_post("はい"), uwi_thread.agent_post("了解", kind=uwi_thread.KIND_REPLY)]
    )
    reask = answered.with_posts([*answered.posts, uwi_thread.question_post(question)])
    approval = uwi_thread.new_report_thread("# 報告: 完了", question=question)
    own = uwi_thread.new_question_thread(question, author=uwi_thread.AUTHOR_USER)
    report = uwi_thread.new_report_thread("# 報告: 完了")
    histories = {"first": first, "answered": answered, "reask": reask, "approval": approval, "own": own, "report": report}
    for name, thread in histories.items():
        meta = {
            "type": "uwi",
            "state": "processing" if name == "reask" else "inbox",
            "question_type": "report" if name in ("approval", "report") else "choice",
        }
        entry_path(tmp_path, name + ".md").write_text(
            frontmatter.serialize_frontmatter(meta, thread.render()), encoding="utf-8"
        )
    broken = "# 問い\n" + uwi_thread.POST_MARKER_PREFIX + "broken -->"
    entry_path(tmp_path, "broken.md").write_text(
        frontmatter.serialize_frontmatter({"type": "uwi", "state": "inbox"}, broken), encoding="utf-8"
    )
    write_uwi(tmp_path, "legacy.md")
    rows, warnings = wi_operations.Operations(tmp_path).entries_with_warnings(
        {"type": "all", "status": "active", "answered": "all"}
    )
    assert not warnings
    entries_by_name = {item["filename"]: item for item in rows}
    assert {name: row.get("notify_posts") for name, row in entries_by_name.items()} == {
        "first.md": [first.posts[0].id],
        "answered.md": [],
        "reask.md": [reask.posts[-1].id],
        "approval.md": [approval.posts[0].id],
        "own.md": [],
        "report.md": [],
        "broken.md": [],
        "legacy.md": None,
    }
    assert entries_by_name["broken.md"]["notice_unreadable"] is True
    assert entries_by_name["answered.md"]["question_posts"] == [first.posts[0].id]
    assert entries_by_name["reask.md"]["question_posts"] == [first.posts[0].id, reask.posts[-1].id]
    assert all(entries_by_name[name + ".md"]["answered"] is False for name in ("approval", "reask", "first", "legacy"))


def test_list_records_unreadable_month_without_hiding_other_months(tmp_path, monkeypatch):
    names = ["20261201-123456-001.md", "20261101-123456-001.md"]
    for name in names:
        write_uwi(tmp_path, name)
    directory = tmp_path / "2026" / "12"
    actual = pathlib.Path.iterdir

    def listing(path):
        if path == directory:
            raise PermissionError(13, "synthetic unreadable month", str(path))
        return actual(path)

    with monkeypatch.context() as context:
        context.setattr(pathlib.Path, "iterdir", listing)
        rows, warnings = wi_operations.Operations(tmp_path).entries_with_warnings({"type": "all", "status": "active"})
    assert [(row["filename"], row["notice_path"]) for row in rows] == [(names[1], "2026/11/" + names[1])]
    assert [warning["unreadable_directory"] for warning in warnings] == ["2026/12"]
    rows, warnings = wi_operations.Operations(tmp_path).entries_with_warnings({"type": "all", "status": "active"})
    assert {row["filename"] for row in rows} == set(names)
    assert warnings == []


@pytest.mark.parametrize("query", ["更新 失敗", "更新\u3000失敗", "\u3000更新　 失敗 "])
def test_search_splits_terms_at_any_space(tmp_path: pathlib.Path, query: str) -> None:
    directory = tmp_path / "2026" / "12"
    directory.mkdir(parents=True)
    for number, title in enumerate(("更新の失敗を直す", "更新を速くする"), start=1):
        (directory / f"20261222-000000-00{number}.md").write_text(
            f"---\nstate: inbox\ntype: awi\ntarget_repo: example/repo\n---\n\n# {title}\n", encoding="utf-8"
        )
    found, warnings = wi_operations.Operations(tmp_path).entries_with_warnings({"status": "all", "q": query})
    assert not warnings
    assert [item["filename"] for item in found] == ["20261222-000000-001.md"]


@pytest.mark.parametrize("closed_at", ["9999-12-31T23:59:59-10:00", "0001-01-01T00:00:00+14:00"])
def test_closing_time_beyond_utc_datetime_range_keeps_destinations_readable(tmp_path: pathlib.Path, closed_at: str) -> None:
    path = write_awi(tmp_path, "closed.md", state="adopted")
    path.write_text(path.read_text(encoding="utf-8") + f"\n## 処理結果\n\n- 処理日時: {closed_at}\n", encoding="utf-8")
    write_awi(tmp_path, "other.md", target_repo="github.com/example/other")
    assert wi_operations.Operations(tmp_path).target_repos() == ["github.com/example/other"]


@pytest.mark.parametrize("until", ["9999-12-31T23:59:59-10:00", "0001-01-01T00:00:00+14:00"])
def test_cooldown_beyond_local_datetime_range_keeps_the_list_readable(tmp_path: pathlib.Path, until: str) -> None:
    write_awi(tmp_path, "forever.md", cooldown_until=until)
    write_awi(tmp_path, "other.md")
    operations = wi_operations.Operations(tmp_path)
    rows, _ = operations.entries_with_warnings({"status": "active"})
    assert {row["filename"]: row["cooldown_until"] for row in rows} == {"forever.md": until, "other.md": None}
    assert len(operations.notification_entries()[0]) == 2
    assert operations.detail("inbox", "forever.md")["cooldown_until"] == until
