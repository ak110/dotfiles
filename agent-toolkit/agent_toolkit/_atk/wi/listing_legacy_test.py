import pathlib
import subprocess

import pytest

from agent_toolkit import atk
from agent_toolkit._testing.wi_listing_support import _clear_agent_environment as _clear_agent_environment
from agent_toolkit.atk_test import _make_subprocess_fake, _setup_notes, _write_awi_file


@pytest.fixture(autouse=True)
def _git_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))


class TestListPlanImplementationClassification:
    @pytest.mark.parametrize("suffix", ["", "\n本文変更\n"], ids=["missing-schedule", "stale-schedule"])
    def test_schedule_metadata_missing_or_stale_is_labeled_plan_implementation(
        self,
        suffix: str,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        notes = _setup_notes(tmp_path)
        plan = tmp_path / "plan.md"
        path = _write_awi_file(notes, "plan.md", target_repo="github.com/example/repo", body="本文")
        path.write_text(
            path.read_text(encoding="utf-8").replace("type: awi\n", f"type: awi\nplan_file: {plan}\n") + suffix,
            encoding="utf-8",
        )

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "list"], home=tmp_path)

        assert exc_info.value.code == 0
        output = capsys.readouterr().out
        assert "[inbox/plan/ready]" in output
        assert "unclassified" not in output

    def test_missing_dependency_displays_repair_reason(
        self,
        tmp_path: pathlib.Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        notes = _setup_notes(tmp_path)
        path = _write_awi_file(notes, "awi.md", target_repo="github.com/example/repo", body="本文")
        path.write_text(
            path.read_text(encoding="utf-8").replace("type: awi\n", "type: awi\ndepends_on: [missing.md]\n"),
            encoding="utf-8",
        )

        with pytest.raises(SystemExit) as exc_info:
            atk.main(["wi", "list", "--target-repo", "github.com/example/repo"], home=tmp_path)

        assert exc_info.value.code == 0
        assert "blocked_reason=missing-dependency" in capsys.readouterr().out
