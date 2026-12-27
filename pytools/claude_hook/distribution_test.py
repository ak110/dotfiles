import json
import os
import pathlib
import re
import subprocess
import sysconfig

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
_MANAGED_SETTINGS = _REPO_ROOT / "share" / "claude_settings_json_managed.posix.json"
_SUBCOMMAND_PATTERN = re.compile(r"dotfiles-claude-hook\s+([a-z_]+)\b")


def _registered_subcommands() -> list[str]:
    settings = json.loads(_MANAGED_SETTINGS.read_text(encoding="utf-8"))
    subcommands: list[str] = []
    for groups in settings["hooks"].values():
        for group in groups:
            for hook in group["hooks"]:
                command = hook["command"]
                if "dotfiles-claude-hook" not in command:
                    continue
                match = _SUBCOMMAND_PATTERN.search(command)
                if match is None:
                    raise AssertionError(f"フックのサブコマンドを抽出できない: {command}")
                subcommands.append(match.group(1))
    return list(dict.fromkeys(subcommands))


def _run_hook(subcommand: str, payload: object) -> subprocess.CompletedProcess[str]:

    executable = pathlib.Path(sysconfig.get_path("scripts")) / (
        "dotfiles-claude-hook.exe" if os.name == "nt" else "dotfiles-claude-hook"
    )
    return subprocess.run(
        [str(executable), subcommand],
        input=json.dumps(payload, ensure_ascii=False),
        capture_output=True,
        check=False,
        cwd=_REPO_ROOT,
        encoding="utf-8",
        timeout=15,
    )


class TestDistributionPath:
    def test_registered_subcommands_run_without_traceback(self):
        subcommands = _registered_subcommands()
        assert subcommands
        for subcommand in subcommands:
            result = _run_hook(subcommand, {})
            assert result.returncode == 0, result.stderr
            assert "Traceback" not in result.stderr

    def test_powershell_directive_check_warns(self):
        result = _run_hook(
            "pretooluse",
            {
                "tool_name": "Write",
                "tool_input": {
                    "file_path": "example.ps1",
                    "content": "Write-Host 'missing directives'\n",
                },
            },
        )
        assert result.returncode == 0, result.stderr
        output = json.loads(result.stdout)["hookSpecificOutput"]
        assert output.keys() == {"hookEventName", "additionalContext"}
        assert "Set-StrictMode" in output["additionalContext"]
        assert "Traceback" not in result.stderr

    def test_plain_write_passes(self):
        result = _run_hook(
            "pretooluse",
            {
                "tool_name": "Write",
                "tool_input": {
                    "file_path": "example.txt",
                    "content": "plain text\n",
                },
            },
        )
        assert result.returncode == 0, result.stderr
        assert "Traceback" not in result.stderr
