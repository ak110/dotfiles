"""リポジトリ直下のテストが共有する補助関数と定数。

`scripts/`配下のテストの補助は`scripts/_scripts_test_helpers.py`が持つ。pytestのprependモードでは直下と`scripts/`が
ともに`sys.path`へ入り、同名のトップレベルモジュールは先に読み込んだ方だけが`sys.modules`に残るため、名前を分ける。
"""

import errno
import functools
import http.server
import json
import os
import pathlib
import re
import select
import shlex
import shutil
import socketserver
import stat
import subprocess
import sys
import threading
import time
import typing
from pathlib import Path

import pytest
import yaml

from pytools._internal import repository_references

REPO_ROOT = pathlib.Path(__file__).resolve().parent
INSTALL_SH = REPO_ROOT / "install-claude.sh"
INSTALL_PS1 = REPO_ROOT / "install-claude.ps1"

_COMMAND_STUB = """#!/bin/sh
command_name=$(basename "$0")
printf '%s %s\\n' "$command_name" "$*" >> "$CLI_STUB_LOG"
case "$command_name $*" in
    *"$STUB_FAIL_PATTERN"*)
        if [ "$command_name $*" = "codex plugin add agent-basics@ak110-dotfiles --json" ] && \\
            [ "$CODEX_STUB_DELETE_CACHE_BEFORE_FAILURE" = "1" ]; then
            rm -rf "$CODEX_PLUGIN_CACHE_ROOT"
        fi
        printf 'stub failure: %s %s\n' "$command_name" "$*" >&2
        exit 9
        ;;
esac
if [ "$command_name $*" = "codex plugin list --json --marketplace ak110-dotfiles" ]; then
    state_index=0
    if [ -f "$CODEX_PLUGIN_STATE_FILE" ]; then
        state_index=$(cat "$CODEX_PLUGIN_STATE_FILE")
    fi
    if [ "$state_index" -eq 0 ]; then
        plugin_version="$CODEX_PLUGIN_BEFORE_VERSION"
        plugin_enabled="$CODEX_PLUGIN_BEFORE_ENABLED"
        if [ -n "$CODEX_PLUGIN_BEFORE_JSON" ]; then
            printf '%s\n' "$CODEX_PLUGIN_BEFORE_JSON"
            exit 0
        fi
    else
        plugin_version="$CODEX_PLUGIN_AFTER_VERSION"
        plugin_enabled="$CODEX_PLUGIN_AFTER_ENABLED"
        [ "$CODEX_BASICS_FAULT" != version ] || plugin_version=9.9.9
        [ "$CODEX_BASICS_FAULT" != enabled ] || plugin_enabled=false
    fi
    if [ "$plugin_version" = "__missing__" ]; then
        printf '{"installed":[]}\n'
    else
        printf '{"installed":[{"pluginId":"agent-basics@ak110-dotfiles","version":"%s","enabled":%s}]}\n' \\
            "$plugin_version" "$plugin_enabled"
    fi
    exit 0
fi
if [ "$command_name $*" = "codex plugin marketplace list --json" ]; then
    printf '{"marketplaces":[{"name":"ak110-dotfiles","root":"%s"}]}\n' "$STUB_MARKETPLACE_ROOT"
    exit 0
fi
if [ "$command_name $*" = "codex plugin marketplace upgrade ak110-dotfiles --json" ] &&
    [ -n "${CODEX_STUB_MARKETPLACE_REPLACES_CACHE:-}" ]; then
    rm -rf "$CODEX_PLUGIN_CACHE_ROOT" "${CODEX_PLUGIN_CACHE_ROOT%/*}/agent-toolkit"
    exit 0
fi
if [ "$command_name $*" = "codex plugin add agent-basics@ak110-dotfiles --json" ]; then
    printf 1 > "$CODEX_PLUGIN_STATE_FILE"
    rm -rf "$CODEX_PLUGIN_CACHE_ROOT"
    [ "$CODEX_BASICS_FAULT" != add ] || exit 9
    if [ "$CODEX_BASICS_FAULT" != skills ]; then
        mkdir -p "$CODEX_PLUGIN_CACHE_ROOT/$CODEX_PLUGIN_AFTER_VERSION/skills/writing-standards"
        printf '# 品質基準\n' > "$CODEX_PLUGIN_CACHE_ROOT/$CODEX_PLUGIN_AFTER_VERSION/skills/writing-standards/SKILL.md"
    fi
    exit 0
fi
exit 0
"""


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args: typing.Any, **kwargs: typing.Any) -> None:
        del args, kwargs


def serve_repository() -> typing.Iterator[str]:
    handler = functools.partial(_QuietHandler, directory=str(REPO_ROOT))

    class _Server(socketserver.TCPServer):
        allow_reuse_address = True

    with _Server(("127.0.0.1", 0), handler) as server:
        port = typing.cast(tuple[str, int], server.server_address)[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{port}"
        finally:
            server.shutdown()
            thread.join()


def installer_runners() -> list[object]:
    sh_marks = [pytest.mark.skip(reason="POSIX shインストーラーはPOSIX環境で検証する")] if os.name == "nt" else []
    params: list[object] = [pytest.param("sh", id="sh", marks=sh_marks)]
    if shutil.which("pwsh"):
        params.append(pytest.param("ps1", id="ps1"))
    else:
        params.append(pytest.param("ps1", id="ps1", marks=pytest.mark.skip(reason="pwsh未インストール")))
    return params


def assert_no_installer_writes(home: Path, kind: str) -> None:
    allowed = {"codex-marketplace"}
    if kind == "ps1":
        allowed.update({".cache", ".local", ".config"})
        runtime = home / ".dotnet"
        if runtime.exists() or runtime.is_symlink():
            shared_memory = runtime / "corefx/Runtime/SharedMemory/.dotnet/shm"
            for path in (runtime, *runtime.rglob("*")):
                assert not path.is_symlink() and path.is_dir() and shared_memory.is_relative_to(path), path
            allowed.add(".dotnet")
    assert {path.name for path in home.iterdir()} <= allowed
    assert not (home / ".local/bin").exists()


def make_command_stubs(
    tmp_path: pathlib.Path,
    *,
    omit: str | None = None,
) -> tuple[pathlib.Path, pathlib.Path]:
    bin_dir = tmp_path / "stub-bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    log_path = tmp_path / "cli.log"
    log_path.touch()
    executable_mode = stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH

    # 限定PATHでも、インストーラーが使うPython 3をテスト実行環境から提供する。
    if omit != "python3":
        python_stub = bin_dir / "python3"
        python_stub.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n', encoding="utf-8")
        python_stub.chmod(python_stub.stat().st_mode | executable_mode)

    for command_name in ("claude", "codex"):
        if command_name == omit:
            continue
        stub = bin_dir / command_name
        stub.write_text(_COMMAND_STUB, encoding="utf-8")
        stub.chmod(stub.stat().st_mode | executable_mode)

    return bin_dir, log_path


def run_installer(
    kind: str,
    home: pathlib.Path,
    raw_base_url: str,
    *,
    stub_bin: pathlib.Path | None,
    stub_log: pathlib.Path,
    cwd: pathlib.Path | None = None,
    fail_pattern: str = "__never_match__",
    codex_plugin_before: tuple[str, bool] | None = None,
    codex_plugin_before_json: str = "",
    codex_plugin_after: tuple[str, bool] = ("1.2.3", True),
    codex_home: pathlib.Path | None = None,
    delete_cache_before_failure: bool = False,
    check: bool = True,
    extra_env: dict[str, str] | None = None,
    basics_only: bool = True,
) -> subprocess.CompletedProcess[str]:
    """インストーラーを隔離したHOMEとstubのPATHで公開された起動コマンドから実行する。

    agent-basicsだけを導入する`--basics-only`が既定で、`basics_only=False`で付けない呼び出しを試す。
    `codex_plugin_before`・`codex_plugin_after`はagent-basicsのversionと有効状態で、afterのversionはmarketplaceが持つ期待値になる。
    """
    path_parts = [str(stub_bin)] if stub_bin is not None else []
    path_parts.extend(["/usr/bin", "/bin"])
    if kind == "ps1" and (pwsh := shutil.which("pwsh")):
        pwsh_dir = str(pathlib.Path(pwsh).parent)
        if pwsh_dir not in path_parts:
            path_parts.insert(1 if stub_bin is not None else 0, pwsh_dir)

    before_version, before_enabled = (
        ("__missing__", "false")
        if codex_plugin_before is None
        else (codex_plugin_before[0], str(codex_plugin_before[1]).lower())
    )
    after_version, after_enabled = codex_plugin_after[0], str(codex_plugin_after[1]).lower()
    effective_codex_home = codex_home or home / ".codex"
    marketplace_root = home / "codex-marketplace"
    marketplace_manifest = marketplace_root / ".claude-plugin" / "marketplace.json"
    marketplace_manifest.parent.mkdir(parents=True, exist_ok=True)
    marketplace_manifest.write_text(
        json.dumps(
            {
                "plugins": [
                    {"name": "agent-basics", "source": "./agent-basics"},
                    {"name": "agent-toolkit", "source": "./agent-toolkit"},
                ]
            }
        ),
        encoding="utf-8",
    )
    manifest = marketplace_root / "agent-basics" / ".codex-plugin" / "plugin.json"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(json.dumps({"name": "agent-basics", "version": after_version}), encoding="utf-8")
    cache_root = effective_codex_home / "plugins/cache/ak110-dotfiles/agent-basics"
    if before_version != "__missing__":
        old_skill = cache_root / before_version / "skills/old"
        old_skill.mkdir(parents=True, exist_ok=True)
        (old_skill / "SKILL.md").write_text("old skill\n", encoding="utf-8")
    env = {
        "HOME": str(home),
        "TMPDIR": str(home.parent),
        "PATH": os.pathsep.join(path_parts),
        "DOTFILES_RAW_BASE_URL": raw_base_url,
        "CLI_STUB_LOG": str(stub_log),
        "STUB_FAIL_PATTERN": fail_pattern,
        "CODEX_BASICS_FAULT": "",
        "CODEX_PLUGIN_STATE_FILE": str(stub_log.with_suffix(".codex-plugin-state")),
        "CODEX_PLUGIN_BEFORE_VERSION": before_version,
        "CODEX_PLUGIN_BEFORE_ENABLED": before_enabled,
        "CODEX_PLUGIN_BEFORE_JSON": codex_plugin_before_json,
        "CODEX_PLUGIN_AFTER_VERSION": after_version,
        "CODEX_PLUGIN_AFTER_ENABLED": after_enabled,
        "CODEX_HOME": str(effective_codex_home),
        "CODEX_PLUGIN_CACHE_ROOT": str(cache_root),
        "CODEX_STUB_DELETE_CACHE_BEFORE_FAILURE": "1" if delete_cache_before_failure else "0",
        "STUB_MARKETPLACE_ROOT": str(marketplace_root),
        **(extra_env or {}),
    }
    command = (
        ["bash", str(INSTALL_SH)] if kind == "sh" else ["pwsh", "-NoProfile", "-NonInteractive", "-File", str(INSTALL_PS1)]
    )
    if basics_only:
        command.append("--basics-only" if kind == "sh" else "-BasicsOnly")
    return subprocess.run(command, cwd=cwd, env=env, check=check, capture_output=True, text=True)


def read_pty_output(master: int) -> bytes:
    output = bytearray()
    deadline = time.monotonic() + 2
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not select.select([master], [], [], remaining)[0]:
            raise TimeoutError("疑似端末の出力が終わらなかった")
        try:
            chunk = os.read(master, 16)
        except OSError as error:
            if error.errno != errno.EIO:
                raise
            break
        if not chunk:
            break
        output.extend(chunk)
    return bytes(output)


def read_log_lines(log_path: pathlib.Path) -> list[str]:
    return [line for line in log_path.read_text(encoding="utf-8").splitlines() if line]


WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "ci.yaml"


def workflow_mapping(value: object) -> dict[str, object]:
    assert isinstance(value, dict)
    return typing.cast(dict[str, object], value)


_OWNER_CONTAINER = re.compile(r"\$\{\{ needs\.common-ci-owner\.outputs\.(?:owns|lint) != 'false' && '([^']+)' \|\| '' \}\}")


def owner_container_value(job: dict[str, object], key: str) -> str:
    value = workflow_mapping(job["container"])[key]
    match = _OWNER_CONTAINER.fullmatch(str(value))
    assert match is not None, value
    return match.group(1)


def workflow_steps(job: dict[str, object]) -> list[dict[str, object]]:
    value = job["steps"]
    assert isinstance(value, list)
    return [workflow_mapping(step) for step in value]


def expanded_workflow_steps(job: dict[str, object]) -> list[dict[str, object]]:
    steps: list[dict[str, object]] = []
    for step in workflow_steps(job):
        uses = str(step.get("uses", ""))
        if uses.startswith(("./.github/actions/", "./dotfiles/.github/actions/")):
            action = REPO_ROOT / uses.removeprefix("./dotfiles/").removeprefix("./") / "action.yml"
            data = workflow_mapping(yaml.load(action.read_text(encoding="utf-8"), Loader=yaml.BaseLoader))
            steps.append(step)
            steps.extend(expanded_workflow_steps(workflow_mapping(data["runs"])))
        else:
            steps.append(step)
    return steps


def workflow_step_source(step: dict[str, object]) -> str:
    command = str(step["run"])
    if command.startswith(("python3 scripts/", "bash scripts/")):
        return (REPO_ROOT / command.split()[1]).read_text(encoding="utf-8-sig")
    if command.startswith('& "$env:DOTFILES_DIR\\scripts\\'):
        filename = command.rsplit("\\", 1)[1].removesuffix('"')
        return (REPO_ROOT / "scripts" / filename).read_text(encoding="utf-8-sig")
    if command.startswith('bash "$DOTFILES_DIR/scripts/'):
        filename = command.rsplit("/", 1)[1].removesuffix('"')
        return (REPO_ROOT / "scripts" / filename).read_text(encoding="utf-8")
    return command


def workflow_jobs(workflow: dict[str, object]) -> dict[str, object]:
    return workflow_mapping(workflow["jobs"])


def load_workflow() -> dict[str, object]:
    with WORKFLOW_PATH.open(encoding="utf-8") as stream:
        # BaseLoaderはYAML 1.1の`on`キーを真偽値へ変換せず、安全なスカラー値だけを構築する。
        value = yaml.load(stream, Loader=yaml.BaseLoader)
    return workflow_mapping(value)


def direct_pytest_targets(workflow: dict[str, object]) -> list[str]:
    targets: list[str] = []
    for value in workflow_jobs(workflow).values():
        for step in expanded_workflow_steps(workflow_mapping(value)):
            command = workflow_step_source(step) if "run" in step else None
            if command is None:
                continue
            for line in command.replace("`\n", " ").replace("\\\n", " ").splitlines():
                if "pytest" not in line.split() or "uv run" not in line:
                    continue
                lexer = shlex.shlex(line, posix=True, punctuation_chars=";&|<>")
                lexer.whitespace_split = True
                statement: list[str] = []
                for token in [*lexer, ";"]:
                    if token and all(char in ";&|<>" for char in token):
                        if "pytest" in statement:
                            index = statement.index("pytest")
                            launch = [word for word in statement[:index] if "=" not in word]
                            if launch[:2] == ["uv", "run"]:
                                targets.extend(
                                    arg
                                    for arg in statement[index + 1 :]
                                    if not arg.startswith(("-", "$")) and ("/" in arg or arg.endswith(".py"))
                                )
                        statement.clear()
                    else:
                        statement.append(token)
    return targets


def render_chezmoi_modify_template(template: pathlib.Path, content: str, environment: dict[str, str] | None = None) -> str:
    """chezmoiのmodifyテンプレートへ既存の配布先本文を標準入力で渡し、評価結果を返す。"""
    result = subprocess.run(
        ["chezmoi", "execute-template", "--file", str(template), "--with-stdin", "--working-tree", str(REPO_ROOT)],
        input=content,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=environment,
        check=False,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


_PLUGIN_PREFIX = repository_references.PLUGIN_PREFIX


def resolve_plugin_reference(value: str, root: pathlib.Path) -> pathlib.Path | None:
    """`agent-toolkit:<スキル>/<パス>`・`agent-toolkit:/<パス>`・`agent-basics:<スキル>/<パス>`の論理名を、checkout内のパスへ解決する。

    スキル名だけの論理名はそのスキルの`SKILL.md`を指す。節の指定（`#`以降）は外す。論理名でない値は`None`を返す。
    """
    plugin, separator, rest = value.split("#", 1)[0].partition(":")
    if not separator or plugin not in (_PLUGIN_PREFIX, "agent-basics") or not rest or " " in rest:
        return None
    if rest.startswith("/"):
        return root / plugin / rest.lstrip("/")
    return root / plugin / "skills" / rest if "/" in rest else root / plugin / "skills" / rest / "SKILL.md"


_SOURCE_SUFFIXES = repository_references.SOURCE_SUFFIXES


_AUDIT_RECORDS = pathlib.Path("docs/development/audit-records.md")


def _tracked_source_paths(root: pathlib.Path, suffixes: frozenset[str] = _SOURCE_SUFFIXES) -> list[pathlib.Path]:
    result = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
        cwd=root,
        check=True,
        capture_output=True,
    )
    return sorted(
        pathlib.Path(raw.decode("utf-8"))
        for raw in result.stdout.split(b"\0")
        if raw and pathlib.Path(raw.decode("utf-8")).suffix in suffixes and (root / pathlib.Path(raw.decode("utf-8"))).is_file()
    )


def _format_unresolved(entries: list[tuple[str, pathlib.Path]]) -> str:
    return "\n".join(f"{reference} <- {source}" for reference, source in entries)


def _run_git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


@pytest.fixture(scope="module", name="workflow_data")
def _workflow_fixture() -> dict[str, object]:
    return load_workflow()


_OWNS = "needs.common-ci-owner.outputs.owns == 'true'"
# masterのrulesetの必須checkに名前が要る実行だけで、結果をまとめるjobを動かす。  pyfltr: allow-comment
_RESULT_RUNS = "(github.event_name == 'pull_request' || startsWith(github.ref, 'refs/heads/release/'))"


_JUNIT_UPLOAD = "${{ !cancelled() && " + _OWNS + " && steps.pytest.outputs.junit != '' }}"


@pytest.fixture(name="raw_base_url", scope="module")
def raw_base_url_fixture() -> typing.Iterator[str]:
    yield from serve_repository()


def _statusline_job(workflow: dict[str, object]) -> dict[str, object]:
    jobs = [
        job
        for value in workflow_jobs(workflow).values()
        if (job := workflow_mapping(value)).get("name") == "statusline-version"
    ]
    assert len(jobs) == 1
    return jobs[0]


_FENCE_PATTERN = re.compile(r"^\s*(`{3,}|~{3,})")
_HEADING_LINE_PATTERN = re.compile(r"^(#{1,6})\s+(.+?)\s*$")


def markdown_section_body(text: str, heading_name: str | None) -> str:
    lines = text.splitlines()
    headings: list[tuple[int, int, str]] = []
    fence = ""
    for index, line in enumerate(lines):
        if marker := _FENCE_PATTERN.match(line):
            if not fence:
                fence = marker[1]
            elif marker[1][0] == fence[0] and len(marker[1]) >= len(fence):
                fence = ""
            continue
        if not fence and (heading := _HEADING_LINE_PATTERN.match(line)):
            headings.append((index, len(heading[1]), heading[2]))
    if heading_name is None:
        end = next((index for index, level, _ in headings if level == 2), len(lines))
        return "\n".join(lines[:end])
    matches = [position for position, (_, _, title) in enumerate(headings) if title == heading_name]
    if len(matches) != 1:
        raise ValueError(f"見出し「{heading_name}」が{len(matches)}件ある")
    start, level, _ = headings[matches[0]]
    end = next((line for line, depth, _ in headings[matches[0] + 1 :] if depth <= level), len(lines))
    return "\n".join(lines[start + 1 : end])


# POSIX上のPowerShell試験ではWin32 Jobの代わりに実Processのパイプを読む。
POSIX_UPDATE_STAGE_JOB = """Add-Type -TypeDefinition @'
using System;
using System.Diagnostics;
using System.Threading.Tasks;
public sealed class UpdateStageJob : IDisposable {
    Process process; Task<string> output, error; bool disposed;
    public UpdateStageJob(string program, string arguments, bool probe, System.IO.TextWriter diagnostics) {
        var start = new ProcessStartInfo(program, arguments);
        start.UseShellExecute = false; start.RedirectStandardOutput = true; start.RedirectStandardError = true;
        process = Process.Start(start);
        output = Task.Run(() => Read(process.StandardOutput, probe ? null : diagnostics));
        error = Task.Run(() => Read(process.StandardError, diagnostics));
    }
    static string Read(System.IO.StreamReader stream, System.IO.TextWriter diagnostics) {
        if (diagnostics == null) return stream.ReadToEnd();
        string line;
        while ((line = stream.ReadLine()) != null) { lock(diagnostics) diagnostics.WriteLine(line); }
        return "";
    }
    public bool Wait(int milliseconds) { return process.WaitForExit(milliseconds); }
    public int ExitCode { get { return process.ExitCode; } }
    public void Stop() {
        if (!process.HasExited) process.Kill(true);
        if (!process.WaitForExit(5000)) throw new TimeoutException("native Processが残っています");
    }
    public string ReadOutput() {
        if (output == null) return "";
        if (!output.Wait(5000)) throw new TimeoutException("native出力を回収できません");
        return output.Result + error.Result;
    }
    public string ReadDiagnostic() { return error.Result; }
    public void Dispose() {
        if (disposed) return;
        try { Stop(); if (output != null && !output.Wait(5000)) throw new TimeoutException("readerが残っています"); }
        finally { process.Dispose(); disposed = true; }
    }
}
'@
"""
