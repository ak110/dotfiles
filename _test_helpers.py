"""リポジトリ直下のテストが共有する補助関数と定数。

`scripts/`配下のテストの補助は`scripts/_scripts_test_helpers.py`が持つ。pytestのprependモードでは直下と`scripts/`が
ともに`sys.path`へ入り、同名のトップレベルモジュールは先に読み込んだ方だけが`sys.modules`に残るため、名前を分ける。
"""

import functools
import http.server
import json
import os
import pathlib
import re
import shlex
import shutil
import socketserver
import stat
import subprocess
import sys
import threading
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
        if [ "$command_name $*" = "codex plugin add agent-toolkit@ak110-dotfiles --json" ] && \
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
    else
        plugin_version="$CODEX_PLUGIN_AFTER_VERSION"
        plugin_enabled="$CODEX_PLUGIN_AFTER_ENABLED"
    fi
    if [ "$state_index" -eq 0 ] && [ -n "$CODEX_PLUGIN_BEFORE_JSON" ]; then
        printf '%s\n' "$CODEX_PLUGIN_BEFORE_JSON"
        exit 0
    fi
    basics_version=1.0.0
    basics_enabled=true
    if [ -f "$CODEX_BASICS_ADDED" ]; then
        [ "$CODEX_BASICS_FAULT" != version ] || basics_version=9.9.9
        [ "$CODEX_BASICS_FAULT" != enabled ] || basics_enabled=false
    fi
    basics_state=$(printf '{"pluginId":"agent-basics@ak110-dotfiles","version":"%s","enabled":%s}' \\
        "$basics_version" "$basics_enabled")
    if [ "$plugin_version" = "__missing__" ]; then
        printf '{"installed":[%s]}\n' "$basics_state"
    else
        printf '{"installed":[{"pluginId":"agent-toolkit@ak110-dotfiles","version":"%s","enabled":%s},%s]}\n' \
            "$plugin_version" "$plugin_enabled" "$basics_state"
    fi
    exit 0
fi
case "$command_name $*" in
    "codex plugin list --json --marketplace "*)
        printf '{"installed":[]}\\n'
        exit 0
        ;;
esac
if [ "$command_name $*" = "codex plugin marketplace list --json" ]; then
    printf '{"marketplaces":[{"name":"ak110-dotfiles","root":"%s"}]}\n' "$STUB_MARKETPLACE_ROOT"
    exit 0
fi
if [ "$command_name $*" = "codex plugin add agent-toolkit@ak110-dotfiles --json" ]; then
    printf 1 > "$CODEX_PLUGIN_STATE_FILE"
    rm -rf "$CODEX_PLUGIN_CACHE_ROOT"
    if [ "$CODEX_STUB_CREATE_CACHE" = "1" ]; then
        mkdir -p "$CODEX_PLUGIN_CACHE_ROOT/$CODEX_PLUGIN_AFTER_VERSION/agent_toolkit" \
            "$CODEX_PLUGIN_CACHE_ROOT/$CODEX_PLUGIN_AFTER_VERSION/scripts"
        printf 'current hook\n' > "$CODEX_PLUGIN_CACHE_ROOT/$CODEX_PLUGIN_AFTER_VERSION/agent_toolkit/hook.py"
        printf 'agents server\n' > "$CODEX_PLUGIN_CACHE_ROOT/$CODEX_PLUGIN_AFTER_VERSION/agent_toolkit/agents_server_mcp.py"
        printf 'import sys\nassert sys.argv[1:] == ["--prepare-if-missing", "scripts/install_git_hooks.py"]\n' \
            > "$CODEX_PLUGIN_CACHE_ROOT/$CODEX_PLUGIN_AFTER_VERSION/scripts/launch.py"
    fi
    if [ -n "$CODEX_STUB_CONFLICT_VERSION" ]; then
        mkdir -p "$CODEX_PLUGIN_CACHE_ROOT/$CODEX_STUB_CONFLICT_VERSION"
        printf 'keep\n' > "$CODEX_PLUGIN_CACHE_ROOT/$CODEX_STUB_CONFLICT_VERSION/keep"
    fi
    exit 0
fi
if [ "$command_name $*" = "codex plugin add agent-basics@ak110-dotfiles --json" ]; then
    rm -rf "$CODEX_HOME/plugins/cache/ak110-dotfiles/agent-basics"
    [ "$CODEX_BASICS_FAULT" != add ] || exit 9
    touch "$CODEX_BASICS_ADDED"
    if [ "$CODEX_BASICS_FAULT" != skills ]; then
        mkdir -p "$CODEX_HOME/plugins/cache/ak110-dotfiles/agent-basics/1.0.0/skills/writing-standards"
        printf '# 品質基準\n' > "$CODEX_HOME/plugins/cache/ak110-dotfiles/agent-basics/1.0.0/skills/writing-standards/SKILL.md"
    fi
    exit 0
fi
if [ "$command_name $*" = "codex app-server daemon version" ]; then
    [ "$CODEX_DAEMON_RUNNING" = "1" ]
    exit $?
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
    params: list[object] = [pytest.param("sh", id="sh")]
    if shutil.which("pwsh"):
        params.append(pytest.param("ps1", id="ps1"))
    else:
        params.append(pytest.param("ps1", id="ps1", marks=pytest.mark.skip(reason="pwsh未インストール")))
    return params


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

    # 限定PATHでも、uv無しのbasics単独導入が使うPython 3をテスト実行環境から提供する。
    python_stub = bin_dir / "python3"
    python_stub.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n', encoding="utf-8")
    python_stub.chmod(python_stub.stat().st_mode | executable_mode)

    for command_name in ("claude", "codex"):
        if command_name == omit:
            continue
        stub = bin_dir / command_name
        stub.write_text(_COMMAND_STUB, encoding="utf-8")
        stub.chmod(stub.stat().st_mode | executable_mode)

    if omit != "uv":
        uv_stub = bin_dir / "uv"
        python_command = shlex.quote(sys.executable)
        uv_stub.write_text(
            "#!/bin/sh\n"
            'printf \'uv %s\\n\' "$*" >> "$CLI_STUB_LOG"\n'
            'if [ "$1" = run ] && [ "$2" = --cache-dir ]; then\n'
            '    case "$3" in */.launch-uv-cache) ;; *) exit 8 ;; esac\n'
            '    [ "$#" -ge 10 ] && [ "$4" = --no-config ] && [ "$5" = --no-project ] && [ "$6" = --python ] && '
            '[ "$7" = 3.15 ] && [ "$8" = python ] || exit 8\n'
            '    [ "${3%/.launch-uv-cache}/scripts/launch.py" = "$9" ] || exit 8\n'
            "    exit 0\n"
            "fi\n"
            'if [ "$#" -lt 9 ] || [ "$1" != run ] || [ "$2" != --no-cache ] || [ "$3" != --no-config ] || '
            '[ "$4" != --no-project ] || [ "$5" != --python ] || [ "$6" != 3.15 ] || '
            '[ "$7" != python ]; then\n'
            "    exit 8\n"
            "fi\n"
            '[ "$8" = - ] || exit 8\n'
            "shift 7\n"
            f'exec {python_command} "$@"\n',
            encoding="utf-8",
        )
        uv_stub.chmod(uv_stub.stat().st_mode | executable_mode)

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
    codex_plugin_after: tuple[str, bool] | None = ("1.2.3", True),
    codex_daemon_running: bool = True,
    codex_home: pathlib.Path | None = None,
    conflict_version: str = "",
    create_cache: bool = True,
    delete_cache_before_failure: bool = False,
    check: bool = True,
    extra_env: dict[str, str] | None = None,
    ps1_script: pathlib.Path | None = None,
    basics_only: bool = False,
) -> subprocess.CompletedProcess[str]:
    """インストーラーを隔離したHOMEとstubのPATHで公開された起動コマンドから実行する。

    `ps1_script`はPowerShell版の起動ファイルを差し替える（cmdletの失敗注入用の起動ラッパーなど）。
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
    after_version, after_enabled = (
        ("__missing__", "false") if codex_plugin_after is None else (codex_plugin_after[0], str(codex_plugin_after[1]).lower())
    )
    effective_codex_home = codex_home or home / ".codex"
    if codex_plugin_before_json:
        try:
            before_data = json.loads(codex_plugin_before_json)
        except json.JSONDecodeError:
            before_data = None
        if isinstance(before_data, dict) and isinstance(before_data.get("installed"), list):
            before_data["installed"].append({"pluginId": "agent-basics@ak110-dotfiles", "version": "1.0.0", "enabled": True})
            codex_plugin_before_json = json.dumps(before_data)
    marketplace_root = home / "codex-marketplace"
    marketplace_manifest = marketplace_root / ".agents" / "plugins" / "marketplace.json"
    marketplace_manifest.parent.mkdir(parents=True, exist_ok=True)
    marketplace_manifest.write_text(
        json.dumps(
            {
                "plugins": [
                    {"name": "agent-basics", "source": {"source": "local", "path": "./agent-basics"}},
                    {
                        "name": "agent-toolkit",
                        "source": {"source": "local", "path": "./agent-toolkit-codex"},
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    manifest = marketplace_root / "agent-toolkit-codex" / ".codex-plugin" / "plugin.json"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(json.dumps({"name": "agent-toolkit", "version": after_version}), encoding="utf-8")
    basics_manifest = marketplace_root / "agent-basics/.codex-plugin/plugin.json"
    basics_manifest.parent.mkdir(parents=True, exist_ok=True)
    basics_manifest.write_text(json.dumps({"name": "agent-basics", "version": "1.0.0"}), encoding="utf-8")
    claude_plugin_root = home / "claude-plugin"
    claude_plugin_script = claude_plugin_root / "agent_toolkit" / "agents_server_mcp.py"
    claude_plugin_script.parent.mkdir(parents=True, exist_ok=True)
    claude_plugin_script.write_text("agents server\n", encoding="utf-8")
    installed_plugins = home / ".claude" / "plugins" / "installed_plugins.json"
    installed_plugins.parent.mkdir(parents=True, exist_ok=True)
    installed_plugins.write_text(
        json.dumps(
            {
                "plugins": {
                    "agent-toolkit@ak110-dotfiles": [
                        {"installPath": str(claude_plugin_root)},
                    ]
                }
            }
        ),
        encoding="utf-8",
    )
    if before_version != "__missing__":
        old_cache = effective_codex_home / "plugins/cache/ak110-dotfiles/agent-toolkit" / before_version / "scripts"
        old_cache.mkdir(parents=True, exist_ok=True)
        (old_cache / "hook.py").write_text("old hook\n", encoding="utf-8")
    env = {
        "HOME": str(home),
        "TMPDIR": str(home.parent),
        "PATH": os.pathsep.join(path_parts),
        "DOTFILES_RAW_BASE_URL": raw_base_url,
        "CLI_STUB_LOG": str(stub_log),
        "STUB_FAIL_PATTERN": fail_pattern,
        "CODEX_BASICS_FAULT": "",
        "CODEX_BASICS_ADDED": str(stub_log.with_suffix(".basics-added")),
        "CODEX_PLUGIN_STATE_FILE": str(stub_log.with_suffix(".codex-plugin-state")),
        "CODEX_PLUGIN_BEFORE_VERSION": before_version,
        "CODEX_PLUGIN_BEFORE_ENABLED": before_enabled,
        "CODEX_PLUGIN_BEFORE_JSON": codex_plugin_before_json,
        "CODEX_PLUGIN_AFTER_VERSION": after_version,
        "CODEX_PLUGIN_AFTER_ENABLED": after_enabled,
        "CODEX_DAEMON_RUNNING": "1" if codex_daemon_running else "0",
        "CODEX_HOME": str(effective_codex_home),
        "CODEX_PLUGIN_CACHE_ROOT": str(effective_codex_home / "plugins/cache/ak110-dotfiles/agent-toolkit"),
        "CODEX_STUB_CONFLICT_VERSION": conflict_version,
        "CODEX_STUB_CREATE_CACHE": "1" if create_cache else "0",
        "CODEX_STUB_DELETE_CACHE_BEFORE_FAILURE": "1" if delete_cache_before_failure else "0",
        "STUB_MARKETPLACE_ROOT": str(marketplace_root),
        **(extra_env or {}),
    }
    command = (
        ["bash", str(INSTALL_SH)]
        if kind == "sh"
        else ["pwsh", "-NoProfile", "-NonInteractive", "-File", str(ps1_script or INSTALL_PS1)]
    )
    if basics_only:
        command.append("--basics-only" if kind == "sh" else "-BasicsOnly")
    return subprocess.run(command, cwd=cwd, env=env, check=check, capture_output=True, text=True)


def read_log_lines(log_path: pathlib.Path) -> list[str]:
    return [line for line in log_path.read_text(encoding="utf-8").splitlines() if line]


WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "ci.yaml"


def workflow_mapping(value: object) -> dict[str, object]:
    assert isinstance(value, dict)
    return typing.cast(dict[str, object], value)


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
        catch (Exception error) {
            throw new InvalidOperationException("次の操作: 試験のstdout/stderrとdriver.ps1を確認し、"
                + "native Processとreaderの残存を回収して再実行してください。", error);
        }
        finally { process.Dispose(); disposed = true; }
    }
}
'@
"""
