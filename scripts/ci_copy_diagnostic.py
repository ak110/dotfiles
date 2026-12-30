import argparse
import hashlib
import io
import json
import os
import sys
from collections.abc import Iterator
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent-toolkit"))
from agent_toolkit._common.diagnostic_redaction import redact_secrets  # noqa: E402


def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(encoding="utf-8", errors="replace")
    if sys.argv[1:] == ["--collect"]:
        collect(Path(os.environ["RUNNER_TEMP"]), windows=os.environ["RUNNER_OS"] == "Windows")
        return
    parser = argparse.ArgumentParser(description="CIのartifactへ保存する診断を、認証値を伏せて複製する")
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    _copy(args.source, args.destination)


def _copy(source: Path, destination: Path) -> None:
    safe = redact_secrets(source.read_text(encoding="utf-8", errors="replace"))
    destination.write_text(safe, encoding="utf-8")


def collect(temp: Path, *, windows: bool) -> None:
    linux = temp / "linux-diagnostics"
    if windows:
        _state(Path(os.environ["LOCALAPPDATA"]) / "agent-toolkit", temp / "windows-diagnostics")
    else:
        state = Path.home() / ".local/state/agent-toolkit"
        _logs(state, linux / "install-state", "*.log*", hidden=False)
        _logs(state / "services/agents-server", linux / "install-services", "*.log*", hidden=False)
    for root in _entries(temp, "update-dotfiles-upgrade-*"):
        if not root.is_dir():
            continue
        if not windows:
            initial = root / "initial-apply"
            target = linux / root.name / "initial-apply"
            _logs(initial, target, "*.log", hidden=False)
            for attempt in _entries(initial, "attempt-*"):
                _logs(attempt, target / attempt.name, "*.log*", hidden=False)
        upgrade = temp / "upgrade-diagnostics" / root.name
        for relative in ("home/AppData/Local/agent-toolkit", "home/.local/state/agent-toolkit"):
            _state(root / relative, upgrade / relative)
        for relative in ("home/.local/share/mise/downloads", "home/AppData/Local/mise/downloads"):
            _downloads(root / relative, upgrade / relative / "mise-downloads.jsonl", windows=windows)


def _state(state: Path, target: Path) -> None:
    _logs(state, target, "*.log*", "sync-report.json")
    for service in _entries(state / "services", "agents-server*"):
        _logs(service, target / "services" / service.name, "*.log*")


def _entries(directory: Path, *patterns: str) -> Iterator[Path]:
    try:
        if directory.is_symlink() or any(parent.is_symlink() for parent in directory.parents):
            return
        for entry in directory.iterdir():
            if any(entry.match(pattern) for pattern in patterns) and not entry.is_symlink():
                yield entry
    except OSError as exc:
        if not isinstance(exc, (FileNotFoundError, NotADirectoryError)):
            _warn(directory, exc)


def _logs(directory: Path, target: Path, *patterns: str, hidden: bool = True) -> None:
    for source in _entries(directory, *patterns):
        try:
            if source.is_file() and (hidden or not source.name.startswith(".")):
                target.mkdir(parents=True, exist_ok=True)
                _copy(source, target / source.name)
        except OSError as exc:
            _warn(source, exc)


def _downloads(downloads: Path, report: Path, *, windows: bool) -> None:
    pending = [downloads]
    while pending:
        for source in _entries(pending.pop(), "*"):
            try:
                if source.is_dir():
                    pending.append(source)
                elif source.is_file():
                    with source.open("rb") as stream:
                        entry = {
                            "path": str(source.relative_to(downloads)),
                            "size": source.stat().st_size,
                            "sha256": hashlib.file_digest(stream, "sha256").hexdigest(),
                        }
                        if windows:
                            stream.seek(0)
                            entry["head_hex"] = stream.read(256).hex()
                    report.parent.mkdir(parents=True, exist_ok=True)
                    with report.open("a", encoding="utf-8") as output:
                        print(json.dumps(entry, separators=(",", ":")), file=output)
            except OSError as exc:
                _warn(source, exc)


def _warn(source: Path, exc: OSError) -> None:
    detail = redact_secrets(f"{source}: {exc}").replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    print(f"::warning::診断ファイルを回収できませんでした: {detail}")


if __name__ == "__main__":
    main()
