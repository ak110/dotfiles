import os
import pathlib
import re
import subprocess
import sys

import pytest

from _test_helpers import read_pty_output

REPO_ROOT = pathlib.Path(__file__).resolve().parent
BASHRC = REPO_ROOT / ".chezmoi-source" / "dot_bashrc"
BASH_PROFILE = REPO_ROOT / ".chezmoi-source" / "dot_bash_profile"


def test_claude_snapshot_defers_bashrc_to_its_explicit_source(tmp_path: pathlib.Path) -> None:
    bashrc = tmp_path / ".bashrc"
    bashrc.write_text("printf '%s\\n' bashrc-loaded\n", encoding="utf-8")
    snapshot = f'SNAPSHOT_FILE=synthetic\n\n      source "{bashrc}" < /dev/null\n      :'
    inactive = f'SNAPSHOT_FILE=synthetic\nif false; then\n      source "{bashrc}" < /dev/null\nfi\n:'
    for command, claude, count in ((snapshot, "1", 1), (snapshot, "", 2), (":", "1", 1), (inactive, "1", 1)):
        completed = subprocess.run(
            ["/bin/bash", "--noprofile", "--norc", "-c", command],
            check=True,
            capture_output=True,
            text=True,
            env={"HOME": str(tmp_path), "BASH_ENV": str(BASH_PROFILE), "CLAUDECODE": claude},
        )
        assert completed.stdout.splitlines() == ["bashrc-loaded"] * count


def _write_completion_stub(path: pathlib.Path, *, fails: bool = False) -> None:
    exit_code = 1 if fails else 0
    path.write_text(
        "#!/bin/sh\n"
        'printf "%s\\n" "${MISE_AUTO_INSTALL-unset}" >> "$COMPLETION_CALL_LOG"\n'
        "printf ': # generated completion\\n'\n"
        f"exit {exit_code}\n",
        encoding="utf-8",
    )
    path.chmod(0o755)


def test_interactive_startup_does_not_list_work_items(tmp_path: pathlib.Path) -> None:
    home = tmp_path / "home"
    bin_dir = home / ".local/bin"
    bin_dir.mkdir(parents=True)
    call_log = home / "atk-calls"
    atk_stub = bin_dir / "atk"
    atk_stub.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$ATK_CALL_LOG"\n', encoding="utf-8")
    atk_stub.chmod(0o755)

    completed = subprocess.run(
        ["/bin/bash", "--noprofile", "--norc", "-i", "-c", '. "$1"', "bash", str(BASHRC)],
        capture_output=True,
        text=True,
        env={"HOME": str(home), "PATH": f"{bin_dir}:/usr/bin:/bin", "TERM": "dumb", "ATK_CALL_LOG": str(call_log)},
        check=False,
    )

    assert completed.returncode == 0
    assert not call_log.exists()


def test_claude_wrapper_preserves_exit_without_screen_commands(tmp_path: pathlib.Path) -> None:
    home = tmp_path / "home"
    bin_dir = home / ".local/bin"
    bin_dir.mkdir(parents=True)
    claude = bin_dir / "claude"
    claude.write_text('#!/bin/sh\nprintf "claude:%s\\n" "$1"\nexit "$2"\n', encoding="utf-8")
    claude.chmod(0o755)
    for name in ("c", "clear", "reset"):
        stub = bin_dir / name
        stub.write_text(f'#!/bin/sh\nprintf "screen:{name}\\n"\n', encoding="utf-8")
        stub.chmod(0o755)
    for code in (0, 7):
        result = subprocess.run(
            ["/bin/bash", "--noprofile", "--norc", "-i", "-c", '. "$1"\nclaude argument "$2"', "bash", str(BASHRC), str(code)],
            capture_output=True,
            text=True,
            env={"HOME": str(home), "PATH": f"{bin_dir}:/usr/bin:/bin", "TERM": "dumb"},
            check=False,
        )
        assert result.returncode == code
        assert "claude:argument" in result.stdout
        assert "screen:" not in result.stdout


def test_completion_generation_is_cached_and_disables_mise_auto_install(tmp_path: pathlib.Path) -> None:
    home = tmp_path / "home"
    fake_bin = home / "fake-bin"
    fake_bin.mkdir(parents=True)
    uv_stub = fake_bin / "uv"
    call_log = home / "completion-calls"
    cache_home = home / "cache"
    _write_completion_stub(uv_stub)
    env = {
        "HOME": str(home),
        "PATH": f"{fake_bin}:/usr/bin:/bin",
        "TERM": "dumb",
        "XDG_CACHE_HOME": str(cache_home),
        "COMPLETION_CALL_LOG": str(call_log),
    }

    completed = subprocess.run(
        [
            "/bin/bash",
            "--noprofile",
            "--norc",
            "-i",
            "-c",
            '. "$1"\n. "$1"\nprintf "mise-auto-install:%s\\n" "${MISE_AUTO_INSTALL-unset}"',
            "bash",
            str(BASHRC),
        ],
        check=True,
        capture_output=True,
        text=True,
        cwd=home,
        env=env,
    )
    assert call_log.read_text(encoding="utf-8").splitlines() == ["false"]
    assert "mise-auto-install:unset" in completed.stdout.splitlines()

    cache_file = cache_home / "dotfiles" / "bash-completion" / "uv.bash"
    newer = cache_file.stat().st_mtime_ns + 1_000_000_000
    os.utime(uv_stub, ns=(newer, newer))

    subprocess.run(
        ["/bin/bash", "--noprofile", "--norc", "-i", "-c", '. "$1"', "bash", str(BASHRC)],
        check=True,
        capture_output=True,
        text=True,
        cwd=home,
        env=env,
    )
    assert call_log.read_text(encoding="utf-8").splitlines() == ["false", "false"]


def test_failed_completion_generation_leaves_no_cache_and_continues(tmp_path: pathlib.Path) -> None:
    home = tmp_path / "home"
    fake_bin = home / "fake-bin"
    fake_bin.mkdir(parents=True)
    call_log = home / "completion-calls"
    cache_home = home / "cache"
    _write_completion_stub(fake_bin / "uv", fails=True)

    completed = subprocess.run(
        ["/bin/bash", "--noprofile", "--norc", "-i", "-c", '. "$1"\nprintf "continued\\n"', "bash", str(BASHRC)],
        check=True,
        capture_output=True,
        text=True,
        cwd=home,
        env={
            "HOME": str(home),
            "PATH": f"{fake_bin}:/usr/bin:/bin",
            "TERM": "dumb",
            "XDG_CACHE_HOME": str(cache_home),
            "COMPLETION_CALL_LOG": str(call_log),
        },
    )

    assert "continued" in completed.stdout.splitlines()
    cache_dir = cache_home / "dotfiles" / "bash-completion"
    assert not list(cache_dir.glob("uv.bash*"))


def test_fixed_paths_are_ordered_and_idempotent(tmp_path: pathlib.Path) -> None:
    home = tmp_path / "home"
    fixed_home_paths = [
        home / ".cargo" / "bin",
        home / ".local" / "bin",
        home / "bin",
        home / "dotfiles" / "bin",
        home / "dotfiles" / "agent-toolkit" / "scripts",
        home / ".poetry" / "bin",
    ]
    for path in fixed_home_paths:
        path.mkdir(parents=True)

    initial_parts = [
        "/external-a",
        "/external-dup",
        "",
        str(home / ".local" / "bin"),
        "/external-dup",
        "/external-b",
    ]
    script = '. "$1"\nfirst=$PATH\n. "$1"\nprintf "%s\\n%s\\n" "$first" "$PATH"\n'
    completed = subprocess.run(
        ["/bin/bash", "--noprofile", "--norc", "-c", script, "bash", str(BASHRC)],
        check=True,
        capture_output=True,
        text=True,
        env={"HOME": str(home), "PATH": ":".join(initial_parts), "TERM": "dumb"},
    )
    first, second = completed.stdout.splitlines()

    expected_parts = [
        str(home / ".poetry" / "bin"),
        str(home / "bin"),
        str(home / ".cargo" / "bin"),
    ]
    cuda_bin = pathlib.Path("/usr/local/cuda/bin")
    if cuda_bin.is_dir():
        expected_parts.append(str(cuda_bin))
    expected_parts.extend(initial_parts)
    expected_parts.extend(
        [
            str(home / "dotfiles" / "bin"),
            str(home / "dotfiles" / "agent-toolkit" / "scripts"),
        ]
    )
    expected = ":".join(expected_parts)

    assert first == expected
    assert second == expected
    assert first.split(":").count("/external-dup") == 2
    assert "" in first.split(":")


def test_noninteractive_mise_uses_normal_activation(tmp_path: pathlib.Path) -> None:
    home = tmp_path / "home"
    fake_bin = home / "fake-bin"
    fake_bin.mkdir(parents=True)
    call_log = home / "mise-calls"
    mise_stub = fake_bin / "mise"
    mise_stub.write_text(
        '#!/bin/sh\nprintf "%s\\n" "$*" >> "$MISE_CALL_LOG"\nprintf "export MISE_ACTIVATED=1\\n"\n',
        encoding="utf-8",
    )
    mise_stub.chmod(0o755)

    completed = subprocess.run(
        [
            "/bin/bash",
            "--noprofile",
            "--norc",
            "-c",
            '. "$1"\nprintf "activated:%s\\n" "${MISE_ACTIVATED-unset}"',
            "bash",
            str(BASHRC),
        ],
        check=True,
        capture_output=True,
        text=True,
        cwd=home,
        env={
            "HOME": str(home),
            "PATH": str(fake_bin),
            "TERM": "dumb",
            "MISE_CALL_LOG": str(call_log),
        },
    )

    assert call_log.read_text(encoding="utf-8").splitlines() == ["activate bash"]
    assert completed.stdout.splitlines() == ["activated:1"]


@pytest.mark.parametrize(
    ("interactive", "mise_node", "loaded"),
    [(False, True, "--no-use"), (False, False, "use"), (True, True, "use")],
)
def test_nvm_selects_no_node_only_when_noninteractive_mise_provides_it(
    tmp_path: pathlib.Path, interactive: bool, mise_node: bool, loaded: str
) -> None:
    home = tmp_path / "home"
    system_bin, mise_bin = home / "system-bin", home / ".local/share/mise/installs/node/26.0.0/bin"
    nvm_dir = home / ".nvm"
    for directory in (system_bin, mise_bin, nvm_dir):
        directory.mkdir(parents=True)
    activation = f'export PATH="{mise_bin}:$PATH"' if mise_node else ":"
    for path, body in (
        (system_bin / "node", ""),
        (mise_bin / "node", ""),
        (system_bin / "mise", f"printf '%s\\n' '{activation}'\n"),
    ):
        path.write_text(f"#!/bin/sh\n{body}", encoding="utf-8")
        path.chmod(0o755)
    (nvm_dir / "nvm.sh").write_text('NVM_LOADED=use; [ "${1-}" != --no-use ] || NVM_LOADED=$1\n', encoding="utf-8")
    nvm_bin = nvm_dir / "versions/node/v22.0.0/bin"
    nvm_bin.mkdir(parents=True)
    for name in ("node", "nvm-global"):
        (nvm_bin / name).write_text("#!/bin/sh\n", encoding="utf-8")
        (nvm_bin / name).chmod(0o755)

    completed = subprocess.run(
        [
            "/bin/bash",
            "--noprofile",
            "--norc",
            *(["-i"] if interactive else []),
            "-c",
            '. "$1"\nprintf "nvm:%s:%s\\n" "${NVM_LOADED-unset}" "$NVM_DIR"\n'
            'printf "command:%s\\n" "$(command -v node)" "$(command -v nvm-global)"',
            "bash",
            str(BASHRC),
        ],
        check=True,
        capture_output=True,
        text=True,
        cwd=home,
        env={"HOME": str(home), "PATH": f"{system_bin}:/usr/bin:/bin", "TERM": "dumb"},
    )

    lines = completed.stdout.splitlines()
    assert f"nvm:{loaded}:{nvm_dir}" in lines
    if not interactive:
        node = mise_bin if mise_node else nvm_bin
        assert [f"command:{node / 'node'}", f"command:{nvm_bin / 'nvm-global'}"] == lines[-2:]


_NONINTERACTIVE_LOADS = {
    ". ~/dotfiles/share/user.env": "代入だけのファイル",
    ". ~/.local/bin/env": "uvのPATHを足すだけのファイル",
    '*i*) [ -s "$NVM_DIR/nvm.sh" ] && \\. "$NVM_DIR/nvm.sh" ;;': "対話シェルだけが読む",
    'eval "$(mise activate bash)"': "nodeなどのPATH。1回のプロセス",
    '*/mise/installs/*) \\. "$NVM_DIR/nvm.sh" --no-use ;;': "nvmコマンドの定義だけ。約0.01秒",
    '*) \\. "$NVM_DIR/nvm.sh" ;;': "miseがnodeを出さないホストだけが読む",
}

_NONINTERACTIVE_PROGRAMS = {"mkdir": "一時ディレクトリの作成", "mise": "nodeなどのPATH"}
"""`nvm.sh`がnodeを選ぶ処理（1回約0.3秒のCPU）は、euryaleで約0.5コアを使い続けていた（2026年12月19日の実測）。
pyfltr: allow-comment(判断の理由)
"""

_MEASURE = (
    "エージェントのコマンドごとに動くため、`time bash -lc :`で増えるCPU時間を測り、対話シェルの節へ移せないかを先に確かめる。"
    "要る場合だけ、理由とともに一覧へ足す"
)


def _noninteractive_part() -> str:
    return BASHRC.read_text(encoding="utf-8").split("# ここまで非対話環境でも共通")[0]


# test-copy-contract: 対象のファイルがない環境では動かない条件付きの読み込みは、実行しても現れないため、ソースから見つける。
def test_noninteractive_startup_loads_only_what_was_measured() -> None:
    lines = [line.strip() for line in _noninteractive_part().splitlines() if not line.strip().startswith("#")]
    loads = {line for line in lines if re.search(r"(?:^|[\s;&(])(?:\\?\.|source|eval)\s", line)}
    unmeasured = loads - set(_NONINTERACTIVE_LOADS)
    assert not unmeasured, f"非対話のシェルの起動に、読み込みが増えた: {unmeasured}。{_MEASURE}"


@pytest.mark.parametrize(
    ("added", "program"),
    [
        ("", None),
        ("git config --global --get user.name >/dev/null", "git"),
        ("direnv export bash >/dev/null", "direnv"),
        ("command -v node >/dev/null && node --version >/dev/null", "node"),
        ("python3 -c pass", "python3"),
        ('eval "$(direnv hook bash)"', "direnv"),
        ("/usr/bin/git --version >/dev/null", "git"),
        ("[ -x ~/.local/bin/direnv ] && ~/.local/bin/direnv export bash", "direnv"),
    ],
)
def test_noninteractive_startup_runs_only_what_was_measured(tmp_path: pathlib.Path, added: str, program: str | None) -> None:
    home, stubs, started = tmp_path / "home", tmp_path / "stubs", tmp_path / "started"
    node = home / ".local/share/mise/installs/node/26.0.0/bin"
    for directory in (stubs, node):
        directory.mkdir(parents=True)
    for path, body in (
        (stubs / "mkdir", '/bin/mkdir "$@"'),
        (stubs / "mise", f"printf 'export PATH=\"%s:$PATH\"\\n' '{node}'"),
        (node / "node", ""),
    ):
        path.write_text(f"#!/bin/sh\necho {path.name} >>'{started}'\n{body}\n", encoding="utf-8")
        path.chmod(0o755)
    part = tmp_path / "bashrc"
    part.write_text(f"{_noninteractive_part()}\n{added}\n", encoding="utf-8")
    script = f"""
command_not_found_handle() {{ echo "$1" >>'{started}'; }}
command() {{ if [ "$1" = -v ]; then builtin command -v "$2" || echo "$2"; else builtin command "$@"; fi; }}
[ () {{ [[ "$1" == -x ]] || builtin [ "$@"; }}
set -T
trap 'word="${{BASH_COMMAND%% *}}"; [[ "$word" != */* || "$word" == *=* ]] || echo "${{word##*/}}" >>"{started}"' DEBUG
. '{part}'
"""
    subprocess.run(
        ["/bin/bash", "--noprofile", "--norc", "-c", script],
        check=False,
        capture_output=True,
        cwd=home,
        env={"HOME": str(home), "PATH": str(stubs), "TERM": "dumb"},
    )

    unmeasured = set(started.read_text(encoding="utf-8").split()) - set(_NONINTERACTIVE_PROGRAMS)
    assert unmeasured == ({program} if program else set()), (
        f"非対話のシェルの起動に、プログラムの起動が増えた: {unmeasured}。{_MEASURE}"
    )


def test_enable_pyenv_keeps_existing_path_position(tmp_path: pathlib.Path) -> None:
    home = tmp_path / "home"
    pyenv_bin = home / ".pyenv" / "bin"
    pyenv_bin.mkdir(parents=True)
    fake_bin = home / "fake-bin"
    fake_bin.mkdir()
    call_log = home / "pyenv-calls"
    pyenv_stub = fake_bin / "pyenv"
    pyenv_stub.write_text(
        '#!/bin/sh\nprintf "%s\\n" "$*" >> "$PYENV_CALL_LOG"\n',
        encoding="utf-8",
    )
    pyenv_stub.chmod(0o755)

    initial_parts = ["/external-a", str(pyenv_bin), str(fake_bin), "/external-b"]
    script = '. "$1"\nfirst=$PATH\nenable-pyenv\nprintf "%s\\n%s\\n" "$first" "$PATH"\n'
    completed = subprocess.run(
        ["/bin/bash", "--noprofile", "--norc", "-i", "-c", script, "bash", str(BASHRC)],
        check=True,
        capture_output=True,
        text=True,
        cwd=home,
        env={
            "HOME": str(home),
            "PATH": ":".join(initial_parts),
            "PYENV_CALL_LOG": str(call_log),
            "TERM": "dumb",
        },
    )
    first, second = completed.stdout.splitlines()

    expected_parts: list[str] = []
    cuda_bin = pathlib.Path("/usr/local/cuda/bin")
    if cuda_bin.is_dir():
        expected_parts.append(str(cuda_bin))
    expected_parts.extend(initial_parts)
    expected = ":".join(expected_parts)

    assert first == expected
    assert second == expected
    assert second.split(":").count(str(pyenv_bin)) == 1
    assert call_log.read_text(encoding="utf-8").splitlines() == [
        "init -",
        "virtualenv-init -",
        "--version",
        "versions",
        "init -",
        "virtualenv-init -",
        "--version",
        "versions",
    ]


def test_tmux_command_state_uses_calling_pane_and_tracks_commands(
    tmp_path: pathlib.Path,
) -> None:
    home = tmp_path / "home"
    fake_bin = home / "fake-bin"
    fake_bin.mkdir(parents=True)
    call_log = home / "tmux-calls"
    tmux_stub = fake_bin / "tmux"
    tmux_stub.write_text(
        '#!/bin/sh\nprintf "%s\\n" "$*" >> "$TMUX_CALL_LOG"\n',
        encoding="utf-8",
    )
    tmux_stub.chmod(0o755)

    pane = "%known-pane"
    script = """\
. "$1"
_tmux_cmd_idle
printf 'first\\n'; printf 'second\\n'
_tmux_cmd_idle
printf 'third\\n'; printf 'fourth\\n'
_tmux_cmd_idle
"""
    subprocess.run(
        ["/bin/bash", "--noprofile", "--norc", "-i", "-c", script, "bash", str(BASHRC)],
        check=True,
        capture_output=True,
        text=True,
        cwd=home,
        env={
            "HOME": str(home),
            "PATH": str(fake_bin),
            "TERM": "dumb",
            "TMUX": "/tmp/tmux-test,1,0",
            "TMUX_PANE": pane,
            "TMUX_CALL_LOG": str(call_log),
        },
    )

    assert call_log.read_text(encoding="utf-8").splitlines() == [
        f"set-option -p -t {pane} -q @cmd_running 1",
        f"set-option -p -t {pane} -qu @cmd_running",
        f"set-option -p -t {pane} -q @cmd_running 1",
        f"set-option -p -t {pane} -qu @cmd_running",
        f"set-option -p -t {pane} -q @cmd_running 1",
        f"set-option -p -t {pane} -qu @cmd_running",
    ]


def test_tmux_command_state_prompt_hook_is_unique_and_gated(
    tmp_path: pathlib.Path,
) -> None:
    home = tmp_path / "home"
    fake_bin = home / "fake-bin"
    fake_bin.mkdir(parents=True)
    call_log = home / "tmux-calls"
    tmux_stub = fake_bin / "tmux"
    tmux_stub.write_text(
        '#!/bin/sh\nprintf "%s\\n" "$*" >> "$TMUX_CALL_LOG"\n',
        encoding="utf-8",
    )
    tmux_stub.chmod(0o755)

    prompt_script = """\
. "$1"
. "$1"
printf 'PROMPT:%s\\n' "$PROMPT_COMMAND"
"""
    completed = subprocess.run(
        [
            "/bin/bash",
            "--noprofile",
            "--norc",
            "-i",
            "-c",
            prompt_script,
            "bash",
            str(BASHRC),
        ],
        check=True,
        capture_output=True,
        text=True,
        cwd=home,
        env={
            "HOME": str(home),
            "PATH": str(fake_bin),
            "PROMPT_COMMAND": "",
            "TERM": "dumb",
            "TMUX": "/tmp/tmux-test,1,0",
            "TMUX_PANE": "%known-pane",
            "TMUX_CALL_LOG": str(call_log),
        },
    )
    prompt_line = next(line for line in completed.stdout.splitlines() if line.startswith("PROMPT:"))
    prompt_command = prompt_line.removeprefix("PROMPT:")

    assert prompt_command.startswith("_show_status;history -a;")
    assert prompt_command.endswith("_tmux_cmd_idle;")
    assert prompt_command.count("_tmux_cmd_idle;") == 1

    outside_call_log = home / "tmux-outside-calls"
    outside_script = """\
. "$1"
printf 'PROMPT:%s\\n' "$PROMPT_COMMAND"
printf 'DEBUG:%s\\n' "$(trap -p DEBUG)"
"""
    outside = subprocess.run(
        [
            "/bin/bash",
            "--noprofile",
            "--norc",
            "-i",
            "-c",
            outside_script,
            "bash",
            str(BASHRC),
        ],
        check=True,
        capture_output=True,
        text=True,
        cwd=home,
        env={
            "HOME": str(home),
            "PATH": str(fake_bin),
            "PROMPT_COMMAND": "",
            "TERM": "dumb",
            "TMUX_CALL_LOG": str(outside_call_log),
        },
    )
    outside_lines = outside.stdout.splitlines()

    assert next(line for line in outside_lines if line.startswith("PROMPT:")).endswith("_show_status;history -a;")
    assert next(line for line in outside_lines if line.startswith("DEBUG:")) == "DEBUG:"
    assert not outside_call_log.exists()


def test_tmux_command_state_discards_stale_command_hash(tmp_path: pathlib.Path) -> None:
    home = tmp_path / "home"
    old_bin = home / "old-bin"
    new_bin = home / "new-bin"
    old_bin.mkdir(parents=True)
    new_bin.mkdir()
    old_tmux = old_bin / "tmux"
    old_tmux.write_text("#!/bin/sh\nexit 99\n", encoding="utf-8")
    old_tmux.chmod(0o755)
    call_log = home / "tmux-calls"
    new_tmux = new_bin / "tmux"
    new_tmux.write_text(
        '#!/bin/sh\nprintf "%s\\n" "$*" >> "$TMUX_CALL_LOG"\n',
        encoding="utf-8",
    )
    new_tmux.chmod(0o755)

    script = """\
hash -p "$2" tmux
/bin/rm "$2"
. "$1"
tmux_executable=$(_dotfiles_tmux_executable)
"$tmux_executable" stale-check
"""
    subprocess.run(
        ["/bin/bash", "--noprofile", "--norc", "-i", "-c", script, "bash", str(BASHRC), str(old_tmux)],
        check=True,
        capture_output=True,
        text=True,
        cwd=home,
        env={
            "HOME": str(home),
            "PATH": f"{new_bin}:{old_bin}",
            "TERM": "dumb",
            "TMUX_CALL_LOG": str(call_log),
        },
    )

    assert call_log.read_text(encoding="utf-8").splitlines() == ["stale-check"]


def test_non_interactive_shell_points_tmpdir_to_cache(tmp_path: pathlib.Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    for cache_home, expected in (
        (None, home / ".cache" / "agent-toolkit" / "tmp"),
        (tmp_path / "xdg", tmp_path / "xdg" / "agent-toolkit" / "tmp"),
    ):
        env = {"HOME": str(home), "PATH": "/usr/bin:/bin"}
        if cache_home is not None:
            env["XDG_CACHE_HOME"] = str(cache_home)
        completed = subprocess.run(
            [
                "/bin/bash",
                "--noprofile",
                "--norc",
                "-c",
                '. "$1"\nprintenv TMPDIR\n"$2" -c "import tempfile; print(tempfile.gettempdir())"',
                "bash",
                str(BASHRC),
                sys.executable,
            ],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )

        assert completed.returncode == 0, completed.stderr
        assert completed.stdout.splitlines() == [str(expected), str(expected)]
        assert expected.stat().st_mode & 0o777 == 0o700


def test_tmpdir_is_not_set_when_directory_cannot_be_created(tmp_path: pathlib.Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    (home / ".cache").write_text("file", encoding="utf-8")

    completed = subprocess.run(
        ["/bin/bash", "--noprofile", "--norc", "-c", '. "$1"\nprintf "%s" "${TMPDIR-unset}"', "bash", str(BASHRC)],
        capture_output=True,
        text=True,
        env={"HOME": str(home), "PATH": "/usr/bin:/bin"},
        check=False,
    )

    assert completed.stdout == "unset"


def test_mouse_reporting_resets_only_on_terminal_prompts(tmp_path: pathlib.Path) -> None:
    rc = tmp_path / "rc"
    rc.write_text(f'. "{BASHRC}"\n. "{BASHRC}"\nPS1="ready> "\n', encoding="utf-8")
    env = {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin", "TERM": "xterm-256color"}
    reset = b"".join(b"\033[?%dl" % mode for mode in (9, 1000, 1001, 1002, 1003, 1005, 1006, 1015, 1016))
    for tty_in, tty_out in ((True, True), (True, False), (False, True), (False, False)):
        master, slave = os.openpty()
        with os.fdopen(master, "r+b", buffering=0), os.fdopen(slave, "r+b", buffering=0) as tty:
            commands = b"false\nexit $?\n"
            if tty_in:
                os.write(master, commands)
            result = subprocess.run(
                ["/bin/bash", "--noprofile", "--rcfile", str(rc), "-i"],
                stdin=tty if tty_in else None,
                input=None if tty_in else commands,
                stdout=tty if tty_out else subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=tmp_path,
                env=env,
                timeout=15,
                check=False,
            )
            tty.close()
            assert result.returncode == 1, result.stderr
            output = read_pty_output(master) if tty_out else result.stdout
            assert (b"\033]2;" in output) is (tty_in and tty_out)
            if tty_in and tty_out:
                assert output.count(reset) == 2
                output = output.replace(reset, b"")
            assert b"\033[?" not in output


def test_bashrc_clears_only_the_previous_shared_mypy_cache(tmp_path: pathlib.Path) -> None:
    custom = str(tmp_path / "my cache")
    for value, expected in ((None, "unset"), (str(tmp_path / ".cache/mypy"), "unset"), (custom, custom)):
        env = {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"}
        if value is not None:
            env["MYPY_CACHE_DIR"] = value
        result = subprocess.run(
            ["/bin/bash", "--norc", "-c", '. "$1"; printf %s "${MYPY_CACHE_DIR-unset}"', "bash", str(BASHRC)],
            capture_output=True,
            text=True,
            env=env,
            check=True,
        )
        assert result.stdout == expected


@pytest.mark.parametrize("with_mise", [False, True])
def test_prompt_shows_exit_code_of_last_command(tmp_path: pathlib.Path, with_mise: bool) -> None:
    if with_mise:
        mise = tmp_path / "mise"
        mise.write_text(
            """#!/bin/sh
[ "$1" = activate ] || exit 1
cat <<'EOF'
_mise_hook_prompt_command() { return $?; }
PROMPT_COMMAND="_mise_hook_prompt_command;$PROMPT_COMMAND"
EOF
""",
            encoding="utf-8",
        )
        mise.chmod(0o755)
    result = subprocess.run(
        ["/bin/bash", "--noprofile", "--rcfile", str(BASHRC), "-i"],
        input="(exit 3) | true\ntrue | false\ntrue | true\nexit\n",
        capture_output=True,
        encoding="utf-8",
        cwd=tmp_path,
        env={"HOME": str(tmp_path), "PATH": f"{tmp_path}:/usr/bin:/bin", "TERM": "dumb"},
        check=True,
    )
    assert re.findall(r"Exit code: ([\d ]+)", result.stdout) == ["3 0", "0 1"]


@pytest.mark.parametrize("existing", ["kept", "kept ", "kept;", "kept; ", "kept &", "kept\n"])
def test_tmux_prompt_hook_stays_separate_from_existing_command(tmp_path: pathlib.Path, existing: str) -> None:
    calls = tmp_path / "calls"
    tmux = tmp_path / "tmux"
    tmux.write_text('#!/bin/sh\necho "$*" >> "$CALLS"\n', encoding="utf-8")
    tmux.chmod(0o755)
    result = subprocess.run(
        [
            "/bin/bash",
            "--noprofile",
            "--norc",
            "-i",
            "-c",
            'kept() { echo KEPT; }\n. "$1"\n. "$1"\neval "$PROMPT_COMMAND"\nwait',
            "bash",
            str(BASHRC),
        ],
        capture_output=True,
        text=True,
        env={
            "HOME": str(tmp_path),
            "PATH": f"{tmp_path}:/usr/bin:/bin",
            "TERM": "dumb",
            "PROMPT_COMMAND": existing,
            "TMUX": "test",
            "TMUX_PANE": "%1",
            "CALLS": str(calls),
        },
        cwd=tmp_path,
        check=False,
    )
    assert result.stdout.splitlines().count("KEPT") == 1, result.stderr
    assert "-qu @cmd_running" in calls.read_text(encoding="utf-8")


def test_startup_reads_dotenv_without_leaving_variables_or_messages(tmp_path: pathlib.Path) -> None:
    lines = ["# comment=1", "", "export FIRST=a=b", "SECOND=two", "BAD-NAME=x", "SPACED=a b", "1ST=x", "plain", "line=kept"]
    (tmp_path / ".env").write_text("\n".join(lines), encoding="utf-8")
    probe = 'printf "%s|%s|%s|%s|%s|%s" "$FIRST" "$SECOND" "${SPACED-unset}" "$line" "${key-unset}" "${!_dotfiles_env*}"'
    result = subprocess.run(
        ["/bin/bash", "--norc", "-c", f'. "$1"\n{probe}', "bash", str(BASHRC)],
        capture_output=True,
        text=True,
        env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"},
        check=True,
    )
    assert (result.stdout, result.stderr) == ("a=b|two|unset|kept|unset|", "")
