from __future__ import annotations

import datetime
import json
import pathlib
from typing import Any

import pytest

from agent_toolkit import atk
from agent_toolkit._atk import lane, lane_records
from agent_toolkit._atk.wi import lease
from agent_toolkit._testing import git_repository


def _invoke(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, dict[str, Any], str]:
    with pytest.raises(SystemExit) as ended:
        atk.main(["lane", *args])
    output = capsys.readouterr()
    assert isinstance(ended.value.code, int)
    result = json.loads(output.out) if output.out.strip() else {}
    if args[0] == "submit" and "report" in result:
        # 応答にない統合の途中経過も試すため、登録に残る状態を合わせて返す。 pyfltr: allow-comment(判断の理由)
        found = [json.loads(path.read_text(encoding="utf-8")) for path in lane_records.find_records(result["lane_id"])]
        states = [record["integration"] for record in found if "integration" in record]
        result |= next((state for state in states if state.get("integrated_head") == result.get("integrated_head")), {})
    return ended.value.code, result, output.err


def lane_wi(lane_id: str = "lane-01") -> str:
    _prefix, _separator, name = lane_id.partition("-")
    return f"{name}.md" if "-" in name else f"20261023-000000-{int(name):03}.md"


def _create_args(repo: pathlib.Path, lane_id: str = "lane-01", *wis: str) -> tuple[str, ...]:
    names = [argument for name in wis or (lane_wi(lane_id),) for argument in ("--wi", name)]
    return ("create", "--repo", str(repo), "--base-branch", "main", "--lane", lane_id, *names)


def assign_wis(record: dict[str, Any], *wis: str) -> None:
    path = pathlib.Path(record["record_path"])
    stored = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps(dict(stored, wis=list(wis)), ensure_ascii=False), encoding="utf-8")


def _fixed(repo: pathlib.Path, lane_id: str) -> pathlib.Path:
    return repo.resolve() / ".claude" / "worktrees" / f"process-wi-{lane_id}"


def _create_in(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    session_id: str,
    repo: pathlib.Path,
    *extra: str,
    lane_id: str = "lane-01",
) -> tuple[int, dict[str, Any], str]:
    monkeypatch.setenv(lane.SESSION_ENV, session_id)
    return _invoke(capsys, *_create_args(repo, lane_id), *extra)


def _create(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *extra: str,
) -> tuple[pathlib.Path, dict[str, Any]]:
    monkeypatch.setenv(lane.SESSION_ENV, "lane-test-session")
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main", commit_message="初期状態")
    code, record, stderr = _invoke(
        capsys,
        *_create_args(repo),
        *extra,
    )
    assert code == 0, stderr
    assert record["ready"]
    assert pathlib.Path(record["record_path"]).is_file()
    return repo, record


def hold_leases(monkeypatch: pytest.MonkeyPatch, held: dict[str, str | None]) -> dict[str, str | None]:
    now = datetime.datetime.now(datetime.UTC)

    def current_leases(_private_notes: pathlib.Path, names: Any) -> dict[str, lease.Holder]:
        return {
            name: lease.Owner(f"lease-{name}", lease.host_name(), lease.Kind.DELEGATE, held[name], None, now)
            for name in set(names)
            if name in held
        }

    monkeypatch.setattr(lease, "current_leases", current_leases)
    return held


def allow_lanes(monkeypatch: pytest.MonkeyPatch, limit: int) -> None:
    monkeypatch.setattr(lane_records, "lane_limit", lambda *_args, **_kwargs: limit)


def partially_integrated(
    record: dict[str, Any],
    wis: tuple[str, str] = ("20260101-000000-001.md", "20260101-000000-002.md"),
    **integration: str,
) -> pathlib.Path:
    path = pathlib.Path(record["record_path"])
    stored = json.loads(path.read_text(encoding="utf-8"))
    stored.update(
        wis=list(wis),
        processed_wis=[wis[0]],
        integration={"phase": "finalized", **integration},
    )
    path.write_text(json.dumps(stored, ensure_ascii=False), encoding="utf-8")
    return path


def settle(record: dict[str, Any]) -> None:
    path = pathlib.Path(record["record_path"])
    stored = json.loads(path.read_text(encoding="utf-8"))
    stored.update(processed_wis=stored["wis"], integration={"phase": "finalized"})
    path.write_text(json.dumps(stored, ensure_ascii=False), encoding="utf-8")
