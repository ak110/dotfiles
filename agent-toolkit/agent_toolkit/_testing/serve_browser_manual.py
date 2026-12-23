import argparse
import asyncio
import copy
import datetime
import json
import os
import subprocess
import sys
import typing
from pathlib import Path

import pytest

from agent_toolkit._atk import config_screen, config_settings
from agent_toolkit._atk.loop import orchestrator_identity, state_file
from agent_toolkit._atk.serve import config, entry_index, process_loop_intervene, settings_routes, timings
from agent_toolkit._common import host_homes, state_paths
from agent_toolkit._common import private_notes as private_notes_store
from agent_toolkit._common.process_identity import ProcessIdentity
from agent_toolkit._plan import creation_times as plan_creation_times
from agent_toolkit._testing import git_repository, isolation, wi_entry_files
from agent_toolkit._testing.serve_browser_harness_support import _write_entries, _write_session_records
from agent_toolkit._testing.serve_browser_support import (
    _browser_app,
    _isolate_process_loop_pressure,
    _require_browser_paths,
    guard_process_launch,
    guard_ssh,
)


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
    remotes = subprocess.run(["git", "-C", str(notes), "remote"], check=True, capture_output=True)  # noqa: S607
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


def _other_checkout(cwd: Path) -> Path | None:
    """作業ツリーと別の場所の`agent_toolkit`を読み込んでいれば、その場所を返す。

    委譲先の`PYTHONPATH`は導入済みの版を指すため、そのままでは変更前の画面を配信する。  pyfltr: allow-comment
    """
    loaded = Path(__file__).resolve().parents[1]
    here = cwd / "agent-toolkit" / "agent_toolkit"
    return loaded if here.is_dir() and here.resolve() != loaded else None


def _manual_browser_main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="隔離した子プロセスでブラウザーの手動確認を起動する。")
    parser.add_argument("mode", choices=("cli", "fixture", "atk"))
    parser.add_argument("root", type=Path)
    parser.add_argument("--port", type=int, default=28766)
    parser.add_argument("--isolated-child", action="store_true", help=argparse.SUPPRESS)
    split = argv.index("--") if "--" in argv else len(argv)
    args = parser.parse_args(argv[:split])
    if (loaded := _other_checkout(Path.cwd())) is not None:
        parser.error(f"作業ツリーと別の版を読み込んでいる: {loaded}。`env -u PYTHONPATH uv run ...`で起動し直す")
    root = args.root.resolve()
    marker = root / ".manual-cli"
    if args.mode == "atk":
        if not argv[split + 1 :]:
            parser.error("-- の後にatkの引数を指定する")
        if not marker.is_file() or not (root / "private-notes" / ".git").is_dir():
            parser.error("cliで起動したディレクトリを指定する")
    elif split != len(argv):
        parser.error("-- の後に引数を渡せるのはatkだけ")
    if not args.isolated_child:
        if args.mode != "atk" and (not root.is_dir() or any(root.iterdir())):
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
                    *argv[split:],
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

    if args.mode == "atk":
        from agent_toolkit import atk  # noqa: PLC0415

        _manual_cli_inputs(root, args.port)
        os.chdir(root)
        atk.main(argv[split + 1 :])
        return 0
    if args.mode == "cli":
        from agent_toolkit import atk  # noqa: PLC0415
        from agent_toolkit._atk.serve import cli  # noqa: PLC0415

        notes = root / "private-notes"
        _require_browser_paths(root, {"home": Path.home(), "WI": notes})
        if not notes.exists():
            git_repository.init_repository(notes)
        notes, serve = _manual_cli_inputs(root, args.port)
        plans = Path(serve.plans.root).expanduser() if serve.plans.root else notes / "plans"
        _seed_manual_browser(notes, plans, root)
        _seed_manual_repositories(root, notes)
        marker.touch()
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(cli, "_weekly_loop", _wait_without_host_weekly_work)
            atk.main(["serve", "--host", "127.0.0.1", "--port", str(args.port)])
        return 0
    plans = root / "plans"
    _seed_manual_browser(root, plans, root)
    with pytest.MonkeyPatch.context() as patch:
        guard_manual_ssh(root, patch)
        # pyfltr: allow-comment 介入の「起動」は実プロセスを起動せず受け付け、成功の後の画面を確かめられるようにする。
        guard_process_launch(root / "launch-guard", patch)
        app = _browser_app(root, plans, **_seed_manual_fixture_states(root, patch))
        asyncio.run(app.run_task(host="127.0.0.1", port=args.port))
    return 0


_REMOTE_HOST = "helios"


def guard_manual_ssh(root: Path, patch: pytest.MonkeyPatch) -> Path:
    """fixtureモードのSSHを、記録して失敗するだけの代わりへ置き換え、記録のパスを返す。  pyfltr: allow-comment

    2台目のホストの常駐接続は試行され続け、起動ログに接続の失敗が出る。実ホストへは届かない。
    """
    return guard_ssh(root / "ssh-guard", patch)


def _seed_manual_fixture_states(root: Path, patch: pytest.MonkeyPatch) -> dict[str, typing.Any]:
    """CLIでは作れない状態を合成する。  pyfltr: allow-comment

    稼働中の委譲先、動いているスーパーバイザーと介入の対象、2台目のホスト、登録済みのリポジトリを用意する。

    2台目のホストへの読み取りと`atk`の起動は応答を合成する。それ以外の経路のSSHは`guard_manual_ssh`が止める。
    """
    _isolate_process_loop_pressure(patch)
    supervisor = orchestrator_identity.supervisor_directory()
    supervisor.mkdir(parents=True, exist_ok=True)
    identity = ProcessIdentity.of(os.getpid())
    if identity is not None:
        (supervisor / state_file.HEARTBEAT).write_text(
            json.dumps({"pid": os.getpid(), "process": identity.payload()}), encoding="utf-8"
        )
    _seed_manual_failure_streak(supervisor)

    def run_atk(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        # pyfltr: allow-comment `atk config repos list --json`と同じ登録を返し、設定画面での変更も介入の選択肢へ反映する。
        repositories = config_settings.repository_settings(check_paths=False)
        return subprocess.CompletedProcess(command, 0, json.dumps(repositories), "")

    patch.setattr(process_loop_intervene, "run_with_timeout", run_atk)
    config_settings.save_config({"remote_hosts": json.dumps([_REMOTE_HOST])})
    _seed_manual_repositories(root, root)
    local_snapshot = config_screen.settings_snapshot(root)

    def remote_snapshot(_host: str, **_kwargs: object) -> tuple[config_screen.SettingsSnapshot, None]:
        data = copy.deepcopy(local_snapshot)
        return data, None

    def remote_update(_host: str, _payload: dict[str, typing.Any], _expected: object = None) -> None:
        return None

    patch.setattr(settings_routes, "_remote_snapshot", remote_snapshot)
    patch.setattr(settings_routes, "_remote_update", remote_update)
    return {
        "remote_hosts": (_REMOTE_HOST,),
        "ssh_runner": _manual_remote_runner,
        "agent_listing": _manual_agent_listing,
    }


# pyfltr: allow-comment 合成のWIの宛先を、設定に登録したリポジトリへ置き換える対応。略称は短縮名あり・URLの末尾の両方を含める。
# pyfltr: allow-comment omegaはprocess_loopを持たないため、process-loopの介入の対象に出ない。
# pyfltr: allow-comment 介入は`process_loop`が有効でpathを持つ登録だけを示す。
_MANUAL_REPOSITORIES = {
    "example/repo": ("example.test/team/alpha", {"edit": "allow", "short_name": "アルファ", "process_loop": True}),
    "adopted/repo": ("example.test/team/zeta", {"edit": "awi", "platforms": "linux", "process_loop": True}),
    "rejected/repo": ("example.test/team/omega", {"edit": "deny"}),
}


def _seed_manual_repositories(root: Path, notes: Path) -> None:
    """リポジトリを設定へ登録し、合成のWIの宛先をその登録へそろえる。  pyfltr: allow-comment

    設定のリポジトリの節、作業項目画面、process-loopの介入の対象が、同じ登録から同じ略称を出すかを確かめられるようにする。
    """
    for repo, attributes in _MANUAL_REPOSITORIES.values():
        payload = {"action": "repo", "operation": "add", "repo": repo, **attributes}
        if attributes.get("process_loop"):
            payload["path"] = str(
                git_repository.init_repository(root / "work" / repo.rsplit("/", 1)[-1], origin=f"https://{repo}")
            )
        config_screen.update_settings(payload)
    for path in notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"):
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            # pyfltr: allow-comment 読めないWIを表す合成データはそのまま残す。
            continue
        replaced = text
        for source, (repo, _attributes) in _MANUAL_REPOSITORIES.items():
            replaced = replaced.replace(f"\ntarget_repo: {source}\n", f"\ntarget_repo: {repo}\n")
        if replaced != text:
            # pyfltr: allow-comment 更新日時の表示を確かめる合成データのため、書き換えの前の更新日時を保つ。
            times = path.stat()
            path.write_text(replaced, encoding="utf-8")
            os.utime(path, ns=(times.st_atime_ns, times.st_mtime_ns))


def _seed_manual_failure_streak(supervisor: Path) -> None:
    """スーパーバイザーが失敗し続けている操作を1件合成し、process-loop画面の要打ち手に失敗の行を出す。  pyfltr: allow-comment"""
    path = supervisor / state_file.NAME
    state = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    now = datetime.datetime.now(datetime.UTC).timestamp()
    state["failure_streaks"] = {
        "launch": {
            "reason": "agy: agy CLI failed",
            "since": now - 2400,
            "notified": True,
            "logged": True,
            "label": "オーケストレーターの起動",
            "last": now,
            "hint": "atk agents listで管理サービスが応答するかと、理由のengineを使えるかを確かめる",
        }
    }
    path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")


def _manual_agent_listing(_include_terminated: bool) -> list[dict[str, typing.Any]]:
    """`atk.serve_agent_listing`の実際の行と同じ項目（label入りの名前、行動、経過時間など）を返す。  pyfltr: allow-comment"""
    return [
        {
            "id": "11111111-2222-3333-4444-555555555555",
            "status": "稼働中",
            "engine": "claude",
            "elapsed": "2h15m",
            "root": True,
            "children": [
                {
                    "id": "manual-delegate",
                    "engine": "codex",
                    "depth": 1,
                    "name": "ui-fix (codex:gpt-5.5/medium)",
                    "running": True,
                    "action": "Bash: command=uv run --frozen pytest -q agent-toolkit/agent_toolkit/_atk/serve",
                    "status": "running",
                    "elapsed": "12m30s",
                    "usage": "53.5k/5%",
                },
                {
                    "id": "manual-review",
                    "engine": "claude",
                    "depth": 2,
                    "name": "code-review (claude:sonnet/high)",
                    "running": True,
                    "action": "Read: agent_toolkit/_atk/serve/static/agents.js",
                    "status": "running",
                    "elapsed": "3m5s",
                    "usage": "21.0k/11%",
                },
            ],
        }
    ]


async def _manual_remote_runner(_host: str, op: str, _args: list[str]) -> str:
    if op in {"agents-list", "agents-list-all"}:
        child = {
            "id": "remote-delegate",
            "engine": "codex",
            "depth": 1,
            "name": "release (codex:gpt-5.5/low)",
            "running": True,
            "action": "Bash: command=git log --oneline -5",
            "status": "running",
            "elapsed": "48s",
            "usage": "8.2k/2%",
        }
        # pyfltr: allow-comment 他のホストの補助プロセスは、根の題名と記録の所在を付けて返す（serveのホストの根と同じ形）。
        root = {
            "id": "remote-root",
            "engine": "codex",
            "status": "稼働中",
            "elapsed": "35m",
            "root": True,
            "title": "heliosで依頼したリリースの準備",
            "children": [child],
        }
        records = {
            "remote-root": [{"engine": "codex", "path": "/home/helios/.codex/sessions/2026/12/09/rollout-remote-root.jsonl"}]
        }
        return json.dumps({"roots": [root], "records": records})
    if op == "process-loop-running":
        return json.dumps({"ok": True, "running": False})
    return json.dumps({"ok": True, "entries": []})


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
        cooldown = (
            f"cooldown_until: {(now + datetime.timedelta(hours=2)).isoformat(timespec='seconds')}\n"
            if filename.endswith("004.md")
            else ""
        )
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
