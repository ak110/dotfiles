import pathlib

import pytest
import removed_names_check
from agent_toolkit._testing.git_repository import commit_all, init_repository

_SIGNALS = "def _install_signal_handlers():\n    pass\n\n\ndef wait():\n    pass\n"
_ALERTS_TEST = (
    "from pkg import wait_ci\n\n\n"
    "def test_alert(monkeypatch):\n"
    '    monkeypatch.setattr(wait_ci, "_install_signal_handlers", lambda: None)\n'
    "    wait_ci.wait()\n"
)


def _repo(tmp_path: pathlib.Path, files: dict[str, str]) -> tuple[pathlib.Path, str]:
    repo = init_repository(tmp_path / "repo", files={"pkg/__init__.py": "", **files}, commit_message="init")
    return repo, commit_all(repo, "base")


def _apply(repo: pathlib.Path, changes: dict[str, str | None]) -> None:
    for relative, text in changes.items():
        path = repo / relative
        if text is None:
            path.unlink()
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
    commit_all(repo, "change")


def _entries(entries: dict[removed_names_check.Removed, list[str]]) -> dict[str, list[str]]:
    return {target.label: [entry.split(": ", 1)[0] for entry in found] for target, found in entries.items()}


def test_reference_left_after_removed_signal_handler_stops(tmp_path: pathlib.Path) -> None:
    repo, base = _repo(tmp_path, {"pkg/wait_ci.py": _SIGNALS, "pkg/alerts_test.py": _ALERTS_TEST})
    _apply(repo, {"pkg/wait_ci.py": "def wait():\n    pass\n"})

    report = removed_names_check.check(repo, base)

    assert _entries(report.blocking) == {"pkg.wait_ci._install_signal_handlers": ["pkg/alerts_test.py:5"]}
    assert "pkg/alerts_test.py:5" in removed_names_check.render(report)


def test_same_name_defined_elsewhere_stops_only_references_through_the_original_module(tmp_path: pathlib.Path) -> None:
    files = {
        "pkg/a.py": "def helper():\n    pass\n\n\ndef keep():\n    pass\n",
        "pkg/other.py": "def helper():\n    pass\n",
        "pkg/via_original.py": "from pkg import a\n\n\ndef run():\n    a.helper()\n",
        "pkg/imports_name.py": "from pkg.a import helper as h\n\n\ndef run():\n    h()\n",
        "pkg/other_user.py": "from pkg.other import helper\n\n\ndef run():\n    helper()\n",
        "pkg/shadowed.py": "from pkg import a\nfrom pkg.other import helper\n\n\ndef run():\n    a.keep()\n    helper()\n",
    }
    repo, base = _repo(tmp_path, files)
    _apply(repo, {"pkg/a.py": "def keep():\n    pass\n"})

    report = removed_names_check.check(repo, base)

    assert _entries(report.blocking) == {"pkg.a.helper": ["pkg/imports_name.py:1", "pkg/via_original.py:5"]}
    candidates = _entries(report.candidates)["pkg.a.helper"]
    assert {"pkg/other.py:1", "pkg/other_user.py:1", "pkg/other_user.py:5", "pkg/shadowed.py:2", "pkg/shadowed.py:7"} <= set(
        candidates
    )


def test_reference_resolving_to_a_local_binding_is_only_a_candidate(tmp_path: pathlib.Path) -> None:
    files = {
        "pkg/helper.py": "def retired():\n    pass\n\n\ndef keep():\n    pass\n",
        "pkg/actual.py": "from pkg import helper\n\n\ndef run():\n    helper.retired()\n",
        "pkg/shadow.py": (
            "from pkg import helper\n\n\ndef read(helper):\n    return helper.retired()\n\n\ndef run():\n    helper.keep()\n"
        ),
        "pkg/local_import.py": "def run():\n    from pkg import helper\n\n    helper.retired()\n",
        "pkg/default.py": "from pkg import helper\n\n\ndef read(helper=helper.retired()):\n    return helper\n",
        "pkg/decorated.py": "from pkg import helper\n\n\n@helper.retired\nasync def read(helper):\n    return helper\n",
        "pkg/lambda_default.py": "from pkg import helper\n\nread = lambda helper=helper.retired(): helper.retired()\n",
        "pkg/comprehension.py": (
            "from pkg import helper\n\nnames = [helper.retired() for helper in []]\nfirst = [x for x in helper.retired()]\n"
        ),
    }
    repo, base = _repo(tmp_path, files)
    _apply(repo, {"pkg/helper.py": "def keep():\n    pass\n"})

    report = removed_names_check.check(repo, base)

    assert _entries(report.blocking) == {
        "pkg.helper.retired": [
            "pkg/actual.py:5",
            "pkg/comprehension.py:4",
            "pkg/decorated.py:4",
            "pkg/default.py:4",
            "pkg/lambda_default.py:3",
            "pkg/local_import.py:4",
        ]
    }
    candidates = _entries(report.candidates)["pkg.helper.retired"]
    assert {"pkg/shadow.py:5", "pkg/comprehension.py:3"} <= set(candidates)


@pytest.mark.parametrize(
    "removed",
    [{"pkg/sub/helper.py": None}, {"pkg/sub/helper.py": None, "pkg/sub/__init__.py": None}],
    ids=["module-only", "whole-package"],
)
def test_import_from_deleted_package_module_stops(tmp_path: pathlib.Path, removed: dict[str, str | None]) -> None:
    files = {
        "pkg/sub/__init__.py": "",
        "pkg/sub/helper.py": "def retired():\n    pass\n",
        "pkg/consumer.py": "from pkg.sub.helper import retired\n\n\ndef run():\n    retired()\n",
    }
    repo, base = _repo(tmp_path, files)
    _apply(repo, removed)

    report = removed_names_check.check(repo, base)

    assert _entries(report.blocking) == {"pkg.sub.helper.retired": ["pkg/consumer.py:1", "pkg/consumer.py:5"]}


def test_deleted_file_and_references_outside_tests_stop(tmp_path: pathlib.Path) -> None:
    files = {
        "pkg/gone.py": "def run_gone():\n    pass\n",
        "pkg/gone_test.py": 'from unittest import mock\n\n\n@mock.patch("pkg.gone.run_gone")\ndef test_gone(_run):\n    pass\n',
        "tools/report.py": 'from pkg import gone\n\nHANDLER = getattr(gone, "run_gone")\n',
        "docs/usage.md": "`pkg.gone.run_gone`を呼ぶ。\n",
    }
    repo, base = _repo(tmp_path, files)
    _apply(repo, {"pkg/gone.py": None})

    report = removed_names_check.check(repo, base)

    assert _entries(report.blocking) == {"pkg.gone.run_gone": ["docs/usage.md:1", "pkg/gone_test.py:4", "tools/report.py:3"]}


def test_removed_class_attribute_and_conftest_fixture_stop(tmp_path: pathlib.Path) -> None:
    files = {
        "pkg/model.py": "class Model:\n    LIMIT = 3\n    NAME = 'x'\n",
        "pkg/use.py": "from pkg.model import Model\n\nVALUE = Model.LIMIT\n",
        "tests/conftest.py": "import pytest\n\n\n@pytest.fixture(name='repo')\ndef _repo():\n    return 1\n",
        "tests/sub/a_test.py": "def test_a(repo):\n    assert repo\n",
    }
    repo, base = _repo(tmp_path, files)
    _apply(repo, {"pkg/model.py": "class Model:\n    NAME = 'x'\n", "tests/conftest.py": "import pytest\n"})

    report = removed_names_check.check(repo, base)

    blocking = _entries(report.blocking)
    assert blocking["pkg.model.Model.LIMIT"] == ["pkg/use.py:3"]
    assert blocking["conftest.repo"] == ["tests/sub/a_test.py:1"]


def test_fixture_moved_to_support_module_and_imported_under_another_name_does_not_stop(tmp_path: pathlib.Path) -> None:
    fixture = "import pytest\n\n\n@pytest.fixture(name='repo')\ndef repo_fixture():\n    return 1\n"
    files = {"pkg/a_test.py": fixture + "\n\ndef test_a(repo):\n    assert repo\n"}
    repo, base = _repo(tmp_path, files)
    _apply(
        repo,
        {
            "pkg/support.py": fixture,
            "pkg/a_test.py": "from pkg.support import repo_fixture as repo_fixture\n\n\ndef test_a(repo):\n    assert repo\n",
        },
    )

    assert not removed_names_check.check(repo, base).blocking


@pytest.mark.parametrize("kept", [False, True], ids=["removed", "kept"])
def test_main_exit_code(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], kept: bool
) -> None:
    repo, base = _repo(tmp_path, {"pkg/wait_ci.py": _SIGNALS, "pkg/alerts_test.py": _ALERTS_TEST})
    _apply(repo, {"pkg/wait_ci.py": _SIGNALS + "\n\nX = 1\n" if kept else "def wait():\n    pass\n"})
    monkeypatch.chdir(repo)

    assert removed_names_check.main([base]) == (0 if kept else 1)
    assert ("撤去・改名した定義への参照が残っている" in capsys.readouterr().out) is not kept
