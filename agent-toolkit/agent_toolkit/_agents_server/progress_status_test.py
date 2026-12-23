import datetime
import json
import os
import pathlib
import subprocess
import sys

import pytest

from agent_toolkit import atk
from agent_toolkit._agents_server import (
    delegation_ownership,
    progress_evidence,
    progress_evidence_lifecycle,
    progress_findings,
    progress_history,
    progress_status,
    service_transport,
    shared_layout,
)
from agent_toolkit._agents_server.service_generations import GenerationRegistry
from agent_toolkit._atk.config_settings import ConfiguredRepository
from agent_toolkit._atk.loop import lane_presence
from agent_toolkit._atk.wi import lease, listing, listing_candidates
from agent_toolkit._atk.wi.frontmatter import serialize_frontmatter
from agent_toolkit._atk.wi.listing import ProgressWiSnapshot, RepositorySnapshot
from agent_toolkit._atk.wi.readiness import ReadinessResult
from agent_toolkit._common import session_registry, state_paths
from agent_toolkit._testing import git_repository, subprocess_diagnostics
from agent_toolkit._testing.atk_support import _setup_notes, _write_awi_file

pytestmark = pytest.mark.usefixtures("own_process_tree")


def test_priority_publication_matches_current_unit_branch_and_receipt(tmp_path, monkeypatch, capsys):
    repo_id = "github.com/example/dotfiles"
    branch = "develop"
    name = "20261203-000000-001.md"
    lane = "lane-01"
    integrated, first, second, other = ("a" * 40, "b" * 40, "c" * 40, "d" * 40)
    repo = ConfiguredRepository(repo_id, tmp_path, tmp_path / ".git", branch)
    selection = tmp_path / "pick-wi.yaml"
    selection.write_text(
        f"選定:\n- WI: {name}\n  レーン: {lane}\n  先行公開: {{対象: {repo_id}, 系統: {branch}}}\n",
        encoding="utf-8",
    )
    assert progress_evidence.priority_selections(selection) == [(repo_id, branch, name, lane, None, None)]
    monkeypatch.setattr(progress_evidence_lifecycle, "publication_common", lambda _: repo.common_dir)
    monkeypatch.setattr(
        progress_evidence_lifecycle,
        "_published",
        lambda _, before, after: "published" if before == integrated and after in {first, second, other} else "not_covered",
    )
    scope = RepositorySnapshot(repo, (), ReadinessResult(ready=(name,)), tmp_path)
    assigned = progress_evidence.Assignments()
    stage = progress_evidence_lifecycle.priority_publication
    assert stage(scope, assigned, name, lane, branch)[0] == "ready"
    blocked = RepositorySnapshot(repo, (), ReadinessResult(blocked=(name,)), tmp_path)
    assert stage(blocked, assigned, name, lane, branch)[0] == "blocked"
    assigned.integrations[repo.key, name] = integrated, "shared-integration"
    assigned.integration_times[repo.key, name] = 20
    assigned.priority_publication[repo_id, branch, first] = 10, "reflected", str(tmp_path)
    assigned.priority_publication[repo_id, "master", second] = 30, "reflected", str(tmp_path)
    assigned.priority_publication[repo_id, branch, other] = 70, "ci_failed", str(tmp_path)
    assert stage(scope, assigned, name, lane, branch)[0] == "unknown"
    assert stage(scope, assigned, name, lane, branch, expected_head=first)[0] == "unknown"
    assert stage(scope, assigned, name, lane, branch, expected_head=second)[0] == "unknown"

    record = progress_evidence_lifecycle._record_priority_publication
    evidence = f'先行公開の証拠: {{"repository":"{repo_id}","branch":"{branch}","reflection":"verified"}}'
    fields = [f"CIで検証したcommit: {second}", evidence]
    record(assigned, tmp_path, [*fields, "CIの結果: CI修正待ち"], 50, second)
    assert stage(scope, assigned, name, lane, branch, expected_head=second)[0] == "ci_failed"
    record(assigned, tmp_path, [*fields, "CIの結果: CI成功"], 55, second)
    assert stage(scope, assigned, name, lane, branch, expected_head=second)[0] == "awaiting_reflection"
    record(assigned, tmp_path, ["公開完了", *fields, "CIの結果: CI成功"], 60, second)
    assert stage(scope, assigned, name, lane, branch, expected_head=second)[0] == "awaiting_reflection"
    observation = tmp_path / "inspection.md"
    runtime = tmp_path / "runtime.out"
    runtime.write_text(f"稼働版: 2.331.0.42、公開OID: {second}\n", encoding="utf-8")
    host = tmp_path / "host.out"
    host.write_text(f"配布版: 2.331.0.42、公開OID: {second}\n", encoding="utf-8")
    proof = {
        "repository": repo_id,
        "branch": branch,
        "head": second,
        "publications": {branch: {"head": second, "version": "2.331.0.42"}},
        "required_hosts": {"fixture-host": branch},
        "hosts": {"fixture-host": {"branch": branch, "head": second, "record": str(host), "version": "2.331.0.42"}},
        "runtime": {"host": "fixture-host", "branch": branch, "head": second, "record": str(runtime), "version": "2.331.0.42"},
    }
    observation.write_text("先行公開の反映検収: " + json.dumps({**proof, "head": first}), encoding="utf-8")
    assert (
        stage(scope, assigned, name, lane, branch, expected_head=second, reflection_record=(tmp_path, str(observation)))[0]
        == "awaiting_reflection"
    )
    observation.write_text("先行公開の反映検収: " + json.dumps(proof), encoding="utf-8")
    selection.write_text(
        f"選定:\n- WI: {name}\n  レーン: {lane}\n  先行公開: "
        + json.dumps({"対象": repo_id, "系統": branch, "公開OID": second, "反映検収": str(observation)}, ensure_ascii=False),
        encoding="utf-8",
    )
    del assigned.integrations[repo.key, name]
    del assigned.integration_times[repo.key, name]
    assigned.retired_priority_integrations[repo.key, branch, name] = integrated, 20
    monkeypatch.setattr(progress_status, "_coordinator", lambda: ("fixture-coordinator", {}))
    monkeypatch.setattr(progress_evidence, "assignments", lambda *_args, **_kwargs: assigned)
    monkeypatch.setattr(
        progress_status.listing,
        "status_snapshot",
        lambda *_args, **_kwargs: ProgressWiSnapshot(None, (scope,), (repo,)),
    )
    monkeypatch.setattr(progress_status, "_versions", lambda *_args: None)
    monkeypatch.setenv("AI_AGENT", "1")
    with pytest.raises(SystemExit) as result:
        atk.main(["status", "--selection-file", str(selection)], home=tmp_path)
    assert result.value.code == 0
    (row,) = json.loads(capsys.readouterr().out)["priority_publications"]
    assert (row["wi"], row["branch"], row["stage"]) == (name, branch, "reflected")
    release = {"branch": "master", "head": other, "version": "2.331.0"}
    proof["publications"]["master"] = {"head": other, "version": "2.331.0"}
    proof["required_hosts"]["release-host"] = "master"
    release_record = tmp_path / "release-host.out"
    release_record.write_text(f"配布版: 2.331.0、公開OID: {other}\n", encoding="utf-8")
    proof["hosts"]["release-host"] = {**release, "record": str(release_record)}
    runtime.write_text(f"稼働版: 2.331.0、公開OID: {other}\n", encoding="utf-8")
    proof["runtime"] = {**release, "host": "release-host", "record": str(runtime)}
    cases = [
        (proof, "reflected"),
        ({**proof, "head": first}, "awaiting_reflection"),
        (
            {**proof, "publications": {**proof["publications"], branch: {"head": first, "version": "2.331.0.42"}}},
            "awaiting_reflection",
        ),
        ({**proof, "hosts": {"fixture-host": proof["hosts"]["fixture-host"]}}, "awaiting_reflection"),
        ({**proof, "runtime": None}, "awaiting_reflection"),
        ({**proof, "runtime": {**proof["runtime"], "host": "fixture-host"}}, "awaiting_reflection"),
        ({**proof, "runtime": {**proof["runtime"], "version": "2.330.0"}}, "awaiting_reflection"),
    ]
    for key, value in (("branch", branch), ("head", first), ("version", "2.330.0"), ("record", str(tmp_path / "missing"))):
        hosts = {**proof["hosts"], "release-host": {**proof["hosts"]["release-host"], key: value}}
        cases.append(({**proof, "hosts": hosts}, "awaiting_reflection"))
    for result_proof, expected in cases:
        observation.write_text("先行公開の反映検収: " + json.dumps(result_proof), encoding="utf-8")
        with pytest.raises(SystemExit) as result:
            atk.main(["status", "--selection-file", str(selection)], home=tmp_path)
        assert result.value.code == 0
        (row,) = json.loads(capsys.readouterr().out)["priority_publications"]
        assert row["stage"] == expected, result_proof


def test_priority_integration_receipt_recovers_oid_after_lane_worktree_cleanup(tmp_path):
    shared = git_repository.init_repository(tmp_path / "integration")
    head = git_repository.commit_all(shared, "integrated")
    names = ("20261203-085921-001.md", "20261203-090107-001.md")
    report = tmp_path / "lanes" / "reports" / "lane-01-1-integrated.json"
    report.parent.mkdir(parents=True)
    outcome = {"plans": [], "adopted": [names[0]], "rejected": [], "deferred": [{"awi": names[1], "commit": head[:9]}]}
    report.write_text(
        json.dumps(
            {
                "lane_id": "lane-01",
                "phase": "integrated",
                "head": head,
                "summary": "統合した",
                "integrated_head": head,
                "outcome": {**outcome, "agent_docs": [], "agent_docs_total": []},
            }
        ),
        encoding="utf-8",
    )
    lines = ["統合完了", f"報告: {report}"]
    assert progress_evidence_lifecycle.integrated_receipt(lines, shared) == (head, frozenset(names))
    assert progress_evidence_lifecycle.integrated_receipt(["統合準備完了", *lines[1:]], shared) is None
    assert progress_evidence_lifecycle.integrated_receipt(lines, tmp_path) is None


def test_status_defaults_to_local_read_and_pulls_only_on_request(tmp_path, monkeypatch):
    one = git_repository.init_repository(tmp_path / "one", origin="https://example.test/team/one.git")
    two = git_repository.init_repository(tmp_path / "two", origin="https://example.test/team/two.git")
    disabled_id = "example.test/team/disabled"
    disabled = git_repository.init_repository(tmp_path / "disabled", origin=f"https://{disabled_id}.git")
    notes = _setup_notes(tmp_path)
    git_repository.init_repository(notes, initial_branch="main")
    remote = git_repository.init_bare_repository(tmp_path / "remote.git")
    one_id, two_id = "example.test/team/one", "example.test/team/two"
    unresolved_id = "example.test/team/unresolved"
    _write_awi_file(notes, "20261123-144500-001.md", target_repo=one_id)
    _write_awi_file(notes, "20261123-144500-002.md", target_repo=two_id)
    _write_awi_file(notes, "20261123-144500-004.md", target_repo=disabled_id)
    _write_awi_file(notes, "20261123-144500-005.md", target_repo=unresolved_id)
    git_repository.commit_all(notes, "initial queue")
    git_repository.run_git(notes, "remote", "add", "origin", str(remote))
    git_repository.run_git(notes, "push", "-u", "origin", "main")
    publisher = tmp_path / "publisher"
    git_repository.run_git(tmp_path, "clone", "-b", "main", str(remote), str(publisher))
    _write_awi_file(publisher, "20261123-144500-003.md", target_repo=one_id)
    git_repository.commit_all(publisher, "external addition")
    git_repository.run_git(publisher, "push")
    monkeypatch.setenv(
        "AGENT_TOOLKIT_CONFIG_REPOSITORIES",
        json.dumps(
            {
                one_id: {"edit": "allow", "path": str(one), "process_loop": True},
                two_id: {"edit": "allow", "path": str(two), "process_loop": True},
                disabled_id: {"edit": "allow", "path": str(disabled), "process_loop": False},
                unresolved_id: {"edit": "allow"},
            }
        ),
    )
    monkeypatch.setenv("AI_AGENT", "1")

    def invoke(*args):
        result = subprocess_diagnostics.run_with_timeout_diagnostics(
            [sys.executable, "-m", "agent_toolkit.atk", "status", *args],
            capture_output=True,
            timeout=30,
            encoding="utf-8",
            cwd=one,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        return result.stdout

    head = git_repository.run_git(notes, "rev-parse", "HEAD").stdout
    result = json.loads(invoke())
    assert {row["repo"]: row["divisions"]["未割当"] for row in result["repositories"]} == {one_id: 1, two_id: 1}
    assert result["freshness"]["wi_queue"] == "local"
    assert all(row["lanes"]["used"] == 0 for row in result["repositories"])
    assert any(item["source"] == "sessions" for item in result["unconfirmed"])
    assert git_repository.run_git(notes, "rev-parse", "HEAD").stdout == head

    pulled = json.loads(invoke("--pull", "--target-repo", str(one)))
    assert [(row["repo"], row["divisions"]["未割当"]) for row in pulled["repositories"]] == [(one_id, 2)]
    assert pulled["freshness"]["wi_queue"] == "pulled"
    assert git_repository.run_git(notes, "rev-parse", "HEAD").stdout != head
    monkeypatch.delenv("AI_AGENT")
    text = invoke("--target-repo", str(one))
    assert "要対応:" in text and one_id in text and "未割当2件" in text and two_id not in text


def test_status_distinguishes_action_from_waiting_and_unknown(tmp_path, monkeypatch, capsys):
    marker = tmp_path / "services" / "agents-server" / "agents-server-scope-failed"
    marker.parent.mkdir(parents=True)
    marker.touch()
    monkeypatch.setattr(progress_status.state_paths, "state_dir", lambda: tmp_path)
    one_id, two_id = "example.test/team/one", "example.test/team/two"
    one = git_repository.init_repository(tmp_path / "one", origin=f"https://{one_id}.git", initial_branch="main")
    two = git_repository.init_repository(tmp_path / "two", origin=f"https://{two_id}.git", initial_branch="main")
    notes = _setup_notes(tmp_path)
    pending, published, waiting = [f"20261123-144500-00{i}.md" for i in range(1, 4)]
    _write_awi_file(notes, pending, target_repo=one_id)
    _write_awi_file(notes, published, target_repo=one_id)
    item = _write_awi_file(notes, waiting, target_repo=two_id)
    item.write_text(
        item.read_text(encoding="utf-8").replace("state: inbox", 'state: inbox\ncooldown_until: "2099-01-01T00:00:00Z"'),
        encoding="utf-8",
    )
    monkeypatch.setenv(
        "AGENT_TOOLKIT_CONFIG_REPOSITORIES",
        json.dumps(
            {repo: {"edit": "allow", "path": str(path), "process_loop": True} for repo, path in ((one_id, one), (two_id, two))}
        ),
    )
    head = git_repository.commit_all(one, "initial published commit")
    git_repository.run_git(one, "update-ref", "refs/remotes/origin/main", head)
    git_repository.run_git(one, "branch", "--set-upstream-to=origin/main", "main")
    git_repository.commit_all(one, "local finished commit")
    local_head = git_repository.run_git(one, "rev-parse", "HEAD").stdout.strip()
    lane = (one_id, "fixture-lane")
    assigned = progress_evidence.Assignments(
        complete=True,
        lane_worktrees={lane: one},
        lane_records={lane: progress_evidence.LaneEvidence("lane-01", frozenset(), frozenset({published}), integrated=True)},
        session_rows={lane[1]: {"status": "running", "engine": "codex", "context_tokens": 1234}},
        integrations={(one_id, published): (local_head, "main")},
        latest_review={one: (20, local_head, "完了返却が未回収")},
        review_history_missing=True,
        uncertain={two_id},
    )
    monkeypatch.setattr(progress_status, "_coordinator", lambda: ("fixture-coordinator", {}))
    monkeypatch.setattr(progress_evidence, "assignments", lambda *_args, **_kwargs: assigned)

    def invoke():
        with pytest.raises(SystemExit) as result:
            atk.main(["status"], home=tmp_path)
        assert result.value.code == 0
        return capsys.readouterr().out

    monkeypatch.setenv("AI_AGENT", "1")
    structured = json.loads(invoke())
    assert structured["freshness"]["wi_queue"] == "local"
    repositories = {row["repo"]: row for row in structured["repositories"]}
    assert repositories[two_id]["divisions"]["未割当"] == 0 and repositories[two_id]["cooldown"] == 1
    assert repositories[two_id]["lanes"]["used"] == 0
    assert structured["lanes"][0]["session_id"] == structured["sessions"][0]["session_id"] == lane[1]
    assert "context_tokens" not in structured["sessions"][0]
    assert {row["kind"] for row in structured["attention"] if row.get("target") == one_id} >= {
        "repository_unassigned",
        "integrated_not_published",
        "review_unresolved",
    }
    assert not any(row.get("target") == two_id for row in structured["attention"])
    assert any(row["source"] == "review" for row in structured["unconfirmed"])
    monkeypatch.delenv("AI_AGENT")
    summary = invoke()
    assert "統合済み・未公開" in summary and "実行レビュー未収束" in summary and "未確認:" in summary
    assert "agents_serverをprocess-loopのサービスから分離できません" in summary
    assert f"{two_id}: 未割当0件。レーン 使用中0/上限1（担当が動作中0・担当停止0・回収待ち0）" in summary


@pytest.mark.parametrize("worker", [False, True])
def test_quiet_lane_distinguishes_live_commands_from_a_stall(tmp_path, monkeypatch, worker):
    lane = ("gh.test/team/repo@next", "lane-session")
    worktree = pathlib.Path(tmp_path)
    assigned = progress_evidence.Assignments(
        live_sessions=frozenset({lane[1]}),
        lane_worktrees={lane: worktree},
        last_activity={lane[1]: "1970-01-01T00:02:00Z"},
        session_rows={
            lane[1]: {
                "model": "model",
                "updated_at": "1970-01-01T00:02:00Z",
                "context_tokens": 4321,
                "context_usage": 0.1,
            }
        },
        lane_records={lane: progress_evidence.LaneEvidence("lane-01", frozenset({"a.md"}), frozenset())},
    )
    monkeypatch.setattr(progress_evidence_lifecycle, "_last_commit", lambda *_: 100)
    report = progress_status.Report()
    progress_status._sessions(report, assigned, {lane: worker}, 2000)  # noqa: SLF001
    assert report.lanes[0]["command_active"] is worker
    assert [item["kind"] for item in report.attention] == ([] if worker else ["lane_stalled"])
    assert report.sessions == [{"model": "model", "session_id": lane[1], "seconds_since_activity": 1880}]


@pytest.mark.parametrize(("branch", "version"), [("develop", "1.2.3.1"), ("master", "1.2.3")])
def test_dotfiles_status_uses_local_publication_route(tmp_path, monkeypatch, capsys, branch, version):
    repo_id = "github.com/ak110/dotfiles"
    checkout = git_repository.init_repository(tmp_path / "dotfiles", origin=f"https://{repo_id}.git", initial_branch=branch)
    _setup_notes(tmp_path)
    for relative, text in (
        ("libexec/update_dotfiles.py", ""),
        ("agent-toolkit/.claude-plugin/plugin.json", '{"version":"1.2.3"}'),
        ("agent-toolkit/agent_toolkit/__init__.py", ""),
    ):
        path = checkout / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    published = git_repository.commit_all(checkout, "publish")
    git_repository.run_git(checkout, "update-ref", f"refs/remotes/origin/{branch}", published)
    git_repository.run_git(checkout, "branch", f"--set-upstream-to=origin/{branch}", branch)
    monkeypatch.setenv(
        "AGENT_TOOLKIT_CONFIG_REPOSITORIES",
        json.dumps({repo_id: {"edit": "allow", "path": str(checkout), "process_loop": True}}),
    )
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    monkeypatch.setenv("AI_AGENT", "1")
    monkeypatch.setattr(progress_status.versions, "serve_running", lambda *_args: published)
    monkeypatch.setattr(progress_status.runtime_version, "observe", lambda: (True, "0.0.0/old"))

    with pytest.raises(SystemExit) as result:
        atk.main(["status", "--target-repo", str(checkout)], home=tmp_path)

    assert result.value.code == 0
    rows = json.loads(capsys.readouterr().out)["repositories"]
    observed = {item["service"]: item for item in rows[0]["versions"]}
    assert all(
        set(item) == {"service", "running", "published", "running_label", "published_label", "status"}
        for item in observed.values()
    )
    assert observed["atk serve"]["status"] == "match"
    assert observed["agents_server"]["status"] == "mismatch"
    assert observed["agents_server"]["published"].partition("/")[0] == version


def test_dotfiles_status_compares_with_the_version_the_update_applied(tmp_path, monkeypatch, capsys):
    """CIの途中でまだ当てていない公開（`origin/develop`だけが先に進んだ状態）を不一致にしない。  pyfltr: allow-comment

    変更前は手元の`origin/develop`の先端と比べ、自動更新が更新しない間も要対応に出していた。
    """
    repo_id = "github.com/ak110/dotfiles"
    checkout = git_repository.init_repository(tmp_path / "dotfiles", origin=f"https://{repo_id}.git", initial_branch="develop")
    _setup_notes(tmp_path)
    for relative, text in (
        ("libexec/update_dotfiles.py", ""),
        ("agent-toolkit/.claude-plugin/plugin.json", '{"version":"1.2.3"}'),
        ("agent-toolkit/agent_toolkit/__init__.py", ""),
    ):
        path = checkout / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    applied = git_repository.commit_all(checkout, "applied")
    (checkout / "next.txt").write_text("next", encoding="utf-8")
    pending = git_repository.commit_all(checkout, "pending")
    git_repository.run_git(checkout, "update-ref", "refs/remotes/origin/develop", pending)
    git_repository.run_git(checkout, "branch", "--set-upstream-to=origin/develop", "develop")
    git_repository.run_git(checkout, "reset", "-q", "--hard", applied)
    monkeypatch.setenv(
        "AGENT_TOOLKIT_CONFIG_REPOSITORIES",
        json.dumps({repo_id: {"edit": "allow", "path": str(checkout), "process_loop": True}}),
    )
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    monkeypatch.setenv("AI_AGENT", "1")
    monkeypatch.setattr(progress_status.versions, "serve_running", lambda *_args: applied)
    monkeypatch.setattr(progress_status.runtime_version, "observe", lambda: (True, "0.0.0/old"))

    with pytest.raises(SystemExit) as result:
        atk.main(["status", "--target-repo", str(checkout)], home=tmp_path)

    assert result.value.code == 0
    payload = json.loads(capsys.readouterr().out)
    observed = {item["service"]: item for item in payload["repositories"][0]["versions"]}
    assert observed["atk serve"]["status"] == "match"
    assert observed["atk serve"]["published"] == applied
    assert not any(
        item["kind"] == "published_version_mismatch" and item.get("service") == "atk serve" for item in payload["attention"]
    )


@pytest.mark.parametrize("source", ("normal", "legacy", "alias", "unavailable"))
def test_progress_coverage_checks_the_transferred_sources(monkeypatch, tmp_path, source):
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    stamp = datetime.datetime.now(datetime.UTC).isoformat()
    process = session_registry.ProcessIdentity.of(os.getpid())
    assert process is not None
    if source == "legacy":
        registry = GenerationRegistry(tmp_path / "services" / "agents-server")
        registry.reserve("fixture", tmp_path, "2.355.0.13619")
        registry.publish("fixture", endpoint="fixture", process=service_transport.process_identity(process.pid))

    def write(owner, identifiers, filename="root.json"):
        directory = shared_layout.status_directory(owner, tmp_path)
        directory.mkdir(parents=True)
        payload = {
            "version": 1,
            "heartbeat_at": stamp,
            "writer_process": session_registry.process_payload(process),
            **({"aggregate_projection": True} if source != "legacy" else {}),
            "sessions": [{"session_id": name, "status": "running", "updated_at": stamp, "turn_seq": 1} for name in identifiers],
        }
        (directory / filename).write_text(json.dumps(payload), encoding="utf-8")

    ended = session_registry.ProcessIdentity(2147483647, 1.0)
    session_registry.publish(
        "orphan",
        state=session_registry.PublicationState.PENDING_RUNNING,
        engine="claude",
        cwd=str(tmp_path),
        turn_seq=1,
        processes=(ended, ended),
    )
    write("next", ["orphan"])
    write("old-a", ["transferred-a", "unrelated"])
    if source != "unavailable":
        write("old-b", ["transferred-b"], filename=f"root-p{os.getpid()}.json" if source == "alias" else "root.json")
    for owner, identifier in (("old-a", "transferred-a"), ("old-b", "transferred-b")):
        delegation_ownership.move(identifier, previous=owner, successor="next", source=(owner, "root.json"), root=tmp_path)
    env = {"CLAUDE_CODE_SESSION_ID": "next"}
    rows = {}
    owner, active = progress_history.progress_coverage("next", environment=env, sessions=rows)
    assert owner == "next"
    assert active == ({"transferred-a": "next", "transferred-b": "next"} if source != "unavailable" else None)
    if source != "unavailable":
        assert rows["orphan"]["status"] == "interrupted"


def test_status_reconciles_processing_owners_only_after_pull(tmp_path):
    remote = git_repository.init_bare_repository(tmp_path / "remote.git")
    git_repository.init_repository(tmp_path / "seed", initial_branch="main", origin=str(remote), commit_message="空のキュー")
    git_repository.run_git(tmp_path / "seed", "push", "--quiet", "-u", "origin", "main")
    for name in ("local", "other"):
        git_repository.run_git(tmp_path, "clone", "--quiet", str(remote), name)
    local, other = tmp_path / "local", tmp_path / "other"
    expired = (
        "lease:\n  id: aaaa\n  host: elsewhere\n  acquired: '2026-12-05T00:00:00+00:00'\n  expires: '2026-12-05T06:00:00+00:00'"
    )
    names = ("20261205-010000-001.md", "20261205-010000-002.md")
    paths = []
    for name in names:
        path = _write_awi_file(other, name)
        path.write_text(
            path.read_text(encoding="utf-8").replace("state: inbox", f"state: processing\n{expired}"), encoding="utf-8"
        )
        git_repository.commit_all(other, "chore: start processing 1 entry")
        git_repository.run_git(other, "push", "--quiet")
        paths.append(path.relative_to(other).as_posix())
        if name == names[0]:
            git_repository.run_git(local, "pull", "--quiet")
    now = datetime.datetime(2026, 12, 5, 12, tzinfo=datetime.UTC).timestamp()
    before = git_repository.git_output(local, "rev-parse", "HEAD")
    progress_status.collect(local, None, pull=False, home=tmp_path, now=now)
    assert git_repository.git_output(local, "rev-parse", "HEAD") == before
    assert git_repository.git_output(remote, "log", "-1", "--format=%s", "main") == "chore: start processing 1 entry"
    progress_status.collect(local, None, pull=True, home=tmp_path, now=now)
    assert git_repository.git_output(remote, "log", "-1", "--format=%s", "main") == "chore: release 2 processing owner(s)"
    for relative in paths:
        released = git_repository.git_output(remote, "show", f"main:{relative}")
        assert "state: inbox" in released and "## 着手の解放" not in released
        trace = git_repository.git_output(remote, "show", f"main:attachments/{pathlib.Path(relative).stem}/history.md")
        assert "## 着手の解放" in trace
    assert git_repository.git_output(local, "status", "--porcelain") == ""


@pytest.mark.parametrize(
    ("lane_sizes", "merge_lanes", "underfilled"),
    [
        pytest.param((1, 1, 1, 1), False, True, id="one-each-at-limit"),
        pytest.param((10, 10, 10, 10), False, False, id="ten-each"),
        pytest.param((1, 1, 1), False, False, id="below-limit"),
        pytest.param((1, 1, 1, 1), True, False, id="merge-lanes-only"),
    ],
)
def test_underfilled_lanes_are_reported_only_when_the_limit_is_full_with_waiting_work(
    tmp_path, lane_sizes, merge_lanes, underfilled
):
    """上限4で通常のレーンが少ない件数のまま埋まり、着手可能なWIが待つ時だけ指摘する。  pyfltr: allow-comment"""
    repo = ConfiguredRepository("example.test/team/repo", tmp_path, tmp_path / ".git", None)
    waiting = [f"20261207-100000-{index:03}.md" for index in range(39)]
    merge = "merge_branch: feat/fixture\n" if merge_lanes else ""
    lanes, entries = {}, []
    for lane, size in enumerate(lane_sizes):
        names = frozenset(f"20261207-090000-{lane}{index:02}.md" for index in range(size))
        lanes[f"session-{lane}"] = names
        entries += [
            (tmp_path / name, repo.repo_id, f"---\ntype: awi\nstate: processing\n{merge}---\n# WI\n", "processing", "awi")
            for name in sorted(names)
        ]
    entries += [
        (tmp_path / name, repo.repo_id, "---\ntype: awi\nstate: inbox\n---\n# WI\n", "inbox", "awi") for name in waiting
    ]
    scope = RepositorySnapshot(repo, tuple(entries), ReadinessResult(ready=tuple(waiting)), tmp_path)
    assert scope.lane_limit == 4
    assigned = progress_evidence.Assignments(
        complete=True,
        lane_records={
            (repo.key, session): progress_evidence.LaneEvidence(session, names, frozenset()) for session, names in lanes.items()
        },
    )
    observed = progress_findings.ScopeEvidence(
        frozenset(),
        {},
        set(waiting),
        set(waiting),
        set(lanes),
        (),
        (),
        ((), ()),
        registered_wis=tuple(lanes.values()),
        divisions=listing_candidates.Divisions(dict.fromkeys(waiting, listing_candidates.UNASSIGNED)),
        usage=lane_presence.Usage(tuple(lane_presence.RUNNING for _ in lanes), scope.lane_limit),
    )
    report = progress_status.Report()
    owners = listing.OwnerView(datetime.datetime(2026, 12, 7, tzinfo=datetime.UTC))
    progress_status._repository(report, scope, observed, assigned, 0, owners)
    findings = [row for row in report.attention if row["kind"] == "lane_underfilled"]
    assert bool(findings) is underfilled
    row = report.repositories[0]
    assert row["divisions"][listing_candidates.UNASSIGNED] == 39
    assert row["lane_wis"] == ([] if merge_lanes else sorted(lane_sizes))
    if underfilled:
        report.freshness["checked_at"] = "fixture"
        summary = progress_status.format_text(report)
        assert "通常のレーンのWI 1・1・1・1件" in summary and "未割当39件" in summary


def _owned(owner: lease.Owner) -> dict[str, object]:
    return {"type": "awi", "state": "processing", lease.KEY: owner.to_frontmatter()}


def test_long_unknown_processing_and_repeated_recheck_are_reported_for_the_user_to_decide(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """会話を除き、長い処理中・判定できない処理中・待ち直しの続く再確認を要対応へ出す。

    別の場所が持つ処理中は、その場所の`atk status`が示すので出さない。  pyfltr: allow-comment
    """
    now = datetime.datetime(2026, 12, 8, 12, tzinfo=datetime.UTC)
    hours = datetime.timedelta(hours=1)

    def owner(kind: lease.Kind, host: str, session: str, age: datetime.timedelta) -> lease.Owner:
        process = session_registry.ProcessIdentity(4242, 1.0) if kind is lease.Kind.CONVERSATION else None
        return lease.Owner(session * 4, host, kind, session, process, now - age)

    metadata = {
        "local.md": _owned(lease.Owner("a" * 16, "here", lease.Kind.CONVERSATION, "local", None, now - 26 * hours)),
        "remote.md": _owned(lease.Owner("b" * 16, "far", lease.Kind.CONVERSATION, "remote", None, now - 26 * hours)),
        "long-alive.md": _owned(owner(lease.Kind.CONVERSATION, "here", "live", 25 * hours)),
        "long-other-host.md": _owned(owner(lease.Kind.CONVERSATION, "elsewhere", "far", 30 * hours)),
        "recent-alive.md": _owned(owner(lease.Kind.CONVERSATION, "here", "live", 23 * hours)),
        "recent-unknown.md": _owned(owner(lease.Kind.USER, "here", "user", hours)),
        "recheck-7.md": {"type": "awi", "state": "inbox", "cooldown_until": "2026-12-09T12:00:00+00:00", "cooldown_recheck": 7},
        "recheck-6.md": {"type": "awi", "state": "inbox", "cooldown_until": "2026-12-09T12:00:00+00:00", "cooldown_recheck": 6},
    }
    repo = ConfiguredRepository("example.test/team/repo", tmp_path, tmp_path / ".git", None)
    entries = tuple(
        (tmp_path / name, repo.repo_id, serialize_frontmatter(data, "# WI\n"), str(data["state"]), "awi")
        for name, data in metadata.items()
    )
    scope = RepositorySnapshot(repo, entries, ReadinessResult(cooldown_pending=("recent-unknown.md",)), tmp_path)
    observer = lease.Observer("here", frozenset({"live"}), lambda _session: "missing")
    monkeypatch.setattr(lease, "observer", lambda: observer)
    monkeypatch.setattr(listing, "_lane_wis", frozenset)
    observed = progress_findings.ScopeEvidence(frozenset(), {}, set(), set(), set(), (), (), ((), ()))
    report = progress_status.Report()
    progress_status._repository(
        report, scope, observed, progress_evidence.Assignments(complete=True), 0, listing.OwnerView(now)
    )

    found = {
        row["wi"]: row
        for row in report.attention
        if row["kind"] in {"processing_long", "processing_unknown", "recheck_repeated"}
    }
    assert {name: row["kind"] for name, row in found.items()} == {
        "long-alive.md": "processing_long",
        "recent-unknown.md": "processing_unknown",
        "recheck-7.md": "recheck_repeated",
    }
    assert found["long-alive.md"] | {"target": None} == {
        "kind": "processing_long",
        "target": None,
        "wi": "long-alive.md",
        "owner_kind": "conversation",
        "host": "here",
        "place": "here",
        "owner_status": "alive",
        "elapsed_seconds": 25 * 3600,
    }
    assert found["recheck-7.md"]["rechecks"] == 7

    report.freshness["checked_at"] = "fixture"
    summary = progress_status.format_text(report)
    assert "着手から長い処理中（続けるか戻すかを判断する） " in summary
    assert "（所有者 conversation@here、判定alive、経過1d1h）" in summary
    assert "所有者の生死を判定できない処理中（続けるか戻すかを判断する） " in summary
    assert "（所有者 user@here、判定unknown、経過1h）" in summary
    assert "再確認の待ち直しが続く（待ち続けるか取り下げるかを判断する） " in summary and "（待ち直し7回）" in summary


def test_cpu_saturation_names_the_action_to_take(monkeypatch: pytest.MonkeyPatch) -> None:
    """CPUの飽和の要対応は、見送る処置を本文に示す。  pyfltr: allow-comment"""
    monkeypatch.setattr(progress_status.status_resources, "load_pressure", lambda: (25.0, 6))
    monkeypatch.setattr(progress_status.status_resources, "queue_pressure", lambda _now: None)
    report = progress_status.Report()
    progress_status._resources(report, 0.0)
    [issue] = [item for item in report.attention if item["kind"] == "cpu_saturated"]
    assert "長い試行・計測・分析スクリプトの開始" in issue["description"]
    report.freshness["checked_at"] = "2026-12-07T13:18:00+09:00"
    assert "長い試行・計測・分析スクリプトの開始" in progress_status.format_text(report)


@pytest.mark.parametrize(
    ("assigned_value", "record", "deadline_delta", "expected"),
    [
        (True, "observation", 1, set()),
        (True, "observation", 0, {"processing_long", "time_overrun", "observation_deadline"}),
        (True, "observation", -1, {"processing_long", "time_overrun", "observation_deadline"}),
        (True, "reflected-record", 1, set()),
        (True, "reflected-record", 0, {"processing_long", "time_overrun", "observation_deadline"}),
        (True, "observation", None, {"processing_long", "time_overrun", "observation_deadline"}),
        (True, "invalid", None, {"processing_long", "time_overrun", "observation_deadline"}),
        (False, "observation", 1, set()),
        (None, "observation", 1, set()),
        (False, "observation", 0, {"processing_long", "time_overrun", "observation_deadline"}),
        (False, "observation", -1, {"processing_long", "time_overrun", "observation_deadline"}),
        (False, "observation", None, {"processing_long", "time_overrun", "observation_deadline"}),
        (False, "invalid", None, {"processing_long", "time_overrun", "observation_deadline"}),
        (True, "empty", 1, {"processing_long", "time_overrun"}),
        (True, "replan", 1, {"processing_long", "time_overrun"}),
    ],
)
def test_processing_observation_waits_until_its_deadline_regardless_of_assignment(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    assigned_value: bool | None,
    record: str,
    deadline_delta: int | None,
    expected: set[str],
) -> None:
    now = datetime.datetime(2026, 12, 11, 12, tzinfo=datetime.UTC)
    repo = ConfiguredRepository("example.test/team/repo", tmp_path, tmp_path / ".git", None)
    wi = "20261211-000001-001.md"
    owner = lease.Owner(
        "abcd" * 4,
        "here",
        lease.Kind.CONVERSATION,
        "live",
        session_registry.ProcessIdentity(4242, 1.0),
        now - datetime.timedelta(days=2),
    )
    metadata = _owned(owner)
    if record != "empty":
        observation = {"resume": "reimplement" if record == "replan" else "observe"}
        if deadline_delta is not None:
            observation["deadline"] = (now + datetime.timedelta(seconds=deadline_delta)).isoformat()
        if record == "invalid":
            observation["deadline"] = "2026-12-14 12:00 JST"
        metadata["observation"] = observation
    completed = now - datetime.timedelta(days=1)
    adopted = [
        (
            tmp_path / f"20261201-00000{n}-001.md",
            repo.repo_id,
            f"# 採用済み\n\n## 処理結果\n\n- 処理日時: {completed.isoformat()}\n",
            "adopted",
            "awi",
        )
        for n in range(3)
    ]
    scope = RepositorySnapshot(
        repo,
        ((tmp_path / wi, repo.repo_id, serialize_frontmatter(metadata, "# WI\n"), "processing", "awi"), *adopted),
        ReadinessResult(),
        tmp_path,
    )
    assigned = progress_evidence.Assignments(complete=assigned_value is not None)
    if assigned_value:
        assigned.wis.add((repo.key, wi))
    else:
        assigned.wis.add(("example.test/other/repo", wi))
    times = {row[0].name: completed.timestamp() - 3600 for row in adopted}
    times[wi] = owner.acquired.timestamp()
    observer = lease.Observer("here", frozenset({"live"}), lambda _session: "missing")
    monkeypatch.setattr(lease, "observer", lambda: observer)
    monkeypatch.setattr(listing, "_lane_wis", frozenset)
    observed = progress_findings.inspect_scope(scope, assigned, now.timestamp(), lambda *_: times)
    if record == "observation":
        assert observed.reflections[wi][0] is None
    report = progress_status.Report()
    progress_status._repository(report, scope, observed, assigned, now.timestamp(), listing.OwnerView(now))
    rows = {row["kind"]: row for row in report.attention if row.get("wi") == wi}
    assert set(rows).intersection({"processing_long", "time_overrun", "observation_deadline"}) == expected
    if not expected:
        assert not any(item["source"] == "observation" for item in report.unconfirmed)
    if "observation_deadline" in rows:
        reason = "invalid" if record == "invalid" else "missing" if deadline_delta is None else "expired"
        assert rows["observation_deadline"]["reason"] == reason
        report.freshness["checked_at"] = now.isoformat()
        assert "反映後の観測の確認期限" in progress_status.format_text(report)


def test_overrun_without_a_live_lane_shows_the_legacy_registration(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    repo = ConfiguredRepository("github.com/example/repo", tmp_path, tmp_path / ".git")
    record = {
        "lane": "lane-10",
        "session_id": "sup-1",
        "common_dir": str(repo.common_dir),
        "selection": {"lane_wis": ["20261207-111900-001.md"], "processed_wis": [], "integrated": False},
    }
    monkeypatch.setattr(progress_status.lane_records, "list_resources", lambda: {"records": [{"record": record}], "errors": []})
    report = progress_status.Report(freshness={"checked_at": "2026-12-07T10:21:00+00:00"})
    report.issue("time_overrun", repo.key, wi="20261207-111900-001.md", elapsed_seconds=28912, median_seconds=11037, lanes=[])
    progress_status._registered_overrun_lanes(report, (repo,), progress_evidence.Assignments())  # noqa: SLF001
    assert report.attention[0]["lanes"] == [{"lane": "lane-10", "session_id": "sup-1", "state": "retained"}]
    assert record["selection"]["lane_wis"] == ["20261207-111900-001.md"]
    assert "wis" not in record


def test_released_cli_left_alive_is_reported_with_its_location(tmp_path: pathlib.Path) -> None:
    """解放した登録に載ったCLIが生きていれば、要対応にpid・session・作業ディレクトリ・所有世代が出る。  pyfltr: allow-comment"""
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    try:
        cli = session_registry.ProcessIdentity.of(child.pid)
        owner = session_registry.owner_process()
        assert cli is not None and owner is not None
        session_registry.publish(
            "left-cli",
            state=session_registry.PublicationState.RESULT_COMPLETED,
            cwd=str(tmp_path),
            processes=(owner, cli),
        )
        assert session_registry.release("left-cli", reason="retention_expired")
        report = progress_status.Report(freshness={"checked_at": "2026-12-08T09:00:00+09:00"})
        progress_status._released_leftovers(report)
        [issue] = report.attention
        assert (issue["kind"], issue["session_id"], issue["pid"], issue["cwd"]) == (
            "released_delegate_leftover",
            "left-cli",
            child.pid,
            str(tmp_path),
        )
        assert "service" in issue
        text = progress_status.format_text(report)
        assert f"pid={child.pid}" in text and "left-cli" in text and str(tmp_path) in text
    finally:
        child.kill()
        child.wait()


def test_status_counts_low_awi_as_unassigned(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo_id = "example.test/team/queue"
    repo = git_repository.init_repository(tmp_path / "repo", origin=f"https://{repo_id}.git")
    notes = _setup_notes(tmp_path)
    git_repository.init_repository(notes, initial_branch="main")
    normal = _write_awi_file(notes, "20261218-172000-001.md", target_repo=repo_id)
    minor = _write_awi_file(notes, "20261218-172000-002.md", target_repo=repo_id)
    body = minor.read_text(encoding="utf-8")
    minor.write_text(body.replace("type: awi\n", "type: awi\npriority: low\n"), encoding="utf-8")
    git_repository.commit_all(notes, "queue")
    monkeypatch.setenv(
        "AGENT_TOOLKIT_CONFIG_REPOSITORIES", json.dumps({repo_id: {"edit": "allow", "path": str(repo), "process_loop": True}})
    )

    def count() -> int:
        with pytest.raises(SystemExit) as result:
            atk.main(["status", "--json", "--target-repo", str(repo)], home=tmp_path)
        assert result.value.code == 0
        data = json.loads(capsys.readouterr().out)
        return next(row["divisions"]["未割当"] for row in data["repositories"] if row["repo"] == repo_id)

    assert count() == 2
    normal.write_text(normal.read_text(encoding="utf-8").replace("state: inbox", "state: adopted"), encoding="utf-8")
    git_repository.commit_all(notes, "regular work completed")
    assert count() == 1


@pytest.mark.parametrize(("complete", "uncertain"), [(True, False), (False, False), (True, True)])
@pytest.mark.parametrize(
    ("lanes", "waiting", "idle"), [(0, 1, True), (1, 8, True), (1, 7, False), (4, 8, False), (1, 0, False)]
)
def test_capacity_uses_unrecovered_registrations(tmp_path, monkeypatch, complete, uncertain, lanes, waiting, idle):
    repo = ConfiguredRepository("example.test/team/repo", tmp_path, tmp_path / ".git", None)
    names = [f"20261207-100000-{index:03}.md" for index in range(waiting + lanes)]
    entries = tuple(
        (tmp_path / name, repo.repo_id, "---\ntype: awi\nstate: inbox\n---\n# WI\n", "inbox", "awi") for name in names
    )
    scope = RepositorySnapshot(repo, entries, ReadinessResult(ready=tuple(names)), tmp_path)
    monkeypatch.setattr(RepositorySnapshot, "lane_limit", 4)
    records = [
        {"record_path": str(tmp_path / f"{name}.json"), "record": {"common_dir": str(repo.common_dir), "wis": [name]}}
        for name in names[:lanes]
    ]
    monkeypatch.setattr(progress_status.lane_records, "list_resources", lambda: {"records": records, "errors": []})
    assigned = progress_evidence.Assignments(complete=complete, uncertain={repo.key} if uncertain else set())
    observed = progress_findings.inspect_scope(scope, assigned, 0, lambda *_: {})
    report = progress_status.Report()
    owners = listing.OwnerView(datetime.datetime(2026, 12, 7, tzinfo=datetime.UTC))
    progress_status._repository(report, scope, observed, assigned, 0, owners)
    assert report.repositories[0]["lanes"]["used"] == lanes
    assert observed.unassigned == set(names[lanes:])
    assert any(issue["kind"] == "lane_capacity_idle" for issue in report.attention) is idle


_STOPPED_LANE = {"lane": "lane-01", "worker_running": False}


@pytest.mark.parametrize(
    ("division", "states", "lane", "unassigned"),
    [
        (listing_candidates.UNASSIGNED, (), None, True),
        (listing_candidates.RESUME, (lane_presence.STOPPED,), None, True),
        (listing_candidates.IN_LANE, (lane_presence.STOPPED,), _STOPPED_LANE, True),
        (listing_candidates.UNASSIGNED, (lane_presence.STOPPED, lane_presence.RUNNING), None, False),
        (listing_candidates.IN_LANE, (lane_presence.RECOVERY,), {"lane": "lane-01", "delete_action": "removable"}, False),
        (listing_candidates.IN_LANE, (lane_presence.RECOVERY,), {"lane": "lane-01", "worker_running": True}, False),
        (listing_candidates.IN_LANE, (lane_presence.UNKNOWN,), {"lane": "lane-01"}, False),
        (listing_candidates.ELSEWHERE, (), None, False),
        (listing_candidates.PUBLISHER_WAIT, (), None, False),
        ("観測待ち", (), None, False),
    ],
)
def test_only_wis_that_can_be_given_a_worker_make_a_repository_unassigned(
    tmp_path, monkeypatch, division, states, lane, unassigned
):
    """委譲の記録に担当が残らないprocess-loopでも、担当を付ける作業がある対象だけを担当なしとする。  pyfltr: allow-comment"""
    repo = ConfiguredRepository("example.test/team/repo", tmp_path, tmp_path / ".git", None)
    name = "20261207-100000-001.md"
    observing = division == "観測待ち"
    entries = ((tmp_path / name, repo.repo_id, "---\ntype: awi\nstate: inbox\n---\n# WI\n", "inbox", "awi"),)
    scope = RepositorySnapshot(repo, entries, ReadinessResult(ready=(name,)), tmp_path)
    monkeypatch.setattr(progress_status.lane_records, "list_resources", lambda: {"records": [], "errors": []})
    monkeypatch.setattr(lane_presence, "usage", lambda *_: lane_presence.Usage(states, 4))
    monkeypatch.setattr(listing, "recorded_observation_wis", lambda *_a, **_k: {name} if observing else set())
    found = listing_candidates.Divisions({name: listing_candidates.RESUME if observing else division})
    monkeypatch.setattr(RepositorySnapshot, "divisions", lambda *_a, **_k: found)
    assigned = progress_evidence.Assignments(complete=False)
    rows = [] if lane is None else [{**lane, "remaining_wis": [name]}]
    observed = progress_findings.inspect_scope(scope, assigned, 0, lambda *_: {}, rows)
    report = progress_status.Report()
    owners = listing.OwnerView(datetime.datetime(2026, 12, 7, tzinfo=datetime.UTC))
    progress_status._repository(report, scope, observed, assigned, 0, owners)
    assert any(row["kind"] == "repository_unassigned" for row in report.attention) is unassigned


@pytest.mark.parametrize("branch", ["develop", "master"])
def test_registered_lane_counts_only_for_its_upstream(tmp_path, monkeypatch, branch):
    repo = ConfiguredRepository("example.test/team/repo", tmp_path, tmp_path / ".git", branch)
    name = "20261207-100000-001.md"
    entries = ((tmp_path / name, repo.repo_id, "---\ntype: awi\nstate: inbox\n---\n# WI\n", "inbox", "awi"),)
    scope = RepositorySnapshot(repo, entries, ReadinessResult(ready=(name,)), tmp_path)
    active = {"common_dir": str(repo.common_dir), "wis": [name], "base_branch": "worktree-develop"}
    recovered = dict(active, base_branch="master", recovery={"phase": "done"})
    records = [
        {"record_path": str(tmp_path / f"{index}.json"), "record": record} for index, record in enumerate((active, recovered))
    ]
    monkeypatch.setattr(progress_status.lane_records, "list_resources", lambda: {"records": records, "errors": []})
    monkeypatch.setattr(progress_status.lane_records, "registered_branch", lambda _, base: base.removeprefix("worktree-"))
    observed = progress_findings.inspect_scope(scope, progress_evidence.Assignments(complete=False), 0, lambda *_: {})
    assert len(observed.registered_wis) == (1 if branch == "develop" else 0)
    assert observed.available_wis == (() if branch == "develop" else (name,))


def test_processing_held_at_another_place_changes_neither_the_limit_nor_the_attention(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """別の場所が処理中のWIが何件あっても、この場所のレーンの上限と要対応は変わらない。

    その場所のレーンが扱う処理中を数えると、上限が膨らんで2か所の合計が倍になり、見込み超過や長い処理中が両方の場所に出る。
    pyfltr: allow-comment
    """
    now = datetime.datetime(2026, 12, 21, 12, tzinfo=datetime.UTC)
    repo = ConfiguredRepository("example.test/team/repo", tmp_path, tmp_path / ".git", None)
    monkeypatch.setattr(lease._place, "current", lambda: lease._place.Place("here"))
    monkeypatch.setattr(lease, "observer", lambda: lease.Observer("here", frozenset(), lambda _session: "running"))
    monkeypatch.setattr(listing, "_lane_wis", frozenset)
    monkeypatch.setattr(progress_status.lane_records, "list_resources", lambda: {"records": [], "errors": []})
    completed = now - datetime.timedelta(days=1)
    adopted = tuple(
        (
            tmp_path / f"20261201-00000{n}-001.md",
            repo.repo_id,
            f"# 採用済み\n\n## 処理結果\n\n- 処理日時: {completed.isoformat()}\n",
            "adopted",
            "awi",
        )
        for n in range(3)
    )
    waiting = [f"20261221-100000-{index:03}.md" for index in range(10)]
    inbox = tuple(
        (tmp_path / name, repo.repo_id, "---\ntype: awi\nstate: inbox\n---\n# WI\n", "inbox", "awi") for name in waiting
    )
    far = [f"20261220-100000-{index:03}.md" for index in range(30)]
    held = tuple(
        (
            tmp_path / name,
            repo.repo_id,
            serialize_frontmatter(
                {
                    **_owned(
                        lease.Owner(
                            f"{index:016}", "far", lease.Kind.DELEGATE, f"lane-{index}", None, now - datetime.timedelta(days=2)
                        )
                    ),
                    "observation": {"resume": "observe"},
                },
                "# WI\n",
            ),
            "processing",
            "awi",
        )
        for index, name in enumerate(far)
    )
    times = {row[0].name: completed.timestamp() - 3600 for row in adopted} | {
        name: (now - datetime.timedelta(days=2)).timestamp() for name in far
    }

    def attention(entries: tuple[tuple[pathlib.Path, str, str, str, str], ...]) -> tuple[int, list[dict[str, object]]]:
        names = tuple(row[0].name for row in entries if row[3] in {"inbox", "processing"})
        scope = RepositorySnapshot(repo, entries, ReadinessResult(ready=names), tmp_path)
        assigned = progress_evidence.Assignments(complete=True)
        observed = progress_findings.inspect_scope(scope, assigned, now.timestamp(), lambda *_: times)
        report = progress_status.Report()
        progress_status._repository(report, scope, observed, assigned, now.timestamp(), listing.OwnerView(now))
        return scope.lane_limit, sorted(report.attention, key=json.dumps)

    alone = attention(adopted + inbox)
    assert attention(adopted + inbox + held) == alone
    assert alone[0] == 1
