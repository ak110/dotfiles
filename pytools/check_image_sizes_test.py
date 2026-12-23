import pathlib
import sys

import pytest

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
