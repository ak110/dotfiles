import hashlib
import io
import os
import re
import subprocess
import tarfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent
INSTALL_ACTION = REPO_ROOT / ".github" / "actions" / "install-chezmoi" / "action.yml"
INSTALL_SCRIPT = REPO_ROOT / "install.sh"


def _action_script() -> str:
    action = yaml.safe_load(INSTALL_ACTION.read_text(encoding="utf-8"))
    resolve, restore, install, save = action["runs"]["steps"]
    assert restore["uses"].startswith("actions/cache/restore@")
    assert save["uses"].startswith("actions/cache/save@")
    outputs = "\n".join(
        f"{name}=$(sed -n 's/^{output}=//p' \"$GITHUB_OUTPUT\")"
        for name, value in install["env"].items()
        if (output := value.removeprefix("${{ steps.release.outputs.").removesuffix(" }}")) != value
        and "steps.release.outputs." in value
    )
    names = " ".join(line.partition("=")[0] for line in outputs.splitlines())
    return f"(\n{resolve['run']}\n) || exit\n{outputs}\nexport {names}\n{install['run']}"


def _action_script_with_fixture_digest(archive: Path) -> str:
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    return re.sub(r"(?m)^([ \t]*sha256=)[0-9a-f]{64}$", rf"\g<1>{digest}", _action_script())


@pytest.mark.parametrize("legacy_http_status", [200, 504])
def test_ci_action_installs_verified_release(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, legacy_http_status: int) -> None:
    archive = tmp_path / "official.tar.gz"
    _write_release_archive(archive)

    result, bin_dir, github_path = _run_ci_action(
        tmp_path, monkeypatch, _action_script_with_fixture_digest(archive), legacy_http_status
    )

    assert result.returncode == 0, result.stderr
    registered = Path(github_path.read_text(encoding="utf-8").strip())
    assert registered == bin_dir
    later_step = subprocess.run(
        ["chezmoi", "--version"],
        check=True,
        capture_output=True,
        text=True,
        env={**os.environ, "PATH": str(registered)},
    )
    assert later_step.stdout == "chezmoi fixture\n"
    assert "get.chezmoi.io" not in (tmp_path / "curl_args").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("failure", "diagnostic", "next_check"),
    [
        ("runner", "対応していないランナー", "ワークフローのruns-on"),
        ("download", "取得できません", "このステップのcurl出力"),
        ("digest", "SHA-256", "公式Releaseのチェックサム一覧"),
        ("extract", "展開できません", "このステップのtarのエラー"),
    ],
)
def test_ci_action_stops_before_publishing_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str, diagnostic: str, next_check: str
) -> None:
    archive = tmp_path / "official.tar.gz"
    if failure != "download":
        archive.write_bytes(b"not an official archive")
    script = _action_script_with_fixture_digest(archive) if failure == "extract" else _action_script()
    arch = "X86" if failure == "runner" else "X64"
    result, bin_dir, github_path = _run_ci_action(tmp_path, monkeypatch, script, 504, arch=arch)

    assert result.returncode != 0
    assert diagnostic in result.stderr
    assert next_check in result.stderr
    assert not github_path.exists()
    assert not (bin_dir / "chezmoi").exists()
    assert not list(tmp_path.glob("chezmoi.*"))


@pytest.mark.parametrize(
    ("status", "expected_statuses"), [(302, [302]), (404, [404]), (429, [429]), (503, [503] * 5), (502, [502, 502, 502, 200])]
)
def test_ci_action_bounds_release_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: int, expected_statuses: list[int]
) -> None:
    archive = tmp_path / "official.tar.gz"
    _write_release_archive(archive)
    body = archive.read_bytes()
    received: list[int] = []

    class ReleaseHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            response = 200 if status == 502 and len(received) == 3 else status
            received.append(response)
            self.send_response(response)
            if response in {429, 503}:
                self.send_header("Retry-After", "120")
            self.end_headers()
            if response == 200:
                self.wfile.write(body)

    bin_dir, github_path = _set_ci_environment(tmp_path, monkeypatch, "X64")
    slept = tmp_path / "slept"
    slept.touch()
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    _write_executable(fake_bin / "sleep", f"#!/bin/sh\necho \"$1\" >> '{slept}'\n")
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    with ThreadingHTTPServer(("127.0.0.1", 0), ReleaseHandler) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            script = _action_script_with_fixture_digest(archive)
            script = script.replace("https://github.com", f"http://127.0.0.1:{server.server_port}").replace(
                "'=https'", "'=http'"
            )
            result = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
        finally:
            server.shutdown()
            thread.join()

    assert received == expected_statuses
    assert slept.read_text(encoding="utf-8").split() == ["2", "4", "8", "16"][: len(expected_statuses) - 1]
    assert not list(tmp_path.glob("chezmoi.*"))
    if status == 502:
        assert result.returncode == 0, result.stderr
        assert github_path.read_text(encoding="utf-8") == f"{bin_dir}\n"
        installed = subprocess.run([bin_dir / "chezmoi"], capture_output=True, text=True, check=True)
        assert installed.stdout == "chezmoi fixture\n"
    else:
        assert result.returncode != 0
        assert f"HTTP {status}" in result.stderr
        if status == 429:
            assert "配信元の利用制限" in result.stderr
        assert not github_path.exists()
        assert not (bin_dir / "chezmoi").exists()


@pytest.mark.parametrize(
    ("curl_exit", "http_status", "failures", "attempts"),
    [(6, "000", 1, 2), (6, "000", 9, 5), (7, "000", 1, 2), (35, "000", 1, 2), (56, "200", 1, 2), (22, "404", 9, 1)],
    ids=["dns-recovers", "dns-keeps-failing", "refused", "tls", "cut-off", "not-found"],
)
def test_ci_action_retries_broken_connections(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, curl_exit: int, http_status: str, failures: int, attempts: int
) -> None:
    archive = tmp_path / "official.tar.gz"
    _write_release_archive(archive)
    monkeypatch.setenv("CURL_FAILURE", f"{curl_exit} {http_status}")
    monkeypatch.setenv("CURL_FAILURES", str(failures))

    result, bin_dir, github_path = _run_ci_action(tmp_path, monkeypatch, _action_script_with_fixture_digest(archive), 200)

    assert len((tmp_path / "curl_args").read_text(encoding="utf-8").splitlines()) == attempts
    if attempts > failures:
        assert result.returncode == 0, result.stderr
        assert (bin_dir / "chezmoi").exists()
    else:
        assert result.returncode != 0
        assert f"curl {curl_exit}" in result.stderr
        assert not github_path.exists()


@pytest.mark.parametrize("damaged", [False, True])
def test_ci_action_reuses_only_a_verified_cached_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, damaged: bool
) -> None:
    archive = tmp_path / "official.tar.gz"
    _write_release_archive(archive)
    script = _action_script_with_fixture_digest(archive)
    result, bin_dir, _ = _run_ci_action(tmp_path, monkeypatch, script, 200)
    assert result.returncode == 0, result.stderr
    (cached,) = (tmp_path / "chezmoi-archive").iterdir()
    assert cached.read_bytes() == archive.read_bytes()
    if damaged:
        cached.write_bytes(b"damaged")
    (bin_dir / "chezmoi").unlink()
    (tmp_path / "curl_args").unlink()
    (tmp_path / "github_output").unlink()

    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True)

    assert result.returncode == 0, result.stderr
    assert (tmp_path / "curl_args").exists() == damaged
    assert cached.read_bytes() == archive.read_bytes()
    installed = subprocess.run([bin_dir / "chezmoi"], capture_output=True, text=True, check=True)
    assert installed.stdout == "chezmoi fixture\n"


def _write_release_archive(archive: Path) -> None:
    executable = b"#!/bin/sh\necho chezmoi fixture\n"
    with tarfile.open(archive, "w:gz") as tar:
        member = tarfile.TarInfo("chezmoi")
        member.mode = 0o755
        member.size = len(executable)
        tar.addfile(member, io.BytesIO(executable))


def _run_ci_action(
    root: Path, monkeypatch: pytest.MonkeyPatch, script: str, legacy_http_status: int, *, arch: str = "X64"
) -> tuple[subprocess.CompletedProcess[str], Path, Path]:
    fake_bin = root / "bin"
    fake_bin.mkdir()
    _write_executable(
        fake_bin / "curl",
        """#!/bin/sh
printf '%s\\n' "$*" >>"$CURL_ARGS"
if [ "$(wc -l <"$CURL_ARGS")" -le "${CURL_FAILURES:-0}" ]; then
    printf %s "${CURL_FAILURE#* }"
    exit "${CURL_FAILURE% *}"
fi
for arg do
    case "$arg" in
        get.chezmoi.io*)
            if [ "$LEGACY_HTTP_STATUS" = 504 ]; then
                printf '%s\\n' 'curl: (22) HTTP 504' >&2
                exit 22
            fi
            printf '%s\\n' 'exit 0'
            exit 0
            ;;
        https://github.com/twpayne/chezmoi/releases/download/v*/chezmoi_*_linux_*.tar.gz)
            cp "$OFFICIAL_ARCHIVE" "$output" || exit 22
            printf 200
            exit 0
            ;;
    esac
    if [ "${previous:-}" = --output ]; then output=$arg; fi
    previous=$arg
done
exit 1
""",
    )
    _write_executable(fake_bin / "sleep", "#!/bin/sh\nexit 0\n")
    bin_dir, github_path = _set_ci_environment(root, monkeypatch, arch)
    for key, value in {
        "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}",
        "CURL_ARGS": str(root / "curl_args"),
        "OFFICIAL_ARCHIVE": str(root / "official.tar.gz"),
        "LEGACY_HTTP_STATUS": str(legacy_http_status),
    }.items():
        monkeypatch.setenv(key, value)
    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
    return result, bin_dir, github_path


def _set_ci_environment(root: Path, monkeypatch: pytest.MonkeyPatch, arch: str) -> tuple[Path, Path]:
    bin_dir = root / "installed bin"
    github_path = root / "github_path"
    for key, value in {
        "RUNNER_OS": "Linux",
        "RUNNER_ARCH": arch,
        "RUNNER_TEMP": str(root),
        "SSL_REVOKE_BEST_EFFORT": "false",
        "BIN_DIR": str(bin_dir),
        "GITHUB_PATH": str(github_path),
        "GITHUB_OUTPUT": str(root / "github_output"),
    }.items():
        monkeypatch.setenv(key, value)
    return bin_dir, github_path


@pytest.mark.parametrize(("first_script", "first_exit"), [("", 1), ("exit 1", 0)])
def test_install_sh_retries_after_failure(tmp_path: Path, first_script: str, first_exit: int) -> None:
    function = _single_install_function(INSTALL_SCRIPT.read_text(encoding="utf-8"))
    _assert_script_retries(tmp_path, f"{function}\ninstall_chezmoi", first_script, first_exit, {})


def _assert_script_retries(root: Path, script: str, first_script: str, first_exit: int, extra_env: dict[str, str]) -> None:
    fake_bin = root / "bin"
    fake_bin.mkdir(parents=True, exist_ok=True)
    counter = root / "attempts"
    _write_executable(
        fake_bin / "curl",
        """#!/bin/sh
printf '%s\\n' "$*" >>"$CURL_ARGS"
attempt=0
if [ -f "$RETRY_COUNTER" ]; then
    attempt=$(cat "$RETRY_COUNTER")
fi
attempt=$((attempt + 1))
printf '%s' "$attempt" >"$RETRY_COUNTER"
if [ "$attempt" -eq 1 ]; then
    printf '%s\n' "$FIRST_SCRIPT"
    exit "$FIRST_EXIT"
else
    printf '%s\n' 'exit 0'
fi
""",
    )
    _write_executable(fake_bin / "sleep", "#!/bin/sh\nexit 0\n")
    env = {
        "HOME": str(root),
        "PATH": f"{fake_bin}{os.pathsep}/usr/bin{os.pathsep}/bin",
        "RETRY_COUNTER": str(counter),
        "CURL_ARGS": str(root / "curl_args"),
        "FIRST_SCRIPT": first_script,
        "FIRST_EXIT": str(first_exit),
        **extra_env,
    }

    subprocess.run(["bash", "-c", script], check=True, env=env)

    assert counter.read_text(encoding="utf-8") == "2"


def _single_install_function(content: str) -> str:
    functions = _extract_install_functions(content)
    assert len(functions) == 1
    return functions[0]


def _extract_install_functions(content: str) -> list[str]:
    functions: list[str] = []
    lines = content.splitlines()
    for index, line in enumerate(lines):
        if "install_chezmoi() {" not in line:
            continue
        depth = 0
        body: list[str] = []
        for function_line in lines[index:]:
            body.append(function_line)
            depth += function_line.count("{") - function_line.count("}")
            if depth == 0:
                break
        functions.append("\n".join(body))
    return functions


def _write_executable(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)
