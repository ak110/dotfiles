import datetime
import pathlib

import pytest

from agent_toolkit._atk.wi import waits
from agent_toolkit._atk.wi.mutations import waits_recheck_test
from agent_toolkit._testing.wi_add_support import _patch_cmd_add_operations
from agent_toolkit._testing.wi_bodies import AGENT_AWI_BODY
from agent_toolkit.atk_test import _FIXED_DT, _write_awi_file

notes = waits_recheck_test.notes
_BODY = "要求\n\n## 再確認の手順\n\nバージョンの変更点を読む\n"
_WAIT = ["--wait-release", "pypi:sample@0.4.1", "--wait-release", "npm:@scope/name@1.2.3"]


@pytest.mark.parametrize("operation", ["add", "edit", "return-to-inbox"])
def test_waiting_for_releases_is_saved_without_counting_a_deferral(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    notes: pathlib.Path,
    operation: str,
) -> None:
    if operation == "add":
        _patch_cmd_add_operations(monkeypatch)
        body = tmp_path / "body.md"
        body.write_text(f"{AGENT_AWI_BODY}\n\n{_BODY}", encoding="utf-8")
        argv = ["add", "--target-repo", "github.com/example/repo", "--body-file", str(body)]
    else:
        _write_awi_file(notes, "entry.md", body=_BODY)
        waits_recheck_test._start(notes, monkeypatch)  # noqa: SLF001
        argv = [operation, "entry.md"]
    capsys.readouterr()

    assert waits_recheck_test._run(tmp_path, [*argv, *_WAIT]) == 0  # noqa: SLF001

    pattern = "[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md" if operation == "add" else "**/entry.md"
    (path,) = notes.glob(pattern)
    metadata = waits_recheck_test._metadata(path)  # noqa: SLF001
    assert waits.release_wait(metadata) == ("pypi:sample@0.4.1", "npm:@scope/name@1.2.3")
    assert waits_recheck_test._deadline(path) > _FIXED_DT.astimezone(datetime.UTC) + datetime.timedelta(days=29)  # noqa: SLF001
    assert not {"cooldown_count", "cooldown_recheck"} & metadata.keys()
    if operation != "return-to-inbox":
        assert "upstream_releases: pypi:sample@0.4.1、npm:@scope/name@1.2.3" in capsys.readouterr().out


@pytest.mark.parametrize(
    "replacement",
    [["--recheck"], ["--cooldown-until", "2999-01-01T00:00:00+00:00", "--cooldown-reason", "告知"], ["--cooldown-until", ""]],
)
def test_another_wait_replaces_the_releases(tmp_path: pathlib.Path, notes: pathlib.Path, replacement: list[str]) -> None:
    path = _write_awi_file(notes, "entry.md", body=_BODY)
    assert waits_recheck_test._run(tmp_path, ["edit", "entry.md", *_WAIT]) == 0  # noqa: SLF001
    assert waits_recheck_test._run(tmp_path, ["edit", "entry.md", *replacement]) == 0  # noqa: SLF001
    assert "upstream_releases" not in waits_recheck_test._metadata(path)  # noqa: SLF001


@pytest.mark.parametrize(
    ("options", "message"),
    [
        (["--wait-release", "dill@0.4.1"], "書き方が不正"),
        (["--wait-release", "pypi:dill"], "書き方が不正"),
        (["--wait-release", "npm:vitepress@2.0.0-alpha.1"], "書き方が不正"),
        (["--wait-release", "pypi:dill@0.4.1", "--wait-release", "pypi:dill@0.5"], "2回"),
        ([*_WAIT, "--recheck"], "同時に指定できません"),
    ],
)
def test_an_ambiguous_release_wait_is_rejected(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    notes: pathlib.Path,
    options: list[str],
    message: str,
) -> None:
    path = _write_awi_file(notes, "entry.md", body=_BODY)
    before = path.read_bytes()
    capsys.readouterr()
    assert waits_recheck_test._run(tmp_path, ["edit", "entry.md", *options]) != 0  # noqa: SLF001
    assert path.read_bytes() == before
    assert message in capsys.readouterr().err
