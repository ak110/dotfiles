import pathlib
import sys

import pytest
from PIL import Image

from pytools import check_image_sizes


def test_directory_without_images_is_explained(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "memo.txt").write_text("a", encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["check-image-sizes", str(tmp_path)])
    with pytest.raises(SystemExit) as raised:
        check_image_sizes.main()
    assert raised.value.code == 1
    assert f"画像がありません: {tmp_path}" in capsys.readouterr().err


def test_images_are_drawn_as_three_histograms_with_summaries(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for index, size in enumerate([(10, 40), (10, 40), (20, 80)]):
        Image.new("RGB", size).save(tmp_path / f"{index}.png")
    monkeypatch.setattr(sys, "argv", ["check-image-sizes", str(tmp_path)])
    with pytest.raises(SystemExit) as raised:
        check_image_sizes.main()
    assert raised.value.code == 0
    charts = capsys.readouterr().out.split("\n\n")
    assert charts[0].strip() == "width"
    assert charts[1].splitlines() == [
        "2| o",
        "1| o" + " " * 18 + "o",
        "   " + "-" * 20,
        "observations: 3",
        "min value: 10.000000",
        "mean: 13.333333",
        "max value: 20.000000",
    ]
    assert [chart.strip() for chart in charts[2::2]] == ["height", "sqrt(width * height)"]
    assert "max value: 80.000000" in charts[3] and "max value: 40.000000" in charts[5]


def test_a_bin_with_one_image_is_drawn_next_to_a_crowded_bin(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for index in range(41):
        Image.new("RGB", (10 if index else 50, 10)).save(tmp_path / f"{index}.png")
    monkeypatch.setattr(sys, "argv", ["check-image-sizes", str(tmp_path)])
    with pytest.raises(SystemExit):
        check_image_sizes.main()
    rows = [line for line in capsys.readouterr().out.split("\n\n")[1].splitlines() if "|" in line]
    assert len(rows) == 20
    assert rows[-1] == " 1| o" + " " * 18 + "o"
    assert all(row.endswith("| o") for row in rows[:-1])
