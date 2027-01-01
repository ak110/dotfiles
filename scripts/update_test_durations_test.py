import json
import sys
from pathlib import Path

import pytest
import update_test_durations


def _inputs(tmp_path: Path, browser_reports: int = 1, *, name: str = "run", scale: float = 1.0) -> list[Path]:
    tmp_path = tmp_path / name
    tmp_path.mkdir()
    paths: list[Path] = []
    for index, duration in enumerate((0.999, 1.0, 3.0, 1.5, 1.2, 1.1, 1.3, 1.4, 2.0, 4.0, 5.0)[: 8 + browser_reports]):
        job, number, count = ("pytest-linux", index + 1, 9) if index < 8 else ("browser-e2e", index - 7, browser_reports)
        path = tmp_path / f"{job}-junit-{number}-of-{count}.xml"
        classname = (
            "agent-toolkit.pkg.sample_test.Class"
            if index < 8
            else "agent-toolkit.agent_toolkit._atk.serve.browser_settings_test"
        )
        path.write_text(
            f'<testsuites><testsuite><testcase classname="{classname}" '
            f'name="test_value[{index}]" time="{duration * scale}"/></testsuite></testsuites>',
            encoding="utf-8",
        )
        paths.append(path)
    for job, number, count, module, seconds in (
        ("pytest-linux", 9, 9, "root_test", 5.9),
        ("perf-controls", 1, 1, "perf_test", 35.0),
        ("pytest-windows", 1, 2, "pkg.sample_test", 7.0),
        ("pytest-windows", 2, 2, "pkg.sample_test", 0.5),
    ):
        path = tmp_path / f"{job}-junit-{number}-of-{count}.xml"
        path.write_text(
            f'<testsuite><testcase classname="{module}" name="test_{number}" time="{seconds * scale}"/></testsuite>',
            encoding="utf-8",
        )
        paths.append(path)
    return paths


@pytest.mark.parametrize("browser_reports", [1, 2, 3])
def test_generate_threshold_and_reproducibility(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, browser_reports: int) -> None:
    runs = [str(_inputs(tmp_path, browser_reports, name=f"run{scale}", scale=scale)[0].parent) for scale in (1.0, 1.5, 0.7)]
    output = tmp_path / "durations.json"
    monkeypatch.setattr(sys, "argv", ["update_test_durations", *runs, "--output", str(output)])
    assert update_test_durations.main() == 0
    first = output.read_bytes()
    expected = {
        "agent-toolkit/pkg/sample_test.py::Class::test_value[1]": 1.0,
        "agent-toolkit/pkg/sample_test.py::Class::test_value[2]": 3.0,
        "agent-toolkit/pkg/sample_test.py::Class::test_value[3]": 1.5,
        "agent-toolkit/pkg/sample_test.py::Class::test_value[4]": 1.2,
        "agent-toolkit/pkg/sample_test.py::Class::test_value[5]": 1.1,
        "agent-toolkit/pkg/sample_test.py::Class::test_value[6]": 1.3,
        "agent-toolkit/pkg/sample_test.py::Class::test_value[7]": 1.4,
        "agent-toolkit/agent_toolkit/_atk/serve/browser_settings_test.py::test_value[8]": 2.0,
    }
    if browser_reports >= 2:
        expected["agent-toolkit/agent_toolkit/_atk/serve/browser_settings_test.py::test_value[9]"] = 4.0
    if browser_reports == 3:
        expected["agent-toolkit/agent_toolkit/_atk/serve/browser_settings_test.py::test_value[10]"] = 5.0
    assert json.loads(first) == {
        "short": expected,
        "linux_extra": {"root_test.py::test_9": 5.9, "perf_test.py::test_1": 35.0},
        "windows": {"pkg/sample_test.py::test_1": 7.0},
        "linux_files": {
            "agent-toolkit/pkg/sample_test.py": 11.5,
            "agent-toolkit/agent_toolkit/_atk/serve/browser_settings_test.py": (2.0, 6.0, 11.0)[browser_reports - 1],
            "root_test.py": 5.9,
        },
        "windows_files": {"pkg/sample_test.py": 7.5},
    }
    monkeypatch.setattr(sys, "argv", ["update_test_durations", *reversed(runs), "--output", str(output)])
    assert update_test_durations.main() == 0
    assert output.read_bytes() == first


@pytest.mark.parametrize("value", ["-1", "nan", "inf", "bad"])
def test_invalid_duration_rejected(
    tmp_path: Path, value: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    paths = _inputs(tmp_path)
    paths[0].write_text(paths[0].read_text().replace('time="0.999"', f'time="{value}"'))
    monkeypatch.setattr(sys, "argv", ["update_test_durations", str(paths[0].parent), "--output", str(tmp_path / "out.json")])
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
        "missing-job",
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
        (paths[0].parent / "again").mkdir()
        (paths[0].parent / "again" / paths[0].name).write_bytes(paths[0].read_bytes())
    elif mode == "duplicate-test":
        paths[1].write_bytes(paths[0].read_bytes())
    elif mode == "missing-shard":
        paths[0].unlink()
    elif mode == "missing-job":
        paths[-3].unlink()
    elif mode == "read":
        paths[0].unlink()
        paths[0].mkdir()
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
    monkeypatch.setattr(sys, "argv", ["update_test_durations", str(paths[0].parent), "--output", str(output)])
    with pytest.raises(SystemExit) as error:
        update_test_durations.main()
    assert error.value.code == 2
    message = capsys.readouterr().err
    causes = {
        "duplicate-path": "重複なし",
        "duplicate-test": "重複",
        "missing-shard": "全分割のJUnitを重複なし",
        "missing-job": "Windowsを合わせて",
        "xml": "XMLが不正",
        "empty": "試験がありません",
        "failed": "未成功",
        "identifier": "識別子が不正",
        "read": "読み取れません",
        "save": "保存できません",
    }
    assert causes[mode] in message


@pytest.mark.parametrize("job", ["pytest-linux", "browser-e2e", "perf-controls", "pytest-windows"])
def test_missing_job_keeps_previous_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, job: str) -> None:
    for path in _inputs(tmp_path):
        if path.name.startswith(job):
            path.unlink()
    output = tmp_path / "out.json"
    output.write_bytes(b"{}")
    monkeypatch.setattr(sys, "argv", ["update_test_durations", str(tmp_path / "run"), "--output", str(output)])
    with pytest.raises(SystemExit) as error:
        update_test_durations.main()
    assert error.value.code == 2
    assert output.read_bytes() == b"{}"
