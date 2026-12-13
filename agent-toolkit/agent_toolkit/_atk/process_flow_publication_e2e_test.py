"""最終化したレーンを公開前に照合する公開CLIの通し試験。  pyfltr: allow-comment"""

from __future__ import annotations

import hashlib
import json
import pathlib
import subprocess
import sys
from typing import Any

import pytest

from agent_toolkit._atk import lane_publication, lane_report
from agent_toolkit._testing import git_repository, wi_entry_files
from agent_toolkit._testing.lane_support import allow_lanes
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


def _check_publication(flow: _Flow, base: str, candidate: str, *args: str) -> tuple[int, str, str]:
    return flow.atk(*_publication_args(flow, base, candidate, *args))


def _publication_args(flow: _Flow, base: str, candidate: str, *args: str) -> tuple[str, ...]:
    return (
        "run-script",
        "check-lane-publication",
        "--",
        "--work-dir",
        str(flow.repo),
        "--branch",
        "main",
        "--repository",
        "github.com/test/repo",
        "--base",
        base,
        "--candidate",
        candidate,
        *args,
    )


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
        check_history = lane_publication.PublishedPart.check_history

        def replace_plan(part: lane_publication.PublishedPart, work: pathlib.Path, recorded: str) -> None:
            check_history(part, work, recorded)
            plan.write_bytes(original + b"changed")

        with monkeypatch.context() as patch:
            patch.setattr(lane_publication.PublishedPart, "check_history", replace_plan)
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


def _publication_lane(flow: _Flow, first: str, *other: str) -> dict[str, Any]:
    return json.loads(
        flow.ok(
            "lane",
            "create",
            "--repo",
            str(flow.repo),
            "--base-branch",
            "main",
            "--lane",
            f"lane-{pathlib.Path(first).stem}",
            *[arg for wi in (first, *other) for arg in ("--wi", wi)],
        )
    )


def _observation_resume(flow: _Flow, wi: str, commit: str, *, mode: str = "反映後の観測だけが残る") -> None:
    draft = flow.tmp / "resume.md"
    draft.write_text(
        f"## 反映後の観測の再開記録\n\n- 再開区分: {mode}\n- 実装commit: {commit}\n- 確認期限: 2099-01-01T00:00:00+09:00\n",
        encoding="utf-8",
    )
    flow.ok("wi", "edit", wi, "--append", "--body-file", str(draft), "--target-repo", str(flow.repo))
    flow.ok("wi", "commit")


def _integrated_report(
    flow: _Flow,
    owner: pathlib.Path,
    lane: str,
    head: str,
    deferred: str,
    commit: str,
    *others: tuple[str, str],
    integrated: str | None = None,
) -> pathlib.Path:
    payload = {
        "lane_id": lane,
        "phase": "integrated",
        "head": head,
        "integrated_head": integrated or head,
        "summary": "観測の再開を残す",
        "outcome": {
            "plans": [],
            "adopted": [],
            "rejected": [],
            "deferred": [{"awi": name, "commit": oid} for name, oid in ((deferred, commit), *others)],
            "agent_docs": [],
            "agent_docs_total": [],
        },
    }
    path = flow.tmp / "integrated.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    output = flow.ok("lane", "report", "--record", str(owner), "--file", str(path))
    return pathlib.Path(json.loads(output)["report"])


@pytest.mark.parametrize("mixed", [False, True], ids=["deferred-only", "mixed"])
@pytest.mark.cpu_limit(4.0, reason="正規CLIで延期の統合と報告、次の通常統合、公開前照合までを対照する。")
def test_publication_checks_deferred_adopt_without_selection(flow: _Flow, monkeypatch: pytest.MonkeyPatch, mixed: bool) -> None:
    allow_lanes(monkeypatch, 2)
    repo = str(flow.repo)
    deferred, regular, idle, correction = (_add_awi(flow, title) for title in ("延期", "採用", "未処置", "後続の修正"))
    lane = _publication_lane(flow, deferred, regular, idle)
    for wi in (deferred, regular) if mixed else (deferred,):
        flow.ok("wi", "start-processing", wi, "--target-repo", repo)
    flow.ok("wi", "commit")
    reviewed = _implement(flow, lane, deferred)
    processed = []
    if mixed:
        reviewed = _implement(flow, lane, regular)
        processed = [_adopt(flow, regular, reviewed)]
    _advance_target(flow)
    base = git_repository.git_output(flow.repo, "rev-parse", "HEAD")
    git_repository.run_git(flow.repo, "update-ref", "refs/remotes/origin/main", base)
    manifest = _manifest(
        flow,
        [{"name": deferred, "commands": []}, {"name": regular, "commands": processed}, {"name": idle, "commands": []}],
        processed_wis=[regular] if mixed else [],
    )
    owner = pathlib.Path(lane["record_path"])
    names = [regular, deferred] if mixed else [deferred]
    args = ("--record", str(owner), *[arg for name in names for arg in ("--wi", name)])
    assert _check_publication(flow, base, reviewed, *args)[0] == 1
    code, integrated, err = _integrate(flow, lane, reviewed, manifest)
    assert code == 0 and integrated["phase"] == "finalized", err
    head = integrated["integrated_head"]
    assert reviewed != head
    assert not git_repository.git_output(flow.repo, "show", "-s", "--format=%(trailers:key=WI,valueonly)", head)
    code, out, err = _check_publication(flow, base, head, *args)
    assert code == 1 and not out and "当回の統合報告と対象AWIの最新の観測再開記録" in err
    assert "選定原本のある割当はpick-wi-check" in err
    _observation_resume(flow, deferred, head)
    report = _integrated_report(flow, owner, lane["lane"], head, deferred, head)

    paths = (owner, report, wi_entry_files.entry_path(flow.notes, deferred, state="processing"))
    snapshot = [path.read_bytes() for path in paths]
    notes = git_repository.git_output(flow.notes, "show-ref")
    refs = git_repository.git_output(flow.repo, "show-ref")
    code, out, err = _check_publication(flow, base, head, *args)
    assert code == 0, err
    assert json.loads(out)["wis"] == names and json.loads(out)["candidate"] == head
    code, _, err = flow.atk(
        "lane", "create", "--repo", repo, "--base-branch", "main", "--lane", lane["lane"], "--wi", regular, "--wi", idle
    )
    assert code == 2 and head in err
    assert _check_publication(flow, base, head, *args)[0] == 0
    assert [path.read_bytes() for path in paths] == snapshot
    assert git_repository.git_output(flow.notes, "show-ref") == notes
    assert git_repository.git_output(flow.repo, "show-ref") == refs
    assert _check_publication(flow, base, head, *args, "--wi", idle)[0] == 1

    if mixed:
        return

    later = _publication_lane(flow, correction)
    flow.ok("wi", "start-processing", correction, "--target-repo", repo)
    flow.ok("wi", "commit")
    candidate = _implement(flow, later, correction)
    manifest = _manifest(flow, [{"name": correction, "commands": [_adopt(flow, correction, candidate)]}])
    code, integrated, err = _integrate(flow, later, candidate, manifest)
    assert code == 0 and integrated["phase"] == "finalized", err
    later_args = ("--record", later["record_path"], "--wi", correction)
    assert _check_publication(flow, base, candidate, *later_args)[0] == 1
    argv = _publication_args(flow, base, candidate, *args, *later_args)
    launcher = pathlib.Path(__file__).parents[1] / "atk.py"
    run = subprocess.run([sys.executable, str(launcher), *argv], capture_output=True, text=True, check=False)
    assert run.returncode == 0, run.stderr
    assert json.loads(run.stdout)["wis"] == [deferred, correction]
    assert json.loads(run.stdout)["candidate"] == candidate
    assert [path.read_bytes() for path in paths] == snapshot
    saved = json.loads(snapshot[0])
    data = json.loads(snapshot[1])
    for path, bad, expected in (
        (owner, {**saved, "integration": {**saved["integration"], "phase": "verified"}}, "最終化されていない"),
        (owner, {**saved, "integration": {**saved["integration"], "integrated_head": candidate}}, "公開対象"),
        (owner, {**saved, "wis": [idle]}, "帰属しない"),
        (report, {**data, "lane_id": later["lane"]}, "統合報告"),
        (report, {**data, "integrated_head": candidate}, "公開対象"),
        (report, {**data, "outcome": {**data["outcome"], "deferred": [{"awi": deferred, "commit": candidate}]}}, "帰属しない"),
    ):
        original = path.read_bytes()
        path.write_text(json.dumps(bad), encoding="utf-8")
        code, out, err = _check_publication(flow, base, candidate, *args, *later_args)
        assert code == 1 and not out and expected in err, (expected, err)
        path.write_bytes(original)

    def change_report(value: lane_report.LaneReport) -> list[str]:
        report.write_text(json.dumps({**data, "summary": "更新"}), encoding="utf-8")
        return original_fields(value)

    def change_notes(value: lane_report.LaneReport) -> list[str]:
        git_repository.run_git(flow.notes, "commit", "--allow-empty", "-m", "照合中にnotesを進める")
        return original_fields(value)

    original_fields = lane_report.field_problems
    for change, diagnostic in ((change_report, "統合報告が変わった"), (change_notes, "private-notesの先端が変わった")):
        with monkeypatch.context() as patch:
            patch.setattr(lane_report, "field_problems", change)
            code, out, err = _check_publication(flow, base, candidate, *args, *later_args)
            assert code == 1 and not out and diagnostic in err
            assert "記録やrefが変わったら入力を取り直す" in err
        report.write_bytes(snapshot[1])
    flow.ok("wi", "commit")

    for replacement in ("a" * 40, candidate):
        _observation_resume(flow, deferred, replacement)
        code, out, err = _check_publication(flow, base, candidate, *args, *later_args)
        assert code == 1 and not out and "最新の観測再開記録" in err
    _observation_resume(flow, deferred, head, mode="再実装へ戻す")
    code, out, err = _check_publication(flow, base, candidate, *args, *later_args)
    assert code == 1 and not out and "最新の観測再開記録" in err
    _observation_resume(flow, deferred, head)
    flow.ok("wi", "adopt", deferred, "--commit", head, "--target-repo", repo)
    flow.ok("wi", "commit")
    code, out, err = _check_publication(flow, base, candidate, *args, *later_args)
    assert code == 1 and not out and "最新の観測再開記録" in err


@pytest.mark.parametrize("extra", ["", "unknown", "missing", "mixed"])
@pytest.mark.cpu_limit(4.0, reason="採用・公開済みの同じAWIを再統合し、修正単独と通常の統合を重ねた候補を照合する。")
def test_publication_checks_ci_fix(flow: _Flow, monkeypatch: pytest.MonkeyPatch, extra: str) -> None:
    allow_lanes(monkeypatch, 2)
    wi, idle, later = (_add_awi(flow, title) for title in ("既採用", "未処置", "次の通常処置"))
    lane = _publication_lane(flow, wi, idle)
    flow.ok("wi", "start-processing", wi, "--target-repo", str(flow.repo))
    flow.ok("wi", "commit")
    base = _implement(flow, lane, wi)
    rows = [{"name": wi, "commands": []}, {"name": idle, "commands": []}]
    initial = [{"name": wi, "commands": [_adopt(flow, wi, base)]}, rows[1]]
    code, result, err = _integrate(flow, lane, base, _manifest(flow, initial, processed_wis=[wi]))
    assert code == 0 and result["phase"] == "finalized", err
    git_repository.run_git(flow.repo, "update-ref", "refs/remotes/origin/main", base)
    work = pathlib.Path(lane["worktree"])
    if extra in {"missing", "mixed"}:
        git_repository.run_git(work, "commit", "--allow-empty", "-m", "fix: 出所不明")
    if extra != "missing":
        name = "20261201-000000-099.md" if extra == "unknown" else wi
        git_repository.run_git(work, "commit", "--allow-empty", "-m", f"fix: CI修正\n\nWI: {name}")
    head = git_repository.git_output(work, "rev-parse", "HEAD")
    manifest = _manifest(flow, rows, processed_wis=[])
    code, result, err = _integrate(flow, lane, head, manifest, "--restart-review")
    assert code == 0 and result["phase"] == "finalized", err
    owner = pathlib.Path(lane["record_path"])
    args = ("--record", str(owner), "--wi", wi)
    paths = (owner, wi_entry_files.entry_path(flow.notes, wi, state="adopted"))
    snapshot = [path.read_bytes() for path in paths]
    refs = [git_repository.git_output(repo, "show-ref") for repo in (flow.repo, flow.notes)]
    code, out, err = _check_publication(flow, base, head, *args)
    assert [path.read_bytes() for path in paths] == snapshot
    assert [git_repository.git_output(repo, "show-ref") for repo in (flow.repo, flow.notes)] == refs
    if extra:
        assert code == 1 and not out, (out, err)
        return
    assert code == 0, err
    data = json.loads(out)
    assert (data["base"], data["candidate"], data["wis"]) == (base, head, [wi])
    saved = json.loads(snapshot[0])
    state = saved["integration"]
    inputs = state["input"]
    incomplete = {**inputs, "manifest": {**inputs["manifest"], "wis": rows[1:]}}
    for change in (
        {"wis": [idle]},
        {"integration": {**state, "input": incomplete}},
        {"integration": {**state, "phase": "verified"}},
        {"integration": {**state, "input": {**inputs, "branch": "other"}}},
    ):
        owner.write_text(json.dumps({**saved, **change}), encoding="utf-8")
        code, out, err = _check_publication(flow, base, head, *args)
        assert code == 1 and not out, (out, err)
    owner.write_bytes(snapshot[0])

    second = _publication_lane(flow, later)
    flow.ok("wi", "start-processing", later, "--target-repo", str(flow.repo))
    flow.ok("wi", "commit")
    candidate = _implement(flow, second, later)
    manifest = _manifest(flow, [{"name": later, "commands": [_adopt(flow, later, candidate)]}])
    code, result, err = _integrate(flow, second, candidate, manifest)
    assert code == 0 and result["phase"] == "finalized", err
    both = (*args, "--record", second["record_path"], "--wi", later)
    launcher = pathlib.Path(__file__).parents[1] / "atk.py"
    argv = _publication_args(flow, base, candidate, *both)
    run = subprocess.run([sys.executable, str(launcher), *argv], capture_output=True, text=True, check=False)
    assert run.returncode == 0, run.stderr
    data = json.loads(run.stdout)
    assert (data["base"], data["candidate"], data["wis"]) == (base, candidate, [wi, later])
    assert [path.read_bytes() for path in paths] == snapshot
    original = snapshot[1].decode()
    missing = "20261201-000000-099.md"
    paths[1].write_text(original.replace("state: adopted", f"state: adopted\ndepends_on: [{missing}]"), encoding="utf-8")
    git_repository.run_git(flow.notes, "commit", "-am", "先行欠落の対照")
    code, out, err = _check_publication(flow, base, candidate, *both)
    assert code == 1 and not out and missing in err, err
    line = next(line for line in original.splitlines() if line.startswith("- 対応commit: "))
    for replacement in ("", f"- 対応commit: {head}", f"{line}\n- 対応commit: {candidate}"):
        paths[1].write_text(original.replace(line, replacement), encoding="utf-8")
        git_repository.run_git(flow.notes, "commit", "-am", "採用記録の対照")
        code, out, err = _check_publication(flow, base, candidate, *both)
        assert code == 1 and not out, (out, err)


def _pin(path: pathlib.Path) -> str:
    return f"{hashlib.sha256(path.read_bytes()).hexdigest()}:{path}"


@pytest.mark.parametrize("order", ["later", "earlier", "overlap"])
@pytest.mark.cpu_limit(5.0, reason="前便の延期とCI修正の再統合を公開CLIで作り、証拠の差し替えと別レーンの統合を照合する。")
def test_publication_checks_deferred_ci_fix(flow: _Flow, monkeypatch: pytest.MonkeyPatch, order: str) -> None:
    allow_lanes(monkeypatch, 2)
    prior, wi, later = (_add_awi(flow, title) for title in ("prior", "fix", "later"))
    repo = str(flow.repo)
    flow.ok("wi", "set-dependencies", wi, "--add", prior, "--target-repo", repo)
    lane = _publication_lane(flow, prior, wi)
    other = _publication_lane(flow, later) if order != "later" else None
    for name in (prior, wi):
        flow.ok("wi", "start-processing", name, "--target-repo", repo)
    flow.ok("wi", "commit")
    first = _implement(flow, lane, prior)
    base = _implement(flow, lane, wi)
    rows = [{"name": name, "commands": []} for name in (prior, wi)]
    code, _, err = _integrate(flow, lane, base, _manifest(flow, rows, processed_wis=[]))
    assert code == 0, err
    owner = pathlib.Path(lane["record_path"])
    _observation_resume(flow, prior, first)
    _observation_resume(flow, wi, base)
    report = _integrated_report(flow, owner, lane["lane"], base, wi, base, (prior, first))
    git_repository.run_git(flow.repo, "update-ref", "refs/remotes/origin/main", base)
    work = pathlib.Path(lane["worktree"])
    start = base
    if other:
        flow.ok("wi", "start-processing", later, "--target-repo", repo)
        flow.ok("wi", "commit")
        change = _implement(flow, other, later)
        tree = pathlib.Path(other["worktree"])
        git_repository.run_git(tree, "merge", "--no-ff", "-m", "CI入力を第2親にする", base)
        if order == "overlap":
            (tree / "src/fix.py").write_text("VALUE = 3\n", encoding="utf-8")
            git_repository.commit_all(tree, f"feat: 同じファイルを変更\n\nWI: {later}")
        start = git_repository.git_output(tree, "rev-parse", "HEAD")
        manifest = _manifest(flow, [{"name": later, "commands": [_adopt(flow, later, change)]}])
        code, _, err = _integrate(flow, other, start, manifest)
        assert code == 0, err
        git_repository.run_git(work, "merge", "--ff-only", start)
    (work / "src/fix.py").write_text("VALUE = 2\n", encoding="utf-8")
    git_repository.commit_all(work, "fix: 観測待ちのCI修正")
    head = git_repository.git_output(work, "rev-parse", "HEAD")
    code, _, err = _integrate(flow, lane, head, _manifest(flow, rows, processed_wis=[]), "--restart-review")
    assert code == 0, err

    def source(filename: str, text: str) -> str:
        path = flow.tmp / filename
        path.write_text(text, encoding="utf-8")
        return _pin(path)

    fix = {"commit": head, "cause": base, "jobs": ["112"], "clause": "条項1", "wis": [wi]}
    proof = {
        "lane": lane["lane"],
        "repository": "github.com/test/repo",
        "ref": "refs/heads/main",
        "base": base,
        "head": head,
        "run": "111",
        "remote": source("remote", f"{base}\trefs/heads/main"),
        "prior": _pin(report),
        "analysis": source("analysis", f"原因分析結果: {base} run 111 job 112 113 114 failure 原因{base}\n修正認可根拠: {wi}"),
        "contract": source("contract", f"## 条項1\n\n- 出典: CI記録 111 job 112、{wi}\n"),
        "review": source(
            "review",
            f"状態: completed\nレビュー開始時点: {start}\nレビューHEAD: {head}\n未解決の指摘数: 0\n"
            "条項1: 達成 — 根拠: src/fix.py:1",
        ),
        "fixes": [fix],
    }
    args = ("--record", str(owner), "--wi", wi)
    assert _check_publication(flow, base, head, *args)[0] == 1
    if other:
        extra = ("--record", other["record_path"], "--wi", later)
        pinned = ("--ci-fix", source("proof.json", json.dumps(proof)))
        code, out, err = _check_publication(flow, base, head, *args, *extra, *pinned)
        if order == "overlap":
            assert code == 1 and not out and "src/fix.py" in err, err
            return
        assert code == 0, err
        assert (json.loads(out)["candidate"], json.loads(out)["wis"]) == (head, [wi, later])
        assert _check_publication(flow, base, head, *extra, *args, *pinned)[0] == 0
        code, out, err = _check_publication(flow, base, head, *args, *pinned)
        assert code == 1 and not out and start in err, err
        review = (flow.tmp / "review").read_text(encoding="utf-8").replace(start, head)
        proof["review"] = source("review", review)
        bad = source("proof.json", json.dumps(proof))
        code, out, err = _check_publication(flow, base, head, *args, *extra, "--ci-fix", bad)
        assert code == 1 and not out and "レビュー" in err, err
        return
    for change in (
        {"fixes": []},
        {"fixes": [{**fix, "jobs": ["999"]}]},
        {"fixes": [{**fix, "jobs": []}]},
        {"fixes": [{**fix, "wis": [prior]}]},
        {"fixes": [{**fix, "commit": first}]},
        {"head": base},
        {"base": first},
        {"analysis": proof["contract"]},
        {"review": proof["analysis"]},
    ):
        bad = source("proof.json", json.dumps({**proof, **change}))
        code, out, err = _check_publication(flow, base, head, *args, "--ci-fix", bad)
        assert code == 1 and not out, err
    args = (*args, "--ci-fix", source("proof.json", json.dumps(proof)))
    paths = [owner, report, *(wi_entry_files.entry_path(flow.notes, name, state="processing") for name in (prior, wi))]
    snapshot = [p.read_bytes() for p in paths]
    refs = [git_repository.git_output(tree, "show-ref") for tree in (flow.repo, flow.notes)]
    code, out, err = _check_publication(flow, base, head, *args)
    assert code == 0, err
    data = json.loads(out)
    assert (data["candidate"], data["wis"], data["prerequisites"]) == (head, [wi], [prior])
    assert snapshot == [p.read_bytes() for p in paths]
    assert refs == [git_repository.git_output(tree, "show-ref") for tree in (flow.repo, flow.notes)]
    second = _publication_lane(flow, later)
    flow.ok("wi", "start-processing", later, "--target-repo", repo)
    flow.ok("wi", "commit")
    candidate = _implement(flow, second, later)
    manifest = _manifest(flow, [{"name": later, "commands": [_adopt(flow, later, candidate)]}])
    assert _integrate(flow, second, candidate, manifest)[0] == 0
    assert _check_publication(flow, base, candidate, *args)[0] == 1
    both = (*args, "--record", second["record_path"], "--wi", later)
    code, out, err = _check_publication(flow, base, candidate, *both)
    assert code == 0 and json.loads(out)["wis"] == [wi, later], err
    for name, original in ((prior, first), (wi, base)):
        _observation_resume(flow, name, candidate)
        code, out, err = _check_publication(flow, base, candidate, *both)
        assert code == 1 and not out and name in err, err
        _observation_resume(flow, name, original)
    _observation_resume(flow, wi, base, mode="再実装へ戻す")
    assert _check_publication(flow, base, candidate, *both)[0] == 1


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


def _deferred_lane(flow: _Flow) -> tuple[str, dict[str, Any], pathlib.Path, str]:
    """延期するAWIと未処置のAWIを割り当て、延期するAWIのtrailerを欠いた実装を1件作る。  pyfltr: allow-comment"""
    repo = str(flow.repo)
    deferred, idle = (_add_awi(flow, title) for title in ("延期", "未処置"))
    lane = _publication_lane(flow, deferred, idle)
    flow.ok("wi", "start-processing", deferred, "--target-repo", repo)
    flow.ok("wi", "commit")
    worktree = pathlib.Path(lane["worktree"])
    (worktree / "src" / "deferred.py").write_text("VALUE = 1\n", encoding="utf-8")
    git_repository.commit_all(worktree, "feat: 延期する実装")
    manifest = _manifest(flow, [{"name": deferred, "commands": []}, {"name": idle, "commands": []}], processed_wis=[])
    return deferred, lane, manifest, git_repository.git_output(worktree, "rev-parse", "HEAD")


def _add_trailer(lane: dict[str, Any], wi: str) -> str:
    worktree = pathlib.Path(lane["worktree"])
    git_repository.run_git(worktree, "commit", "--allow-empty", "--quiet", "-m", f"fix: 延期の対応付け\n\nWI: {wi}")
    return git_repository.git_output(worktree, "rev-parse", "HEAD")


@pytest.mark.parametrize("check_only", [True, False], ids=["check-only", "integrate"])
@pytest.mark.cpu_limit(3.0, reason="正規CLIで延期AWIの観測再開記録を保存し、統合前のtrailer照合を正負で対照する。")
def test_integration_requires_trailer_of_deferred_wi(flow: _Flow, check_only: bool) -> None:
    deferred, lane, manifest, reviewed = _deferred_lane(flow)
    _observation_resume(flow, deferred, reviewed)
    target = git_repository.git_output(flow.repo, "rev-parse", "HEAD")
    extra = ("--check-only",) if check_only else ()
    code, _, err = _integrate(flow, lane, reviewed, manifest, *extra)
    assert code == 2 and "WI: trailerが無い" in err and deferred in err and "--reviewed-head" in err, err
    assert git_repository.git_output(flow.repo, "rev-parse", "HEAD") == target
    fixed = _add_trailer(lane, deferred)
    code, result, err = _integrate(flow, lane, fixed, manifest, *extra)
    assert code == 0, err
    assert result.get("passed") if check_only else result["integrated_head"] == fixed


@pytest.mark.parametrize("case", ["append", "target-advanced", "not-descendant", "advanced-on-retry"])
@pytest.mark.cpu_limit(4.0, reason="未送信の最終化へ補正commitを追加統合し、公開前照合と拒否の組み合わせを正規CLIで対照する。")
def test_integration_appends_to_unsent_finalized_lane(flow: _Flow, case: str) -> None:
    deferred, lane, manifest, reviewed = _deferred_lane(flow)
    base = git_repository.git_output(flow.repo, "rev-parse", "HEAD")
    git_repository.run_git(flow.repo, "update-ref", "refs/remotes/origin/main", base)
    code, integrated, err = _integrate(flow, lane, reviewed, manifest)
    assert code == 0 and integrated["phase"] == "finalized", err
    head = integrated["integrated_head"]
    owner = pathlib.Path(lane["record_path"])
    _observation_resume(flow, deferred, head)
    _integrated_report(flow, owner, lane["lane"], head, deferred, head)
    args = ("--record", str(owner), "--wi", deferred)
    code, _, err = _check_publication(flow, base, head, *args)
    assert code == 1 and "帰属しない" in err, err

    if case == "target-advanced":
        _advance_target(flow)
    if case == "not-descendant":
        git_repository.run_git(pathlib.Path(lane["worktree"]), "reset", "--quiet", "--hard", f"{head}^")
    fixed = _add_trailer(lane, deferred)
    if case in {"target-advanced", "not-descendant"}:
        target = git_repository.git_output(flow.repo, "rev-parse", "HEAD")
        for extra in (("--check-only",), ()):
            code, _, err = _integrate(flow, lane, fixed, manifest, *extra)
            assert code == 2 and "送信を確認できない" in err and head in err, err
        assert git_repository.git_output(flow.repo, "rev-parse", "HEAD") == target
        assert json.loads(owner.read_text(encoding="utf-8"))["integration"]["integrated_head"] == head
        return
    if case == "advanced-on-retry":
        failing = json.loads(manifest.read_text(encoding="utf-8"))
        passing = failing["verification"]
        failing["verification"] = [[sys.executable, "-c", "raise SystemExit(3)"]]
        manifest.write_text(json.dumps(failing), encoding="utf-8")
        code, _, err = _integrate(flow, lane, fixed, manifest)
        assert code == 2 and "verification-0" in err, err
        _advance_target(flow)
        target = git_repository.git_output(flow.repo, "rev-parse", "HEAD")
        manifest.write_text(json.dumps({**failing, "verification": passing}), encoding="utf-8")
        code, _, err = _integrate(flow, lane, fixed, manifest, "--restart-review")
        assert code == 2 and "送信を確認できない" in err and head in err, err
        assert git_repository.git_output(flow.repo, "rev-parse", "HEAD") == target
        assert git_repository.git_output(pathlib.Path(lane["worktree"]), "rev-parse", "HEAD") == fixed
        return

    code, checked, err = _integrate(flow, lane, fixed, manifest, "--check-only")
    assert code == 0 and checked["passed"], err
    code, appended, err = _integrate(flow, lane, fixed, manifest)
    assert code == 0 and appended["phase"] == "finalized", err
    assert appended["integrated_head"] == fixed and appended["verified_base"] == base
    assert git_repository.git_output(flow.repo, "rev-parse", "HEAD") == fixed
    _integrated_report(flow, owner, lane["lane"], fixed, deferred, head)
    code, out, err = _check_publication(flow, base, fixed, *args)
    assert code == 0, err
    assert json.loads(out)["wis"] == [deferred] and json.loads(out)["candidate"] == fixed


@pytest.mark.parametrize("stale", ["reimplement", "other-commit"])
@pytest.mark.cpu_limit(
    3.0, reason="正規CLIで延期AWIの再開記録が未更新の統合報告の拒否と、更新後の受理・公開前照合の通過を対照する。"
)
def test_integrated_report_requires_resume_record_of_deferred_wi(flow: _Flow, stale: str) -> None:
    deferred, lane, manifest, _ = _deferred_lane(flow)
    fixed = _add_trailer(lane, deferred)
    base = git_repository.git_output(flow.repo, "rev-parse", "HEAD")
    git_repository.run_git(flow.repo, "update-ref", "refs/remotes/origin/main", base)
    code, integrated, err = _integrate(flow, lane, fixed, manifest)
    assert code == 0 and integrated["phase"] == "finalized", err
    head = integrated["integrated_head"]
    owner = pathlib.Path(lane["record_path"])
    if stale == "reimplement":
        _observation_resume(flow, deferred, head, mode="再実装へ戻す")
    else:
        _observation_resume(flow, deferred, "a" * 40)
    payload = {
        "lane_id": lane["lane"],
        "phase": "integrated",
        "head": head,
        "integrated_head": head,
        "summary": "観測の再開を残す",
        "outcome": {
            "plans": [],
            "adopted": [],
            "rejected": [],
            "deferred": [{"awi": deferred, "commit": head}],
            "agent_docs": [],
            "agent_docs_total": [],
        },
    }
    source = flow.tmp / "stale-integrated.json"
    source.write_text(json.dumps(payload), encoding="utf-8")
    reports = owner.parent / "reports"
    for extra in ((), ("--force", "--reason", "手動統合の対照")):
        code, out, err = flow.atk("lane", "report", "--record", str(owner), "--file", str(source), *extra)
        assert code == 1 and not out, (out, err)
        assert deferred in err and "atk wi edit" in err and "反映後の観測だけが残る" in err, err
        assert not reports.is_dir() or not list(reports.glob("*.json"))
    _observation_resume(flow, deferred, head)
    _integrated_report(flow, owner, lane["lane"], head, deferred, head)
    code, out, err = _check_publication(flow, base, head, "--record", str(owner), "--wi", deferred)
    assert code == 0, err
    assert json.loads(out)["wis"] == [deferred] and json.loads(out)["candidate"] == head
