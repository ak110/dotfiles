"""最終化したレーンを公開前に照合する公開CLIの通し試験（部分統合・送信範囲・集約統合）。

延期adopt・CI修正・統合前のtrailer照合は`process_flow_deferred_publication_e2e_test.py`にあり、補助は`agent_toolkit/_testing/process_flow_publication_support.py`を共有する。
pyfltr: allow-comment
"""

from __future__ import annotations

import json
import pathlib
from typing import Any

import pytest

from agent_toolkit._atk import lane_published_part, lane_report
from agent_toolkit._testing import git_repository, wi_entry_files
from agent_toolkit._testing.lane_support import allow_lanes
from agent_toolkit._testing.process_flow_publication_support import _check_publication as _check_publication
from agent_toolkit._testing.process_flow_publication_support import _integrated_report as _integrated_report
from agent_toolkit._testing.process_flow_publication_support import _observation_resume as _observation_resume
from agent_toolkit._testing.process_flow_publication_support import _pin as _pin
from agent_toolkit._testing.process_flow_publication_support import _publication_args as _publication_args
from agent_toolkit._testing.process_flow_publication_support import _publication_lane as _publication_lane
from agent_toolkit._testing.process_flow_support import _add_awi as _add_awi
from agent_toolkit._testing.process_flow_support import _adopt as _adopt
from agent_toolkit._testing.process_flow_support import _advance_target as _advance_target
from agent_toolkit._testing.process_flow_support import _Flow as _Flow
from agent_toolkit._testing.process_flow_support import _flow as _flow
from agent_toolkit._testing.process_flow_support import _implement as _implement
from agent_toolkit._testing.process_flow_support import _integrate as _integrate
from agent_toolkit._testing.process_flow_support import _manifest as _manifest
from agent_toolkit._testing.process_flow_support import _state as _state

# 実Gitとprivate-notesの送信、統合の子プロセスを段ごとに動かすため、既定の10秒では-n 2の並列で足りない。  pyfltr: allow-comment
pytestmark = pytest.mark.timeout(120)


@pytest.mark.cpu_limit(3.0, reason="実Gitで部分統合し、同じ候補の読み取り専用検査を正負で対照する。")
def test_publication_checks_partial_lane_without_selection(flow: _Flow) -> None:
    prior, transitive, first, pending = (_add_awi(flow, title) for title in ("先行", "間接の先行", "今回", "未処置"))
    flow.ok("wi", "set-dependencies", prior, "--add", transitive, "--target-repo", str(flow.repo))
    flow.ok("wi", "set-dependencies", first, "--add", prior, "--target-repo", str(flow.repo))
    repo = str(flow.repo)
    external = "20261210-000000-001.md"
    external_entry = wi_entry_files.entry_path(flow.notes, external, state="inbox")
    external_entry.write_text(
        "---\ntype: awi\nstate: inbox\ntarget_repo: github.com/test/other\n---\n# 先行の反映\n",
        encoding="utf-8",
    )
    no_code = _add_awi(flow, "差分なしの先行")
    for dependency in (external, no_code):
        flow.ok("wi", "set-dependencies", first, "--add", dependency, "--target-repo", repo)
    published = git_repository.git_output(flow.repo, "rev-parse", "HEAD")
    commits = {}
    for wi in (transitive, prior):
        git_repository.run_git(flow.repo, "commit", "--allow-empty", "-m", f"feat: 先行\n\nWI: {wi}")
        commits[wi] = git_repository.git_output(flow.repo, "rev-parse", "HEAD")
    base = git_repository.git_output(flow.repo, "rev-parse", "HEAD")
    git_repository.run_git(flow.repo, "update-ref", "refs/remotes/origin/main", base)
    lane = json.loads(
        flow.ok(
            "lane",
            "create",
            "--repo",
            repo,
            "--base-branch",
            "main",
            "--lane",
            f"lane-{pathlib.Path(first).stem}",
            "--wi",
            first,
            "--wi",
            pending,
        )
    )
    assert lane["selection_file"] is None
    flow.ok("wi", "start-processing", first, "--target-repo", repo)
    flow.ok("wi", "commit")
    head = _implement(flow, lane, first)
    manifest = _manifest(
        flow,
        [{"name": first, "commands": [_adopt(flow, first, head)]}, {"name": pending, "commands": []}],
        processed_wis=[first],
    )
    code, result, error = _integrate(flow, lane, head, manifest)
    assert code == 0 and result["phase"] == "finalized", error
    assert _state(flow, pending) == "inbox"
    owner = pathlib.Path(lane["record_path"])
    before = owner.read_bytes()

    def check(candidate: str, *names: str) -> tuple[int, str, str]:
        return _check_publication(
            flow, base, candidate, "--record", str(owner), *[arg for name in names for arg in ("--wi", name)]
        )

    code, _, error = check(head, first)
    assert code == 1 and prior in error
    for wi in (prior, transitive):
        flow.ok("wi", "start-processing", wi, "--target-repo", repo)
        flow.ok("wi", "adopt", wi, "--commit", commits[wi], "--target-repo", str(flow.repo))
        flow.ok("wi", "commit")
        if wi == prior:
            code, _, error = check(head, first)
            assert code == 1 and transitive in error
    code, _, error = check(head, first)
    assert code == 1 and external in error
    flow.ok("wi", "start-processing", external, "--target-repo", "github.com/test/other")
    flow.ok("wi", "adopt", external, "--target-repo", "github.com/test/other", "--note", "別リポジトリで反映済み")
    flow.ok("wi", "commit")
    code, _, error = check(head, first)
    assert code == 1 and no_code in error
    flow.ok("wi", "start-processing", no_code, "--target-repo", repo)
    flow.ok("wi", "adopt", no_code, "--target-repo", repo, "--note", "既存の結果で充足した")
    flow.ok("wi", "commit")
    code, out, error = check(head, first)
    assert code == 0, error
    assert json.loads(out)["candidate"] == head and json.loads(out)["wis"] == [first]
    assert owner.read_bytes() == before
    git_repository.run_git(flow.repo, "update-ref", "refs/remotes/origin/main", published)
    code, _, error = check(head, first)
    assert code == 1 and "公開先の基点" in error
    code, _, error = _check_publication(flow, published, head, "--record", str(owner), "--wi", first)
    assert code == 1 and "実送信範囲に最終化を証明できないcommit" in error and commits[prior] in error
    git_repository.run_git(flow.repo, "update-ref", "refs/remotes/origin/main", base)
    assert check(head, first, pending)[0] == 1
    assert check(base, first)[0] == 1
    git_repository.run_git(flow.repo, "commit", "--allow-empty", "-m", "他レーンの統合")
    code, _, error = check(head, first)
    assert code == 1 and "先端" in error


@pytest.mark.cpu_limit(3.0, reason="同じ2レーンの送信前後で、実送信に対応する所有登録の不足を対照する。")
def test_publication_requires_coverage_of_the_outgoing_range(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    allow_lanes(monkeypatch, 2)
    repo = str(flow.repo)
    base = git_repository.git_output(flow.repo, "rev-parse", "HEAD")
    first, second = (_add_awi(flow, title) for title in ("先に統合", "後で統合"))
    heads = []
    groups = []
    for wi in (first, second):
        record = json.loads(
            flow.ok(
                "lane", "create", "--repo", repo, "--base-branch", "main", "--lane", f"lane-{pathlib.Path(wi).stem}", "--wi", wi
            )
        )
        flow.ok("wi", "start-processing", wi, "--target-repo", repo)
        flow.ok("wi", "commit")
        head = _implement(flow, record, wi)
        manifest = _manifest(flow, [{"name": wi, "commands": [_adopt(flow, wi, head)]}])
        code, result, error = _integrate(flow, record, head, manifest)
        assert code == 0 and result["phase"] == "finalized", error
        heads.append(head)
        groups.append(("--record", record["record_path"], "--wi", wi))

    git_repository.run_git(flow.repo, "update-ref", "refs/remotes/origin/main", base)
    code, _, error = _check_publication(flow, base, heads[1], *groups[1])
    assert code == 1 and "実送信範囲に最終化を証明できないcommit" in error and heads[0] in error
    code, out, error = _check_publication(flow, base, heads[1], *groups[0], *groups[1])
    assert code == 0, error
    assert json.loads(out)["wis"] == [first, second]

    git_repository.run_git(flow.repo, "update-ref", "refs/remotes/origin/main", heads[0])
    code, out, error = _check_publication(flow, heads[0], heads[1], *groups[1])
    assert code == 0, error
    assert json.loads(out)["wis"] == [second]

    fetch_url = git_repository.git_output(flow.repo, "remote", "get-url", "origin")
    git_repository.run_git(flow.repo, "remote", "set-url", "--push", "origin", "https://github.com/test/push-only.git")
    code, _, error = _check_publication(flow, heads[0], heads[1], *groups[1])
    assert code == 1 and "取得先と送信先が同じ公開先ではない" in error
    git_repository.run_git(flow.repo, "remote", "set-url", "--push", "origin", fetch_url)
    git_repository.run_git(flow.repo, "config", "--unset-all", "remote.origin.fetch")
    git_repository.run_git(flow.repo, "config", "--add", "remote.origin.fetch", "+refs/heads/other:refs/remotes/origin/main")
    code, _, error = _check_publication(flow, heads[0], heads[1], *groups[1])
    assert code == 1 and "同名branch" in error


@pytest.mark.parametrize("scope", ["normal", "published", "shared", "fix", "other", "split", "unknown"])
@pytest.mark.cpu_limit(3.0, reason="集約候補のfast-forwardと代表以外のマージなし最終化を実Gitで対照する。")
def test_publication_checks_finalized_aggregate(flow: _Flow, monkeypatch: pytest.MonkeyPatch, scope: str) -> None:
    allow_lanes(monkeypatch, 2)
    prior, first, second = (_add_awi(flow, title) for title in ("先に送る変更", "代表", "合成する変更"))
    repo = str(flow.repo)
    proof = _published_part(flow, first, second, shared=scope == "shared") if scope in {"published", "shared"} else None
    base = git_repository.git_output(flow.repo, "rev-parse", "HEAD")
    git_repository.run_git(flow.repo, "update-ref", "refs/remotes/origin/main", base)
    participant = _publication_lane(flow, prior, second)
    flow.ok("wi", "start-processing", prior, "--target-repo", repo)
    flow.ok("wi", "commit")
    previous = _implement(flow, participant, prior)
    old = _manifest(
        flow,
        [{"name": prior, "commands": [_adopt(flow, prior, previous)]}, {"name": second, "commands": []}],
        processed_wis=[prior],
    )
    assert _integrate(flow, participant, previous, old)[0] == 0
    assert _integrate(flow, participant, previous, old)[0] == 0
    records = [_publication_lane(flow, first), participant]
    for wi in (first, second):
        flow.ok("wi", "start-processing", wi, "--target-repo", repo)
    for member, scopes in zip(records, ({"other", "split"}, {"fix", "split", "unknown"}), strict=True):
        if scope in scopes:
            work = pathlib.Path(member["worktree"])
            git_repository.run_git(work, "commit", "--allow-empty", "-m", f"fix: {member['lane']}の修正\n\nWI: {prior}")
            if scope == "unknown":
                git_repository.run_git(work, "commit", "--allow-empty", "-m", "fix: 出所不明")
    first_head = _implement(flow, records[0], first)
    second_head = _implement(flow, records[1], second)
    worktree = pathlib.Path(records[0]["worktree"])
    git_repository.run_git(worktree, "merge", "--no-ff", "-m", "レーンを集約", second_head)
    candidate = git_repository.git_output(worktree, "rev-parse", "HEAD")
    flow.ok("wi", "commit")
    participant_wis = [{"name": prior, "commands": []}, {"name": second, "commands": [_adopt(flow, second, second_head)]}]
    manifest = _manifest(flow, participant_wis, processed_wis=[second])
    owner = pathlib.Path(participant["record_path"])
    before = owner.read_bytes()
    code, _, error = flow.atk(
        "lane", "create", "--repo", repo, "--base-branch", "main", "--lane", participant["lane"], "--wi", second
    )
    assert code and previous in error and owner.read_bytes() == before, error
    for flags in (("--check-only",), ("--no-merge", "--check-only"), (), ("--no-merge",)):
        code, _, error = _integrate(flow, participant, second_head, manifest, *flags)
        assert code and previous in error and participant["lane"] in error, error
        assert "次の操作: 前回分を先に送信" in error
        assert owner.read_bytes() == before
        assert git_repository.git_output(flow.repo, "rev-parse", "HEAD") == previous
    code, out, error = _check_publication(flow, base, previous, "--record", str(owner), "--wi", prior)
    assert code == 0 and json.loads(out)["wis"] == [prior], error
    git_repository.run_git(flow.repo, "update-ref", "refs/remotes/origin/main", previous)
    base = previous
    assert _integrate(flow, participant, second_head, manifest, "--check-only")[0] == 0
    git_repository.run_git(flow.repo, "update-ref", "-d", "refs/remotes/origin/main")
    code, _, error = _integrate(flow, participant, second_head, manifest)
    assert code and previous in error and owner.read_bytes() == before, error
    git_repository.run_git(flow.repo, "update-ref", "refs/remotes/origin/main", previous)
    manifest = _manifest(flow, [{"name": first, "commands": [_adopt(flow, first, first_head)]}])
    code, result, error = _integrate(flow, records[0], candidate, manifest)
    assert code == 0 and result["phase"] == "finalized", error

    def check(*pairs: tuple[str, str]) -> tuple[int, str, str]:
        return _check_publication(flow, base, candidate, *[arg for rec, wi in pairs for arg in ("--record", rec, "--wi", wi)])

    primary = (records[0]["record_path"], first)
    secondary = (records[1]["record_path"], second)
    assert check(primary)[0] == 1
    assert check(primary, secondary)[0] == 1
    manifest = _manifest(flow, participant_wis, processed_wis=[second])
    code, result, error = _integrate(flow, records[1], second_head, manifest, "--no-merge")
    assert code == 0 and result["phase"] == "finalized", error
    if scope in {"fix", "other", "split", "unknown"}:
        args = ("--record", primary[0], "--record", secondary[0], "--wi", first, "--wi", second)
        correction = ("--wi", prior)
        code, out, error = _check_publication(flow, base, candidate, *args, *correction)
        if scope != "fix":
            assert code == 1 and not out, (out, error)
            return
        assert code == 0, error
        data = json.loads(out)
        assert (data["base"], data["candidate"], sorted(data["wis"])) == (base, candidate, sorted([first, second, prior]))
        for extra in ((), correction * 2):
            code, out, error = _check_publication(flow, base, candidate, *args, *extra)
            assert code == 1 and not out, (out, error)
        code, out, error = _check_publication(flow, base, candidate, "--record", secondary[0], "--wi", second, *correction)
        assert code == 1 and not out and "最終化を証明できない" in error
        with pytest.raises(AssertionError, match="延期と報告したWI"):
            _integrated_report(flow, owner, participant["lane"], second_head, prior, second_head, integrated=candidate)
        # 受理で拒否される報告を直接保存し、公開前検査も同じ不一致で止めることを確かめる。  pyfltr: allow-comment
        report = lane_report.save(
            owner,
            lane_report.LaneReport.model_validate_json((flow.tmp / "integrated.json").read_text(encoding="utf-8")),
        )
        code, out, error = _check_publication(flow, base, candidate, *args, *correction)
        assert code == 1 and not out and "延期WI" in error
        report.unlink()
        _check_correction_source(flow, base, candidate, (*args, *correction), prior, monkeypatch)
        return
    code, out, error = check(primary, secondary)
    if proof:
        assert code == 1 and proof["prior"] in error
        proof.update(
            base=base,
            candidate=candidate,
            consumer_source=_pin(wi_entry_files.entry_path(flow.notes, first)),
            prior_source=_pin(wi_entry_files.entry_path(flow.notes, proof["prior"])),
        )

        def verify(**override: Any) -> tuple[int, str, str]:
            path = flow.tmp / "published.json"
            path.write_text(json.dumps(proof | override), encoding="utf-8")
            return _check_publication(
                flow,
                base,
                candidate,
                "--record",
                primary[0],
                "--record",
                secondary[0],
                "--wi",
                first,
                "--wi",
                second,
                "--published-part",
                _pin(path),
            )

        code, out, error = verify()
        if scope == "shared":
            assert code == 1 and proof["prior"] in error and not out
            return
        assert code == 0, error
        assert json.loads(out)["observations"][0]["observation_only"] == proof["observation_only"]
        assert json.loads(out)["prerequisites"] == [proof["prior"]]
        for invalid in (
            {"uses": "原文にない利用"},
            {"remaining": ""},
            {"integrated": candidate},
            {"changes": proof["changes"][:1]},
            {"changes": proof["changes"][1:]},
            {"observation_only": []},
            {"base": candidate},
        ):
            assert verify(**invalid)[0] == 1
        plan = pathlib.Path(proof["plan"].partition(":")[2])
        original = plan.read_bytes()
        check_history = lane_published_part.PublishedPart.check_history

        def replace_plan(part: lane_published_part.PublishedPart, work: pathlib.Path, recorded: str) -> None:
            check_history(part, work, recorded)
            plan.write_bytes(original + b"changed")

        with monkeypatch.context() as patch:
            patch.setattr(lane_published_part.PublishedPart, "check_history", replace_plan)
            assert verify()[0] == 1
        plan.write_bytes(original)
        reports = lane_report.reports_directory(pathlib.Path(primary[0]))
        reports.mkdir(exist_ok=True)
        lane = f"lane-{pathlib.Path(proof['prior']).stem}"
        report = reports / f"{lane}-1-integrated.json"
        report.write_text(
            json.dumps(
                {
                    "lane_id": lane,
                    "phase": "integrated",
                    "head": base,
                    "integrated_head": base,
                    "summary": "別の延期",
                    "outcome": {
                        "plans": [],
                        "adopted": [],
                        "rejected": [],
                        "deferred": [{"awi": proof["prior"], "commit": proof["changes"][0]["commit"]}],
                        "agent_docs": [],
                        "agent_docs_total": [],
                    },
                }
            ),
            encoding="utf-8",
        )
        assert verify()[0] == 1
    assert code == 0, error
    assert json.loads(out)["candidate"] == candidate and json.loads(out)["wis"] == [first, second]


@pytest.mark.parametrize("extra", ["", "unknown", "tagged"])
@pytest.mark.cpu_limit(4.0, reason="代表の修正とWIのない参加レーンを含む3レーンの集約を実Gitで統合し、帰属を対照する。")
def test_publication_attributes_aggregate_with_correction_and_idle_lane(
    flow: _Flow, monkeypatch: pytest.MonkeyPatch, extra: str
) -> None:
    allow_lanes(monkeypatch, 3)
    prior, first, idle, second = (_add_awi(flow, title) for title in ("修正元", "代表", "未着手", "参加"))
    repo = str(flow.repo)
    git_repository.run_git(
        flow.repo, "update-ref", "refs/remotes/origin/main", git_repository.git_output(flow.repo, "rev-parse", "HEAD")
    )
    primary = _publication_lane(flow, prior, first)
    flow.ok("wi", "start-processing", prior, "--target-repo", repo)
    flow.ok("wi", "commit")
    previous = _implement(flow, primary, prior)
    old = _manifest(
        flow,
        [{"name": prior, "commands": [_adopt(flow, prior, previous)]}, {"name": first, "commands": []}],
        processed_wis=[prior],
    )
    assert _integrate(flow, primary, previous, old)[0] == 0
    git_repository.run_git(flow.repo, "update-ref", "refs/remotes/origin/main", previous)
    quiet, member = _publication_lane(flow, idle), _publication_lane(flow, second)
    for wi in (first, second):
        flow.ok("wi", "start-processing", wi, "--target-repo", repo)
    flow.ok("wi", "commit")
    work = pathlib.Path(primary["worktree"])
    git_repository.run_git(work, "commit", "--allow-empty", "-m", f"fix: CIの修正\n\nWI: {prior}")
    if extra == "unknown":
        git_repository.run_git(work, "commit", "--allow-empty", "-m", "fix: 出所不明")
    first_head = _implement(flow, primary, first)
    for message in ("fix: 受付の修正", f"docs: 受付の追記\n\nWI: {second}" if extra == "tagged" else "docs: 受付の追記"):
        git_repository.run_git(pathlib.Path(quiet["worktree"]), "commit", "--allow-empty", "-m", message)
    quiet_head = git_repository.git_output(pathlib.Path(quiet["worktree"]), "rev-parse", "HEAD")
    second_head = _implement(flow, member, second)
    for head in (quiet_head, second_head):
        git_repository.run_git(work, "merge", "--no-ff", "-m", "レーンを集約", head)
    candidate = git_repository.git_output(work, "rev-parse", "HEAD")
    manifest = _manifest(
        flow,
        [{"name": first, "commands": [_adopt(flow, first, first_head)]}, {"name": prior, "commands": []}],
        processed_wis=[first],
    )
    code, result, error = _integrate(flow, primary, candidate, manifest)
    assert code == 0 and result["phase"] == "finalized", error
    for record, head, rows, processed in (
        (quiet, quiet_head, [{"name": idle, "commands": []}], []),
        (member, second_head, [{"name": second, "commands": [_adopt(flow, second, second_head)]}], [second]),
    ):
        code, result, error = _integrate(flow, record, head, _manifest(flow, rows, processed_wis=processed), "--no-merge")
        assert code == 0 and result["phase"] == "finalized", error
    names = ("--wi", first, "--wi", second, "--wi", prior)
    everyone = [arg for record in (quiet, member, primary) for arg in ("--record", record["record_path"])]
    code, out, error = _check_publication(flow, previous, candidate, *everyone, *names)
    if extra:
        assert code == 1 and not out and ("出所" if extra == "unknown" else "確定できない") in error, (out, error)
        return
    assert code == 0, error
    assert sorted(json.loads(out)["wis"]) == sorted([first, second, prior])
    # WIのない参加レーンを渡さなければ、その寄与は代表の修正の出所として説明できない。  pyfltr: allow-comment
    without = [arg for record in (primary, member) for arg in ("--record", record["record_path"])]
    code, out, error = _check_publication(flow, previous, candidate, *without, *names)
    assert code == 1 and not out and "出所" in error and quiet_head in error and second_head not in error, (out, error)


def _check_correction_source(
    flow: _Flow, base: str, candidate: str, args: tuple[str, ...], prior: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = wi_entry_files.entry_path(flow.notes, prior, state="adopted")
    original = source.read_text(encoding="utf-8")
    read_record = lane_report.read_record
    seen: set[pathlib.Path] = set()

    def change_source(path: pathlib.Path) -> dict[str, Any]:
        if path in seen:
            source.write_text(original + "更新", encoding="utf-8")
        seen.add(path)
        return read_record(path)

    with monkeypatch.context() as patch:
        patch.setattr(lane_report, "read_record", change_source)
        code, out, error = _check_publication(flow, base, candidate, *args)
        assert code == 1 and not out and "照合中" in error
    line = next(line for line in original.splitlines() if line.startswith("- 対応commit: "))
    for changed in (
        original.replace("state: adopted", "state: rejected"),
        original.replace("github.com/test/repo", "github.com/test/other"),
        original.replace(line, ""),
        original.replace(line, f"{line}\n- 対応commit: {candidate}"),
    ):
        source.write_text(changed, encoding="utf-8")
        git_repository.run_git(flow.notes, "commit", "-am", "修正元の対照")
        code, out, error = _check_publication(flow, base, candidate, *args)
        assert code == 1 and not out, (out, error)


def _published_part(flow: _Flow, first: str, second: str, *, shared: bool) -> dict[str, Any]:
    prior, outstanding = (_add_awi(flow, name) for name in ("公開済み", "観測先"))
    for dependent, prerequisite in [(prior, outstanding), (first, prior), *([(second, prior)] if shared else [])]:
        flow.ok("wi", "set-dependencies", dependent, "--add", prerequisite, "--target-repo", str(flow.repo))
    git_repository.run_git(flow.repo, "switch", "-c", "earlier")
    changes = []
    for name, line in (("src/value.py", "VALUE = 3"), ("guide.md", "値の使い方")):
        (flow.repo / name).write_text(line + "\n", encoding="utf-8")
        git_repository.run_git(flow.repo, "add", name)
        git_repository.run_git(flow.repo, "commit", "-m", f"先行の実装\n\nWI: {prior}")
        changes.append({"commit": git_repository.git_output(flow.repo, "rev-parse", "HEAD"), "path": name, "line": line})
    git_repository.run_git(flow.repo, "switch", "main")
    git_repository.run_git(flow.repo, "merge", "--no-ff", "-m", "先行を統合", "earlier")
    lane = f"lane-{pathlib.Path(prior).stem}"
    plan = flow.notes / "plans/2026/12/12-1646_先行.md"
    plan.parent.mkdir(parents=True, exist_ok=True)
    plan.write_text(f"---\nlaunch_route: process-wi {lane}\nrelated_wis:\n  - {prior}\n---\n\n# 先行\n", encoding="utf-8")
    draft = flow.tmp / "resume.md"
    draft.write_text(
        f"## 反映後の観測の再開記録\n\n- 再開区分: 反映後の観測だけが残る\n- 実装commit: {changes[-1]['commit']}\n"
        f"- 計画: {plan.name}\n- 残る条件: 稼働の観測\n",
        encoding="utf-8",
    )
    flow.ok("wi", "edit", prior, "--append", "--body-file", str(draft), "--target-repo", str(flow.repo))
    git_repository.run_git(flow.notes, "add", "plans")
    git_repository.run_git(flow.notes, "commit", "-m", "計画を保存")
    return {
        "consumer": first,
        "prior": prior,
        "plan": _pin(plan),
        "integrated": git_repository.git_output(flow.repo, "rev-parse", "HEAD"),
        "uses": "src/代表.py",
        "provided": "src/公開済み.py",
        "remaining": "稼働の観測",
        "reason": "代表は定数だけを使い、稼働の観測結果を使わない",
        "observation_only": [outstanding],
        "changes": changes,
    }


@pytest.mark.cpu_limit(3.0, reason="実Gitで同じレーンを2回統合し、送信済みの前便分を重ねた旧形の所有登録を照合する。")
def test_publication_excludes_wis_processed_by_sent_previous_integration(flow: _Flow) -> None:
    """当回の処置済みWIへ送信済みの前便分を重ねて最終化した所有登録は、当回分だけを公開集合として照合する。

    統合の入力検査が重複を拒否する前に最終化された記録の形を、所有登録の当回の入力を書き換えて再現する。
    pyfltr: allow-comment
    """
    previous, current = _add_awi(flow, "前便"), _add_awi(flow, "当回")
    repo = str(flow.repo)
    published = git_repository.git_output(flow.repo, "rev-parse", "HEAD")
    git_repository.run_git(flow.repo, "update-ref", "refs/remotes/origin/main", published)
    lane = _publication_lane(flow, previous, current)
    owner = pathlib.Path(lane["record_path"])
    for wi in (previous, current):
        flow.ok("wi", "start-processing", wi, "--target-repo", repo)
    flow.ok("wi", "commit")
    first = _implement(flow, lane, previous)
    rows = [{"name": previous, "commands": [_adopt(flow, previous, first)]}, {"name": current, "commands": []}]
    code, result, error = _integrate(flow, lane, first, _manifest(flow, rows, processed_wis=[previous]))
    assert code == 0 and result["phase"] == "finalized", error
    sent = git_repository.git_output(flow.repo, "rev-parse", "HEAD")
    report = {
        "lane_id": owner.stem,
        "phase": "integrated",
        "head": first,
        "integrated_head": sent,
        "summary": "前便",
        "outcome": {
            "plans": [],
            "adopted": [previous],
            "rejected": [],
            "deferred": [],
            "agent_docs": [],
            "agent_docs_total": [],
        },
    }
    (flow.tmp / "previous.json").write_text(json.dumps(report), encoding="utf-8")
    flow.ok("lane", "report", "--record", str(owner), "--file", str(flow.tmp / "previous.json"))
    git_repository.run_git(flow.repo, "update-ref", "refs/remotes/origin/main", sent)

    second = _implement(flow, lane, current)
    rows = [{"name": previous, "commands": []}, {"name": current, "commands": [_adopt(flow, current, second)]}]
    code, result, error = _integrate(flow, lane, second, _manifest(flow, rows, processed_wis=[current]))
    assert code == 0 and result["phase"] == "finalized", error
    candidate = git_repository.git_output(flow.repo, "rev-parse", "HEAD")
    stored = json.loads(owner.read_text(encoding="utf-8"))
    stored["integration"]["input"]["manifest"]["processed_wis"] = [previous, current]
    owner.write_text(json.dumps(stored), encoding="utf-8")

    code, out, error = _check_publication(flow, sent, candidate, "--record", str(owner), "--wi", current)
    assert code == 0, error
    assert json.loads(out)["wis"] == [current] and json.loads(out)["carried_over"] == [previous]
    # 前便を送信していなければ、前便のtrailerが送信範囲に入り、前便分は除かない。  pyfltr: allow-comment
    git_repository.run_git(flow.repo, "update-ref", "refs/remotes/origin/main", published)
    code, _, error = _check_publication(flow, published, candidate, "--record", str(owner), "--wi", current)
    assert code == 1 and "公開対象のWI集合が今回の統合の公開集合と一致しない" in error
