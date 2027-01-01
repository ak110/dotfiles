import pathlib

import ci_skipped_tests
import pytest

_SKIP = '<skipped type="pytest.skip" message="{}"/>'


def _case(module: str, name: str, child: str = "") -> str:
    return f'<testcase classname="{module}" name="{name}">{child}</testcase>'


def _write(directory: pathlib.Path, **cases: list[str]) -> None:
    names = {
        "linux": "pytest-linux-junit-1-of-2",
        "other": "pytest-linux-junit-2-of-2",
        "windows": "pytest-windows-junit-1-of-2",
    }
    for key, name in names.items():
        (directory / name).mkdir()
        body = "".join(cases.get(key, []))
        (directory / name / f"{name}.xml").write_text(
            f"<testsuites><testsuite>{body}</testsuite></testsuites>", encoding="utf-8"
        )


def test_test_skipped_in_every_job_fails_with_its_name(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write(
        tmp_path,
        linux=[
            _case("a_test", "test_new[x]", _SKIP.format("ツールが無い")),
            _case("a_test", "test_windows", _SKIP.format("Windows専用")),
        ],
        windows=[_case("a_test", "test_new[x]", _SKIP.format("Linux専用")), _case("a_test", "test_windows")],
    )

    assert ci_skipped_tests.main([str(tmp_path)]) == 1

    output = capsys.readouterr().out
    assert "a_test::test_new[x]: ツールが無い" in output
    assert "pytest-linux" in output
    assert "test_windows" not in output


@pytest.mark.parametrize(
    "child", ["", "<failure message='x'/>", '<skipped type="pytest.xfail" message="known"/>'], ids=["passed", "failed", "xfail"]
)
def test_test_that_ran_somewhere_is_accepted(tmp_path: pathlib.Path, child: str) -> None:
    _write(tmp_path, linux=[_case("a_test", "test_it", _SKIP.format("r"))], windows=[_case("a_test", "test_it", child)])

    assert ci_skipped_tests.main([str(tmp_path)]) == 0


@pytest.mark.parametrize("collected", [True, False])
def test_module_skipped_at_collection_needs_a_job_that_collects_it(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], collected: bool
) -> None:
    skip = '<skipped type="pytest.skip" message="collection skipped">("a", 1, "Skipped: 依存が無い")</skipped>'
    _write(
        tmp_path, linux=[_case("", "scripts.a_test", skip)], windows=[_case("scripts.a_test", "test_it")] if collected else []
    )

    assert ci_skipped_tests.main([str(tmp_path)]) == (0 if collected else 1)
    assert ("scripts.a_test: " in capsys.readouterr().out) is not collected


def test_heavy_module_skipped_at_collection_is_excluded(tmp_path: pathlib.Path) -> None:
    skip = '<skipped type="pytest.skip" message="collection skipped">("a", 1, "Skipped: 重い検査")</skipped>'
    _write(tmp_path, linux=[_case("", "x.b_interleaving_test", skip)])

    assert ci_skipped_tests.main([str(tmp_path)]) == 0


def test_exclusion_covers_only_the_named_function(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    module = "pytools._internal.codex_plugin_manifests_proxy_test"
    _write(
        tmp_path,
        linux=[
            _case(module, "test_codex_stdio_inherits_proxy_variables[a]", _SKIP.format("codex")),
            _case(module, "test_added", _SKIP.format("codex")),
            _case("x.b_interleaving_test", "test_heavy", _SKIP.format("重い検査")),
        ],
    )

    assert ci_skipped_tests.main([str(tmp_path)]) == 1

    output = capsys.readouterr().out
    assert f"{module}::test_added" in output
    assert "test_codex_stdio" not in output
    assert "test_heavy" not in output


@pytest.mark.parametrize("skip", [False, True])
def test_browser_shard_requires_every_case(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], skip: bool) -> None:
    path = tmp_path / "browser-e2e-junit.xml"
    cases = _case("browser_test", "test_first") + _case("browser_test", "test_second", _SKIP.format("依存") if skip else "")
    path.write_text(f"<testsuites><testsuite>{cases}</testsuite></testsuites>", encoding="utf-8")

    assert ci_skipped_tests.main(["--browser", str(path)]) == (1 if skip else 0)
    assert ("browser_test::test_second" in capsys.readouterr().out) is skip


def test_missing_job_result_fails(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write(tmp_path)
    (tmp_path / "pytest-windows-junit-1-of-2" / "pytest-windows-junit-1-of-2.xml").unlink()

    assert ci_skipped_tests.main([str(tmp_path)]) == 1
    assert "pytest-windows-junit-" in capsys.readouterr().out
