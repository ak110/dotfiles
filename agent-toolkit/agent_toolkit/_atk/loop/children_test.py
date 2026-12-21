import pathlib
import sys

import pytest

from agent_toolkit._atk.loop import children, sessions

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="シグナルによる終了コードはPOSIXだけにある")

_CRASH = """
import faulthandler, os
def crash_site(depth, token):
    faulthandler._sigsegv() if depth == 0 else crash_site(depth - 1, token)
crash_site({depth}, os.environ["CRASH_TEST_VALUE"])
"""


def _crash_instead_of_atk(monkeypatch: pytest.MonkeyPatch, depth: int = 0) -> None:
    options = children.argv([])
    options = options[: options.index("-m")]
    monkeypatch.setenv("CRASH_TEST_VALUE", "value-not-to-be-logged")
    monkeypatch.setattr(children, "argv", lambda _args: [*options, "-c", _CRASH.format(depth=depth)])


def test_crash_of_called_atk_leaves_its_location_and_no_value_in_the_journal(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    _crash_instead_of_atk(monkeypatch, depth=200)

    result = children.atk(["agents", "kill", "引数の本文"], session_id=None, timeout=30)

    assert result.returncode == -11
    journal = capfd.readouterr().out
    assert "子のatk agents killが終了-11で落ちた: Fatal Python error: Segmentation fault" in journal
    assert ", line 4 in crash_site" in journal
    assert "value-not-to-be-logged" not in journal + result.stderr
    assert "引数の本文" not in journal
    # 標準出力の捕捉はほかの試験のスレッドの出力も拾うため、長さはこの部品が書いた分だけで測る。  pyfltr: allow-comment
    printed: list[str] = []
    monkeypatch.setattr(children, "print", lambda text, **_kwargs: printed.append(text), raising=False)
    children.report_crash(["agents", "kill"], result.returncode, result.stderr)
    assert len(result.stderr) > children._CRASH_LIMIT
    assert len("".join(printed)) <= children._CRASH_LIMIT + 100


def test_crash_of_waiting_child_is_reported_before_its_log_is_overwritten(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    _crash_instead_of_atk(monkeypatch)
    waiter = sessions.Waiter(tmp_path / "wait.log")
    waiter.poll("supervisor", wanted=True)
    assert waiter.process is not None
    waiter.process.wait(timeout=30)

    assert waiter.poll("supervisor", wanted=False)

    journal = capfd.readouterr().out
    assert "子のatk agents waitが終了-11で落ちた" in journal
    assert ", line 4 in crash_site" in journal


@pytest.mark.parametrize(("returncode", "output"), [(1, "Fatal Python error: x"), (-15, "")])
def test_ordinary_exit_is_not_reported_as_a_crash(returncode: int, output: str, capsys: pytest.CaptureFixture[str]) -> None:
    children.report_crash(["agents", "wait"], returncode, output)
    assert capsys.readouterr().out == ""
