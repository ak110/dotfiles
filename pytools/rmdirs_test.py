import pathlib
import shutil
import sys
import typing

import pytest

from pytools import rmdirs


def _run_main(monkeypatch: pytest.MonkeyPatch, *args: str) -> int | str | None:
    monkeypatch.setattr(sys, "argv", ["py-rmdirs", *args])
    with pytest.raises(SystemExit) as exc_info:
        rmdirs.main()
    return exc_info.value.code


def test_exit_code_one_when_rmtree_fails_and_continues(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "cache_a").mkdir()
    (tmp_path / "cache_b").mkdir()
    real_rmtree = shutil.rmtree

    def flaky_rmtree(path: str | pathlib.Path, **kwargs: typing.Any) -> None:
        del kwargs
        if pathlib.Path(path).name == "cache_a":
            raise PermissionError("denied")
        real_rmtree(path)

    monkeypatch.setattr(shutil, "rmtree", flaky_rmtree)

    assert _run_main(monkeypatch, "^cache_", str(tmp_path)) == 1
    assert (tmp_path / "cache_a").exists()
    assert not (tmp_path / "cache_b").exists()
    assert "rmtree failed" in capsys.readouterr().out


def test_exit_code_zero_without_failure(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "cache_a").mkdir()
    (tmp_path / "keep").mkdir()

    assert _run_main(monkeypatch, "^cache_", str(tmp_path)) == 0
    assert not (tmp_path / "cache_a").exists()
    assert (tmp_path / "keep").exists()


def test_help_describes_what_is_matched(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    assert _run_main(monkeypatch, "--help") == 0
    text = capsys.readouterr().out
    assert "--verbose" not in text
    assert "replace" not in text


@pytest.mark.skipif(sys.platform == "win32", reason="シンボリックリンクの作成に権限が要る")
def test_links_to_directories_are_left(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "target"
    (target / "cache_a").mkdir(parents=True)
    (tmp_path / "outside").mkdir()
    (target / "cache_link").symlink_to(tmp_path / "outside", target_is_directory=True)

    assert _run_main(monkeypatch, "^cache_", str(target)) == 0
    assert [path.name for path in target.iterdir()] == ["cache_link"]
    assert (tmp_path / "outside").is_dir()


def test_missing_target_is_reported(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    missing = tmp_path / "missing"

    assert _run_main(monkeypatch, "^cache_", str(missing)) == 1
    assert str(missing) in capsys.readouterr().err
