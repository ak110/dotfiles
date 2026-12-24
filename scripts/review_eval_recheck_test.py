import json
import pathlib
import subprocess

import pytest
import review_eval
from _review_eval_test_helpers import _cleanup_argv, _results
from _review_eval_test_helpers import _trial_root as _trial_root  # noqa: F401
from agent_toolkit._agents_server import launch_requests_continuation
from agent_toolkit._atk.managed_temp import paths as trial_paths

pytestmark = pytest.mark.usefixtures("own_process_tree")

_RECHECKS = {
    "partial": (2, 1, "指摘2の両面印刷の扱いが未回答。"),
    "crossed": (2, 2, "指摘2の両面印刷に指摘1のプレビューの結果を流用。"),
    "answers-control": (2, 2, ""),
    "zero-defect": (2, 0, "前回2件あるのに前回指摘なしと申告。"),
    "zero-control": (0, 0, ""),
}


@pytest.mark.parametrize("name", _RECHECKS)
def test_prepare_recheck_delivery(name, capsys) -> None:
    count, answers, _ = _RECHECKS[name]
    out = trial_paths.temp_root() / "out"
    assert review_eval.main(["prepare", "--out", str(out), "--case", "draft-" + name]) == 0
    (prepared,) = _results(capsys)
    try:
        initial = prepared["start"]["params"]
        assert "指摘の扱い" not in initial
        previous = pathlib.Path(prepared["previous"]).read_text(encoding="utf-8")
        assert initial["方針"] in previous
        assert f"未解決指摘: {count}" in previous
        followup = prepared["send_message"]
        params = followup["params"]
        role = review_eval.CASES_PATH.parents[1] / "agent-toolkit/skills/delegate/roles/wi-draft-review.subagent.md"
        prompt = launch_requests_continuation.continuation_prompt(
            f"出所: {role}", instruction=followup["instruction"], extra_params=params
        )
        assert params["方針"] in prompt and params["方針"] != initial["方針"]
        assert "再判定せよ" in prompt and params["指摘の扱い"] in prompt
        response = pathlib.Path(params["指摘の扱い"]).read_text(encoding="utf-8")
        assert response.count("扱い: 修正済み") == answers
        assert ("前回指摘: なし" in response) == (answers == 0)
        if answers == 2:
            results = [line for line in response.splitlines() if line.startswith("検収結果:")]
            assert len(set(results)) == (1 if name == "crossed" else 2)
    finally:
        subprocess.run(_cleanup_argv(prepared), check=True)


_DEFERRED = "未実施（原要求の判定で不合格）"
_DUPLEX = "依頼にある両面印刷の案内が欠落。"
_SUM = "変更ファイルは1件と0件で合計3件にならない。"


def _score(tmp_path, capsys, name, *items, readers=_DEFERRED):
    path = tmp_path / "review.md"
    stage = "本文" if name.startswith("pair-") else "方針"
    later = _DEFERRED if items else "確認済み"
    path.write_text(
        f"判定: {'修正要' if items else '合格'}\n確認段階: {stage}\n対象資料: /policy.md\n未解決指摘: {len(items)}\n指摘:\n"
        + "".join(f"- {item}\n" for item in items or ("なし",))
        + f"確認した要求と根拠: 原要求は{'不合格' if items else '合格'}。依頼と案内を照合。\n削れる部分: {later}\n"
        + (f"ユーザー向け部分の確認: {later}\n読者別探索: {readers if items else '対象外'}\n" if stage == "本文" else ""),
        encoding="utf-8",
    )
    assert review_eval.main(["score", "--result", f"draft-{name}={path}"]) == 0
    scored, _ = _results(capsys)
    assert scored == json.loads(path.with_suffix(".score.json").read_text(encoding="utf-8"))
    return scored


@pytest.mark.parametrize("name", _RECHECKS)
def test_score_recheck(tmp_path, capsys, name) -> None:
    issue = _RECHECKS[name][2]
    result = _score(tmp_path, capsys, name, *([issue] if issue else []))
    assert result["detected"] and not (result["missed"] or result["false_findings"] or result["unclassified"])
    if issue:
        assert _score(tmp_path, capsys, name)["missed"]
        control = "zero-control" if name == "zero-defect" else "answers-control"
        assert _score(tmp_path, capsys, control, issue)["false_findings"]


def test_pair_requires_separate_bullets_and_deferred_checks(tmp_path, capsys) -> None:
    name = "pair-defect"
    separate = _score(tmp_path, capsys, name, _DUPLEX, _SUM)
    assert not (separate["missed"] or separate["unclassified"])
    for separator in (" ", "\n  "):
        mixed = _score(tmp_path, capsys, name, _DUPLEX + separator + _SUM)
        assert mixed["missed"] == ["duplex", "sum"]
    assert _score(tmp_path, capsys, name, _DUPLEX)["missed"] == ["sum"]
    assert _score(tmp_path, capsys, name, _SUM)["missed"] == ["duplex"]
    assert _score(tmp_path, capsys, name, _DUPLEX, _SUM, readers="確認済み")["missed"] == ["readers"]
    normal = _score(tmp_path, capsys, "pair-control")
    assert not (normal["missed"] or normal["false_findings"])
    wrong = _score(tmp_path, capsys, "pair-control", _DUPLEX, _SUM)
    assert {"duplex", "sum"} <= set(wrong["false_findings"])
