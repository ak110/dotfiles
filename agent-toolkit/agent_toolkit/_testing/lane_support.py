from __future__ import annotations

import datetime
import json
import pathlib
from typing import Any

import pytest
import yaml

from agent_toolkit import atk
from agent_toolkit._atk import lane, lane_records
from agent_toolkit._atk.wi import lease
from agent_toolkit._testing import git_repository


def _invoke(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, dict[str, Any], str]:
    with pytest.raises(SystemExit) as ended:
        atk.main(["lane", *args])
    output = capsys.readouterr()
    assert isinstance(ended.value.code, int)
    return ended.value.code, json.loads(output.out) if output.out.strip() else {}, output.err


def _create_args(repo: pathlib.Path, selected: pathlib.Path) -> tuple[str, ...]:
    return ("create", "--repo", str(repo), "--base-branch", "main", "--lane", "lane-01", "--selection-file", str(selected))


def _selection(path: pathlib.Path, *, integrated: bool = True) -> None:
    state = "統合済み" if integrated else "未統合"
    path.write_text(
        yaml.safe_dump(
            {
                "選定": [],
                "レーン上限の候補数": 11,
                "レーン順序": [{"レーン": lane, "統合状態": state} for lane in ("lane-01", "lane-02")],
            }
        ),
        encoding="utf-8",
    )


def _fixed(repo: pathlib.Path, lane_id: str) -> pathlib.Path:
    return repo.resolve() / ".claude" / "worktrees" / f"process-wi-{lane_id}"


def _create_in(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    session_id: str,
    repo: pathlib.Path,
    selected: pathlib.Path,
    *extra: str,
    lane_id: str = "lane-01",
) -> tuple[int, dict[str, Any], str]:
    monkeypatch.setenv(lane.SESSION_ENV, session_id)
    args = ("create", "--repo", str(repo), "--base-branch", "main", "--lane", lane_id, "--selection-file", str(selected))
    return _invoke(capsys, *args, *extra)


def _create(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *extra: str,
) -> tuple[pathlib.Path, pathlib.Path, dict[str, Any]]:
    monkeypatch.setenv(lane.SESSION_ENV, "lane-test-session")
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main", commit_message="初期状態")
    selected = tmp_path / "selection.yaml"
    _selection(selected)
    code, record, stderr = _invoke(
        capsys,
        *_create_args(repo, selected),
        *extra,
    )
    assert code == 0, stderr
    assert record["ready"]
    assert pathlib.Path(record["record_path"]).is_file()
    return repo, selected, record


def hold_leases(monkeypatch: pytest.MonkeyPatch, held: dict[str, str | None]) -> dict[str, str | None]:
    """割当のWIのリース（processing）を差し替える。

    `held`はWI名からリースを持つ会話IDへの対応で、返した辞書を書き換えると取得・解放を表せる。  pyfltr: allow-comment
    """
    now = datetime.datetime.now(datetime.UTC)

    def current_leases(_private_notes: pathlib.Path, names: Any) -> dict[str, lease.Lease]:
        return {
            name: lease.Lease(
                f"lease-{name}", lease.host_name(), held[name], False, False, now, now + datetime.timedelta(hours=1)
            )
            for name in set(names)
            if name in held
        }

    monkeypatch.setattr(lease, "current_leases", current_leases)
    return held


def allow_lanes(monkeypatch: pytest.MonkeyPatch, limit: int) -> None:
    """レーン数の上限を与える。試験環境のprivate-notesは空で、算出値は1になる。  pyfltr: allow-comment"""
    monkeypatch.setattr(lane_records, "lane_limit", lambda *_args, **_kwargs: limit)


def partially_integrated(
    record: dict[str, Any],
    wis: tuple[str, str] = ("20260101-000000-001.md", "20260101-000000-002.md"),
    **integration: str,
) -> pathlib.Path:
    """登録を、先頭のWIだけ統合して最終化した割当（中断できる状態）にする。選定原本は失効させる。  pyfltr: allow-comment"""
    path = pathlib.Path(record["record_path"])
    stored = json.loads(path.read_text(encoding="utf-8"))
    stored.update(
        selection_file=None,
        wis=list(wis),
        processed_wis=[wis[0]],
        integration={"phase": "finalized", **integration},
    )
    path.write_text(json.dumps(stored, ensure_ascii=False), encoding="utf-8")
    return path
