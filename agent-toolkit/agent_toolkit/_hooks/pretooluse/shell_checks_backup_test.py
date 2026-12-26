import pathlib

import pytest

from agent_toolkit._testing.pretooluse_support import _additional_context, _plan_file_state_env, _run

_NOTICE = "一時領域（managed-temp）の外へ退避の複製"
_REPORTED = "cp -p ~/.config/agent-toolkit/config.json ~/.cache/agent-toolkit/config.json.bak-20261208"


def _warns(tmp_path: pathlib.Path, command: str) -> bool:
    result = _run(
        {"tool_name": "Bash", "tool_input": {"command": command}, "session_id": "backup-copy", "cwd": str(tmp_path)},
        env_overrides=_plan_file_state_env(tmp_path),
    )
    assert result.returncode == 0, result.stderr
    return _NOTICE in _additional_context(result)


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        (_REPORTED, True),
        ("sudo install -m 644 nginx.conf /etc/nginx/nginx.conf.ORIG", True),
        ("cp -t /root/backup a.conf", True),
        ("cp -p ~/.config/a.json /home/u/.cache/agent-toolkit/managed-temp/s/a.json.bak", False),
        ("T=/home/u/.cache/agent-toolkit/managed-temp/s; cp -p a.json $T/a.json.bak", False),
        ('cp -p a.json "$WORK/a.json.bak"', False),
        ("cd /home/u/.cache/agent-toolkit/managed-temp/s/x && cp a.py ../a.py.bak", False),
        ("cd /home/u/.cache/agent-toolkit/managed-temp/s && cp a.py ../../../a.py.bak", True),
        ('cp -p ~/.config/a.json "$WORK/a.json.bak"', False),
        ('cp -p ~/.config/a.json -t "$WORK/backup"', False),
        ("cp -p a.json ~/a.json.bak", True),
        ("cp -t ~/backup a.json", True),
        ('cd "$WORK" && cp a.py a.py.bak', False),
        ("cd /etc && cp a.conf a.conf.bak", True),
        ("cp /etc/a /etc/a.bak.$(date +%F)", True),
        ("cp -a /etc/a /etc/a.$(date +%F).bak", True),
        ("sudo cp /etc/a /etc/a.bak.`date +%s`", True),
        ("cd /etc && cp a a.bak.$(date +%F)", True),
        ("ssh host bash <<'E'\ncp /etc/a /etc/a.bak.$(date +%F)\nE", True),
        ('T=/home/u/.cache/agent-toolkit/managed-temp/s; cp a "$T/a.bak.$(date +%F)"', False),
        ('cp "$F" "$F.bak"', False),
        ("cp a.conf b.conf", False),
        ("mv a.conf.bak a.conf", False),
    ],
)
def test_local_backup_copy_outside_temp(tmp_path: pathlib.Path, command: str, *, expected: bool) -> None:
    assert _warns(tmp_path, command) is expected


@pytest.mark.parametrize(
    ("script", "expected"),
    [
        (f"set -e\n{_REPORTED}\npython3 edit.py\n", True),
        ("cp -p ~/.config/a.json /home/u/.cache/agent-toolkit/managed-temp/s/a.json.bak\n", False),
        ("cp a.json a.json.bak\n", True),
    ],
)
@pytest.mark.parametrize(
    "form",
    [
        "ssh host bash -s < {path}",
        "ssh host 'bash -s' < {path}",
        "cat {path} | ssh host sh -s",
        "ssh host pwsh - < {path}",
        "LC_ALL=C ssh host bash -s < {path}",
        "ssh \\\n  host bash -s < {path}",
    ],
)
def test_script_passed_to_remote_shell(tmp_path: pathlib.Path, script: str, form: str, *, expected: bool) -> None:
    path = tmp_path / "remote.sh"
    path.write_text(script, encoding="utf-8")
    assert _warns(tmp_path, form.format(path="remote.sh")) is expected


@pytest.mark.parametrize(
    "launcher",
    ["ssh host bash -s", "ssh \\\n  host bash -s", "LC_ALL=C ssh host bash -s", "printf ok | ssh host 'bash -s'"],
)
def test_heredoc_passed_to_remote_shell(tmp_path: pathlib.Path, launcher: str) -> None:
    assert _warns(tmp_path, f"{launcher} <<'EOF'\n{_REPORTED}\nEOF")


def test_heredoc_not_passed_to_remote_shell_is_not_inspected(tmp_path: pathlib.Path) -> None:
    assert not _warns(tmp_path, f"ssh host bash -s <<'A'\nprintf '%s\\n' ok\nA\ncat <<'B'\n{_REPORTED}\nB")


def test_unreadable_script_and_remote_command_are_not_inspected(tmp_path: pathlib.Path) -> None:
    (tmp_path / "remote.sh").write_text(f"{_REPORTED}\n", encoding="utf-8")
    assert not _warns(tmp_path, "ssh host bash -s < missing.sh")
    assert not _warns(tmp_path, "ssh host bash -c true < remote.sh")


def test_heredoc_body_is_data_for_remote_script_lookup(tmp_path: pathlib.Path) -> None:
    (tmp_path / "remote.sh").write_text(f"{_REPORTED}\n", encoding="utf-8")
    remote = "ssh host bash -s < remote.sh"
    assert not _warns(tmp_path, f"cat > memo.md <<'E'\n{remote}\nE")
    assert _warns(tmp_path, f"cat > memo.md <<'E'\nit's a memo\nE\n{remote}")
