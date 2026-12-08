import argparse
import asyncio
import datetime
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from agent_toolkit._atk import config_settings
from agent_toolkit._atk.serve import config, entry_index, timings
from agent_toolkit._common import host_homes, state_paths
from agent_toolkit._common import private_notes as private_notes_store
from agent_toolkit._plan import creation_times as plan_creation_times
from agent_toolkit._testing import git_repository, isolation, wi_entry_files
from agent_toolkit._testing.serve_browser_harness_support import _write_entries, _write_session_records
from agent_toolkit._testing.serve_browser_support import _browser_app, _require_browser_paths


def _manual_cli_inputs(root: Path, port: int) -> tuple[Path, config.ServeConfig]:
    home = Path.home()
    state = state_paths.state_dir()
    notes = private_notes_store.default_private_notes(home)
    claude = host_homes.claude_config_dir()
    codex = host_homes.codex_home()
    _require_browser_paths(
        root,
        {
            "home": home,
            "設定": config_settings.config_file_path(),
            "状態": state,
            "WI": notes,
            "WI設定": notes / ".git" / "config",
            "WI索引": entry_index.default_cache_path(),
            "計測": timings.default_log_path(),
            "計画作成時刻の索引": plan_creation_times.index_path(),
            "Claude Code": claude / "projects",
            "Codex": codex / "sessions",
            "古いCodex記録": codex / "archived_sessions",
            **{
                name: state / "serve" / name
                for name in ("session-summaries.json", "session-list.json", "session-costs.json", "cost-records")
            },
        },
    )
    if not (notes / ".git").is_dir():
        raise ValueError("ブラウザー検証のWIは独立したローカルGitリポジトリにする")
    remotes = subprocess.run(["git", "-C", str(notes), "remote"], check=True, capture_output=True, timeout=10)  # noqa: S607
    if remotes.stdout.strip():
        raise ValueError("ブラウザー検証のWIにはリモートを設定しない")
    serve = config.resolve_config(host="127.0.0.1", port=port)
    if serve.plans.remote_hosts or serve.sessions.remote_hosts:
        raise ValueError("ブラウザー検証の計画・会話にはリモートを設定しない")
    roots = (
        {"計画": Path(serve.plans.root).expanduser()}
        if serve.plans.root
        else {"WI内の計画": notes / "plans", "作業中の計画": claude / "plans"}
    )
    _require_browser_paths(root, roots)
    return notes, serve


_BROWSER_SUPPORT_MODULE = "agent_toolkit._testing.serve_browser_manual"


def _manual_browser_main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="隔離した子プロセスでブラウザーの手動確認を起動する。")
    parser.add_argument("mode", choices=("cli", "fixture"))
    parser.add_argument("root", type=Path)
    parser.add_argument("--port", type=int, default=28766)
    parser.add_argument("--isolated-child", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    root = args.root.resolve()
    if not args.isolated_child:
        if not root.is_dir() or any(root.iterdir()):
            parser.error("別に作成した空の一時ディレクトリを指定する")
        with isolation.isolated_development_state(root):
            environment = {**os.environ, "CLAUDE_CONFIG_DIR": str(root / "claude"), "CODEX_HOME": str(root / "codex")}
            with subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    _BROWSER_SUPPORT_MODULE,
                    args.mode,
                    str(root),
                    "--port",
                    str(args.port),
                    "--isolated-child",
                ],
                env=environment,
            ) as child:
                try:
                    return child.wait()
                except KeyboardInterrupt:
                    try:
                        return child.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        child.terminate()
                        return child.wait(timeout=10)

    if args.mode == "cli":
        from agent_toolkit import atk  # noqa: PLC0415  # pylint: disable=import-outside-toplevel
        from agent_toolkit._atk.serve import cli  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

        notes = root / "private-notes"
        _require_browser_paths(root, {"home": Path.home(), "WI": notes})
        if not notes.exists():
            git_repository.init_repository(notes)
        notes, serve = _manual_cli_inputs(root, args.port)
        plans = Path(serve.plans.root).expanduser() if serve.plans.root else notes / "plans"
        _seed_manual_browser(notes, plans, root)
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(cli, "_weekly_loop", _wait_without_host_weekly_work)
            atk.main(["serve", "--host", "127.0.0.1", "--port", str(args.port)])
        return 0
    plans = root / "plans"
    app = _browser_app(root, plans)
    _seed_manual_browser(root, plans, root)
    asyncio.run(app.run_task(host="127.0.0.1", port=args.port))
    return 0


async def _wait_without_host_weekly_work(stop: asyncio.Event) -> None:
    await stop.wait()


def _seed_manual_browser(notes: Path, plans: Path, root: Path) -> None:
    _write_entries(notes)
    plans.mkdir(parents=True, exist_ok=True)
    (plans / "sample.md").write_text("# 検証用の計画\n", encoding="utf-8")
    _write_session_records(root)
    _seed_manual_times(notes, root)


def _seed_manual_times(notes: Path, root: Path) -> None:
    now = datetime.datetime.now().astimezone()
    today = now.date()
    yesterday = today - datetime.timedelta(days=1)
    before_midnight = datetime.datetime.combine(yesterday, datetime.time(23, 55)).astimezone()
    after_midnight = datetime.datetime.combine(today, datetime.time(0, 5)).astimezone()
    for filename, title, updated in (
        ("20251201-235500-001.md", "数分前に更新", now - datetime.timedelta(minutes=3)),
        ("20251201-235500-002.md", "前日の23時台に更新", before_midnight),
        ("20251201-235500-003.md", "数日前に更新", now - datetime.timedelta(days=4)),
        ("20251201-235500-004.md", "冷却中のWI", now - datetime.timedelta(minutes=5)),
    ):
        path = wi_entry_files.entry_path(notes, filename)
        cooldown = f"cooldown_until: {(now + datetime.timedelta(hours=2)).isoformat()}\n" if filename.endswith("004.md") else ""
        path.write_text(
            f"---\nstate: inbox\ntype: awi\ntarget_repo: example/repo\n{cooldown}---\n\n# {title}\n", encoding="utf-8"
        )
        os.utime(path, (updated.timestamp(), updated.timestamp()))

    path = root / "claude" / "projects" / "-home-aki-proj" / "44444444-5555-4666-8777-888888888888.jsonl"
    records = (
        {"type": role, "timestamp": stamp.isoformat(), "cwd": "/home/aki/proj", "message": {"content": text}}
        for role, stamp, text in (
            ("user", before_midnight, "前日の発話"),
            ("assistant", after_midnight, "当日の発話"),
        )
    )
    path.write_text("".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records), encoding="utf-8")


if __name__ == "__main__":
    raise SystemExit(_manual_browser_main(sys.argv[1:]))
