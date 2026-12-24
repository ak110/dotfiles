import json
import os
import pathlib
import subprocess
import sys
from collections.abc import Mapping

import pytest
import yaml
from agent_toolkit._testing import impact_boundary
from agent_toolkit._testing.git_repository import init_repository, run_git

pytest.importorskip("testscope")

pytestmark = pytest.mark.linux_vm

_SCRIPTS = pathlib.Path(__file__).parent
_WORKFLOW = _SCRIPTS.parent / ".github" / "workflows" / "ci.yaml"
_CONFTEST = """import pytest


def pytest_addoption(parser):
    parser.addoption("--test-shard", default=None)


def pytest_collection_modifyitems(config, items):
    value = config.getoption("test_shard")
    if value:
        index, count = map(int, value.split("/"))
        ordered = sorted(item.nodeid for item in items)
        items[:] = [item for item in items if ordered.index(item.nodeid) % count == index - 1]
"""
_TESTS = {
    "cases.py": "CASES = [1]\n",
    "case_test.py": (
        "import pytest\n\nimport cases\n\n\n@pytest.mark.parametrize('n', cases.CASES)\ndef test_case(n):\n    assert n\n"
    ),
    "calc.py": "def add(a, b):\n    return a + b\n",
    "text.py": "def shout(s):\n    return s.upper()\n",
    "calc_test.py": "import calc\n\n\ndef test_add():\n    assert calc.add(1, 2) == 3\n",
    "text_test.py": "import text\n\n\ndef test_shout():\n    assert text.shout('a') == 'A'\n",
    # 環境変数を明示した子のPythonは、testscopeの記録が届かない。  pyfltr: allow-comment
    "spawn_test.py": (
        "import os\nimport subprocess\nimport sys\n\n\ndef test_child():\n"
        "    env = {'PATH': os.environ['PATH'], 'PYTHONPATH': os.path.dirname(__file__)}\n"
        "    code = \"import sys, text; sys.exit(text.shout('a') != 'A')\"\n"
        "    subprocess.run([sys.executable, '-c', code], env=env, check=True)\n"
    ),
    # 試験がshutil.whichを差し替えても、記録は試験を壊さずに子を数える。  pyfltr: allow-comment
    "patched_test.py": (
        "import shutil\nimport subprocess\n\n\ndef test_patched_which(monkeypatch):\n"
        "    monkeypatch.setattr(shutil, 'which', lambda command: command)\n"
        "    subprocess.run(['true'], check=True)\n"
    ),
    # 環境変数を引き継いだ同じ仮想環境のPythonとGitの子は、境界に数えない。  pyfltr: allow-comment
    "traced_test.py": (
        "import subprocess\nimport sys\n\n\ndef test_inherited_child():\n"
        "    subprocess.run([sys.executable, '-c', 'pass'], check=True)\n\n\n"
        "def test_git():\n    subprocess.run(['git', '--version'], check=True, capture_output=True)\n\n\n"
        "def test_inherited_grandchild():\n"
        "    code = \"import subprocess, sys; subprocess.run([sys.executable, '-c', 'pass'], check=True)\"\n"
        "    subprocess.run([sys.executable, '-c', code], check=True)\n"
    ),
}
# 計測を確かめられない子（隔離オプション、spawn）だけが実行するコードと、実行ビットを検査する試験。  pyfltr: allow-comment
_UNCONFIRMED_TESTS = {
    "child_only.py": "def ok():\n    return True\n",
    "isolated_test.py": (
        "import os\nimport subprocess\nimport sys\n\n\ndef test_isolated_child():\n"
        "    code = f'import sys; sys.path.insert(0, {os.path.dirname(os.path.abspath(__file__))!r}); "
        "import child_only; sys.exit(not child_only.ok())'\n"
        "    subprocess.run([sys.executable, '-I', '-S', '-c', code], check=True)\n"
    ),
    # 結果を返した後に止められたspawnの子は、終了時の記録を残さない（Pool.terminateと同じ）。  pyfltr: allow-comment
    "spawned_test.py": (
        "import multiprocessing\nimport time\n\n\ndef _child(results):\n    import child_only\n\n"
        "    results.put(child_only.ok())\n    time.sleep(60)\n\n\n"
        "def test_spawned_child():\n    context = multiprocessing.get_context('spawn')\n    results = context.Queue()\n"
        "    process = context.Process(target=_child, args=(results,))\n    process.start()\n"
        "    try:\n        assert results.get(timeout=30)\n"
        "    finally:\n        process.terminate()\n        process.join(30)\n"
    ),
    # 記録するラッパーと孫が記録の数を埋めても、記録しない子自身のPIDの記録が無ければ境界に残す。  pyfltr: allow-comment
    "wrapped_test.py": (
        "import os\nimport subprocess\nimport sys\n\n"
        "_CHILD = f'import sys; sys.path.insert(0, {os.path.dirname(os.path.abspath(__file__))!r}); import child_only'\n"
        "_WRAPPER = \"import subprocess, sys; subprocess.run([sys.executable, '-c', 'pass'], check=True)\"\n\n\n"
        "def test_unrecorded_environment_beside_wrapper():\n"
        "    env = {key: value for key, value in os.environ.items() if not key.startswith('TESTSCOPE')}\n"
        "    subprocess.run([sys.executable, '-c', _CHILD + '; sys.exit(not child_only.ok())'], env=env, check=True)\n"
        "    subprocess.run([sys.executable, '-c', _WRAPPER], check=True)\n\n\n"
        "def test_killed_child_beside_wrapper():\n"
        "    code = _CHILD + '; import os, signal; print(child_only.ok(), flush=True); '\n"
        "    code += 'os.kill(os.getpid(), signal.SIGKILL)'\n"
        "    killed = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True, check=False)\n"
        "    assert killed.stdout.strip() == 'True'\n"
        "    subprocess.run([sys.executable, '-c', _WRAPPER], check=True)\n"
    ),
    # 記録する子が隔離オプションで起動した孫は、記録を残さない。  pyfltr: allow-comment
    "grandchild_test.py": (
        "import os\nimport subprocess\nimport sys\n\n\ndef test_isolated_grandchild():\n"
        "    code = f'import sys; sys.path.insert(0, {os.path.dirname(os.path.abspath(__file__))!r}); "
        "import child_only; sys.exit(not child_only.ok())'\n"
        '    child = f\'import subprocess, sys; subprocess.run([sys.executable, "-I", "-S", "-c", {code!r}], check=True)\'\n'
        "    subprocess.run([sys.executable, '-c', child], check=True)\n"
    ),
    "tool.sh": "#!/bin/sh\n",
    "mode_test.py": (
        "import os\nimport pathlib\n\n\ndef test_tool_is_executable():\n"
        "    assert os.access(pathlib.Path(__file__).with_name('tool.sh'), os.X_OK)\n"
    ),
}
_UNCONFIRMED_NODES = [
    "isolated_test.py::test_isolated_child",
    "spawned_test.py::test_spawned_child",
    "wrapped_test.py::test_unrecorded_environment_beside_wrapper",
    "wrapped_test.py::test_killed_child_beside_wrapper",
    "grandchild_test.py::test_isolated_grandchild",
]
_FAKE_UV = """#!/bin/sh
[ "$1" = sync ] && exit 0
shift
[ "$1" = --frozen ] && shift
case "$1" in
  python) shift; exec "$PYTHON_UNDER_TEST" "$@" ;;
  pytest) shift; exec "$PYTHON_UNDER_TEST" -m pytest -p no:cacheprovider "$@" ;;
esac
exit 99
"""


def _files(prefix: str = "", extra: dict[str, str] | None = None) -> dict[str, str]:
    scripts = {
        f"scripts/{name}": (_SCRIPTS / name).read_text(encoding="utf-8")
        for name in ("ci_pytest_select.py", "ci_pytest_impact.sh", "golden_paths.py", "check_rejection.py")
    }
    tests = {f"{prefix}{path}": content for path, content in {**_TESTS, **(extra or {})}.items()}
    return {**scripts, **tests, "conftest.py": _CONFTEST, "pytest.ini": "[pytest]\n", "README.md": "# sample\n"}


def _environ() -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if not key.startswith(("PYTEST_", "TESTSCOPE", "DOTFILES_IMPACT"))}
    return {**env, "PYTHONDONTWRITEBYTECODE": "1"}


def _targets(root: pathlib.Path) -> list[str]:
    return sorted(path.name for path in root.glob("*_test.py"))


def _record(root: pathlib.Path, *args: str) -> None:
    subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "agent_toolkit._testing.impact_boundary"]
        + ["--testscope-record", *args, *_targets(root)],
        cwd=root,
        env=_environ(),
        check=True,
        capture_output=True,
    )


def _repository_with_unconfirmed_children(path: pathlib.Path) -> pathlib.Path:
    root = init_repository(path, files=_files(extra=_UNCONFIRMED_TESTS), commit_message="init")
    (root / "tool.sh").chmod(0o755)
    run_git(root, "add", "tool.sh")
    run_git(root, "commit", "-q", "-m", "tool")
    return root


@pytest.fixture(name="recorded")
def _recorded(tmp_path: pathlib.Path) -> pathlib.Path:
    root = init_repository(tmp_path / "repo", files=_files(), commit_message="init")
    _record(root)
    return root


def _forget_module_import(root: pathlib.Path, test_file: str) -> None:
    """試験ファイルのimportを試験へ帰属できなかった記録の形にする。  pyfltr: allow-comment"""
    path = root / ".testscope" / "map.json"
    mapping = json.loads(path.read_text(encoding="utf-8"))
    dropped = {index for index, dep in enumerate(mapping["deps"]) if dep == f"f:{test_file}::<module>"}
    assert dropped
    mapping["tests"] = {node: [i for i in ids if i not in dropped] for node, ids in mapping["tests"].items()}
    path.write_text(json.dumps(mapping), encoding="utf-8")


def _select(root: pathlib.Path, *args: str) -> tuple[int, list[str], str]:
    completed = subprocess.run(
        [sys.executable, "scripts/ci_pytest_select.py", *args, *_targets(root)],
        cwd=root,
        env=_environ(),
        check=False,
        capture_output=True,
        text=True,
    )
    return completed.returncode, completed.stdout.splitlines(), completed.stderr


@pytest.mark.timeout(60)
def test_selects_only_tests_that_ran_the_changed_code(recorded: pathlib.Path) -> None:
    (recorded / "calc.py").write_text("def add(a, b):\n    return b + a\n", encoding="utf-8")
    (recorded / "README.md").write_text("# changed\n", encoding="utf-8")

    exit_code, selected, message = _select(recorded)

    assert (exit_code, selected) == (
        0,
        ["calc_test.py::test_add", "patched_test.py::test_patched_which", "spawn_test.py::test_child"],
    ), message


@pytest.mark.timeout(60)
def test_records_only_tests_that_start_untraced_children(recorded: pathlib.Path) -> None:
    boundary = sorted(impact_boundary.load(recorded) or ())

    assert boundary == ["patched_test.py::test_patched_which", "spawn_test.py::test_child"]


@pytest.mark.timeout(60)
def test_change_run_only_by_an_untraced_child_selects_its_test(recorded: pathlib.Path) -> None:
    """記録の届かない子だけが実行したコードの変更でも、その子を起動した試験を選ぶ。  pyfltr: allow-comment"""
    (recorded / "text.py").write_text("def shout(s):\n    return s.lower()\n", encoding="utf-8")
    mapping = json.loads((recorded / ".testscope" / "map.json").read_text(encoding="utf-8"))
    spawn_deps = {mapping["deps"][i] for i in mapping["tests"]["spawn_test.py::test_child"]}
    assert "f:text.py::shout" not in spawn_deps

    exit_code, selected, message = _select(recorded)

    assert exit_code == 0, message
    assert selected == ["patched_test.py::test_patched_which", "spawn_test.py::test_child", "text_test.py::test_shout"]


@pytest.mark.timeout(60)
def test_new_test_in_recorded_file_is_selected(recorded: pathlib.Path) -> None:
    _forget_module_import(recorded, "text_test.py")
    with (recorded / "text_test.py").open("a", encoding="utf-8") as stream:
        stream.write("\n\ndef test_added():\n    assert False\n")

    exit_code, selected, message = _select(recorded)

    assert exit_code == 0, message
    assert "text_test.py::test_added" in selected


@pytest.mark.timeout(60)
def test_new_parameter_in_unchanged_file_is_selected(recorded: pathlib.Path) -> None:
    (recorded / "cases.py").write_text("CASES = [1, 2]\n", encoding="utf-8")

    exit_code, selected, message = _select(recorded)

    assert exit_code == 0, message
    assert {"case_test.py::test_case[1]", "case_test.py::test_case[2]"} <= set(selected)


@pytest.mark.timeout(60)
def test_shard_selects_its_own_nodes_and_nodes_moved_into_it(tmp_path: pathlib.Path) -> None:
    """分割の選定は自分の分割のnodeだけを出し、他の分割で記録したnodeが移ってきたら選ぶ。  pyfltr: allow-comment"""
    root = init_repository(tmp_path / "repo", files=_files(), commit_message="init")
    _record(root, "--test-shard=1/2")
    recorded = set(json.loads((root / ".testscope" / "map.json").read_text(encoding="utf-8"))["tests"])
    (root / "README.md").write_text("# changed\n", encoding="utf-8")

    own = _select(root, "--test-shard=1/2")
    other = _select(root, "--test-shard=2/2")

    assert own[:2] == (0, ["patched_test.py::test_patched_which"]), own[2]
    assert other[0] == 0, other[2]
    assert other[1] and not set(other[1]) & recorded


@pytest.mark.timeout(60)
def test_documentation_change_selects_only_untraced_children(recorded: pathlib.Path) -> None:
    (recorded / "README.md").write_text("# changed\n", encoding="utf-8")

    assert _select(recorded)[:2] == (0, ["patched_test.py::test_patched_which", "spawn_test.py::test_child"])


_LEDGER = {
    "paths": {
        "calc": {"owners": ["guide/calc.md"], "tests": ["calc_test.py::test_add"]},
        "text": {"owners": ["text.py"], "tests": ["text_test.py"]},
    }
}


def _with_ledger(tmp_path: pathlib.Path, ledger: Mapping[str, object]) -> pathlib.Path:
    extra = {"scripts/golden_paths.json": json.dumps(ledger), "guide/calc.md": "# calc\n"}
    root = init_repository(tmp_path / "repo", files={**_files(), **extra}, commit_message="init")
    _record(root)
    return root


@pytest.mark.timeout(60)
def test_document_owned_by_a_golden_path_selects_that_paths_tests(tmp_path: pathlib.Path) -> None:
    """importの依存では選ばれない文書の変更でも、一覧の持ち主のglobに当たった経路の試験を選ぶ。  pyfltr: allow-comment"""
    root = _with_ledger(tmp_path, _LEDGER)
    (root / "guide" / "calc.md").write_text("# calc changed\n", encoding="utf-8")

    exit_code, selected, message = _select(root)

    assert exit_code == 0, message
    assert "calc_test.py::test_add" in selected and "text_test.py::test_shout" not in selected
    assert "重要経路: calc: 持ち主のファイルの変更（guide/calc.md）" in message


@pytest.mark.timeout(60)
def test_ledger_change_selects_every_golden_path(tmp_path: pathlib.Path) -> None:
    root = _with_ledger(tmp_path, _LEDGER)
    (root / "scripts" / "golden_paths.json").write_text(json.dumps(_LEDGER, indent=1), encoding="utf-8")

    exit_code, selected, message = _select(root)

    assert exit_code == 0, message
    assert {"calc_test.py::test_add", "text_test.py::test_shout"} <= set(selected)


@pytest.mark.timeout(60)
def test_golden_path_whose_test_is_absent_fails_with_its_identifier(tmp_path: pathlib.Path) -> None:
    ledger = {"paths": {"calc": {"owners": ["guide/calc.md"], "tests": ["calc_test.py::test_removed"]}}}
    root = _with_ledger(tmp_path, ledger)
    (root / "guide" / "calc.md").write_text("# calc changed\n", encoding="utf-8")

    exit_code, _, message = _select(root)

    assert exit_code == 1
    assert "経路calcの試験calc_test.py::test_removedを収集できない" in message and "直し方" in message


@pytest.mark.timeout(60)
def test_unchanged_tree_selects_nothing(recorded: pathlib.Path) -> None:
    assert _select(recorded)[:2] == (0, [])


@pytest.mark.timeout(60)
@pytest.mark.parametrize(
    "relative", [".pyfltr-comment-baseline.json", "agent-toolkit/agent_toolkit/_testing/test_durations.json"]
)
def test_generated_files_that_no_test_reads_do_not_request_a_full_run(recorded: pathlib.Path, relative: str) -> None:
    path = recorded / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}\n", encoding="utf-8")

    exit_code, selected, message = _select(recorded)

    assert (exit_code, selected) == (0, ["patched_test.py::test_patched_which", "spawn_test.py::test_child"]), message


@pytest.mark.timeout(60)
@pytest.mark.parametrize(
    ("relative", "content"),
    [
        ("conftest.py", "import pytest\n"),
        (".gitignore", "*.tmp\n"),
        ("pytest.ini", "[pytest]\naddopts = -q\n"),
        ("settings.toml", "key = 1\n"),
    ],
)
def test_change_that_cannot_be_scoped_requests_a_full_run(recorded: pathlib.Path, relative: str, content: str) -> None:
    (recorded / relative).write_text(content, encoding="utf-8")

    exit_code, selected, message = _select(recorded)

    assert (exit_code, selected) == (3, []), message
    assert "全件を実行する" in message


@pytest.mark.timeout(60)
def test_serve_static_js_change_selects_boundary_and_assets_tests_without_full_run(tmp_path: pathlib.Path) -> None:
    extra = {
        "agent-toolkit/agent_toolkit/_atk/serve/assets.py": "SCRIPTS = {'app.js': 'v1'}\n",
        "agent-toolkit/agent_toolkit/_atk/serve/static/app.js": "export const version = 1;\n",
        "assets_dep_test.py": (
            "import importlib.util\n"
            "import pathlib\n\n\n"
            "def test_reads_assets():\n"
            "    path = pathlib.Path('agent-toolkit/agent_toolkit/_atk/serve/assets.py')\n"
            "    spec = importlib.util.spec_from_file_location('serve_assets', path)\n"
            "    assert spec is not None and spec.loader is not None\n"
            "    module = importlib.util.module_from_spec(spec)\n"
            "    spec.loader.exec_module(module)\n"
            "    assert module.SCRIPTS['app.js'] == 'v1'\n"
        ),
    }
    root = init_repository(tmp_path / "repo", files=_files(extra=extra), commit_message="init")
    _record(root)
    (root / "agent-toolkit/agent_toolkit/_atk/serve/static/app.js").write_text("export const version = 2;\n", encoding="utf-8")

    exit_code, selected, message = _select(root)

    assert exit_code == 0, message
    assert {"patched_test.py::test_patched_which", "spawn_test.py::test_child", "assets_dep_test.py::test_reads_assets"} <= set(
        selected
    )
    assert "calc_test.py::test_add" not in selected


@pytest.mark.timeout(60)
@pytest.mark.parametrize("record", ["map", "boundary", "modes"])
def test_missing_record_requests_a_full_run(recorded: pathlib.Path, record: str) -> None:
    (recorded / ".testscope" / f"{record}.json").unlink()

    assert _select(recorded)[:2] == (3, [])


@pytest.mark.timeout(60)
def test_boundary_of_another_record_version_requests_a_full_run(recorded: pathlib.Path) -> None:
    """子孫をたどらない旧方式の境界の記録（試験の配列）が復元されたら、全件の記録に戻す。  pyfltr: allow-comment"""
    (recorded / ".testscope" / "boundary.json").write_text(json.dumps(["spawn_test.py::test_child"]), encoding="utf-8")

    assert _select(recorded)[:2] == (3, [])


def _run_ci_step(
    root: pathlib.Path, tmp_path: pathlib.Path, job: str, shard: str, *, record: bool = False
) -> subprocess.CompletedProcess[str]:
    jobs = yaml.safe_load(_WORKFLOW.read_text(encoding="utf-8"))["jobs"]
    step = next(step for step in jobs[job]["steps"] if step.get("id") == "pytest")
    bin_directory = tmp_path / "bin"
    bin_directory.mkdir(exist_ok=True)
    (bin_directory / "uv").write_text(_FAKE_UV, encoding="utf-8")
    (bin_directory / "uv").chmod(0o755)
    runner = tmp_path / "runner"
    runner.mkdir(exist_ok=True)
    (runner / "output").write_text("", encoding="utf-8")
    env = {
        **_environ(),
        "PATH": f"{bin_directory}{os.pathsep}{os.environ['PATH']}",
        "PYTHON_UNDER_TEST": sys.executable,
        "RUNNER_TEMP": str(runner),
        "GITHUB_OUTPUT": str(runner / "output"),
        "TEST_SHARD": shard,
        "PYTEST_IMPACT": str(not record).lower(),
        "PYTEST_RECORD": str(record).lower(),
    }
    return subprocess.run(["bash", "-c", step["run"]], cwd=root, env=env, check=False, capture_output=True, text=True)


@pytest.mark.timeout(240)
@pytest.mark.parametrize(
    ("job", "prefix", "shards"), [("pytest-root", "", ["1/2", "2/2"]), ("pytest-toolkit", "agent-toolkit/", ["1/2", "2/2"])]
)
@pytest.mark.parametrize("failing", [True, False])
def test_ci_step_records_then_fails_when_a_test_added_to_a_recorded_file_fails(
    tmp_path: pathlib.Path, job: str, prefix: str, shards: list[str], failing: bool
) -> None:
    """CIのstepが分割ごとに記録を作り、次のpushで既存ファイルへ足した試験をどれかの分割で実行する。  pyfltr: allow-comment"""
    target = f"{prefix}text_test.py"
    runs: list[subprocess.CompletedProcess[str]] = []
    for index, shard in enumerate(shards):
        work = tmp_path / f"shard-{index}"
        root = init_repository(work / "repo", files=_files(prefix), commit_message="init")
        recording = _run_ci_step(root, work, job, shard)
        assert recording.returncode == 0, recording.stdout + recording.stderr
        assert "impact_record=true" not in (work / "runner" / "output").read_text(encoding="utf-8")
        assert (root / ".testscope" / "map.json").is_file()
        assert (root / ".testscope" / "boundary.json").is_file()
        assert (root / ".testscope" / "modes.json").is_file()
        with (root / target).open("a", encoding="utf-8") as stream:
            stream.write(f"\n\ndef test_added():\n    assert {not failing}\n")
        runs.append(_run_ci_step(root, work, job, shard))

    ran = [run for run in runs if f"{target}::test_added" in run.stdout]
    assert len(ran) == 1, [run.stdout + run.stderr for run in runs]
    assert (ran[0].returncode != 0) is failing, ran[0].stdout
    assert all(run.returncode == 0 for run in runs if run is not ran[0]), [run.stdout for run in runs]


@pytest.mark.timeout(120)
@pytest.mark.parametrize(("job", "prefix"), [("pytest-root", ""), ("pytest-toolkit", "agent-toolkit/")])
def test_ci_step_on_develop_records_every_test_even_with_a_previous_record(
    tmp_path: pathlib.Path, job: str, prefix: str
) -> None:
    """developのpushのstepは前の記録があっても選定せずに全件を記録し、成果物の保存だけを求める。  pyfltr: allow-comment"""
    root = init_repository(tmp_path / "repo", files=_files(prefix), commit_message="init")
    first = _run_ci_step(root, tmp_path, job, "1/1")
    assert first.returncode == 0, first.stdout + first.stderr
    output = tmp_path / "runner" / "output"
    output.write_text("", encoding="utf-8")

    recording = _run_ci_step(root, tmp_path, job, "1/1", record=True)

    assert recording.returncode == 0, recording.stdout + recording.stderr
    assert "影響選択" not in recording.stderr
    assert f"{prefix}calc_test.py::test_add PASSED" in recording.stdout
    values = output.read_text(encoding="utf-8")
    assert "impact_record=true" in values
    assert json.loads((root / ".testscope" / "map.json").read_text(encoding="utf-8"))["tests"]


@pytest.mark.timeout(60)
def test_records_children_whose_measurement_is_not_confirmed(tmp_path: pathlib.Path) -> None:
    """記録を残さなかった子（隔離オプション、spawn、ラッパーと孫の隣の子）の試験を境界に残す。  pyfltr: allow-comment"""
    root = _repository_with_unconfirmed_children(tmp_path / "repo")
    _record(root)

    boundary = impact_boundary.load(root) or set()

    assert set(_UNCONFIRMED_NODES) <= boundary
    assert not {"traced_test.py::test_inherited_child", "traced_test.py::test_inherited_grandchild"} & boundary


@pytest.mark.timeout(240)
@pytest.mark.parametrize(
    ("change", "failed"),
    [
        ("child", _UNCONFIRMED_NODES),
        ("mode", ["mode_test.py::test_tool_is_executable"]),
    ],
)
def test_ci_step_fails_when_a_change_reaches_only_what_the_record_cannot_see(
    tmp_path: pathlib.Path, change: str, failed: list[str]
) -> None:
    """計測を確かめられない子だけが実行するコードの変更と、実行ビットだけの変更でCIが失敗する。  pyfltr: allow-comment"""
    root = _repository_with_unconfirmed_children(tmp_path / "repo")
    recording = _run_ci_step(root, tmp_path, "pytest-root", "1/1")
    assert recording.returncode == 0, recording.stdout + recording.stderr
    if change == "child":
        (root / "child_only.py").write_text("def ok():\n    return False\n", encoding="utf-8")
    else:
        (root / "tool.sh").chmod(0o644)
        run_git(root, "add", "tool.sh")
        run_git(root, "commit", "-q", "-m", "drop the executable bit")

    run = _run_ci_step(root, tmp_path, "pytest-root", "1/1")

    assert run.returncode != 0, run.stdout + run.stderr
    assert all(f"{node} FAILED" in run.stdout for node in failed), run.stdout + run.stderr


@pytest.mark.timeout(120)
def test_ci_step_fails_when_a_selected_golden_path_test_is_skipped(tmp_path: pathlib.Path) -> None:
    """CIのstepは、持ち主の変更で選んだ経路の試験がskipされたら、経路の識別子を示して失敗する。  pyfltr: allow-comment"""
    ledger = {"paths": {"calc": {"owners": ["guide/calc.md"], "tests": ["calc_test.py::test_add"]}}}
    extra = {"scripts/golden_paths.json": json.dumps(ledger), "guide/calc.md": "# calc\n"}
    root = init_repository(tmp_path / "repo", files={**_files(), **extra}, commit_message="init")
    recording = _run_ci_step(root, tmp_path, "pytest-root", "1/1")
    assert recording.returncode == 0, recording.stdout + recording.stderr
    (root / "guide" / "calc.md").write_text("# calc changed\n", encoding="utf-8")
    (root / "calc_test.py").write_text(
        "import pytest\n\nimport calc\n\n\n@pytest.mark.skip(reason='一時的に外す')\n"
        "def test_add():\n    assert calc.add(1, 2) == 3\n",
        encoding="utf-8",
    )

    run = _run_ci_step(root, tmp_path, "pytest-root", "1/1")

    assert run.returncode != 0, run.stdout + run.stderr
    assert "経路calcの試験calc_test.py::test_addがskipされた" in run.stderr
