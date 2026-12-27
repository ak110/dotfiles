import datetime
import os
import pathlib
import subprocess

import pytest

from agent_toolkit import atk
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._plan import locations as _plan_file
from agent_toolkit._testing import git_repository


def test_file_birth_date_falls_back_to_mtime_when_creation_time_is_unavailable(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan = tmp_path / "plan.md"
    plan.write_text("# plan\n", encoding="utf-8")
    modified_epoch = datetime.datetime(2024, 2, 2, 12).timestamp()
    os.utime(plan, (modified_epoch, modified_epoch))
    expected = datetime.datetime.fromtimestamp(modified_epoch).date()

    def unavailable_creation(_path: pathlib.Path) -> float | None:
        return None

    monkeypatch.setattr(_plan_file, "_creation_epoch", unavailable_creation)

    assert _plan_file.file_birth_date(plan) == expected


@pytest.mark.skipif(hasattr(os.stat_result, "st_birthtime"), reason="GNU statによる代替処理を使わない環境")
def test_file_birth_date_falls_back_to_mtime_when_gnu_stat_cannot_start(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan = tmp_path / "plan.md"
    plan.write_text("# plan\n", encoding="utf-8")
    modified_epoch = datetime.datetime(2024, 2, 2, 12).timestamp()
    os.utime(plan, (modified_epoch, modified_epoch))
    expected = datetime.datetime.fromtimestamp(modified_epoch).date()

    def unavailable_stat(_args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError

    monkeypatch.setattr(_plan_file.subprocess, "run", unavailable_stat)

    assert _plan_file.file_birth_date(plan) == expected


@pytest.mark.skipif(hasattr(os.stat_result, "st_birthtime"), reason="GNU statによる代替処理を使わない環境")
@pytest.mark.parametrize("raw_creation_time", ["0\n", "-1\n"])
def test_creation_epoch_rejects_non_positive_gnu_stat_birth_time(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    raw_creation_time: str,
) -> None:
    plan = tmp_path / "plan.md"
    plan.write_text("# plan\n", encoding="utf-8")

    def run_stat(_args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(["stat"], 0, stdout=raw_creation_time, stderr="")

    monkeypatch.setattr(_plan_file.subprocess, "run", run_stat)

    assert _plan_file._creation_epoch(plan) is None


@pytest.mark.parametrize("filename", ["plan.md", "31-0900_計画.md"])
def test_file_birth_date_prefers_creation_time_over_mtime(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    filename: str,
) -> None:
    plan = tmp_path / filename
    plan.write_text("# plan\n", encoding="utf-8")
    creation_epoch = datetime.datetime(2025, 3, 3, 12).timestamp()
    modified_epoch = datetime.datetime(2024, 2, 2, 12).timestamp()
    os.utime(plan, (modified_epoch, modified_epoch))
    expected = datetime.datetime.fromtimestamp(creation_epoch).date()

    def fixed_creation(_path: pathlib.Path) -> float:
        return creation_epoch

    monkeypatch.setattr(_plan_file, "_creation_epoch", fixed_creation)

    assert _plan_file.file_birth_date(plan) == expected


@pytest.mark.parametrize(("modified", "month"), [("2026-11-01", "2026/10"), ("2027-01-01", "2026/12")])
def test_cli_saves_and_checks_out_month_crossing_bundle_without_creation_time(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, modified: str, month: str
) -> None:
    notes = git_repository.init_repository(tmp_path / "notes", commit_message="初期状態")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    monkeypatch.setenv("AGENT_TOOLKIT_OWNER_SESSION", "plan-location-test")
    home = tmp_path / "home"
    working = _plan_file.working_plans_root(home)
    working.mkdir(parents=True)
    name = "31-0900_計画.md"
    contents = {name: "# 計画\r\n".encode(), "31-0900_計画.bugs.md": "# 調査\n".encode()}
    for filename, content in contents.items():
        path = working / filename
        path.write_bytes(content)
        modified_epoch = datetime.datetime.fromisoformat(f"{modified}T12:00:00").timestamp()
        os.utime(path, (modified_epoch, modified_epoch))

    def unavailable_creation(_path: pathlib.Path, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(_plan_file, "_creation_epoch", unavailable_creation)

    with pytest.raises(SystemExit) as saved:
        atk.main(["review-records", "commit", name, "--skip-push"], home=home)
    assert saved.value.code == 0
    assert all(not (working / filename).exists() for filename in contents)
    assert (notes / "plans" / month / name).is_file()
    assert {path.name: path.read_bytes() for path in (notes / "plans" / month).iterdir()} == contents

    with pytest.raises(SystemExit) as checked_out:
        atk.main(["review-records", "checkout", f"{month}/{name}"], home=home)
    assert checked_out.value.code == 0
    assert {filename: (working / filename).read_bytes() for filename in contents} == contents
    edited = datetime.datetime(2028, 3, 31, 12).timestamp()
    os.utime(working / name, (edited, edited))
    with pytest.raises(SystemExit) as resaved:
        atk.main(["review-records", "commit", name, "--skip-push"], home=home)
    assert resaved.value.code == 0
    assert {path.name: path.read_bytes() for path in (notes / "plans" / month).iterdir()} == contents


@pytest.mark.parametrize("root", ["plans", "wi-processing-lists"])
def test_reject_saved_plans_root_write_guides_checkout_and_commit(tmp_path: pathlib.Path, root: str) -> None:
    private_notes = tmp_path / "private-notes"
    target = private_notes / root / "2026/08/30-計画保存先移行-d4f9.md"

    with pytest.raises(ActionableError, match="直接更新できない") as error_info:
        _plan_file.reject_saved_plans_root_write(target, private_notes=private_notes)

    assert "atk review-records checkout" in error_info.value.next_action
    assert "atk review-records commit" in error_info.value.next_action
    assert str(target) in error_info.value.next_action


_LANE_TABLE = "2026/12/wi-0123456-20261207-000000-000"


@pytest.mark.parametrize(
    ("directory", "record", "checkout"),
    [
        ("plans", "2026/08/30-計画保存先移行-d4f9.similar-review.md", "2026/08/30-計画保存先移行-d4f9.md"),
        ("plans", "ci/ci-0123456.similar-review.md", "ci/ci-0123456.exec-review.tsv"),
        ("wi-processing-lists", f"{_LANE_TABLE}.similar-review.md", f"{_LANE_TABLE}.exec-review.tsv"),
        ("wi-processing-lists", f"{_LANE_TABLE}.exec-review.tsv", f"{_LANE_TABLE}.exec-review.tsv"),
    ],
)
def test_reject_saved_similar_review_write_guides_checkout_of_its_bundle(
    tmp_path: pathlib.Path, directory: str, record: str, checkout: str
) -> None:
    private_notes = tmp_path / "private-notes"
    root = private_notes / directory

    with pytest.raises(ActionableError, match="直接更新できない") as error_info:
        _plan_file.reject_saved_plans_root_write(root / record, private_notes=private_notes)

    assert f"で {root / checkout} を取得する" in error_info.value.next_action
    if record != checkout:
        assert record.rsplit("/", 1)[1] not in error_info.value.next_action


@pytest.mark.parametrize("suffix", ["0900_計画.md", "計画-d4f9.md", "legacy-name.md"])
@pytest.mark.parametrize(
    ("modified", "day", "expected_month"),
    [
        ((2026, 11, 1), 31, "2026/10"),
        ((2026, 1, 1), 31, "2025/12"),
        ((2026, 3, 1), 31, "2026/01"),
        ((2026, 11, 15), 20, "2026/10"),
        ((2026, 11, 15), 15, "2026/11"),
        ((2026, 11, 15), 1, "2026/11"),
        ((2024, 3, 1), 29, "2024/02"),
        ((2025, 3, 1), 29, "2025/01"),
    ],
)
def test_file_birth_date_uses_latest_valid_named_day_without_creation_time(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    suffix: str,
    modified: tuple[int, int, int],
    day: int,
    expected_month: str,
) -> None:
    working = tmp_path / f"{day:02d}-{suffix}"
    working.write_text("# 計画\n", encoding="utf-8")
    modified_epoch = datetime.datetime(*modified, 12).timestamp()
    os.utime(working, (modified_epoch, modified_epoch))
    monkeypatch.setattr(_plan_file, "_creation_epoch", lambda _path: None)

    assert _plan_file.file_birth_date(working).strftime("%Y/%m") == expected_month
    relative = f"{expected_month}/{working.name}"
    assert _plan_file.validate_list_path(relative) == pathlib.Path(relative)


@pytest.mark.parametrize("value", ["01-0900_計画.md", "01-計画-d4f9.md", "31-legacy-name.md", "2026/08/30-計画-d4f9.md"])
def test_validate_list_path_accepts_working_and_saved_forms(value: str) -> None:
    assert _plan_file.validate_list_path(value) == pathlib.Path(value)


@pytest.mark.parametrize(
    "value",
    [
        "00-計画-d4f9.md",
        "32-計画-d4f9.md",
        "2026/08/計画.md",
        "2026/08",
        "2026/02/30-計画.md",
        "../2026/08/30-計画.md",
        "30-計画:禁止.md",
        "30-計画.detail.md",
    ],
)
def test_validate_list_path_shows_the_accepted_forms(value: str) -> None:
    with pytest.raises(ActionableError) as error_info:
        _plan_file.validate_list_path(value)

    assert "yyyy/MM/dd-<名称>.md" in error_info.value.next_action


@pytest.mark.parametrize("saved", [False, True], ids=["working", "saved"])
def test_record_input_does_not_follow_a_link_out_of_its_root(tmp_path: pathlib.Path, saved: bool) -> None:
    home, notes = tmp_path / "home", tmp_path / "notes"
    parent = notes if saved else _plan_file.working_plans_root(home).parent
    old = parent / "plans/2026/08/30-作業-d4f9.md"
    old.parent.mkdir(parents=True)
    old.write_text("# 旧\n", encoding="utf-8")
    new_root = parent / "wi-processing-lists"
    try:
        new_root.symlink_to(parent / "plans", target_is_directory=True)
    except OSError:
        pytest.skip("シンボリックリンクを作成できない環境")

    with pytest.raises(ActionableError):
        _plan_file.locate_plan_input(new_root / "2026/08" / old.name, private_notes=notes, home=home)
