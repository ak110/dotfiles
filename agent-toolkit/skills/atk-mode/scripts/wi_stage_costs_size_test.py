from __future__ import annotations

import datetime
import pathlib

import pytest
import wi_stage_costs_size
from agent_toolkit._atk import review_quality_sources
from agent_toolkit._common import review_quality
from agent_toolkit._git import command as git_command
from agent_toolkit._testing import git_repository
from wi_stage_costs_daily import start_of

DAY = datetime.date(2026, 12, 21)


def test_defect_rates_are_split_by_the_size_of_the_landed_code(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    large, small, shared, unseen = (f"20261220-000000-{number:03}.md" for number in range(4))
    repository = git_repository.init_repository(tmp_path / "repo")
    for name, count, path, wis in (
        ("large", 1300, "a.py", (large, shared)),
        ("small", 600, "b.py", (small,)),
        ("doc", 5000, "c.md", (small,)),
        ("unlanded", 5000, "d.py", (unseen,)),
    ):
        if name == "unlanded":
            git_command.run(["-C", str(repository), "update-ref", "refs/remotes/origin/develop", "HEAD"], check=True)
        (repository / path).write_text("x\n" * count, encoding="utf-8")
        git_repository.commit_all(repository, f"feat: {name}\n\n" + "\n".join(f"WI: {wi}" for wi in wis))
    monkeypatch.setattr(wi_stage_costs_size, "_repositories", lambda: [repository])
    at = start_of(DAY) + datetime.timedelta(hours=1)
    decision = review_quality.Decision(
        id="found",
        at=at,
        observed_at=at,
        wi=large,
        status="confirmed",
        axes=("incomplete-wi",),
        evidence=("e",),
        references=("r",),
    )
    batch = review_quality.QualityBatch(id="batch", observations=(), decisions=(decision,))
    monkeypatch.setattr(review_quality_sources, "reports", lambda _notes: [batch])
    monkeypatch.setattr(review_quality_sources, "filter_saved_batches", lambda _notes, saved, **_range: (saved, {}))
    processed = [{"name": name, "at": at, "counted": True} for name in (large, small, shared, unseen)]
    [row] = [line for line in wi_stage_costs_size.size_rows(tmp_path, processed, [("週", [DAY])]) if line.startswith("| 週 ")]
    assert [cell.strip() for cell in row.strip("|").split("|")] == [
        "週",
        "3",
        "2（66.7%）",
        "1（50.0%以上）",
        "0（0.0%以上）",
        "1",
    ]
