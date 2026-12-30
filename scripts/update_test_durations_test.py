import json
import sys
from pathlib import Path

import pytest
import update_test_durations


def _inputs(tmp_path: Path, browser_reports: int = 1) -> list[Path]:
    paths: list[Path] = []
    for index, duration in enumerate((0.999, 1.0, 3.0, 1.5, 1.2, 1.1, 1.3, 1.4, 2.0, 4.0, 5.0)[: 8 + browser_reports]):
        job, number, count = ("pytest-toolkit", index + 1, 8) if index < 8 else ("browser-e2e", index - 7, browser_reports)
        path = tmp_path / f"{job}-junit-{number}-of-{count}.xml"
        classname = "pkg.sample_test.Class" if index < 8 else "agent-toolkit.agent_toolkit._atk.serve.browser_settings_test"
        path.write_text(
            f'<testsuites><testsuite><testcase classname="{classname}" '
            f'name="test_value[{index}]" time="{duration}"/></testsuite></testsuites>',
            encoding="utf-8",
        )
        paths.append(path)
    return paths


@pytest.mark.parametrize("browser_reports", [1, 2, 3])
def test_generate_threshold_and_reproducibility(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, browser_reports: int) -> None:
    paths = _inputs(tmp_path, browser_reports)
    output = tmp_path / "durations.json"
    monkeypatch.setattr(sys, "argv", ["update_test_durations", *map(str, paths), "--output", str(output)])
    assert update_test_durations.main() == 0
    first = output.read_bytes()
    expected = {
        "pkg/sample_test.py::Class::test_value[1]": 1.0,
        "pkg/sample_test.py::Class::test_value[2]": 3.0,
        "pkg/sample_test.py::Class::test_value[3]": 1.5,
        "pkg/sample_test.py::Class::test_value[4]": 1.2,
        "pkg/sample_test.py::Class::test_value[5]": 1.1,
        "pkg/sample_test.py::Class::test_value[6]": 1.3,
        "pkg/sample_test.py::Class::test_value[7]": 1.4,
        "agent-toolkit/agent_toolkit/_atk/serve/browser_settings_test.py::test_value[8]": 2.0,
    }
    if browser_reports >= 2:
        expected["agent-toolkit/agent_toolkit/_atk/serve/browser_settings_test.py::test_value[9]"] = 4.0
    if browser_reports == 3:
        expected["agent-toolkit/agent_toolkit/_atk/serve/browser_settings_test.py::test_value[10]"] = 5.0
    assert json.loads(first) == expected
    monkeypatch.setattr(sys, "argv", ["update_test_durations", *map(str, reversed(paths)), "--output", str(output)])
    assert update_test_durations.main() == 0
    assert output.read_bytes() == first


@pytest.mark.parametrize("value", ["-1", "nan", "inf", "bad"])
def test_invalid_duration_rejected(
    tmp_path: Path, value: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    paths = _inputs(tmp_path)
    paths[0].write_text(paths[0].read_text().replace('time="0.999"', f'time="{value}"'))
    monkeypatch.setattr(sys, "argv", ["update_test_durations", *map(str, paths), "--output", str(tmp_path / "out.json")])
    with pytest.raises(SystemExit) as error:
        update_test_durations.main()
    assert error.value.code == 2
    assert "試験所要が不正" in capsys.readouterr().err


@pytest.mark.parametrize(
    "mode",
    [
        "duplicate-path",
        "duplicate-test",
        "missing-shard",
        "extra-shard",
        "xml",
        "empty",
        "failed",
        "identifier",
        "read",
        "save",
    ],
)
def test_invalid_inputs_rejected(
    tmp_path: Path, mode: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    paths = _inputs(tmp_path)
    output = tmp_path / "out.json"
    if mode == "duplicate-path":
        paths[1] = paths[0]
    elif mode == "duplicate-test":
        paths[1].write_bytes(paths[0].read_bytes())
    elif mode == "missing-shard":
        paths.pop(0)
    elif mode == "extra-shard":
        paths.append(tmp_path / "pytest-root-junit-1-of-1.xml")
    elif mode == "read":
        paths[0].unlink()
    elif mode == "save":
        output = tmp_path / "missing" / "out.json"
    else:
        text = {
            "xml": "<",
            "empty": "<testsuites/>",
            "failed": '<testsuite><testcase classname="x_test" name="test_x" time="1"><failure/></testcase></testsuite>',
            "identifier": '<testsuite><testcase classname="invalid" name="test_x" time="1"/></testsuite>',
        }[mode]
        paths[0].write_text(text, encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["update_test_durations", *map(str, paths), "--output", str(output)])
    with pytest.raises(SystemExit) as error:
        update_test_durations.main()
    assert error.value.code == 2
    message = capsys.readouterr().err
    causes = {
        "duplicate-path": "重複なし",
        "duplicate-test": "重複",
        "missing-shard": "全分割のJUnitを重複なし",
        "extra-shard": "toolkitとブラウザーE2Eの全分割",
        "xml": "XMLが不正",
        "empty": "試験がありません",
        "failed": "未成功",
        "identifier": "識別子が不正",
        "read": "読み取れません",
        "save": "保存できません",
    }
    assert causes[mode] in message


def test_file_record_separates_windows_and_requires_every_shard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    paths = _inputs(tmp_path)
    root = tmp_path / "pytest-root-junit-1-of-1.xml"
    root.write_text('<testsuite><testcase classname="root_test" name="test_x" time="3"/></testsuite>', encoding="utf-8")
    paths.append(root)
    for index, duration in ((1, 7.0), (2, 0.5)):
        path = tmp_path / f"pytest-windows-junit-{index}-of-2.xml"
        path.write_text(
            f'<testsuite><testcase classname="pkg.sample_test" name="test_{index}" time="{duration}"/></testsuite>',
            encoding="utf-8",
        )
        paths.append(path)
    output = tmp_path / "files.json"
    monkeypatch.setattr(sys, "argv", ["update_test_durations", *map(str, paths), "--files-output", str(output)])
    assert update_test_durations.main() == 0
    assert json.loads(output.read_text(encoding="utf-8")) == {
        "linux": {
            "pkg/sample_test.py": 11.5,
            "agent-toolkit/agent_toolkit/_atk/serve/browser_settings_test.py": 2.0,
            "root_test.py": 3.0,
        },
        "windows": {"pkg/sample_test.py": 7.5},
    }
    monkeypatch.setattr(sys, "argv", ["update_test_durations", *map(str, paths[:-1]), "--files-output", str(output)])
    with pytest.raises(SystemExit):
        update_test_durations.main()
    assert "全分割のJUnit" in capsys.readouterr().err
    original = output.read_bytes()
    for job in ("pytest-root", "browser-e2e", "pytest-toolkit", "pytest-windows"):
        remaining = [str(path) for path in paths if not path.name.startswith(job)]
        monkeypatch.setattr(sys, "argv", ["update_test_durations", *remaining, "--files-output", str(output)])
        with pytest.raises(SystemExit) as error:
            update_test_durations.main()
        assert error.value.code == 2
        assert output.read_bytes() == original


def test_long_record_keeps_each_platform_and_requires_every_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    paths: list[Path] = []
    for job, module, seconds in (
        ("pytest-toolkit", "a", 6.0),
        ("pytest-root", "b", 4.9),
        ("browser-e2e", "c", 1.0),
        ("perf-controls", "d", 35.0),
        ("pytest-windows", "a", 30.0),
    ):
        path = tmp_path / f"{job}-junit-1-of-1.xml"
        path.write_text(
            f'<testsuite><testcase classname="{module}_test" name="test_x" time="{seconds}"/></testsuite>', encoding="utf-8"
        )
        paths.append(path)
    output = tmp_path / "long.json"
    monkeypatch.setattr(sys, "argv", ["update_test_durations", *map(str, paths), "--long-output", str(output)])
    assert update_test_durations.main() == 0
    assert json.loads(output.read_text(encoding="utf-8")) == {
        "linux": {"a_test.py::test_x": 6.0, "d_test.py::test_x": 35.0},
        "windows": {"a_test.py::test_x": 30.0},
    }
    monkeypatch.setattr(sys, "argv", ["update_test_durations", *map(str, paths[:-1]), "--long-output", str(output)])
    with pytest.raises(SystemExit):
        update_test_durations.main()
    assert "Windowsを合わせて" in capsys.readouterr().err
