"""混在AWIを統合のmanifestで上流待ちへ差し戻した公開単位の公開前検収の通し試験。  pyfltr: allow-comment"""

from __future__ import annotations

import json

import pytest

from agent_toolkit._atk import lane_integration_steps
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.process_flow_publication_support import _check_publication as _check_publication
from agent_toolkit._testing.process_flow_publication_support import _publication_lane as _publication_lane
from agent_toolkit._testing.process_flow_support import _add_awi as _add_awi
from agent_toolkit._testing.process_flow_support import _adopt as _adopt
from agent_toolkit._testing.process_flow_support import _Flow as _Flow
from agent_toolkit._testing.process_flow_support import _flow as _flow
from agent_toolkit._testing.process_flow_support import _implement as _implement
from agent_toolkit._testing.process_flow_support import _integrate as _integrate
from agent_toolkit._testing.process_flow_support import _manifest as _manifest

__all__ = ["_flow"]

pytestmark = pytest.mark.timeout(120)


@pytest.mark.cpu_limit(5.0, reason="実Gitで混在AWIの統合から公開前検収までを通しで確かめる。")
def test_mixed_awi_returned_in_manifest_passes_publication_check(flow: _Flow) -> None:
    repo = str(flow.repo)
    mixed, adopted, upstream = (_add_awi(flow, title) for title in ("混在", "通常採用", "上流依存"))
    git_repository.run_git(flow.repo, "commit", "--allow-empty", "-m", "統合先の基点")
    base = git_repository.git_output(flow.repo, "rev-parse", "HEAD")
    git_repository.run_git(flow.repo, "update-ref", "refs/remotes/origin/main", base)

    lane = _publication_lane(flow, mixed, adopted)
    flow.ok("wi", "start-processing", mixed, adopted, "--target-repo", repo)
    flow.ok("wi", "commit")
    _implement(flow, lane, mixed)
    head = _implement(flow, lane, adopted)
    manifest = _manifest(
        flow,
        [
            {
                "name": mixed,
                "commands": [
                    lane_integration_steps.atk_script(
                        "wi", "set-dependencies", mixed, "--add", upstream, "--target-repo", repo
                    ),
                    lane_integration_steps.atk_script("wi", "return-to-inbox", mixed, "--target-repo", repo),
                ],
            },
            {"name": adopted, "commands": [_adopt(flow, adopted, head)]},
        ],
        processed_wis=[mixed, adopted],
    )
    code, result, error = _integrate(flow, lane, head, manifest)
    assert code == 0 and result["phase"] == "finalized", error

    owner = str(lane["record_path"])
    code, out, error = _check_publication(flow, base, head, "--record", owner, "--wi", mixed, "--wi", adopted)
    assert code == 0, error
    payload = json.loads(out)
    assert payload["wis"] == [mixed, adopted]
    assert payload["prerequisites"] == []
    assert payload["observations"] == [{"wi": mixed, "observation_only": [upstream]}]


@pytest.mark.cpu_limit(5.0, reason="実Gitで統合前からある未終了依存とmanifest外の差し戻しが拒否されることを確かめる。")
def test_mixed_awi_rejects_preexisting_dependency_and_unmanaged_inbox(flow: _Flow) -> None:
    repo = str(flow.repo)
    mixed, prior, upstream, unmanaged = (_add_awi(flow, title) for title in ("混在", "既存先行", "上流依存", "未処置"))
    flow.ok("wi", "set-dependencies", mixed, "--add", prior, "--target-repo", repo)
    git_repository.run_git(flow.repo, "commit", "--allow-empty", "-m", "統合先の基点")
    base = git_repository.git_output(flow.repo, "rev-parse", "HEAD")
    git_repository.run_git(flow.repo, "update-ref", "refs/remotes/origin/main", base)

    lane = _publication_lane(flow, mixed, unmanaged)
    flow.ok("wi", "start-processing", mixed, "--target-repo", repo)
    flow.ok("wi", "commit")
    head = _implement(flow, lane, mixed)
    manifest = _manifest(
        flow,
        [
            {
                "name": mixed,
                "commands": [
                    lane_integration_steps.atk_script(
                        "wi", "set-dependencies", mixed, "--add", upstream, "--target-repo", repo
                    ),
                    lane_integration_steps.atk_script("wi", "return-to-inbox", mixed, "--target-repo", repo),
                ],
            },
            {"name": unmanaged, "commands": []},
        ],
        processed_wis=[mixed],
    )
    code, result, error = _integrate(flow, lane, head, manifest)
    assert code == 0 and result["phase"] == "finalized", error
    owner = str(lane["record_path"])

    # pyfltr: allow-comment 統合前からある未終了依存（prior）は引き続き拒否される。
    code, _, error = _check_publication(flow, base, head, "--record", owner, "--wi", mixed)
    assert code == 1 and prior in error

    # pyfltr: allow-comment commandsが空のinbox WI（unmanaged）は公開集合外として拒否される。
    code, _, error = _check_publication(flow, base, head, "--record", owner, "--wi", mixed, "--wi", unmanaged)
    assert code == 1 and "公開集合と一致しない" in error


@pytest.mark.cpu_limit(5.0, reason="実Gitでmanifestの外で差し戻したWIにmanifestでの差し戻し案内が出ることを確かめる。")
def test_inbox_wi_returned_outside_manifest_guides_to_manifest(flow: _Flow) -> None:
    repo = str(flow.repo)
    outside, adopted = (_add_awi(flow, title) for title in ("事後差戻し", "通常採用"))
    git_repository.run_git(flow.repo, "commit", "--allow-empty", "-m", "統合先の基点")
    base = git_repository.git_output(flow.repo, "rev-parse", "HEAD")
    git_repository.run_git(flow.repo, "update-ref", "refs/remotes/origin/main", base)

    lane = _publication_lane(flow, outside, adopted)
    flow.ok("wi", "start-processing", outside, adopted, "--target-repo", repo)
    flow.ok("wi", "commit")
    _implement(flow, lane, outside)
    head = _implement(flow, lane, adopted)
    # pyfltr: allow-comment 統合の受理後にmanifest外でinboxへ戻したケース。
    manifest = _manifest(
        flow,
        [
            {
                "name": outside,
                "commands": [lane_integration_steps.atk_script("wi", "set-dependencies", outside, "--target-repo", repo)],
            },
            {"name": adopted, "commands": [_adopt(flow, adopted, head)]},
        ],
        processed_wis=[outside, adopted],
    )
    code, result, error = _integrate(flow, lane, head, manifest)
    assert code == 0 and result["phase"] == "finalized", error

    flow.ok("wi", "return-to-inbox", outside, "--target-repo", repo)
    owner = str(lane["record_path"])
    code, _, error = _check_publication(flow, base, head, "--record", owner, "--wi", outside, "--wi", adopted)
    assert code == 1 and "manifestのcommands" in error and outside in error


@pytest.mark.cpu_limit(5.0, reason="実Gitで成果なしのreturn-to-inbox WIが公開集合から外れることを確かめる。")
def test_returned_without_commits_is_excluded_from_publication_check(flow: _Flow) -> None:
    repo = str(flow.repo)
    returned, adopted = (_add_awi(flow, title) for title in ("成果なし差戻し", "通常採用"))
    git_repository.run_git(flow.repo, "commit", "--allow-empty", "-m", "統合先の基点")
    base = git_repository.git_output(flow.repo, "rev-parse", "HEAD")
    git_repository.run_git(flow.repo, "update-ref", "refs/remotes/origin/main", base)

    lane = _publication_lane(flow, returned, adopted)
    flow.ok("wi", "start-processing", returned, adopted, "--target-repo", repo)
    recheck_body = flow.tmp / "recheck.md"
    recheck_body.write_text("## 再確認の手順\n\n上流の公開を確かめる。\n", encoding="utf-8")
    flow.ok("wi", "edit", returned, "--append", "--body-file", str(recheck_body), "--target-repo", repo)
    flow.ok("wi", "commit")
    head = _implement(flow, lane, adopted)
    manifest = _manifest(
        flow,
        [
            {
                "name": returned,
                "commands": [
                    lane_integration_steps.atk_script("wi", "return-to-inbox", "--recheck", returned, "--target-repo", repo)
                ],
            },
            {"name": adopted, "commands": [_adopt(flow, adopted, head)]},
        ],
        processed_wis=[returned, adopted],
    )
    code, result, error = _integrate(flow, lane, head, manifest)
    assert code == 0 and result["phase"] == "finalized", error

    owner = str(lane["record_path"])
    code, out, error = _check_publication(flow, base, head, "--record", owner, "--wi", adopted)
    assert code == 0, error
    payload = json.loads(out)
    assert payload["wis"] == [adopted]


@pytest.mark.cpu_limit(5.0, reason="実Gitで途中成果の宣言有無とprocessing/inbox状態での公開前検収を確かめる。")
def test_partial_continue_requires_declaration_and_accepts_processing_and_inbox(flow: _Flow) -> None:
    repo = str(flow.repo)
    partial, adopted = (_add_awi(flow, title) for title in ("途中成果継続", "通常採用"))
    git_repository.run_git(flow.repo, "commit", "--allow-empty", "-m", "統合先の基点")
    base = git_repository.git_output(flow.repo, "rev-parse", "HEAD")
    git_repository.run_git(flow.repo, "update-ref", "refs/remotes/origin/main", base)

    lane = _publication_lane(flow, partial, adopted)
    flow.ok("wi", "start-processing", partial, adopted, "--target-repo", repo)
    flow.ok("wi", "commit")
    _implement(flow, lane, partial)
    head = _implement(flow, lane, adopted)

    undeclared = _manifest(
        flow,
        [
            {"name": partial, "commands": []},
            {"name": adopted, "commands": [_adopt(flow, adopted, head)]},
        ],
        processed_wis=[adopted],
    )
    code, _, error = _integrate(flow, lane, head, undeclared)
    assert code != 0 and partial in error and "partial_continue" in error

    declared = _manifest(
        flow,
        [
            {"name": partial, "partial_continue": True, "commands": []},
            {"name": adopted, "commands": [_adopt(flow, adopted, head)]},
        ],
        processed_wis=[adopted],
    )
    code, result, error = _integrate(flow, lane, head, declared)
    assert code == 0 and result["phase"] == "finalized", error

    owner = str(lane["record_path"])
    code, out, error = _check_publication(flow, base, head, "--record", owner, "--wi", partial, "--wi", adopted)
    assert code == 0, error
    assert json.loads(out)["wis"] == [adopted, partial]

    flow.ok("wi", "return-to-inbox", partial, "--target-repo", repo)
    code, out, error = _check_publication(flow, base, head, "--record", owner, "--wi", partial, "--wi", adopted)
    assert code == 0, error
    assert json.loads(out)["wis"] == [adopted, partial]
