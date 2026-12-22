"""差し戻すWIと処理を続けるWIの途中成果を、統合の記録から公開前の照合まで通す公開CLIの通し試験。  pyfltr: allow-comment"""

from __future__ import annotations

import json
import pathlib
import threading
from typing import Any

import pytest

from agent_toolkit._atk import lane_activity, lane_cleanup, lane_integration_steps, lane_records
from agent_toolkit._atk.wi import partial_record
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.lane_support import allow_lanes
from agent_toolkit._testing.process_flow_publication_support import _check_publication as _check_publication
from agent_toolkit._testing.process_flow_publication_support import _finalize as _finalize
from agent_toolkit._testing.process_flow_publication_support import _fix as _fix
from agent_toolkit._testing.process_flow_publication_support import _observation_resume as _observation_resume
from agent_toolkit._testing.process_flow_publication_support import _publication_lane as _publication_lane
from agent_toolkit._testing.process_flow_publication_support import _published as _published
from agent_toolkit._testing.process_flow_publication_support import _start as _start
from agent_toolkit._testing.process_flow_publication_support import _track as _track
from agent_toolkit._testing.process_flow_support import _add_awi as _add_awi
from agent_toolkit._testing.process_flow_support import _adopt as _adopt
from agent_toolkit._testing.process_flow_support import _claim as _claim
from agent_toolkit._testing.process_flow_support import _edit_elsewhere as _edit_elsewhere
from agent_toolkit._testing.process_flow_support import _Flow as _Flow
from agent_toolkit._testing.process_flow_support import _flow as _flow
from agent_toolkit._testing.process_flow_support import _implement as _implement
from agent_toolkit._testing.process_flow_support import _integrate as _integrate
from agent_toolkit._testing.process_flow_support import _manifest as _manifest
from agent_toolkit._testing.process_flow_support import _state as _state

# 実Gitとprivate-notesの送信、統合の子プロセスを段ごとに動かすため、既定の10秒では-n 2の並列で足りない。  pyfltr: allow-comment
pytestmark = [pytest.mark.timeout(120), pytest.mark.usefixtures("own_process_tree")]


def _body(flow: _Flow, wi: str) -> str:
    return flow.ok("wi", "show", wi, "--skip-pull")


def _return(flow: _Flow, kind: str, wi: str, upstream: str) -> list[list[str]]:
    repo = str(flow.repo)
    if kind == "hold":
        return [lane_integration_steps.atk_script("wi", "hold", wi, "--target-repo", repo)]
    return [
        lane_integration_steps.atk_script("wi", "set-dependencies", wi, "--add", upstream, "--target-repo", repo),
        lane_integration_steps.atk_script("wi", "return-to-inbox", wi, "--target-repo", repo),
    ]


@pytest.mark.parametrize("kind", ["upstream", "hold"])
@pytest.mark.cpu_limit(5.0, reason="実Gitで途中成果を残して戻すWIの統合から公開前の照合までを通しで確かめる。")
def test_returned_wi_is_published_as_partial_result(flow: _Flow, kind: str) -> None:
    returned, adopted, bare, upstream = (_add_awi(flow, title) for title in ("差し戻し", "採用", "成果なし", "上流"))
    base = _track(flow)
    lane = _publication_lane(flow, returned, adopted, bare)
    _start(flow, returned, adopted, bare)
    _implement(flow, lane, returned)
    head = _implement(flow, lane, adopted)
    _finalize(
        flow,
        lane,
        head,
        [
            {"name": returned, "commands": _return(flow, kind, returned, upstream)},
            {"name": adopted, "commands": [_adopt(flow, adopted, head)]},
            {"name": bare, "commands": _return(flow, kind, bare, upstream)},
        ],
    )
    assert _state(flow, returned) == ("hold" if kind == "hold" else "inbox")
    assert partial_record.heads(_body(flow, returned)) == {head} and not partial_record.heads(_body(flow, bare))
    assert _published(flow, base, head) == {returned: "partial", adopted: "adopted"}


@pytest.mark.cpu_limit(6.0, reason="同じWIの途中成果を2回続けて統合し、記録の件数と照合、宣言のない統合の拒否を対照する。")
def test_partial_result_is_published_across_repeated_integrations(flow: _Flow) -> None:
    wi, adopted = (_add_awi(flow, title) for title in ("継続", "採用"))
    base = _track(flow)
    lane = _publication_lane(flow, wi, adopted)
    _start(flow, wi, adopted)
    head = _implement(flow, lane, wi)
    rows: list[dict[str, Any]] = [{"name": wi, "commands": []}, {"name": adopted, "commands": []}]
    code, _, err = _integrate(flow, lane, head, _manifest(flow, rows, processed_wis=[]))
    assert code == 2 and wi in err and "partial_continue" in err, err
    rows[0]["partial_continue"] = True
    _finalize(flow, lane, head, rows)
    assert _published(flow, base, head) == {wi: "partial"}
    latest = _fix(lane, wi)
    code, out, err = _check_publication(flow, base, head)
    assert code == 0, (out, err)
    # 同じ入力の再実行は、同じ承認HEADの記録を重ねない。  pyfltr: allow-comment
    _finalize(flow, lane, latest, rows)
    _finalize(flow, lane, latest, rows)
    text = _body(flow, wi)
    assert partial_record.heads(text) == {head, latest} and text.count("- 統合commit: ") == 2
    assert _published(flow, base, latest) == {wi: "partial"}
    # 担当の終了で着手が解放されても、途中成果として通る。  pyfltr: allow-comment
    flow.ok("wi", "return-to-inbox", wi, "--target-repo", str(flow.repo))
    assert _published(flow, base, latest) == {wi: "partial"}


@pytest.mark.cpu_limit(5.0, reason="マージなしで最終化する参加レーンの途中成果が、代表の候補の照合を通るかを確かめる。")
def test_partial_result_of_no_merge_member_is_published(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    allow_lanes(monkeypatch, 2)
    first, second = (_add_awi(flow, title) for title in ("代表", "参加の継続"))
    base = _track(flow)
    primary, member = _publication_lane(flow, first), _publication_lane(flow, second)
    _start(flow, first, second)
    second_head = _implement(flow, member, second)
    git_repository.run_git(primary["worktree"], "merge", "--quiet", "--ff-only", second_head)
    head = _implement(flow, primary, first)
    _finalize(flow, primary, head, [{"name": first, "commands": [_adopt(flow, first, head)]}])
    rows: list[dict[str, Any]] = [{"name": second, "commands": [], "partial_continue": True}]
    _finalize(flow, member, second_head, rows, "--no-merge")
    assert partial_record.heads(_body(flow, second)) == {second_head}
    assert _published(flow, base, head) == {first: "adopted", second: "partial"}


@pytest.mark.parametrize("stopped", ["outside-manifest", "replaced-body"])
@pytest.mark.cpu_limit(5.0, reason="統合の記録がない途中成果の候補を拒否し、診断に出た本文の保存だけで通るかを確かめる。")
def test_diagnosed_body_settles_partial_result_without_record(flow: _Flow, stopped: str) -> None:
    wi, adopted = (_add_awi(flow, title) for title in ("記録なし", "採用"))
    base = _track(flow)
    lane = _publication_lane(flow, wi, adopted)
    _start(flow, wi, adopted)
    own = _implement(flow, lane, wi)
    head = _implement(flow, lane, adopted)
    if stopped == "replaced-body":
        # 以前の途中成果の記録が今回のcommitを含まない時も、同じ見出しの追記で通せる。  pyfltr: allow-comment
        draft = flow.tmp / "old-record.md"
        draft.write_text(partial_record.body(base), encoding="utf-8")
        flow.ok("wi", "edit", wi, "--append", "--body-file", str(draft), "--target-repo", str(flow.repo))
        flow.ok("wi", "commit")
    manifest = _manifest(
        flow,
        [{"name": wi, "commands": []}, {"name": adopted, "commands": [_adopt(flow, adopted, head)]}],
        processed_wis=[adopted],
    )
    code, _, err = _integrate(flow, lane, head, manifest, "--force", "--reason", "対照")
    assert code == 0, err
    flow.ok("wi", "return-to-inbox", wi, "--target-repo", str(flow.repo))
    code, out, err = _check_publication(flow, base, head)
    assert code == 1 and not out and f"- {wi}（状態 inbox）: {own}" in err and "--append --body-file" in err, err
    draft = flow.tmp / "diagnosed.md"
    draft.write_text(err[err.index("## ") :], encoding="utf-8")
    flow.ok("wi", "edit", wi, "--append", "--body-file", str(draft), "--target-repo", str(flow.repo))
    assert _published(flow, base, head) == {wi: "partial", adopted: "adopted"}


@pytest.mark.parametrize("restarted", [False, True])
@pytest.mark.cpu_limit(6.0, reason="1件だけ統合したレーンの残りを、要約と重ねて差し戻し、回収までを通す。")
def test_return_during_summary_leaves_lane_removable(flow: _Flow, monkeypatch: pytest.MonkeyPatch, restarted: bool) -> None:
    adopted, returned = (_add_awi(flow, title) for title in ("採用", "差し戻し"))
    lane = _publication_lane(flow, adopted, returned)
    _start(flow, adopted, returned)
    head = _implement(flow, lane, adopted)
    rows: list[dict[str, Any]] = [
        {"name": adopted, "commands": [_adopt(flow, adopted, head)]},
        {"name": returned, "commands": []},
    ]
    code, _, err = _integrate(flow, lane, head, _manifest(flow, rows, processed_wis=[adopted]))
    assert code == 0, err
    inside, resume = threading.Event(), threading.Event()

    def paused(*_args: object, **_kwargs: object) -> None:
        inside.set()
        assert resume.wait(30)

    with monkeypatch.context() as patch:
        patch.setattr(lane_activity, "worktree_activity", paused)
        patch.setattr(lane_records, "processing_wis", lambda _record: [])
        summary = threading.Thread(target=lambda: lane_cleanup.summarize_resources(frozenset()))
        summary.start()
        try:
            assert inside.wait(30)
            code, out, err = flow.atk("wi", "return-to-inbox", returned, "--target-repo", str(flow.repo))
        finally:
            resume.set()
            summary.join()
    assert code == 0 and "返却として残せなかった" not in out + err, out + err
    if restarted:
        flow.ok("wi", "commit")
        _edit_elsewhere(flow, returned, _claim)
    code, out, err = flow.atk("lane", "delete", "--record", lane["record_path"])
    assert code == 0 and json.loads(out)["removed"] == [lane["lane"]], out + err


@pytest.mark.cpu_limit(4.0, reason="要約の途中でレーンを回収し、消えた登録を一覧から外すことを確かめる。")
def test_lane_removed_during_summary_is_not_listed(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    wi = _add_awi(flow, "取りやめ")
    lane = _publication_lane(flow, wi)
    real = lane_records.cleanup_repository

    def removed(record: dict[str, Any]) -> pathlib.Path:
        monkeypatch.setattr(lane_records, "cleanup_repository", real)
        flow.ok("lane", "delete", "--record", lane["record_path"], "--discard")
        return real(record)

    monkeypatch.setattr(lane_records, "cleanup_repository", removed)
    entries, indeterminate = lane_cleanup.summarize_resources(frozenset())
    assert (entries, indeterminate) == ([], False)
