from __future__ import annotations

import pathlib

import pytest

from agent_toolkit._atk import config_settings, publisher
from agent_toolkit._atk.loop import periodic
from agent_toolkit._atk.loop.supervisor_records import DELIVERY_DEADLINE_SECONDS
from agent_toolkit._atk.loop_state import publication_scope

HERE = publisher.Publisher("euryale", "aki", "Linux")
OTHER = publisher.Publisher("circe", "eco", "Linux")
_DAY = 24 * 3600.0


def _due(*, publishing: bool, pressed: bool = False, since: float = 0.0, now: float = 8 * _DAY) -> set[str]:
    done = dict.fromkeys(periodic.KEYS, since)
    return {
        item.job.key
        for item in periodic.due_jobs(done, {}, 0.0, (), now, pressed=lambda: pressed, publishing=lambda: publishing)
    }


def test_every_job_decides_where_it_runs() -> None:
    assert {job.key: job.scope for job in periodic.JOBS} == {
        "dotfiles-update": periodic.Scope.PLACE,
        "alerts": periodic.Scope.REPOSITORY,
        "publication": periodic.Scope.REPOSITORY,
        "queue": periodic.Scope.PLACE,
        "reviews": periodic.Scope.REPOSITORY,
        "report": periodic.Scope.PLACE,
        "notices": periodic.Scope.PLACE,
        "operations": periodic.Scope.PLACE,
        "glatasks": periodic.Scope.PUBLISHING,
        "followup": periodic.Scope.REPOSITORY,
        "upstream": periodic.Scope.REPOSITORY,
        "dependency-update": periodic.Scope.REPOSITORY,
        "session-review": periodic.Scope.PLACE,
        "efficiency": periodic.Scope.PUBLISHING_OR_PRESSED,
    }


def test_the_followup_waits_a_week() -> None:
    def due(now: float) -> set[str]:
        return {
            item.job.key
            for item in periodic.due_jobs(dict.fromkeys(periodic.KEYS, 0.0), {}, 0.0, (), now, publishing=lambda: True)
        }

    assert "followup" not in due(7 * _DAY - 1) and "followup" in due(7 * _DAY)


def test_the_publishing_place_keeps_every_job() -> None:
    assert _due(publishing=True) == set(periodic.KEYS)


def test_another_place_leaves_the_once_only_jobs() -> None:
    assert _due(publishing=False) == set(periodic.KEYS) - {"glatasks", "efficiency"}


@pytest.mark.parametrize(
    ("elapsed", "pressed", "due"),
    [
        (periodic.PRESSED_EFFICIENCY_SECONDS - 1, True, False),
        (periodic.PRESSED_EFFICIENCY_SECONDS, True, True),
        (periodic.PRESSED_EFFICIENCY_SECONDS, False, False),
        (3 * _DAY, False, False),
        (3 * _DAY, True, True),
    ],
)
def test_another_place_checks_efficiency_only_while_its_quota_is_pressed(elapsed: float, pressed: bool, due: bool) -> None:
    assert ("efficiency" in _due(publishing=False, pressed=pressed, since=0.0, now=elapsed)) is due


def test_another_place_never_wakes_for_the_once_only_jobs_alone() -> None:
    now = 10 * _DAY + DELIVERY_DEADLINE_SECONDS
    due = periodic.due_jobs({}, {}, 0.0, (), now, publishing=lambda: False)
    assert {item.job.key for item in due if item.standalone} == set(periodic.KEYS) - {"glatasks", "efficiency"}


def _records(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, *owners: publisher.Publisher) -> None:
    settings = tmp_path / "atk-settings.json"
    monkeypatch.setattr(config_settings, "shared_settings_path", lambda **_: settings)
    monkeypatch.setattr(publisher, "here", lambda: HERE)
    directory = tmp_path / "atk-repository-publishers"
    directory.mkdir()
    for index, owner in enumerate(owners):
        (directory / f"{index:02d}.json").write_text(
            f'{{"host": "{owner.host}", "user": "{owner.user}", "system": "{owner.system}"}}', encoding="utf-8"
        )


@pytest.mark.parametrize(
    ("owners", "expected"),
    [
        ((), True),
        ((HERE, HERE), True),
        ((OTHER, OTHER), False),
        ((HERE, OTHER), True),
        ((OTHER, HERE), False),
    ],
    ids=["unregistered", "all-here", "all-other", "first-here", "first-other"],
)
def test_the_publishing_place_follows_the_shared_records(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, owners: tuple[publisher.Publisher, ...], expected: bool
) -> None:
    _records(tmp_path, monkeypatch, *owners)
    assert publication_scope.publishing_place() is expected


def test_an_unreadable_record_keeps_the_jobs_here(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _records(tmp_path, monkeypatch)
    (tmp_path / "atk-repository-publishers" / "00.json").write_text("{", encoding="utf-8")
    assert publication_scope.publishing_place() is True
