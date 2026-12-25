from __future__ import annotations

import json
import os
import pathlib

import pytest

from agent_toolkit._common import plugin_environment, published_distribution
from agent_toolkit._testing import distribution_files


@pytest.mark.skipif(os.name == "nt", reason="POSIXの起動し直しの経路")
def test_restart_argv_bypasses_uv(tmp_path: pathlib.Path) -> None:
    argv = published_distribution.restart_argv(tmp_path, ["wi", "process-loop", "run"])

    assert argv[0] == str(plugin_environment.base_python())
    assert not any(pathlib.Path(part).name in ("uv", "atk", "atk-launcher") for part in argv)
    assert argv[1:] == [
        str(tmp_path / "scripts" / "launch.py"),
        "--prepare-if-missing",
        str(tmp_path / "agent_toolkit" / "atk.py"),
        "wi",
        "process-loop",
        "run",
    ]


@pytest.mark.skipif(not pathlib.Path("/proc/self/fd").is_dir(), reason="記述子の参照先を/procで読めるOSだけ")
def test_release_inherited_locks(tmp_path: pathlib.Path) -> None:
    with (tmp_path / "env.usage-lock").open("a+b") as lock, (tmp_path / "other").open("a+b") as other:
        os.set_inheritable(lock.fileno(), True)
        os.set_inheritable(other.fileno(), True)

        published_distribution.release_inherited_locks()

        assert not os.get_inheritable(lock.fileno())
        assert os.get_inheritable(other.fileno())


def test_generation_ignores_tests_and_test_support_but_not_runtime_code(tmp_path: pathlib.Path) -> None:
    package = tmp_path / "agent_toolkit"
    (package / "_testing").mkdir(parents=True)
    (tmp_path / "skills" / "s").mkdir(parents=True)
    (tmp_path / ".claude-plugin").mkdir()
    (tmp_path / ".claude-plugin" / "plugin.json").write_text('{"version": "1.0.0"}', encoding="utf-8")
    (package / "module.py").write_text("A = 1\n", encoding="utf-8")
    (package / "module_test.py").write_text("B = 1\n", encoding="utf-8")
    (package / "_testing" / "support.py").write_text("C = 1\n", encoding="utf-8")
    (tmp_path / "skills" / "s" / "SKILL.md").write_text("手順\n", encoding="utf-8")
    before = published_distribution.generation(tmp_path)

    (package / "_testing" / "support.py").write_text("C = 2\n", encoding="utf-8")
    (package / "module_test.py").write_text("B = 2\n", encoding="utf-8")
    assert published_distribution.generation(tmp_path) == before

    (package / "module.py").write_text("A = 2\n", encoding="utf-8")
    after_code = published_distribution.generation(tmp_path)
    assert after_code != before
    (tmp_path / "skills" / "s" / "SKILL.md").write_text("手順2\n", encoding="utf-8")
    assert published_distribution.generation(tmp_path) != after_code


@pytest.mark.parametrize(
    "changed",
    [
        "agent_toolkit/_agents_server/service.py",
        "agent_toolkit/_hooks/hook.py",
        "scripts/launch.py",
        "scripts/launch.py.lock",
        "hooks/hooks.json",
        "hooks/runtime_restart.ts",
        "mcp.json",
        "agent_toolkit/_atk/serve/static/app.js",
        "skills/s/scripts/tool.py",
        ".claude-plugin/plugin.json",
    ],
)
def test_generation_ignores_version_only_but_changes_with_any_runtime_content(tmp_path: pathlib.Path, changed: str) -> None:
    manifest = tmp_path / ".claude-plugin" / "plugin.json"
    manifest.parent.mkdir(parents=True)
    for relative in (
        "agent_toolkit/atk.py",
        "agent_toolkit/_agents_server/service.py",
        "agent_toolkit/_hooks/hook.py",
        "hooks/hooks.json",
        "hooks/runtime_restart.ts",
        "mcp.json",
        "agent_toolkit/_atk/serve/static/app.js",
        "skills/s/scripts/tool.py",
    ):
        (tmp_path / relative).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / relative).write_text("A = 1\n", encoding="utf-8")
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "launch.py").write_text("A = 1\n", encoding="utf-8")
    (tmp_path / "scripts" / "launch.py.lock").write_text("lock-1\n", encoding="utf-8")
    manifest.write_text('{"version": "1.0.0"}', encoding="utf-8")
    before = published_distribution.generation(tmp_path)

    manifest.write_text('{"version": "1.0.1"}', encoding="utf-8")
    assert published_distribution.generation(tmp_path) == before

    if changed.endswith("plugin.json"):
        manifest.write_text('{"version": "1.0.1", "mcpServers": {}}', encoding="utf-8")
    else:
        (tmp_path / changed).write_text("A = 2\n", encoding="utf-8")
    assert published_distribution.generation(tmp_path) != before


def test_generation_ignores_tests_and_test_helpers(tmp_path: pathlib.Path) -> None:
    (tmp_path / "agent_toolkit" / "_testing").mkdir(parents=True)
    (tmp_path / "agent_toolkit" / "atk.py").write_text("A = 1\n", encoding="utf-8")
    before = published_distribution.generation(tmp_path)
    for relative in ("agent_toolkit/atk_test.py", "agent_toolkit/_testing/helper.py", "conftest.py", "hooks/hook.test.ts"):
        (tmp_path / relative).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / relative).write_text("A = 2\n", encoding="utf-8")
    assert published_distribution.generation(tmp_path) == before


@pytest.fixture(name="dotfiles")
def _dotfiles(tmp_path: pathlib.Path) -> pathlib.Path:
    return distribution_files.dotfiles(tmp_path)


def test_published_root_is_read_from_the_same_marketplace(dotfiles: pathlib.Path) -> None:
    assert published_distribution.published_root((dotfiles / "agent-toolkit").resolve()) == distribution_files.release(
        dotfiles, "a"
    )
    assert published_distribution.published_root(distribution_files.release(dotfiles, "a")) == distribution_files.release(
        dotfiles, "a"
    )
    assert published_distribution.published_root(distribution_files.release(dotfiles, "b")) == distribution_files.release(
        dotfiles, "a"
    )


@pytest.mark.parametrize(
    "catalog",
    [
        None,
        "{",
        json.dumps({"plugins": [{"name": "agent-basics", "source": "./releases/a/agent-basics"}]}),
        json.dumps({"plugins": [{"name": "agent-toolkit", "source": "./releases/missing/agent-toolkit"}]}),
    ],
    ids=["no-marketplace", "unreadable", "no-agent-toolkit", "missing-target"],
)
def test_published_root_is_none_when_it_cannot_be_resolved(dotfiles: pathlib.Path, catalog: str | None) -> None:
    path = dotfiles / published_distribution.LOCAL_MARKETPLACE / ".claude-plugin" / "marketplace.json"
    if catalog is None:
        path.unlink()
    else:
        path.write_text(catalog, encoding="utf-8")

    assert published_distribution.published_root((dotfiles / "agent-toolkit").resolve()) is None


def _supports_identity(root: pathlib.Path) -> None:
    module = root / "agent_toolkit" / "_common" / "published_distribution.py"
    module.parent.mkdir(parents=True)
    module.touch()


def test_serving_root_stays_until_the_published_distribution_can_answer_its_version(dotfiles: pathlib.Path) -> None:
    launched = (dotfiles / "agent-toolkit").resolve()
    release = distribution_files.release(dotfiles, "a")
    assert published_distribution.serving_root(launched) == launched

    _supports_identity(release)

    assert published_distribution.serving_root(launched) == release
    assert published_distribution.serving_root(release) == release


def test_serving_generation_tells_the_checkout_from_a_distribution_with_the_same_content(dotfiles: pathlib.Path) -> None:
    checkout = dotfiles / "agent-toolkit"
    release = distribution_files.release(dotfiles, "a")
    for path in release.rglob("*"):
        if path.is_file():
            (checkout / path.relative_to(release)).write_bytes(path.read_bytes())

    assert published_distribution.generation(checkout) == published_distribution.generation(release)
    assert published_distribution.serving_generation(checkout) != published_distribution.serving_generation(release)


def test_checkout_is_the_same_from_the_working_tree_and_the_distribution(dotfiles: pathlib.Path) -> None:
    root = dotfiles.resolve()
    assert published_distribution.checkout(root / "agent-toolkit") == root
    assert published_distribution.checkout(distribution_files.release(dotfiles, "b")) == root
