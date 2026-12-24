"""公開担当の初回登録と、担当を移した後の巡回を確かめる。  pyfltr: allow-comment"""

from __future__ import annotations

import datetime
import pathlib
from unittest.mock import Mock

import pytest

from agent_toolkit._atk import config_settings, publisher
from agent_toolkit._atk.loop import periodic_commands, runner
from agent_toolkit._atk.loop_state import publication_scope
from agent_toolkit._atk.wi import process_loop_alerts

APP = "github.com/example/app"
OTHER = "github.com/example/other"
HERE = publisher.Publisher("host", "user", "Linux")
REMOTE = publisher.Publisher("host", "user", "Windows")


def test_claim_new_repositories(monkeypatch: pytest.MonkeyPatch) -> None:
    targets = {APP: {"process_loop": True, "path": "/app"}, OTHER: {"process_loop": False, "path": "/other"}}
    owners: dict[str, publisher.Publisher] = {}
    monkeypatch.setattr(config_settings, "repository_settings", lambda **_: targets)
    monkeypatch.setattr(publisher, "get_publisher", owners.get)
    claim = Mock(side_effect=lambda repo: owners.setdefault(repo, HERE))
    monkeypatch.setattr(publisher, "claim_publisher", claim)
    runner._claim_publishers()
    assert owners == {APP: HERE}
    targets[OTHER]["process_loop"] = True
    owners[APP] = REMOTE
    runner._claim_publishers()
    assert owners == {APP: REMOTE, OTHER: HERE}
    assert claim.call_count == 2


@pytest.mark.parametrize("grouped", [True, False], ids=["configured-repos", "target-repo"])
@pytest.mark.parametrize("owner", [HERE, REMOTE, None])
def test_only_publisher_checks_ci_imports_and_audits(
    owner: publisher.Publisher | None, grouped: bool, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    monkeypatch.setattr(publisher, "here", lambda: HERE)
    monkeypatch.setattr(publisher, "get_publisher", lambda repo: owner)
    monkeypatch.setattr(publication_scope, "repositories", lambda: {APP: {}})
    ci = Mock(return_value=Mock(submitted=0, failures=[]))
    monkeypatch.setattr(process_loop_alerts._alerts, "check_and_submit_alerts", ci)
    imports = Mock(return_value=Mock(failed=False, enabled=False))
    monkeypatch.setattr(process_loop_alerts._github_submission, "check_and_submit", imports)
    process_loop_alerts._check_repository(
        tmp_path, datetime.datetime.now(datetime.UTC), "github", APP, tmp_path, None, grouped=grouped
    )
    assert imports.call_count == int(owner != REMOTE), "Issue・PRの取り込みも公開担当だけが行う"
    audit = Mock(return_value=Mock(returncode=0, stdout='{"counts":{}}'))
    monkeypatch.setattr(periodic_commands, "_atk", audit)
    context = periodic_commands.Context(tmp_path, "sup", 0, 0, tmp_path)
    periodic_commands._review_audits(context, periodic_commands._Report())
    assert ci.call_count == audit.call_count == int(owner != REMOTE)
    assert publication_scope.release_due_here() == (owner != REMOTE)
