from __future__ import annotations

import pathlib

import pytest
from agent_toolkit import atk
from PIL import Image


def _run(*args: str) -> int:
    with pytest.raises(SystemExit) as result:
        atk.main(["run-script", "image-grid", "--", *args])
    assert isinstance(result.value.code, int)
    return result.value.code


@pytest.mark.windows
def test_grid_preserves_scale_order_and_only_the_selected_rows(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    Image.new("RGB", (320, 60), "red").save("before.png")
    Image.new("RGB", (390, 80), "green").save("after.png")
    Image.new("RGB", (1280, 50), "blue").save("wide.png")
    long = Image.new("RGB", (320, 3000), "magenta")
    long.paste("yellow", (0, 900, 320, 910))
    long.save("縦 長.png")
    assert _run("-o", "grid.png", "-c", "2", "before.png", "after.png", "wide.png", "--crop", "縦 長.png", "900", "910") == 0
    with Image.open("grid.png") as grid:
        pixels = grid.get_flattened_data()
        red, green, blue, yellow = (255, 0, 0), (0, 128, 0), (0, 0, 255), (255, 255, 0)
        assert pixels.count(red) == 320 * 60
        assert pixels.count(green) == 390 * 80
        assert pixels.count(blue) == 1280 * 50
        assert pixels.count(yellow) == 320 * 10
        assert (255, 0, 255) not in pixels
        y1, x1 = divmod(pixels.index(red), grid.width)
        y2, x2 = divmod(pixels.index(green), grid.width)
        y3, x3 = divmod(pixels.index(blue), grid.width)
        y4, x4 = divmod(pixels.index(yellow), grid.width)
        assert 0 < y1 == y2 and y2 + 80 < y3 == y4
        assert x1 == x3 and x3 + 1280 < x2 == x4


@pytest.mark.windows
def test_same_destination_is_replaced_by_the_latest_images(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    for color in ((255, 0, 0), (0, 0, 255)):
        Image.new("RGB", (320, 60), color).save("shot.png")
        assert _run("-o", "grid.png", "shot.png") == 0
        with Image.open("grid.png") as grid:
            assert grid.get_flattened_data().count(color) == 320 * 60
    previous = (tmp_path / "grid.png").read_bytes()
    assert _run("-o", "grid.png", "--crop", "shot.png", "0", "61") == 1
    assert (tmp_path / "grid.png").read_bytes() == previous
    assert {path.name for path in tmp_path.iterdir()} == {"grid.png", "shot.png"}


@pytest.mark.windows
@pytest.mark.parametrize(
    "output,bottom", [("source.png", "20"), ("sub/../source.png", "20"), ("{absolute}", "20"), ("new.png", "21")]
)
def test_invalid_destination_or_crop_preserves_files(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, output: str, bottom: str
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "sub").mkdir()
    output = output.format(absolute=tmp_path / "source.png")
    source = tmp_path / "source.png"
    Image.new("RGB", (320, 20)).save(source)
    original = source.read_bytes()
    assert _run("-o", output, "--crop", "source.png", "0", bottom) == 1
    assert source.read_bytes() == original
    assert not (tmp_path / "new.png").exists()
