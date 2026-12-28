import datetime
import pathlib
import time

import pytest

from agent_toolkit._atk.wi import filenames as _wi_filenames
from agent_toolkit._testing.session_evidence_support import local_time_jst  # noqa: F401


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="時刻帯の変更はtime.tzsetがある環境だけを対象にする")
@pytest.mark.usefixtures("local_time_jst")
@pytest.mark.parametrize(
    "now",
    [
        datetime.datetime(2026, 12, 31, 15, 6, 14, tzinfo=datetime.UTC),
        datetime.datetime(2027, 1, 1, 0, 6, 14, tzinfo=datetime.timezone(datetime.timedelta(hours=9))),
        datetime.datetime(2027, 1, 1, 0, 6, 14),
    ],
    ids=["utc", "local-aware", "naive"],
)
def test_timestamp_prefix_is_local_time(now: datetime.datetime) -> None:
    assert _wi_filenames.timestamp_prefix(now) == "20270101-000614"


def test_case_sensitivity_probe_reports_linux_filesystem_as_case_sensitive(tmp_path: pathlib.Path) -> None:
    assert _wi_filenames.is_case_sensitive(tmp_path) is True
    assert not list(tmp_path.iterdir())


def test_case_sensitivity_probe_detects_case_insensitive_directory(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_exists = pathlib.Path.exists

    def case_folding_exists(self: pathlib.Path) -> bool:
        if original_exists(self):
            return True
        return any(entry.name.lower() == self.name.lower() for entry in self.parent.iterdir())

    monkeypatch.setattr(pathlib.Path, "exists", case_folding_exists)

    assert _wi_filenames.is_case_sensitive(tmp_path) is False
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    ("case_sensitive", "expected"),
    [(True, False), (False, True)],
)
def test_comparison_key_folds_case_only_when_insensitive(case_sensitive: bool, expected: bool) -> None:
    left = _wi_filenames.comparison_key("Same.md", case_sensitive=case_sensitive)
    right = _wi_filenames.comparison_key("same.md", case_sensitive=case_sensitive)

    assert (left == right) is expected


@pytest.mark.parametrize("case_sensitive", [True, False])
def test_missing_dependency_warnings_reports_only_unresolvable_references(case_sensitive: bool) -> None:
    warnings = _wi_filenames.missing_dependency_warnings(
        [("a.md", "Present.md"), ("a.md", "absent.md")],
        resolvable={"present.md"},
        case_sensitive=case_sensitive,
    )

    expected = ["a.mdのdepends_onが参照するPresent.mdは取り込み先に実在しません"] if case_sensitive else []
    assert warnings == [*expected, "a.mdのdepends_onが参照するabsent.mdは取り込み先に実在しません"]


class TestValidateFilename:
    def test_appends_md_extension_when_missing(self, tmp_path: pathlib.Path) -> None:
        (tmp_path / "20260721-160220-001.md").write_text("dummy", encoding="utf-8")
        path = _wi_filenames.validate_filename("20260721-160220-001", tmp_path)  # noqa: SLF001
        assert path == tmp_path / "20260721-160220-001.md"

    def test_preserves_md_extension_when_present(self, tmp_path: pathlib.Path) -> None:
        (tmp_path / "20260721-160220-001.md").write_text("dummy", encoding="utf-8")
        path = _wi_filenames.validate_filename("20260721-160220-001.md", tmp_path)  # noqa: SLF001
        assert path == tmp_path / "20260721-160220-001.md"
