import errno
import pathlib

import pytest

from pytools._internal import file_ops


def _cross_device(monkeypatch: pytest.MonkeyPatch) -> None:
    def rename(_self: pathlib.Path, _target: pathlib.Path) -> pathlib.Path:
        raise OSError(errno.EXDEV, "cross-device")

    monkeypatch.setattr(pathlib.Path, "rename", rename)


def test_move_across_devices_leaves_no_partial_target(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source, target = tmp_path / "source", tmp_path / "target"
    source.write_text("content", encoding="utf-8")
    _cross_device(monkeypatch)

    def interrupted(_source: pathlib.Path, temporary: pathlib.Path) -> None:
        temporary.write_text("c", encoding="utf-8")
        raise KeyboardInterrupt

    with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
        patch.setattr(file_ops.shutil, "copy2", interrupted)
        file_ops.move(source, target)
    assert [path.name for path in tmp_path.iterdir()] == ["source"]

    file_ops.move(source, target)
    assert [path.name for path in tmp_path.iterdir()] == ["target"]
    assert target.read_text(encoding="utf-8") == "content"


def test_move_does_not_overwrite(tmp_path: pathlib.Path) -> None:
    source, target = tmp_path / "source", tmp_path / "target"
    for path in (source, target):
        path.write_text(path.name, encoding="utf-8")

    with pytest.raises(FileExistsError):
        file_ops.move(source, target)

    assert {path.name: path.read_text(encoding="utf-8") for path in tmp_path.iterdir()} == {
        "source": "source",
        "target": "target",
    }


def test_hard_link_of_the_same_name_is_not_lost(tmp_path: pathlib.Path) -> None:
    source, target = tmp_path / "a/file", tmp_path / "b/file"
    for path in (source, target):
        path.parent.mkdir()
    source.touch()
    target.hardlink_to(source)

    with pytest.raises(FileExistsError):
        file_ops.move(source, target)


def test_move_rejects_distinct_names_of_one_file(tmp_path: pathlib.Path) -> None:
    source, target = tmp_path / "foo", tmp_path / "Foo"
    source.touch()
    if target.exists():
        pytest.skip("大小文字の異なる2項目を作れない")
    target.hardlink_to(source)
    with pytest.raises(FileExistsError):
        file_ops.move(source, target)
    assert {path.name for path in tmp_path.iterdir()} == {"foo", "Foo"}


def test_unreadable_directory_is_reported(tmp_path: pathlib.Path) -> None:
    failures = file_ops.Failures()
    assert not file_ops.scan(tmp_path / "missing", failures)
    assert failures.count == 1
