import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from pytools._internal import update_claude_settings as mod
from pytools._internal.update_claude_settings import update_claude_settings
from pytools._internal.update_claude_settings_test_helpers import (
    _PROD_MANAGED_SETTINGS,
    _PROD_MANAGED_SETTINGS_FILES,
    _PROD_POSTTOOLUSE_SCRIPT,
    _PROD_PRETOOLUSE_SCRIPT,
)


class TestProductionManagedSettings:
    @pytest.mark.parametrize("suffix", ["posix", "win32"])
    def test_personal_stop_hooks_match_platform_contract(self, suffix: str):
        path = _PROD_MANAGED_SETTINGS.with_suffix(f".{suffix}.json")
        data = json.loads(path.read_text(encoding="utf-8"))
        assert "Stop" not in data["hooks"]
        assert all(group.get("matcher") != "AskUserQuestion" for group in data["hooks"]["PreToolUse"])

    def test_managed_settings_declares_no_deny_rules(self):
        data = json.loads(_PROD_MANAGED_SETTINGS.read_text(encoding="utf-8"))
        assert "deny" not in data["permissions"]

    @pytest.mark.parametrize("hook_exit_code", [0, 1, 2])
    def test_posix_hook_commands_preserve_exit_contract(self, tmp_path: Path, hook_exit_code: int) -> None:
        path = _PROD_MANAGED_SETTINGS.with_suffix(".posix.json")
        command = json.loads(path.read_text(encoding="utf-8"))["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        args_path = tmp_path / "hook-args.json"
        hook_path = bin_dir / "dotfiles-claude-hook"
        hook_path.write_text(
            '#!/bin/sh\nprintf \'%s\' "$1" > "$HOOK_ARGS_PATH"\nexit "$HOOK_EXIT_CODE"\n',
            encoding="utf-8",
        )
        hook_path.chmod(0o755)
        env = os.environ.copy()
        env.update(
            {
                "PATH": os.pathsep.join((str(bin_dir), "/usr/bin", "/bin")),
                "HOOK_ARGS_PATH": str(args_path),
                "HOOK_EXIT_CODE": str(hook_exit_code),
            }
        )

        result = subprocess.run(["/bin/sh", "-c", command], check=False, env=env)

        assert result.returncode == 0
        assert args_path.read_text(encoding="utf-8") == "pretooluse"

    def test_posix_hook_commands_allow_missing_console_script(self, tmp_path: Path) -> None:
        path = _PROD_MANAGED_SETTINGS.with_suffix(".posix.json")
        command = json.loads(path.read_text(encoding="utf-8"))["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
        empty_bin = tmp_path / "bin"
        empty_bin.mkdir()
        env = os.environ.copy()
        env["PATH"] = os.pathsep.join((str(empty_bin), "/usr/bin", "/bin"))

        result = subprocess.run(["/bin/sh", "-c", command], check=False, env=env, capture_output=True)

        assert result.returncode == 0
        assert result.stdout == b""
        assert result.stderr == b""

    # test-copy-contract: Windows PowerShell 5.1が読む配布PreToolUseスクリプトのBOM付きUTF-8/CRLF形式を保つ。
    def test_windows_pretooluse_script_uses_bom_and_crlf(self):
        raw = _PROD_PRETOOLUSE_SCRIPT.read_bytes()
        assert raw.startswith(b"\xef\xbb\xbf")
        assert b"\r\n" in raw
        assert b"\n" not in raw.replace(b"\r\n", b"")

    # test-copy-contract: Windows PowerShell 5.1が読む配布PostToolUseスクリプトのBOM付きUTF-8/CRLF形式を保つ。
    def test_windows_posttooluse_script_uses_bom_and_crlf(self):
        raw = _PROD_POSTTOOLUSE_SCRIPT.read_bytes()
        assert raw.startswith(b"\xef\xbb\xbf")
        assert b"\r\n" in raw
        assert b"\n" not in raw.replace(b"\r\n", b"")

    @pytest.mark.linux_vm
    @pytest.mark.parametrize(("hook_exit_code", "expected_exit_code"), [(0, 0), (1, 0), (2, 0)])
    @pytest.mark.parametrize("invocation", ["direct", "bash"])
    def test_windows_pretooluse_script_runs_via_pwsh(
        self,
        tmp_path: Path,
        hook_exit_code: int,
        expected_exit_code: int,
        invocation: str,
    ) -> None:
        pwsh = shutil.which("pwsh")
        if pwsh is None:
            pytest.skip("pwshを利用できないためPowerShell実行時テストを省略する")

        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        args_path = tmp_path / f"hook-args-{invocation}-{hook_exit_code}.json"
        stub_path = tmp_path / "hook_stub.py"
        stub_path.write_text(
            """import json
import os
import sys
from pathlib import Path

Path(os.environ["HOOK_ARGS_PATH"]).write_text(json.dumps(sys.argv[1:]), encoding="utf-8")
sys.exit(int(os.environ["HOOK_EXIT_CODE"]))
""",
            encoding="utf-8",
        )
        hook_path = bin_dir / "dotfiles-claude-hook"
        hook_path.write_text(
            f"#!{sys.executable}\nimport runpy\nrunpy.run_path({str(stub_path)!r}, run_name='__main__')\n",
            encoding="utf-8",
        )
        hook_path.chmod(0o755)
        (bin_dir / "dotfiles-claude-hook.cmd").write_text(
            f'@"{sys.executable}" "{stub_path}" %*\r\n',
            encoding="utf-8",
        )

        env = os.environ.copy()
        env.update(
            {
                "PATH": os.pathsep.join((str(bin_dir), env["PATH"])),
                "HOOK_ARGS_PATH": str(args_path),
                "HOOK_EXIT_CODE": str(hook_exit_code),
            }
        )
        direct_command = [pwsh, "-NoProfile", "-File", str(_PROD_PRETOOLUSE_SCRIPT)]
        if invocation == "direct":
            command = direct_command
        else:
            bash = shutil.which("bash")
            if bash is None:
                pytest.skip("bashを利用できないためシェル経由のPowerShell実行時テストを省略する")
            command = [bash, "-c", shlex.join(direct_command)]

        result = subprocess.run(command, check=False, env=env, capture_output=True, text=True)

        assert result.returncode == expected_exit_code
        assert json.loads(args_path.read_text(encoding="utf-8")) == ["pretooluse"]

    @pytest.mark.linux_vm
    def test_windows_pretooluse_script_allows_missing_console_script(self, tmp_path: Path) -> None:
        pwsh = shutil.which("pwsh")
        if pwsh is None:
            pytest.skip("pwshを利用できないためPowerShell実行時テストを省略する")
        empty_bin = tmp_path / "bin"
        empty_bin.mkdir()
        env = os.environ.copy()
        env["PATH"] = str(empty_bin)

        result = subprocess.run(
            [pwsh, "-NoProfile", "-File", str(_PROD_PRETOOLUSE_SCRIPT)],
            check=False,
            env=env,
        )

        assert result.returncode == 0

    @pytest.mark.linux_vm
    @pytest.mark.parametrize("hook_exit_code", [0, 1, 2])
    def test_windows_posttooluse_command_always_succeeds(self, tmp_path: Path, hook_exit_code: int) -> None:
        pwsh = shutil.which("pwsh")
        if pwsh is None:
            pytest.skip("pwshを利用できないためPowerShell実行時テストを省略する")
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        hook_path = bin_dir / "dotfiles-claude-hook"
        hook_path.write_text(f"#!/bin/sh\nexit {hook_exit_code}\n", encoding="utf-8")
        hook_path.chmod(0o755)
        env = os.environ.copy()
        env["PATH"] = os.pathsep.join((str(bin_dir), "/usr/bin", "/bin"))

        result = subprocess.run([pwsh, "-NoProfile", "-File", str(_PROD_POSTTOOLUSE_SCRIPT)], check=False, env=env)

        assert result.returncode == 0

    @pytest.mark.linux_vm
    def test_windows_posttooluse_command_allows_missing_console_script(self, tmp_path: Path) -> None:
        pwsh = shutil.which("pwsh")
        if pwsh is None:
            pytest.skip("pwshを利用できないためPowerShell実行時テストを省略する")
        empty_bin = tmp_path / "bin"
        empty_bin.mkdir()
        env = os.environ.copy()
        env["PATH"] = str(empty_bin)

        result = subprocess.run(
            [pwsh, "-NoProfile", "-File", str(_PROD_POSTTOOLUSE_SCRIPT)],
            check=False,
            env=env,
            capture_output=True,
        )

        assert result.returncode == 0
        assert result.stdout == b""
        assert result.stderr == b""

    def test_windows_hook_generation_quotes_home_path_with_spaces(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: Path("C:\\Users\\Aki User")))
        target_path = tmp_path / "settings.json"
        update_claude_settings(
            _PROD_MANAGED_SETTINGS,
            target_path,
            overrides=[_PROD_MANAGED_SETTINGS.with_suffix(".win32.json")],
            removed_hook_substrings=(),
            removed_env_keys=(),
            removed_list_item_substrings=(),
        )

        data = json.loads(target_path.read_text(encoding="utf-8"))
        commands = [
            hook["command"] for group in data["hooks"]["PreToolUse"] for hook in group["hooks"] if hook.get("type") == "command"
        ]
        assert len(commands) == 1
        assert '-File "C:/Users/Aki User\\dotfiles\\libexec\\claude-hook-pretooluse.ps1"' in commands[0]
        assert data["hooks"]["Notification"] == [
            {"matcher": mod._INPUT_BELL_MATCHER, "hooks": [{"type": "command", "command": mod._BELL_COMMAND}]}
        ]

    def test_posix_personal_hooks_converge_to_single_current_registration(self, tmp_path: Path) -> None:
        current = json.loads(_PROD_MANAGED_SETTINGS.with_suffix(".posix.json").read_text(encoding="utf-8"))["hooks"]
        current_pretooluse = current["PreToolUse"][0]["hooks"][0]["command"]
        existing_hooks = {
            "PreToolUse": [
                {
                    "matcher": "Write|Edit|MultiEdit",
                    "hooks": [
                        {
                            "type": "command",
                            "command": "sh -c 'dotfiles-claude-hook pretooluse; code=$?; [ $code -eq 2 ] && exit 2 || exit 0'",
                        }
                    ],
                },
                {"matcher": "Write|Edit|MultiEdit", "hooks": [{"type": "command", "command": current_pretooluse}]},
            ],
            "PostToolUse": [
                {
                    "matcher": "Skill|Read",
                    "hooks": [{"type": "command", "command": "sh -c 'dotfiles-claude-hook posttooluse; exit 0'"}],
                },
                {
                    "matcher": "Skill|Read",
                    "hooks": [
                        {
                            "type": "command",
                            "command": (
                                "sh -c 'command -v dotfiles-claude-hook >/dev/null 2>&1 || exit 0; "
                                "dotfiles-claude-hook posttooluse; exit 0'"
                            ),
                        }
                    ],
                },
            ],
            "Stop": [
                {"hooks": [{"type": "command", "command": "sh -c 'dotfiles-claude-hook stop_bell; exit 0'"}]},
            ],
        }
        target_path = tmp_path / "settings.json"
        target_path.write_text(json.dumps({"hooks": existing_hooks}), encoding="utf-8")

        update_claude_settings(
            _PROD_MANAGED_SETTINGS, target_path, overrides=[_PROD_MANAGED_SETTINGS.with_suffix(".posix.json")]
        )

        hooks = json.loads(target_path.read_text(encoding="utf-8"))["hooks"]
        personal = {
            event: [hook["command"] for group in groups for hook in group["hooks"] if "dotfiles-claude-hook" in hook["command"]]
            for event, groups in hooks.items()
        }
        assert personal["PreToolUse"] == [current_pretooluse]
        assert "Stop" not in hooks
        assert not personal.get("PostToolUse")


class TestManagedAutoModeSchema:
    def test_subkeys_match_official_schema_snapshot(self) -> None:
        allowed = {"allow", "soft_deny", "environment", "hard_deny", "classifyAllShell"}
        for path in _PROD_MANAGED_SETTINGS_FILES:
            data = json.loads(path.read_text(encoding="utf-8"))
            if "autoMode" in data:
                assert set(data["autoMode"]) <= allowed, path


class TestManagedAutoModeAllowLabelFormat:
    def test_all_entries_match_labeled_format(self) -> None:
        managed = json.loads(_PROD_MANAGED_SETTINGS.read_text(encoding="utf-8"))
        allow = managed["autoMode"]["allow"]
        unlabeled = [item for item in allow if item != "$defaults" and not mod._LABELED_LIST_ITEM_PATTERN.match(item)]
        assert unlabeled == []

    def test_labels_are_unique(self) -> None:
        managed = json.loads(_PROD_MANAGED_SETTINGS.read_text(encoding="utf-8"))
        allow = managed["autoMode"]["allow"]
        labels = [match.group(1) for item in allow if (match := mod._LABELED_LIST_ITEM_PATTERN.match(item))]
        assert len(labels) == len(set(labels))
