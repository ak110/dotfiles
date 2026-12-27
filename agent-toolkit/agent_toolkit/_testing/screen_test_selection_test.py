import pathlib

import pytest

from agent_toolkit._testing import git_repository, network_isolation
from agent_toolkit._testing.pytest_plugin_support import _run_child_pytest


def test_collect_named_browser_case(tmp_path: pathlib.Path) -> None:
    module = pathlib.Path(__file__).parents[1] / "_atk" / "serve" / "browser_wi_attachments_test.py"
    name = "test_download_saves_the_attachment_and_keeps_the_detail"
    result = _run_child_pytest(
        tmp_path, "--collect-only", "-q", "-m", "browser", "--screen-orders=all", f"{module}::{name}[True]"
    )
    assert result.returncode == pytest.ExitCode.OK, result.stdout + result.stderr
    assert sorted(line.split("::")[-1] for line in result.stdout.splitlines() if "::" in line) == [
        f"{name}[True]",
        f"{name}[slow-reads-True]",
        f"{name}[update-first-True]",
    ]


@pytest.mark.parametrize(
    ("targets", "selected"),
    [
        (["five"], None),
        (["six"], 6),
        (["five", "one"], 6),
        (["."], 12),
    ],
    ids=["five", "six", "total-six", "directory"],
)
def test_lane_decides_browser_files_by_the_number_of_tests(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, targets: list[str], selected: int | None
) -> None:
    serve = tmp_path / "agent-toolkit" / "agent_toolkit" / "_atk" / "serve"
    serve.mkdir(parents=True)
    for name, count in {"one": 1, "five": 5, "six": 6}.items():
        tests = "".join(f"\n\ndef test_{index}():\n    pass\n" for index in range(count))
        (serve / f"browser_{name}_test.py").write_text(
            f"import pytest\n\npytestmark = [pytest.mark.browser]\n{tests}", encoding="utf-8"
        )
    (tmp_path / "pyproject.toml").write_text("[tool.pytest.ini_options]\n", encoding="utf-8")
    (tmp_path / "conftest.py").write_text(
        """import os
import pytest
from pyfltr.command import execution_slot

if os.name == "posix":
    os.environ.pop("PYFLTR_CACHE_DIR", None)

@pytest.hookimpl(tryfirst=True)
def pytest_cmdline_main(config):
    if config.args[0].endswith("browser_six_test.py"):
        os.rename(".git", "unavailable")

@pytest.hookimpl(tryfirst=True)
def pytest_runtestloop():
    assert any(owner.pid == os.getpid() for owner in execution_slot.read_owners())
""",
        encoding="utf-8",
    )
    git_repository.init_repository(tmp_path, initial_branch="lane")
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setenv("AGENT_TOOLKIT_OWNER_SESSION", "owner")
    monkeypatch.setenv(network_isolation.ISOLATED_ENV, "1000")
    monkeypatch.delenv("_PYFLTR_PYTEST_MARK_REPORT", raising=False)
    paths = [str(serve if target == "." else serve / f"browser_{target}_test.py") for target in targets]

    result = _run_child_pytest(
        tmp_path,
        "-o",
        "addopts=-m 'not browser' -n 1 --dist=worksteal",
        "-p",
        "xdist.plugin",
        "-q",
        "-m",
        "browser",
        *paths,
    )

    output = result.stdout + result.stderr
    if selected is None:
        assert result.returncode == pytest.ExitCode.OK, output
        assert "15 passed" in result.stdout, output
    else:
        assert result.returncode == pytest.ExitCode.USAGE_ERROR, output
        assert f"選ばれた試験は{selected}件" in output and "scripts/ci_candidate.py" in output
        assert "passed" not in result.stdout, output


@pytest.mark.parametrize(
    ("mark", "code", "expected"),
    [
        ('"update-first", "古い画面で押す"', pytest.ExitCode.OK, "5 passed"),
        ('"update-first"', pytest.ExitCode.USAGE_ERROR, "動かさない順序（update-firstかslow-reads）と理由を1つずつ書く"),
        ('"late", "理由"', pytest.ExitCode.USAGE_ERROR, "動かさない順序（update-firstかslow-reads）と理由を1つずつ書く"),
    ],
    ids=["excluded", "without-reason", "unknown-order"],
)
def test_marked_screen_tests_skip_only_the_named_order(
    tmp_path: pathlib.Path, mark: str, code: pytest.ExitCode, expected: str
) -> None:
    (tmp_path / "browser_sample_test.py").write_text(
        f"""import pytest

pytestmark = [pytest.mark.browser]


@pytest.mark.parametrize("value", [pytest.param(1, marks=pytest.mark.without_screen_order({mark})), 2])
def test_value(value):
    pass
""",
        encoding="utf-8",
    )
    (tmp_path / "pyproject.toml").write_text("[tool.pytest.ini_options]\n", encoding="utf-8")

    result = _run_child_pytest(tmp_path, "-q", "-m", "browser", "--screen-orders=all", "browser_sample_test.py")

    output = result.stdout + result.stderr
    assert result.returncode == code, output
    assert expected in output, output
