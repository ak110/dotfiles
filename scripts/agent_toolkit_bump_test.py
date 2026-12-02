import json
import os
import pathlib
import shutil
import subprocess
import sys
from collections.abc import Callable
from contextlib import ExitStack
from typing import Never

import agent_toolkit_bump as bump
import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "agent-toolkit"))
# pylint: disable=wrong-import-position,import-error
from agent_toolkit._plan import structure as _plan_format  # noqa: E402
from agent_toolkit._testing.git_repository import git_output, init_repository  # noqa: E402

from pytools._internal import antigravity_plugin, codex_plugin_manifests

# pylint: enable=wrong-import-position,import-error


class TestParseVersion:
    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("0.40.1", (0, 40, 1)),
            ("1.0.0", (1, 0, 0)),
            ("12.34.567", (12, 34, 567)),
        ],
    )
    def test_parse_valid(self, text: str, expected: tuple[int, int, int]) -> None:
        assert bump.parse_version(text) == expected

    @pytest.mark.parametrize(
        "text",
        [
            "",
            "0.40",
            "0.40.1.2",
            "0.40.x",
            "v0.40.1",
            "0.-1.0",
        ],
    )
    def test_parse_invalid(self, text: str) -> None:
        with pytest.raises(ValueError):
            bump.parse_version(text)

    def test_format_roundtrip(self) -> None:
        assert bump.format_version(bump.parse_version("0.40.1")) == "0.40.1"


class TestComputeNewVersion:
    @pytest.mark.parametrize(
        ("current", "kind", "expected"),
        [
            ("0.40.1", "patch", "0.40.2"),
            ("0.40.1", "minor", "0.41.0"),
            ("0.40.1", "major", "1.0.0"),
            ("0.0.0", "patch", "0.0.1"),
            ("1.2.3", "minor", "1.3.0"),
            ("1.2.3", "major", "2.0.0"),
        ],
    )
    def test_bump(self, current: str, kind: bump.BumpKind, expected: str) -> None:
        assert bump.compute_new_version(current, kind) == expected


class TestInferBumpKind:
    @pytest.mark.parametrize(
        ("base", "current", "expected"),
        [
            ("0.40.1", "0.40.1", None),
            ("0.40.1", "0.40.2", "patch"),
            ("0.40.1", "0.40.5", "patch"),
            ("0.40.1", "0.41.0", "minor"),
            ("0.40.1", "0.42.0", "minor"),
            ("0.40.1", "1.0.0", "major"),
            ("1.2.3", "2.0.0", "major"),
        ],
    )
    def test_valid(self, base: str, current: str, expected: bump.BumpKind | None) -> None:
        assert bump.infer_bump_kind(base, current) == expected

    @pytest.mark.parametrize(
        ("base", "current"),
        [
            ("0.40.1", "0.41.1"),
            ("0.40.1", "1.0.1"),
            ("0.40.1", "1.1.0"),
            ("0.40.2", "0.40.1"),
            ("0.40.0", "0.39.9"),
        ],
    )
    def test_invalid(self, base: str, current: str) -> None:
        with pytest.raises(ValueError):
            bump.infer_bump_kind(base, current)


@pytest.mark.parametrize(
    ("current", "requested", "expected"),
    [
        ("0.40.1", "patch", "0.40.2"),
        ("0.40.2", "patch", None),
        ("0.40.2", "minor", "0.41.0"),
        ("0.41.0", "patch", None),
        ("0.41.0", "major", "1.0.0"),
        ("1.0.0", "minor", None),
    ],
)
def test_main_upgrades_bump_without_downgrade(
    monkeypatch: pytest.MonkeyPatch,
    current: str,
    requested: str,
    expected: str | None,
) -> None:
    written: list[str] = []

    def _update(_target: bump.PluginTarget, new_version: str) -> bool:
        written.append(new_version)
        return True

    monkeypatch.setattr(bump, "_read_current_version", lambda _target: current)
    monkeypatch.setattr(bump, "resolve_base_version", lambda _target: ("0.40.1", "@{u}"))
    monkeypatch.setattr(bump, "_update_manifests", _update)

    assert bump.main([requested]) == 0
    assert written == ([] if expected is None else [expected])


def _make_repo(root: pathlib.Path) -> dict[str, pathlib.Path]:
    manifests: dict[str, pathlib.Path] = {}
    entries = []
    sources = bump.plugin_targets()
    for name, version in (("agent-basics", "1.6.0"), ("agent-toolkit", "2.231.0")):
        manifest = root / name / ".claude-plugin" / "plugin.json"
        manifest.parent.mkdir(parents=True)
        data = json.loads(sources[name].manifest.read_text(encoding="utf-8"))
        manifest.write_text(json.dumps({**data, "version": version}) + "\n", encoding="utf-8")
        manifests[name] = manifest
        entries.append({"name": name, "source": f"./{name}", "version": version, "description": data["description"]})
        for filename in ("README.md", "LICENSE"):
            (root / name / filename).write_text(f"{name}\n", encoding="utf-8")
    toolkit_source = sources["agent-toolkit"].manifest.parent.parent
    shutil.copyfile(toolkit_source / ".mcp.json", root / codex_plugin_manifests.MCP_SOURCE)
    hooks = root / "agent-toolkit" / "hooks"
    hooks.mkdir()
    for filename in ("hooks.json", "hooks.codex.json"):
        shutil.copyfile(toolkit_source / "hooks" / filename, hooks / filename)
    marketplace = root / ".claude-plugin" / "marketplace.json"
    marketplace.parent.mkdir(parents=True)
    marketplace.write_text(json.dumps({"name": "test-marketplace", "plugins": entries}) + "\n", encoding="utf-8")
    return manifests


def _versions(root: pathlib.Path, manifests: dict[str, pathlib.Path]) -> dict[str, tuple[str, str]]:
    marketplace = json.loads((root / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8"))
    listed = {entry["name"]: entry["version"] for entry in marketplace["plugins"]}
    return {name: (json.loads(path.read_text(encoding="utf-8"))["version"], listed[name]) for name, path in manifests.items()}


class TestPluginSelection:
    @pytest.fixture(name="repo")
    def _repo(self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, pathlib.Path]:
        manifests = _make_repo(tmp_path)
        monkeypatch.setattr(bump, "_REPO_ROOT", tmp_path)
        monkeypatch.setattr(bump, "_MARKETPLACE_MANIFEST", tmp_path / ".claude-plugin" / "marketplace.json")

        def _base(target: bump.PluginTarget) -> tuple[str, str]:

            return json.loads(target.manifest.read_text(encoding="utf-8"))["version"], "@{u}"

        monkeypatch.setattr(bump, "resolve_base_version", _base)
        return manifests

    @pytest.mark.parametrize("has_projection", [False, True], ids=["fresh", "existing"])
    @pytest.mark.parametrize(
        ("name", "new_version", "other"),
        [
            ("agent-basics", "1.6.1", "agent-toolkit"),
            ("agent-toolkit", "2.231.1", "agent-basics"),
        ],
    )
    def test_bump_updates_only_selected_plugin_and_preserves_existing_differences(
        self,
        tmp_path: pathlib.Path,
        repo: dict[str, pathlib.Path],
        name: str,
        new_version: str,
        other: str,
        has_projection: bool,
    ) -> None:
        init_repository(tmp_path, commit_message="initial")
        codex_plugin_manifests.sync(tmp_path)
        (tmp_path / name / ".codex-plugin" / "plugin.json").chmod(0o644)
        codex_plugin_manifests.sync(tmp_path)
        projection = tmp_path / codex_plugin_manifests.CODEX_PLUGIN_ROOT_TARGET
        if not has_projection:
            shutil.rmtree(projection)
        untouched = tmp_path / other / ".codex-plugin" / "plugin.json"
        untouched.write_bytes(untouched.read_bytes() + b"\n")
        previous = untouched.read_bytes()

        assert bump.main(["--plugin", name, "patch"]) == 0

        assert _versions(tmp_path, repo)[name] == (new_version, new_version)
        assert previous == untouched.read_bytes()
        for path in ("plugin.json", ".codex-plugin/plugin.json"):
            selected = tmp_path / name / path
            assert json.loads(selected.read_text(encoding="utf-8"))["version"] == new_version
        assert projection.is_dir()
        assert not git_output(tmp_path, "diff", "--cached", "--name-only")
        assert codex_plugin_manifests.check_diagnostics(tmp_path) == (f"{untouched.relative_to(tmp_path)}: 内容差",)

    @pytest.mark.parametrize("name", antigravity_plugin.PLUGIN_NAMES)
    @pytest.mark.parametrize("has_projection", [False, True], ids=["fresh", "existing"])
    def test_bump_updates_antigravity_without_rewriting_other_plugin(
        self, tmp_path: pathlib.Path, repo: dict[str, pathlib.Path], name: str, has_projection: bool
    ) -> None:
        init_repository(tmp_path, commit_message="initial")
        codex_plugin_manifests.sync(tmp_path)
        other = next(plugin for plugin in antigravity_plugin.PLUGIN_NAMES if plugin != name)
        untouched = tmp_path / antigravity_plugin.plugin_directory(other) / "plugin.json"
        original = b""
        if has_projection:
            for plugin in antigravity_plugin.PLUGIN_NAMES:
                antigravity_plugin.sync(tmp_path, plugin)
            original = untouched.read_bytes() + b"\n"
            untouched.write_bytes(original)

        assert bump.main(["--plugin", name, "patch"]) == 0

        assert not antigravity_plugin.check_diagnostics(tmp_path, name)
        selected = tmp_path / antigravity_plugin.plugin_directory(name)
        for relative in ("plugin.json", ".claude-plugin/plugin.json"):
            assert json.loads((selected / relative).read_bytes())["version"] == _versions(tmp_path, repo)[name][0]
        if has_projection:
            assert untouched.read_bytes() == original
        else:
            assert not antigravity_plugin.check_diagnostics(tmp_path, other)

    def test_omitted_plugin_updates_agent_toolkit(self, tmp_path: pathlib.Path, repo: dict[str, pathlib.Path]) -> None:
        init_repository(tmp_path, commit_message="initial")
        assert bump.main(["patch"]) == 0
        assert _versions(tmp_path, repo) == {
            "agent-basics": ("1.6.0", "1.6.0"),
            "agent-toolkit": ("2.231.1", "2.231.1"),
        }

    @pytest.mark.parametrize("kind", [[], ["patch"]])
    def test_status_and_sufficient_existing_bump_skip_generation(
        self, tmp_path: pathlib.Path, repo: dict[str, pathlib.Path], monkeypatch: pytest.MonkeyPatch, kind: list[str]
    ) -> None:
        def unexpected_render() -> Never:
            pytest.fail("採番しない操作が生成器を呼んだ")

        monkeypatch.setattr(bump, "resolve_base_version", lambda _target: ("1.5.0", "@{u}"))
        monkeypatch.setattr(bump, "_render_manifests", unexpected_render)
        before = _versions(tmp_path, repo)
        assert bump.main(["--plugin", "agent-basics", *kind]) == 0
        assert _versions(tmp_path, repo) == before

    @pytest.mark.parametrize("name", antigravity_plugin.PLUGIN_NAMES)
    @pytest.mark.parametrize("failure_kind", ["codex", "agy"])
    @pytest.mark.parametrize("dirty", [False, True], ids=["clean", "other-diff"])
    def test_failed_write_reports_recovery_without_another_bump(
        self,
        tmp_path: pathlib.Path,
        repo: dict[str, pathlib.Path],
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        name: str,
        failure_kind: str,
        dirty: bool,
    ) -> None:
        init_repository(tmp_path, commit_message="initial")
        codex_plugin_manifests.sync(tmp_path)
        for plugin in antigravity_plugin.PLUGIN_NAMES:
            antigravity_plugin.sync(tmp_path, plugin)
        other = next(plugin for plugin in antigravity_plugin.PLUGIN_NAMES if plugin != name)
        untouched_codex = tmp_path / other / ".codex-plugin/plugin.json"
        untouched_agy = tmp_path / antigravity_plugin.plugin_directory(other) / "plugin.json"
        untouched = (untouched_codex, untouched_agy)
        if dirty:
            for path in untouched:
                path.write_bytes(path.read_bytes() + b"\n")
        previous = [(path.read_bytes(), path.stat().st_mtime_ns) for path in untouched]
        codex_diagnostics = codex_plugin_manifests.check_diagnostics(tmp_path)
        agy_diagnostics = antigravity_plugin.check_diagnostics(tmp_path, other)
        assert bool(codex_diagnostics) == dirty
        assert bool(agy_diagnostics) == dirty

        if failure_kind == "codex":
            projection = codex_plugin_manifests.CODEX_PLUGIN_ROOT_TARGET if name == "agent-toolkit" else pathlib.Path(name)
            relative = projection / ".codex-plugin" / "plugin.json"
        else:
            relative = pathlib.Path(antigravity_plugin.plugin_directory(name)) / "plugin.json"
        derived = tmp_path / relative
        original_content = derived.read_bytes()
        original_mode = derived.stat().st_mode
        derived.unlink()
        derived.mkdir()

        baseline = _versions(tmp_path, repo)[name][0]
        latest = bump.compute_new_version(baseline, "patch")
        monkeypatch.setattr(bump, "resolve_base_version", lambda _target: (baseline, "@{u}"))
        assert bump.main(["--plugin", name, "patch"]) == 1
        failure = capsys.readouterr()
        assert not failure.out
        assert _versions(tmp_path, repo)[name] == (baseline, baseline)
        assert "同じ採番を再実行" in failure.err

        derived.rmdir()
        derived.write_bytes(original_content)
        derived.chmod(original_mode)
        assert codex_plugin_manifests.check_diagnostics(tmp_path) == codex_diagnostics
        assert not antigravity_plugin.check_diagnostics(tmp_path, name)
        assert bump.main(["--plugin", name, "patch"]) == 0
        capsys.readouterr()
        assert codex_plugin_manifests.check_diagnostics(tmp_path) == codex_diagnostics
        assert not antigravity_plugin.check_diagnostics(tmp_path, name)
        assert antigravity_plugin.check_diagnostics(tmp_path, other) == agy_diagnostics
        assert [(path.read_bytes(), path.stat().st_mtime_ns) for path in untouched] == previous
        assert not git_output(tmp_path, "diff", "--cached", "--name-only")
        assert bump.main(["--plugin", name, "patch"]) == 0
        assert "何もしない" in capsys.readouterr().out
        assert _versions(tmp_path, repo)[name] == (latest, latest)

    @pytest.mark.parametrize("name", antigravity_plugin.PLUGIN_NAMES)
    def test_failure_in_initial_projection_can_be_retried(
        self,
        tmp_path: pathlib.Path,
        repo: dict[str, pathlib.Path],
        monkeypatch: pytest.MonkeyPatch,
        name: str,
    ) -> None:
        init_repository(tmp_path, commit_message="initial")
        codex_plugin_manifests.sync(tmp_path)
        shutil.rmtree(tmp_path / codex_plugin_manifests.CODEX_PLUGIN_ROOT_TARGET)
        before = _versions(tmp_path, repo)
        blocked = tmp_path / antigravity_plugin.plugin_directory(name) / "plugin.json"
        write = bump.common.atomic_write_bytes

        with monkeypatch.context() as fault:

            def fail_in_projection(path: pathlib.Path, content: bytes, *, mode: int | None = None) -> bool:
                return path != blocked and write(path, content, mode=mode)

            fault.setattr(bump.common, "atomic_write_bytes", fail_in_projection)
            assert bump.main(["--plugin", name, "patch"]) == 1

        assert _versions(tmp_path, repo) == before
        assert not (tmp_path / codex_plugin_manifests.CODEX_PLUGIN_ROOT_TARGET).exists()
        assert all(
            not (tmp_path / antigravity_plugin.plugin_directory(plugin)).exists() for plugin in antigravity_plugin.PLUGIN_NAMES
        )
        assert bump.main(["--plugin", name, "patch"]) == 0
        assert codex_plugin_manifests.check(tmp_path)
        assert all(not antigravity_plugin.check_diagnostics(tmp_path, plugin) for plugin in antigravity_plugin.PLUGIN_NAMES)

    def test_unknown_plugin_is_rejected_with_accepted_names(
        self, tmp_path: pathlib.Path, repo: dict[str, pathlib.Path], capsys: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(SystemExit) as raised:
            bump.main(["--plugin", "unknown", "patch"])
        assert raised.value.code != 0
        err = capsys.readouterr().err
        assert "unknown" in err
        assert "agent-basics" in err and "agent-toolkit" in err
        assert _versions(tmp_path, repo) == {
            "agent-basics": ("1.6.0", "1.6.0"),
            "agent-toolkit": ("2.231.0", "2.231.0"),
        }

    @pytest.mark.skipif(os.name == "nt", reason="Gitの実行ビットを扱う")
    @pytest.mark.parametrize("name", antigravity_plugin.PLUGIN_NAMES)
    @pytest.mark.parametrize("change_source", [True, False], ids=["source-mode", "direct-mode"])
    def test_ambiguous_projection_mode_stops_before_bump(
        self,
        tmp_path: pathlib.Path,
        repo: dict[str, pathlib.Path],
        capsys: pytest.CaptureFixture[str],
        name: str,
        change_source: bool,
    ) -> None:
        relative = pathlib.Path("skills/synthetic/example.txt")
        source = tmp_path / name / relative
        source.parent.mkdir(parents=True)
        source.write_bytes(b"mode fixture\n")
        source.chmod(0o644)
        init_repository(tmp_path, commit_message="initial")
        codex_plugin_manifests.sync(tmp_path)
        for plugin in antigravity_plugin.PLUGIN_NAMES:
            antigravity_plugin.sync(tmp_path, plugin)
        outputs = [tmp_path / antigravity_plugin.plugin_directory(name) / relative]
        if name == "agent-toolkit":
            outputs.append(tmp_path / codex_plugin_manifests.CODEX_PLUGIN_ROOT_TARGET / relative)
        other = next(plugin for plugin in antigravity_plugin.PLUGIN_NAMES if plugin != name)
        unrelated = tmp_path / other / ".codex-plugin/plugin.json"
        if change_source:
            source.chmod(0o755)
            git_output(tmp_path, "add", "--", str(source.relative_to(tmp_path)))
        else:
            for path in outputs:
                path.chmod(0o755)
            unrelated.write_bytes(unrelated.read_bytes() + b"\n")
        unchanged = [*outputs, unrelated]
        snapshot = [(p.read_bytes(), p.stat().st_mode, p.stat().st_mtime_ns) for p in unchanged]
        index = (tmp_path / ".git/index").read_bytes()
        before = _versions(tmp_path, repo)
        args = ["--plugin", name, "patch"]

        assert bump.main(args) == 1

        result = capsys.readouterr()
        assert not result.out
        assert all(path.relative_to(tmp_path).as_posix() in result.err for path in outputs)
        assert f"scripts/sync_antigravity_plugin.py --plugin {name}" in result.err
        assert "同じ採番を再実行" in result.err
        if not change_source:
            assert "scripts/sync_codex_plugin_manifests.py`" not in result.err
        assert _versions(tmp_path, repo) == before
        assert (tmp_path / ".git/index").read_bytes() == index
        assert [(p.read_bytes(), p.stat().st_mode, p.stat().st_mtime_ns) for p in unchanged] == snapshot

        if change_source:
            if name == "agent-toolkit":
                assert "scripts/sync_codex_plugin_manifests.py`" in result.err
                codex_plugin_manifests.sync(tmp_path)
            antigravity_plugin.sync(tmp_path, name)
            assert bump.main(args) == 0
            expected = bump.compute_new_version(before[name][0], "patch")
            assert _versions(tmp_path, repo)[name] == (expected, expected)
            assert (tmp_path / ".git/index").read_bytes() == index
            assert codex_plugin_manifests.check(tmp_path)
            assert not antigravity_plugin.check_diagnostics(tmp_path, name)

    @pytest.mark.parametrize("name", antigravity_plugin.PLUGIN_NAMES)
    @pytest.mark.parametrize("edited_projection", [False, True], ids=["untouched", "direct-edit"])
    @pytest.mark.usefixtures("repo")
    def test_bump_projects_pending_selected_source(self, tmp_path: pathlib.Path, name: str, edited_projection: bool) -> None:
        init_repository(tmp_path, commit_message="initial")
        codex_plugin_manifests.sync(tmp_path)
        for plugin in antigravity_plugin.PLUGIN_NAMES:
            antigravity_plugin.sync(tmp_path, plugin)
        other = next(plugin for plugin in antigravity_plugin.PLUGIN_NAMES if plugin != name)
        nonselected = tmp_path / antigravity_plugin.plugin_directory(other) / "plugin.json"
        nonselected.write_bytes(nonselected.read_bytes() + b"\n")
        other_diagnostics = antigravity_plugin.check_diagnostics(tmp_path, other)
        directories = [tmp_path / antigravity_plugin.plugin_directory(name)]
        if name == "agent-toolkit":
            directories.append(tmp_path / codex_plugin_manifests.CODEX_PLUGIN_ROOT_TARGET)
        protected = [nonselected]
        if edited_projection:
            for directory in directories:
                direct = directory / "LICENSE"
                direct.write_bytes(b"local projection edit\n")
                protected.append(direct)
        original = [(p.read_bytes(), p.stat().st_mtime_ns) for p in protected]
        (tmp_path / name / "README.md").write_bytes(b"new canonical content\n")

        assert bump.main(["--plugin", name, "patch"]) == 0

        assert all((directory / "README.md").read_bytes() == b"new canonical content\n" for directory in directories)
        assert [(p.read_bytes(), p.stat().st_mtime_ns) for p in protected] == original
        assert antigravity_plugin.check_diagnostics(tmp_path, other) == other_diagnostics
        assert not git_output(tmp_path, "diff", "--cached", "--name-only")
        if not edited_projection:
            assert codex_plugin_manifests.check(tmp_path)
            assert not antigravity_plugin.check_diagnostics(tmp_path, name)


@pytest.mark.parametrize("name", antigravity_plugin.PLUGIN_NAMES)
def test_called_checkout_is_bound_before_writing(
    tmp_path: pathlib.Path, host_environ: Callable[[], dict[str, str]], name: str
) -> None:
    parent = tmp_path / "other-checkout"
    child = tmp_path / "called-checkout"
    source = pathlib.Path(bump.__file__).resolve()
    base = source.parents[1]
    for root in (parent, child):
        _make_repo(root)
        init_repository(root, commit_message="initial")
        git_output(root, "update-ref", "refs/remotes/origin/master", "HEAD")
        codex_plugin_manifests.sync(root)
        for plugin in antigravity_plugin.PLUGIN_NAMES:
            antigravity_plugin.sync(root, plugin)
    shutil.copytree(base / "pytools", parent / "pytools", ignore=shutil.ignore_patterns("__pycache__", "*_test.py"))
    dependencies = tmp_path / "dependencies"
    shutil.copytree(
        base / "agent-toolkit" / "agent_toolkit",
        dependencies / "agent_toolkit",
        ignore=shutil.ignore_patterns("__pycache__", "*_test.py"),
    )
    script = child / "scripts" / source.name
    script.parent.mkdir()
    shutil.copyfile(source, script)
    snapshot = {p: p.read_bytes() for p in parent.rglob("*.json") if ".git" not in p.relative_to(parent).parts}
    index = (parent / ".git/index").read_bytes()
    other = next(plugin for plugin in antigravity_plugin.PLUGIN_NAMES if plugin != name)
    untouched = child / antigravity_plugin.plugin_directory(other) / "plugin.json"
    untouched.write_bytes(untouched.read_bytes() + b"\n")
    original = untouched.read_bytes(), untouched.stat().st_mtime_ns
    env = {**host_environ(), "PYTHONPATH": os.pathsep.join(map(str, (parent, dependencies))), "PYTHONDONTWRITEBYTECODE": "1"}
    code = """
import runpy
import sys
from pathlib import Path

ns = runpy.run_path(sys.argv[1])
root = ns["_REPO_ROOT"]
assert root == Path.cwd(), f"called checkout: {Path.cwd()}, write root: {root}"
raise SystemExit(ns["main"](["--plugin", sys.argv[2], "patch"]))
"""
    result = subprocess.run(
        [sys.executable, "-c", code, str(script), name], cwd=child, env=env, capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    assert snapshot == {p: p.read_bytes() for p in snapshot}
    assert (parent / ".git/index").read_bytes() == index
    assert (untouched.read_bytes(), untouched.stat().st_mtime_ns) == original
    assert codex_plugin_manifests.check(child)
    assert not antigravity_plugin.check_diagnostics(child, name)
    assert not git_output(child, "diff", "--cached", "--name-only")


class TestWriteVersion:
    """manifest同時更新のテスト。"""

    def test_marketplace_mismatch_does_not_modify_plugin(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path,
    ) -> None:
        """marketplace検証失敗時、plugin.jsonを部分更新しない。"""
        plugin_manifest = tmp_path / "plugin.json"
        marketplace_manifest = tmp_path / "marketplace.json"
        plugin_manifest.write_text(json.dumps({"version": "0.1.0"}) + "\n", encoding="utf-8")
        marketplace_manifest.write_text(json.dumps({"plugins": []}) + "\n", encoding="utf-8")
        monkeypatch.setattr(bump, "_MARKETPLACE_MANIFEST", marketplace_manifest)

        with ExitStack() as rollback, pytest.raises(RuntimeError):
            bump._write_version(  # pylint: disable=protected-access  # noqa: SLF001
                rollback, bump.PluginTarget("agent-toolkit", plugin_manifest), "0.1.1"
            )

        assert json.loads(plugin_manifest.read_text(encoding="utf-8"))["version"] == "0.1.0"


class TestResolveBaseVersion:
    _TARGET = bump.PluginTarget("agent-toolkit", pathlib.Path("agent-toolkit/.claude-plugin/plugin.json"))

    @staticmethod
    def _fake_reader(available: dict[str, str]):
        def _read(ref: str, _target: bump.PluginTarget) -> str | None:
            return available.get(ref)

        return _read

    @pytest.fixture(autouse=True)
    def _isolated_refs(self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
        init_repository(tmp_path, commit_message="initial")
        monkeypatch.setattr(bump, "_REPO_ROOT", tmp_path)

    def test_does_not_fall_back_when_published_version_cannot_be_read(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        git_output(tmp_path, "update-ref", "refs/remotes/origin/master", "HEAD")
        monkeypatch.setattr(bump, "_read_version_at", self._fake_reader({"origin/HEAD": "0.9.0"}))
        assert bump.resolve_base_version(self._TARGET) is None

    def test_prefers_upstream_branch(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """上流ブランチを解決できる場合はそちらを採用する。"""
        monkeypatch.setattr(
            bump,
            "_read_version_at",
            self._fake_reader({"@{u}": "1.0.0", "origin/HEAD": "0.9.0"}),
        )
        assert bump.resolve_base_version(self._TARGET) == ("1.0.0", "@{u}")

    def test_falls_back_to_origin_head(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """上流ブランチを解決できない場合はorigin/HEADを使う。"""
        monkeypatch.setattr(bump, "_read_version_at", self._fake_reader({"origin/HEAD": "0.9.0"}))
        assert bump.resolve_base_version(self._TARGET) == ("0.9.0", "origin/HEAD")

    def test_returns_none_when_no_ref_resolves(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(bump, "_read_version_at", self._fake_reader({}))
        assert bump.resolve_base_version(self._TARGET) is None

    def test_main_exits_nonzero_without_base_version(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setattr(bump, "_read_current_version", lambda _target: "1.0.0")
        monkeypatch.setattr(bump, "resolve_base_version", lambda _target: None)

        def _fail(_rollback: ExitStack, _target: bump.PluginTarget, _new_version: str) -> None:
            raise AssertionError("基準版が未確定のまま書き込んではならない")

        monkeypatch.setattr(bump, "_write_version", _fail)

        assert bump.main(["patch"]) == 1
        assert "基準版を確定できなかった" in capsys.readouterr().err


class TestBumpManifestPathsSsot:
    """`_plan_format.BUMP_MANIFEST_PATHS`とのSSOT整合性検証。"""

    def test_bump_target_paths_match_plan_format_ssot(self) -> None:
        """`--plugin`省略時に更新するmanifestの集合が`_plan_format.BUMP_MANIFEST_PATHS`と一致する。"""
        target = bump.plugin_targets()[bump.DEFAULT_PLUGIN]
        bump_paths = {
            target.manifest.relative_to(bump._REPO_ROOT).as_posix(),  # pylint: disable=protected-access  # noqa: SLF001
            bump._MARKETPLACE_MANIFEST.relative_to(bump._REPO_ROOT).as_posix(),  # pylint: disable=protected-access  # noqa: SLF001
        }
        assert bump_paths == set(_plan_format.BUMP_MANIFEST_PATHS)

    def test_every_marketplace_plugin_has_its_manifest(self) -> None:
        targets = bump.plugin_targets()
        assert {"agent-basics", "agent-toolkit"} <= set(targets)
        for name, target in targets.items():
            assert json.loads(target.manifest.read_text(encoding="utf-8"))["name"] == name
