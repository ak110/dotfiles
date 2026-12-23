"""昇格MRの`allow_failure`のジョブの失敗を、GitLab APIの応答から登録する流れを確かめる。  pyfltr: allow-comment"""

import datetime
import pathlib
import urllib.parse
from typing import Any

import pytest

from agent_toolkit._atk import config_repositories
from agent_toolkit._atk.wi import alerts, branches
from agent_toolkit._atk.wi import entries as _wi_entries
from agent_toolkit._atk.wi.constants import WI_STATES
from agent_toolkit._testing.wi_alerts_support import fixed_branch_heads as fixed_branch_heads
from agent_toolkit._testing.wi_sync_stub import disable_git_sync

_NOW = datetime.datetime(2026, 12, 22, 9, 0, tzinfo=datetime.UTC)
_REPO = "gitlab.example.com/group/repo"
_JOB = "check: [a, b]"


def _request(iid: int, source: str = "develop", target: str = "release/next", **values: Any) -> dict[str, Any]:
    projects = {"source_project_id": 1, "target_project_id": 1}
    return {"iid": iid, "source_branch": source, "target_branch": target, "state": "opened", **projects, **values}


class _GitLab:
    """MRの番号をパイプラインの番号にも使う、読み取りだけのAPI。  pyfltr: allow-comment"""

    def __init__(self) -> None:
        self.opened: list[dict[str, Any]] = []
        self.merged: list[dict[str, Any]] = []
        self.jobs: dict[int, list[dict[str, Any]]] = {}
        self.status = "success"
        self.unavailable = ""

    def add(self, request: dict[str, Any], *jobs: dict[str, Any]) -> None:
        (self.merged if request.get("merged_at") else self.opened).append(request)
        self.jobs[request["iid"]] = list(jobs or [self.job(request["iid"])])

    @staticmethod
    def job(job_id: int, name: str = _JOB, **values: Any) -> dict[str, Any]:
        return {"id": job_id, "name": name, "status": "failed", "allow_failure": True, "web_url": f"job-{job_id}", **values}

    def __call__(self, _target: str, endpoint: str) -> object:
        path, _, query = endpoint.removeprefix("projects/group%2Frepo/").partition("?")
        if self.unavailable and self.unavailable in path:
            raise alerts.AlertCollectError("API到達不能")
        parameters = dict(urllib.parse.parse_qsl(query))
        start = (int(parameters.get("page", "1")) - 1) * 100
        match path.split("/"):
            case ["pipeline_schedules"]:
                return []
            case ["protected_branches"]:
                return [{"name": "develop"}, {"name": "hotfix"}, {"name": "release/*"}][start:]
            case ["merge_requests"]:
                return (self.opened if parameters["state"] == "opened" else self.merged)[start : start + 100]
            case ["merge_requests", iid]:
                return {"head_pipeline": {"id": int(iid), "status": self.status}}
            case ["pipelines", iid, "jobs"]:
                assert parameters["scope[]"] == "failed"
                return self.jobs[int(iid)][start : start + 100]
        raise AssertionError(endpoint)


@pytest.fixture(name="gitlab")
def _gitlab(monkeypatch: pytest.MonkeyPatch) -> _GitLab:
    disable_git_sync(monkeypatch)
    monkeypatch.setattr(alerts, "_run_alert_text_command", lambda command, **_kwargs: f"error: {command[3]}のログ")
    return _GitLab()


def _check(gitlab: _GitLab, notes: pathlib.Path, *registered: str) -> alerts.AlertCheckResult:
    (notes / "inbox").mkdir(parents=True, exist_ok=True)
    return alerts.check_and_submit_alerts(
        notes,
        _REPO,
        notes,
        forge="gitlab",
        now=_NOW,
        ci_list_fn=lambda _repo, _branch: [],
        glab_api_fn=gitlab,
        git_fn=lambda _path, args: "origin" if args == ["remote"] else "refs/remotes/origin/main",
        branch="main" if registered else None,
        branches=registered,
    )


def _saved(notes: pathlib.Path) -> list[str]:
    return [text for _, _, text, _, _ in _wi_entries.iter_entries(notes, WI_STATES, None, "awi")]


@pytest.mark.parametrize("status", ["success", "failed"])
@pytest.mark.parametrize("merged_at", [None, "2026-12-16T00:00:00.000Z"])
def test_failed_allowed_job_of_promotion_is_filed(
    gitlab: _GitLab, tmp_path: pathlib.Path, status: str, merged_at: str | None
) -> None:
    gitlab.status = status
    gitlab.add(_request(7, merged_at=merged_at), gitlab.job(70), gitlab.job(71, "build", allow_failure=False))
    assert _check(gitlab, tmp_path) == alerts.AlertCheckResult(1, ())
    (saved,) = _saved(tmp_path)
    for expected in (_JOB, "job-70", "MR !7", "error: 70のログ", "失敗を許容する理由を記録する", "成功だけを理由に閉じない"):
        assert expected in saved
    assert "job-71" not in saved and "target_branch" not in saved


def test_same_job_of_the_same_request_is_filed_only_once(gitlab: _GitLab, tmp_path: pathlib.Path) -> None:
    gitlab.add(_request(7))
    assert _check(gitlab, tmp_path).submitted == 1
    gitlab.jobs[7] = [gitlab.job(700)]
    assert _check(gitlab, tmp_path).submitted == 0
    ((entry, *_rest),) = _wi_entries.iter_entries(tmp_path, WI_STATES, None, "awi")
    entry.write_text(entry.read_text(encoding="utf-8").replace("state: inbox", "state: adopted"), encoding="utf-8")
    assert not list(_wi_entries.iter_entries(tmp_path, ("inbox",), None, "awi"))
    assert _check(gitlab, tmp_path).submitted == 0
    gitlab.add(_request(8))
    assert _check(gitlab, tmp_path).submitted == 1


def test_other_requests_are_ignored(gitlab: _GitLab, tmp_path: pathlib.Path) -> None:
    gitlab.add(_request(1, source="feat/x"))
    gitlab.add(_request(2, target="feat/x"))
    gitlab.add(_request(3, source_project_id=2))
    gitlab.add(_request(4, merged_at="2026-12-15T08:00:00.000Z"))
    assert _check(gitlab, tmp_path) == alerts.AlertCheckResult(0, ())


def test_request_on_a_later_page_is_filed_to_the_registered_source_branch(
    gitlab: _GitLab, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = config_repositories.BranchSettings(("main", "develop"), "main", {})
    monkeypatch.setattr(branches, "registry", lambda *_args, **_kwargs: {_REPO: settings})
    for iid in range(1, 101):
        gitlab.add(_request(iid, source="feat/x"))
    gitlab.add(_request(101))
    gitlab.add(_request(102, source="hotfix"))
    assert _check(gitlab, tmp_path, *settings.branches).submitted == 2
    saved = {text.partition("MR !")[2][:3]: text for text in _saved(tmp_path)}
    assert "target_branch: develop\n" in saved["101"] and "target_branch: main\n" in saved["102"]


@pytest.mark.parametrize("unavailable", ["protected_branches", "merge_requests", "merge_requests/7", "jobs"])
def test_unavailable_promotion_is_reported(
    gitlab: _GitLab, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], unavailable: str
) -> None:
    gitlab.add(_request(7))
    gitlab.unavailable = unavailable
    result = _check(gitlab, tmp_path)
    assert result.submitted == 0
    assert len(result.failures) == 1 and "昇格MR" in result.failures[0]
    assert "昇格MR" in capsys.readouterr().err
