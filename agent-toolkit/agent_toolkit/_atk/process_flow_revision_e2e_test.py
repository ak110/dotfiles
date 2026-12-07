"""WIの更新版の照合（割当・採否・統合）を、公開CLIだけでつないで通す。

準備と操作は`agent_toolkit/_testing/process_flow_support.py`を`process_flow_e2e_test.py`と共有する。
pyfltr: allow-comment
"""

from __future__ import annotations

import json
import pathlib
import types

import pytest
import yaml

from agent_toolkit._atk import git_sync, lane_integration, lane_integration_input, output_file
from agent_toolkit._atk.wi import sync
from agent_toolkit._git import command as git_command
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.git_sync_support import reject_pushes
from agent_toolkit._testing.process_flow_support import _add_awi as _add_awi
from agent_toolkit._testing.process_flow_support import _adopt as _adopt
from agent_toolkit._testing.process_flow_support import _create_lane as _create_lane
from agent_toolkit._testing.process_flow_support import _Flow as _Flow
from agent_toolkit._testing.process_flow_support import _flow as _flow
from agent_toolkit._testing.process_flow_support import _generate as _generate
from agent_toolkit._testing.process_flow_support import _implement as _implement
from agent_toolkit._testing.process_flow_support import _integrate as _integrate
from agent_toolkit._testing.process_flow_support import _manifest as _manifest
from agent_toolkit._testing.process_flow_support import _merge as _merge
from agent_toolkit._testing.process_flow_support import _other_notes as _other_notes
from agent_toolkit._testing.process_flow_support import _push_wi_update as _push_wi_update
from agent_toolkit._testing.process_flow_support import _state as _state

# 実Gitとprivate-notesの送信、統合の子プロセスを段ごとに動かすため、既定の10秒では-n 2の並列で足りない。  pyfltr: allow-comment
pytestmark = pytest.mark.timeout(120)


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


@pytest.mark.parametrize("peer_change", ["none", "other-file", "same-wi"])
def test_state_transition_with_expected_revision_resends_after_temporary_rejection(
    flow: _Flow, monkeypatch: pytest.MonkeyPatch, peer_change: str
) -> None:
    name = _add_awi(flow, "retry")
    flow.ok("wi", "commit")
    revision = json.loads(flow.ok("wi", "show", name, "--with-revision"))["revision"]
    remote = flow.tmp / "notes-remote.git"
    advanced = None
    if peer_change != "none":
        other = _other_notes(flow)
        changed = next(other.glob(f"20??/??/{name}")) if peer_change == "same-wi" else other / "unrelated.md"
        changed.write_text(
            changed.read_text(encoding="utf-8") + "\n別の環境からの追記。\n" if changed.exists() else "別の主体\n",
            encoding="utf-8",
        )
        advanced = git_repository.commit_all(other, "別の主体の更新")
        git_repository.run_git(other, "push", "--quiet", "origin", "HEAD:refs/heads/peer")
    rejections = reject_pushes(remote, "incorrect old value provided", advance_to=advanced)
    waits: list[float] = []
    monkeypatch.setattr(git_sync, "time", types.SimpleNamespace(sleep=waits.append), raising=False)
    before = git_repository.git_output(flow.notes, "rev-parse", "HEAD")

    code, _out, err = flow.atk(
        "wi", "reject", name, "--expect-revision", revision, "--target-repo", str(flow.repo), "--note=再送の確認"
    )

    assert waits == ([] if advanced else [2.0]), (err, rejections.read_text(encoding="utf-8"))
    if peer_change == "same-wi":
        assert code != 0 and "着手後に更新された" in err
        assert rejections.read_text(encoding="utf-8").split() == ["rejected"]
        assert git_repository.git_output(flow.notes, "rev-parse", "HEAD") == before
        assert git_repository.git_output(remote, "rev-parse", "main") == advanced
    else:
        assert code == 0, err
        assert rejections.read_text(encoding="utf-8").split() == ["rejected", "accepted"]
        assert "[rejected]" in flow.ok("wi", "show", name)
        flow.assert_notes_synced()


def test_lease_renewal_does_not_change_compared_requirement(flow: _Flow) -> None:
    """リースの延長と値を変えない表記の書き戻しだけのcommitは照合を通し、本文や他の値の変更では止める。pyfltr: allow-comment"""
    name = _add_awi(flow, "lease")
    flow.ok("wi", "commit")
    flow.ok("wi", "start-processing", name, "--target-repo", str(flow.repo))
    other = _other_notes(flow)
    path = next(other.glob(f"20??/??/{name}"))
    path.write_text(path.read_text().replace("state: processing\n", "state: processing\ndetailed: true\n", 1), encoding="utf-8")
    git_repository.run_git(other, "commit", "-am", "詳細化")
    git_repository.run_git(other, "push")
    revision = json.loads(flow.ok("wi", "show", name, "--revision-only"))["revision"]

    def push(change: str, message: str) -> None:
        git_repository.run_git(other, "pull", "--rebase")
        text = path.read_text()
        if change == "lease":
            assert "  expires:" in text and "detailed: true" in text
            text = text.replace("detailed: true", "detailed: 'true'", 1)
            text = "\n".join(
                "  expires: '2099-01-01T00:00:00+00:00'" if line.startswith("  expires:") else line for line in text.split("\n")
            )
        else:
            text += "\n着手後の要求の変更。\n"
        path.write_text(text, encoding="utf-8")
        git_repository.run_git(other, "commit", "-am", message)
        git_repository.run_git(other, "push")

    push("lease", "リースの延長")
    current = json.loads(flow.ok("wi", "show", name, "--revision-only"))["revision"]
    assert current != revision
    assert json.loads(flow.ok("wi", "show", name, "--revision-only", "--expect-revision", revision))["revision"] == current
    assert json.loads(flow.ok("wi", "show", "--expect-revisions", json.dumps({name: revision}))) == {
        "revisions": {name: revision}
    }
    push("body", "本文の変更")
    code, _, err = flow.atk("wi", "show", name, "--revision-only", "--expect-revision", revision)
    assert code != 0 and "着手後にWIが更新された" in err
    code, _, err = flow.atk("wi", "show", "--expect-revisions", json.dumps({name: revision}))
    assert code != 0 and "着手後にWIが更新された" in err
    code, _, err = flow.atk("wi", "adopt", name, "--expect-revision", revision, "--target-repo", str(flow.repo))
    assert code != 0 and "着手後に更新された" in err
