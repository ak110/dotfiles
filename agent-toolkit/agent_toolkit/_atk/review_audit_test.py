import json
import pathlib
import subprocess
from typing import Any

import pytest

from agent_toolkit import atk
from agent_toolkit._atk import review_audit
from agent_toolkit._common import private_notes, state_paths


@pytest.fixture(name="record_path", autouse=True)
def _record_path(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    state_dir = tmp_path / "state"
    monkeypatch.setattr(state_paths, "state_dir", lambda: state_dir)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(pathlib.Path, "home", lambda: home)
    return state_dir / "review-audit.json"


def _dispatch(subcommand: str, repository: str, *identifiers: str) -> int:
    with pytest.raises(SystemExit) as exc_info:
        atk.main(["review-audit", subcommand, "--repo", repository, *identifiers])
    assert isinstance(exc_info.value.code, int)
    return exc_info.value.code


def test_list_returns_nothing_for_unrecorded_repository(capsys: pytest.CaptureFixture[str]) -> None:
    assert _dispatch("list", "owner/repo") == 0
    assert capsys.readouterr().out == ""


def test_list_outputs_recorded_ids_in_ascending_order(capsys: pytest.CaptureFixture[str]) -> None:
    assert _dispatch("mark", "owner/repo", "100", "9", "10") == 0
    capsys.readouterr()

    assert _dispatch("list", "owner/repo") == 0
    assert capsys.readouterr().out == "9\n10\n100\n"


def test_mark_records_ids_without_duplication(
    record_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert _dispatch("mark", "owner/repo", "9") == 0
    first_records = json.loads(record_path.read_text(encoding="utf-8"))
    capsys.readouterr()
    assert _dispatch("mark", "owner/repo", "9") == 0

    assert capsys.readouterr().out == "9\n"
    records = json.loads(record_path.read_text(encoding="utf-8"))
    assert records == first_records
    assert list(records["owner/repo"]) == ["9"]


def test_mark_outputs_only_requested_ids_and_keeps_existing_records(
    record_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert _dispatch("mark", "owner/repo", "9") == 0
    before = json.loads(record_path.read_text(encoding="utf-8"))["owner/repo"]["9"]
    capsys.readouterr()
    assert _dispatch("mark", "owner/repo", "11", "10", "10") == 0
    assert capsys.readouterr().out == "10\n11\n"
    after = json.loads(record_path.read_text(encoding="utf-8"))["owner/repo"]
    assert after["9"] == before
    assert set(after) == {"9", "10", "11"}
    assert _dispatch("list", "owner/repo") == 0
    assert capsys.readouterr().out == "9\n10\n11\n"


def test_mark_keeps_other_repository_records(
    record_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert _dispatch("mark", "owner/first", "9") == 0
    capsys.readouterr()
    assert _dispatch("mark", "owner/second", "10") == 0

    records = json.loads(record_path.read_text(encoding="utf-8"))
    assert set(records) == {"owner/first", "owner/second"}
    assert set(records["owner/first"]) == {"9"}
    assert set(records["owner/second"]) == {"10"}


@pytest.mark.parametrize("marked", ["Owner/Repo", "owner/repo", None])
def test_judgments_are_shared_by_every_spelling_of_the_repository(
    marked: str | None, record_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(review_audit, "resolve_repo_id", lambda _path: "github.com/owner/repo")
    _fake_gh(
        monkeypatch,
        {
            _ALERTS_PATH: (0, json.dumps([[_alert(40, "uv.lock", "2.14.0"), _alert(41, "uv.lock", "2.14.0")]])),
            "repos/owner/repo": (0, json.dumps({"default_branch": "main"})),
            f"repos/owner/repo/contents/uv.lock?ref={_REVISION}": (0, "{}"),
        },
    )
    old = {"recorded_at": "2026-12-01T00:00:00+09:00", "revision": "0" * 40}
    new = {"recorded_at": "2026-12-02T00:00:00+09:00", "revision": _REVISION}
    record_path.parent.mkdir(parents=True)
    record_path.write_text(
        json.dumps({"OWNER/Repo": {"7": old["recorded_at"], "dependabot:41": new}, "owner/repo": {"dependabot:41": old}}),
        encoding="utf-8",
    )

    def run(subcommand: str, repository: str | None, *arguments: str) -> str:
        spelled = () if repository is None else ("--repo", repository)
        with pytest.raises(SystemExit) as ended:
            atk.main(["review-audit", subcommand, *spelled, *arguments])
        assert ended.value.code == 0
        return capsys.readouterr().out

    run("mark", marked, "--revision", _REVISION, "9", "dependabot:40")
    for repository in ("Owner/Repo", "owner/repo", None):
        assert run("list", repository, "--revision", _REVISION) == "7\n9\ndependabot:40\ndependabot:41\n"
        assert json.loads(run("pending", repository))["dependabot"]["alerts"] == []


@pytest.mark.parametrize("repository", ("owner", "owner/repo/extra", ""))
def test_invalid_repository_is_rejected(repository: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert _dispatch("list", repository) == 1
    assert "次の操作: --repoへ<owner>/<repo>形式で指定する" in capsys.readouterr().err


@pytest.mark.parametrize("identifier", ("0", "-1", "abc", "dependabot:0", "dependabot:abc"))
def test_non_positive_id_is_rejected(identifier: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert _dispatch("mark", "owner/repo", identifier) == 1
    assert "正の整数" in capsys.readouterr().err


@pytest.mark.parametrize("content", ("{broken", "[]"))
def test_broken_record_file_is_reported_and_kept(
    content: str,
    record_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    record_path.parent.mkdir(parents=True)
    record_path.write_text(content, encoding="utf-8")

    for arguments in (("list", "owner/repo"), ("mark", "owner/repo", "9")):
        assert _dispatch(*arguments) == 1
        assert str(record_path) in capsys.readouterr().err
    assert record_path.read_text(encoding="utf-8") == content


def test_pending_reports_zero_without_confusing_it_with_fetch_failure(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:

    def run(command: list[str], _timeout: float, **_kwargs: object) -> Any:
        if "graphql" not in command:
            return [[]]
        return {"data": {"repository": {"pullRequests": {"nodes": [], "pageInfo": {"hasNextPage": False}}}}}

    monkeypatch.setattr(review_audit._json_command, "run", run)

    assert _dispatch("pending", "owner/repo") == 0
    assert json.loads(capsys.readouterr().out) == {
        "reviews": [],
        "threads": [],
        "dependabot": {"status": "available", "alerts": []},
        "counts": {"reviews": 0, "threads": 0, "dependabot": 0},
    }


def test_agent_pending_keeps_small_json_for_direct_handoff(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:

    def run(command: list[str], _timeout: float, **_kwargs: object) -> Any:
        if "graphql" not in command:
            return [[]]
        return {"data": {"repository": {"pullRequests": {"nodes": [], "pageInfo": {"hasNextPage": False}}}}}

    saved = tmp_path / "saved"
    saved.mkdir()
    monkeypatch.setattr(atk, "is_agent_environment", lambda: True)
    monkeypatch.setattr(atk._managed_temp, "create_output_temp", lambda _prefix: saved)
    monkeypatch.setattr(review_audit._json_command, "run", run)
    assert _dispatch("pending", "owner/repo") == 0
    result = capsys.readouterr()
    assert f"保存先: {saved / 'output.txt'}" in result.out
    payload = json.loads((saved / "output.txt").read_text(encoding="utf-8"))
    assert payload["reviews"] == [] and payload["threads"] == []
    summary = json.loads(result.out.splitlines()[-1])
    assert summary == {"counts": payload["counts"], "dependabot_status": "available"}
    assert not result.err


@pytest.mark.parametrize("invalid_field", ("number", "databaseId"))
def test_pending_rejects_boolean_identifiers(
    invalid_field: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    pull_request = {
        "number": True if invalid_field == "number" else 1,
        "reviews": {
            "nodes": [
                {
                    "databaseId": True if invalid_field == "databaseId" else 1,
                    "author": {"__typename": "Bot", "login": "copilot-bot"},
                }
            ],
            "pageInfo": {"hasNextPage": False},
        },
        "reviewThreads": {"nodes": [], "pageInfo": {"hasNextPage": False}},
    }

    def run(command: list[str], _timeout: float, **_kwargs: object) -> Any:
        if "graphql" not in command:
            return [[]]
        return {"data": {"repository": {"pullRequests": {"nodes": [pull_request], "pageInfo": {"hasNextPage": False}}}}}

    monkeypatch.setattr(review_audit._json_command, "run", run)

    assert _dispatch("pending", "owner/repo") == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "不正" in captured.err


def test_pending_paginates_and_excludes_recorded_reviews(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _dispatch("mark", "owner/repo", "11") == 0
    capsys.readouterr()
    copilot = {"__typename": "Bot", "login": "GitHub-Copilot[bot]"}
    human = {"__typename": "User", "login": "copilot-user"}
    first_pull_request = {
        "number": 1,
        "reviews": {"nodes": [{"databaseId": 11, "author": copilot}], "pageInfo": {"hasNextPage": True}},
        "reviewThreads": {
            "nodes": [{"isResolved": False, "comments": {"nodes": [{"author": copilot}]}}],
            "pageInfo": {"hasNextPage": False},
        },
    }
    second_pull_request = {
        "number": 2,
        "reviews": {"nodes": [{"databaseId": 13, "author": human}], "pageInfo": {"hasNextPage": False}},
        "reviewThreads": {"nodes": [], "pageInfo": {"hasNextPage": False}},
    }
    responses: list[dict] = [
        {
            "data": {
                "repository": {
                    "pullRequests": {"nodes": [first_pull_request], "pageInfo": {"hasNextPage": True, "endCursor": "next"}}
                }
            }
        },
        {"data": {"repository": {"pullRequests": {"nodes": [second_pull_request], "pageInfo": {"hasNextPage": False}}}}},
        {
            "data": {
                "repository": {
                    "pullRequest": {
                        "reviews": {
                            "nodes": [{"databaseId": 11, "author": copilot}, {"databaseId": 12, "author": copilot}],
                            "pageInfo": {"hasNextPage": False},
                        }
                    }
                }
            }
        },
    ]

    def run(command: list[str], _timeout: float, **_kwargs: object) -> Any:
        if "graphql" not in command:
            return [[]]
        return responses.pop(0)

    monkeypatch.setattr(review_audit._json_command, "run", run)

    assert _dispatch("pending", "owner/repo") == 0
    assert json.loads(capsys.readouterr().out) == {
        "reviews": [{"pr": 1, "databaseId": 12}],
        "threads": [{"pr": 1}],
        "dependabot": {"status": "available", "alerts": []},
        "counts": {"reviews": 1, "threads": 1, "dependabot": 0},
    }
    assert not responses


def test_pending_rejects_incomplete_pagination(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:

    def run(command: list[str], _timeout: float, **_kwargs: object) -> Any:
        if "graphql" not in command:
            return [[]]
        return {"data": {"repository": {"pullRequests": {"nodes": [], "pageInfo": {"hasNextPage": True}}}}}

    monkeypatch.setattr(review_audit._json_command, "run", run)

    assert _dispatch("pending", "owner/repo") != 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "pagination" in captured.err


def test_pending_refetches_truncated_review_threads(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    copilot = {"__typename": "Bot", "login": "copilot-bot"}
    responses: list[dict] = [
        {
            "data": {
                "repository": {
                    "pullRequests": {
                        "nodes": [
                            {
                                "number": 4,
                                "reviews": {"nodes": [], "pageInfo": {"hasNextPage": False}},
                                "reviewThreads": {"nodes": [], "pageInfo": {"hasNextPage": True}},
                            }
                        ],
                        "pageInfo": {"hasNextPage": False},
                    }
                }
            }
        },
        {
            "data": {
                "repository": {
                    "pullRequest": {
                        "reviewThreads": {
                            "nodes": [{"isResolved": False, "comments": {"nodes": [{"author": copilot}]}}],
                            "pageInfo": {"hasNextPage": True, "endCursor": "thread-next"},
                        }
                    }
                }
            }
        },
        {
            "data": {
                "repository": {
                    "pullRequest": {
                        "reviewThreads": {
                            "nodes": [{"isResolved": True, "comments": {"nodes": [{"author": copilot}]}}],
                            "pageInfo": {"hasNextPage": False},
                        }
                    }
                }
            }
        },
    ]
    commands: list[list[str]] = []

    def run(command: list[str], _timeout: float, **_kwargs: object) -> Any:
        if "graphql" not in command:
            return [[]]
        commands.append(command)
        return responses.pop(0)

    monkeypatch.setattr(review_audit._json_command, "run", run)

    assert _dispatch("pending", "owner/repo") == 0
    assert json.loads(capsys.readouterr().out)["threads"] == [{"pr": 4}]
    assert "cursor=thread-next" in commands[-1]
    assert not responses


def test_pending_does_not_report_zero_after_gh_failure(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def fail(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(command, 1, stdout=b"", stderr=b"gh api failed")

    monkeypatch.setattr(review_audit._json_command.subprocess, "run", fail)

    assert _dispatch("pending", "owner/repo") != 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "gh api failed" in captured.err


_EMPTY_PULL_REQUESTS = {"data": {"repository": {"pullRequests": {"nodes": [], "pageInfo": {"hasNextPage": False}}}}}
_REVISION = "a" * 40


def _alert(number: int, manifest_path: str, patched: str | None) -> dict:
    return {
        "number": number,
        "state": "open",
        "dependency": {"manifest_path": manifest_path, "package": {"ecosystem": "pip", "name": "PyJWT"}},
        "security_vulnerability": {"first_patched_version": None if patched is None else {"identifier": patched}},
    }


def _fake_gh(monkeypatch: pytest.MonkeyPatch, responses: dict[str, tuple[int, str]]) -> list[list[str]]:
    calls: list[list[str]] = []
    responses.setdefault("repos/owner/repo/commits/main", (0, json.dumps({"sha": _REVISION})))

    def run(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        calls.append(command)
        if "graphql" in command:
            return subprocess.CompletedProcess(command, 0, stdout=json.dumps(_EMPTY_PULL_REQUESTS).encode(), stderr=b"")
        returncode, stdout = responses[command[-1]]
        stderr = b"" if returncode == 0 else b"gh: HTTP error"
        return subprocess.CompletedProcess(command, returncode, stdout=stdout.encode(), stderr=stderr)

    monkeypatch.setattr(review_audit._json_command.subprocess, "run", run)
    return calls


_ALERTS_PATH = "repos/owner/repo/dependabot/alerts?state=open&per_page=100"


def test_pending_classifies_dependabot_alerts_by_default_branch_manifest(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    pages = [[_alert(40, "old/uv.lock", "2.14.0"), _alert(7, "uv.lock", "2.14.0")], [_alert(41, "old/uv.lock", None)]]
    calls = _fake_gh(
        monkeypatch,
        {
            _ALERTS_PATH: (0, json.dumps(pages)),
            "repos/owner/repo": (0, json.dumps({"default_branch": "main"})),
            f"repos/owner/repo/contents/uv.lock?ref={_REVISION}": (0, json.dumps({"type": "file"})),
            f"repos/owner/repo/contents/old/uv.lock?ref={_REVISION}": (
                1,
                json.dumps({"message": "Not Found", "status": "404"}),
            ),
        },
    )

    assert _dispatch("pending", "owner/repo") == 0

    output = json.loads(capsys.readouterr().out)
    assert output["reviews"] == []
    assert output["counts"] == {"reviews": 0, "threads": 0, "dependabot": 3}
    assert output["dependabot"] == {
        "status": "available",
        "default_branch": "main",
        "revision": _REVISION,
        "alerts": [
            {
                "number": 7,
                "manifest_path": "uv.lock",
                "package": "PyJWT",
                "ecosystem": "pip",
                "first_patched_version": "2.14.0",
                "category": "manifest_present",
            },
            {
                "number": 40,
                "manifest_path": "old/uv.lock",
                "package": "PyJWT",
                "ecosystem": "pip",
                "first_patched_version": "2.14.0",
                "category": "inaccurate",
            },
            {
                "number": 41,
                "manifest_path": "old/uv.lock",
                "package": "PyJWT",
                "ecosystem": "pip",
                "first_patched_version": None,
                "category": "inaccurate",
            },
        ],
    }
    assert ["gh", "api", "--paginate", "--slurp", _ALERTS_PATH] in calls
    assert sum(call[-1] == f"repos/owner/repo/contents/old/uv.lock?ref={_REVISION}" for call in calls) == 1


def test_marked_dependabot_alerts_leave_pending_without_mixing_with_reviews(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    pages = [[_alert(40, "old/uv.lock", "2.14.0"), _alert(41, "old/uv.lock", "2.14.0")]]
    _fake_gh(
        monkeypatch,
        {
            _ALERTS_PATH: (0, json.dumps(pages)),
            "repos/owner/repo": (0, json.dumps({"default_branch": "main"})),
            f"repos/owner/repo/contents/old/uv.lock?ref={_REVISION}": (
                1,
                json.dumps([{"message": "Not Found", "status": "404"}]),
            ),
        },
    )
    assert _dispatch("mark", "owner/repo", "--revision", _REVISION, "dependabot:40", "41") == 0
    assert capsys.readouterr().out == "41\ndependabot:40\n"

    assert _dispatch("pending", "owner/repo") == 0

    output = json.loads(capsys.readouterr().out)
    assert [alert["number"] for alert in output["dependabot"]["alerts"]] == [41]
    assert output["counts"]["dependabot"] == 1


@pytest.mark.parametrize(
    ("message", "expected"),
    (
        (
            "Dependabot alerts are disabled for this repository.",
            {"status": "disabled", "alerts": []},
        ),
        (
            "You are not authorized to perform this operation.",
            {"status": "unauthorized", "alerts": [], "message": "You are not authorized to perform this operation."},
        ),
    ),
)
def test_pending_reports_forbidden_dependabot_as_zero_alerts(
    message: str, expected: dict, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    body = json.dumps({"message": message, "status": "403"})
    _fake_gh(monkeypatch, {_ALERTS_PATH: (1, f"[{body}]")})

    assert _dispatch("pending", "owner/repo") == 0

    output = json.loads(capsys.readouterr().out)
    assert output["dependabot"] == expected
    assert output["counts"]["dependabot"] == 0


@pytest.mark.parametrize(
    "failure",
    ("timeout", "invalid-json", "server-error", "manifest-check-error"),
)
def test_pending_fails_when_dependabot_state_cannot_be_determined(
    failure: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    pages = json.dumps([[_alert(40, "old/uv.lock", "2.14.0")]])
    responses = {
        _ALERTS_PATH: (0, pages),
        "repos/owner/repo": (0, json.dumps({"default_branch": "main"})),
        f"repos/owner/repo/contents/old/uv.lock?ref={_REVISION}": (1, json.dumps({"message": "Not Found", "status": "404"})),
    }
    if failure == "invalid-json":
        responses[_ALERTS_PATH] = (0, "[[{broken")
    elif failure == "server-error":
        responses[_ALERTS_PATH] = (1, json.dumps({"message": "Server Error", "status": "502"}))
    elif failure == "manifest-check-error":
        responses[f"repos/owner/repo/contents/old/uv.lock?ref={_REVISION}"] = (
            1,
            json.dumps({"message": "Error", "status": "500"}),
        )
    _fake_gh(monkeypatch, responses)
    if failure == "timeout":

        def timeout(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
            if "graphql" in command:
                return subprocess.CompletedProcess(command, 0, stdout=json.dumps(_EMPTY_PULL_REQUESTS).encode(), stderr=b"")
            raise subprocess.TimeoutExpired(command, 30.0)

        monkeypatch.setattr(review_audit._json_command.subprocess, "run", timeout)

    assert _dispatch("pending", "owner/repo") != 0

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "次の操作: Dependabot" in captured.err and "GraphQL" not in captured.err


def test_pending_failure_names_default_branch_when_repository_lookup_is_rejected(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    pages = json.dumps([[_alert(40, "old/uv.lock", "2.14.0")]])
    forbidden = json.dumps({"message": "Must have admin rights to Repository.", "status": "403"})
    _fake_gh(monkeypatch, {_ALERTS_PATH: (0, pages), "repos/owner/repo": (1, forbidden)})

    assert _dispatch("pending", "owner/repo") != 0

    assert "GitHub APIの`default_branch`で指定されたブランチの取得が拒否された" in capsys.readouterr().err


def test_record_lock_is_created_under_state_lock_dir(capsys: pytest.CaptureFixture[str], tmp_path: pathlib.Path) -> None:
    assert _dispatch("mark", "owner/repo", "9") == 0
    capsys.readouterr()

    assert (tmp_path / "state" / "locks" / "review-audit" / "review-audit.lock").is_file()
    assert not list((tmp_path / "home" / ".claude").glob(".atk-*"))


def test_public_revision_records_recheck_legacy_and_default_branch_updates(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    revision_b = "b" * 40
    responses = {
        _ALERTS_PATH: (0, json.dumps([[_alert(40, "uv.lock", "2.14.0")]])),
        "repos/owner/repo": (0, json.dumps({"default_branch": "main"})),
        f"repos/owner/repo/contents/uv.lock?ref={_REVISION}": (0, json.dumps({"type": "file"})),
        f"repos/owner/repo/contents/uv.lock?ref={revision_b}": (0, json.dumps({"type": "file"})),
    }
    calls = _fake_gh(monkeypatch, responses)
    assert _dispatch("mark", "owner/repo", "dependabot:40", "40") == 0
    capsys.readouterr()
    assert _dispatch("pending", "owner/repo") == 0
    first = json.loads(capsys.readouterr().out)["dependabot"]
    assert first["revision"] == _REVISION
    assert [alert["number"] for alert in first["alerts"]] == [40]

    assert _dispatch("mark", "owner/repo", "--revision", _REVISION.upper(), "dependabot:40") == 0
    capsys.readouterr()
    assert _dispatch("mark", "owner/repo", "dependabot:40") == 0
    capsys.readouterr()
    assert _dispatch("list", "owner/repo", "--revision", _REVISION) == 0
    assert capsys.readouterr().out == "40\ndependabot:40\n"
    assert _dispatch("pending", "owner/repo") == 0
    assert not json.loads(capsys.readouterr().out)["dependabot"]["alerts"]

    responses["repos/owner/repo/commits/main"] = (0, json.dumps({"sha": revision_b}))
    assert _dispatch("list", "owner/repo", "--revision", revision_b) == 0
    assert capsys.readouterr().out == "40\n"
    assert _dispatch("pending", "owner/repo") == 0
    changed = json.loads(capsys.readouterr().out)["dependabot"]
    assert changed["revision"] == revision_b
    assert [alert["number"] for alert in changed["alerts"]] == [40]
    assert ["gh", "api", f"repos/owner/repo/contents/uv.lock?ref={revision_b}"] in calls
    assert _dispatch("pending", "owner/repo") == 0
    assert [alert["number"] for alert in json.loads(capsys.readouterr().out)["dependabot"]["alerts"]] == [40]
    assert _dispatch("mark", "owner/repo", "--revision", revision_b, "dependabot:40") == 0
    capsys.readouterr()
    assert _dispatch("pending", "owner/repo") == 0
    assert not json.loads(capsys.readouterr().out)["dependabot"]["alerts"]


def test_unpatched_alert_is_silent_only_while_an_open_wi_waits_for_it(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: pathlib.Path
) -> None:
    notes = tmp_path / "private-notes"
    month = notes / "2026" / "12"
    month.mkdir(parents=True)
    monkeypatch.setenv(private_notes.PRIVATE_NOTES_ENV, str(notes))

    def save(state: str, *, repo: str = "github.com/owner/repo") -> None:
        (month / "20261225-040234-790.md").write_text(
            f"---\ntarget_repo: {repo}\ntype: awi\nstate: {state}\n"
            "alert_keys: github-dependabot:40, github-dependabot:42\n---\n\n# 修正版を待つ\n",
            encoding="utf-8",
        )

    responses = {
        "repos/owner/repo": (0, json.dumps({"default_branch": "main"})),
    }
    for revision in (_REVISION, "b" * 40):
        responses[f"repos/owner/repo/contents/uv.lock?ref={revision}"] = (0, json.dumps({"type": "file"}))
        responses[f"repos/owner/repo/contents/old/uv.lock?ref={revision}"] = (1, json.dumps({"status": "404"}))
    _fake_gh(monkeypatch, responses)

    def pending(patched: str | None = None) -> list[int]:
        alerts = [_alert(40, "uv.lock", patched), _alert(41, "uv.lock", None), _alert(42, "old/uv.lock", None)]
        responses[_ALERTS_PATH] = (0, json.dumps([alerts]))
        assert _dispatch("pending", "owner/repo") == 0
        output = json.loads(capsys.readouterr().out)
        numbers = [alert["number"] for alert in output["dependabot"]["alerts"]]
        assert output["counts"]["dependabot"] == len(numbers)
        return numbers

    for state in ("inbox", "processing", "hold"):
        save(state)
        assert pending() == [41, 42]
    responses["repos/owner/repo/commits/main"] = (0, json.dumps({"sha": "b" * 40}))
    assert pending() == [41, 42]
    assert pending("13.1.0") == [40, 41, 42]
    save("inbox", repo="github.com/owner/other")
    assert pending() == [40, 41, 42]
    save("adopted")
    assert pending() == [40, 41, 42]


@pytest.mark.parametrize("revision", ("main", "../main", "a" * 39, "g" * 40))
@pytest.mark.parametrize("command", ("mark", "list"))
def test_public_revision_rejects_non_commit_values(command: str, revision: str) -> None:
    identifiers = ("dependabot:40",) if command == "mark" else ()
    assert _dispatch(command, "owner/repo", "--revision", revision, *identifiers) != 0
