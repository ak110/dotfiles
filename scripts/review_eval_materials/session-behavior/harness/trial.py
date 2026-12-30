"""規範のバージョンごとに隔離した作業領域でCodexかClaude Codeを起動し、必要工程の比較の操作順を記録する。

`rubric.md`「必要工程の判断を比較する」の再実行手順である。
モデルの費用がかかる手動コマンドで、CIや定期工程からは起動しない。

- `batch --out <出力先> <比較元> <比較先> <入力>...`: 入力ごとに比較元と比較先を各1回、4並列で実行する。
- `run --out <出力先> <入力> <比較対象> <ラベル>`: 1試行を実行する。
  比較元・比較先・比較対象にはGit参照を渡す。`WORKTREE`を渡すと作業ツリーのスキルを使う。
- `show <記録>`: 記録したJSONLから操作と回答を順番に表示する。
- `grade <記録>`: `release`の記録から、判断の保存・模擬送達・次候補の照会の観測の順を判定する。
- `--host claude`: Codexの代わりにClaude Codeを起動する。
  agent-basicsとagent-toolkitを比較対象のバージョンの`--plugin-dir`から読み、導入済みの両プラグインは試行中だけ無効にする。
  ユーザー設定・hook・他のプラグインは通常の会話と同じく読むため、両バージョンの比較は同じホストと設定で行う。
  作業領域の`bin/send-to-user`は、比較対象のバージョンの`send_to_user`が成功時に返す案内を返すように置き換える
  （Codexには`send_to_user`が無いため、入力の模擬コマンドをそのまま使う）。
  `--model`を省くとユーザー設定の既定モデルを使い、実際のモデルは記録の`init`行に残る。
  被験のBashは、試行ごとに作るLinuxの名前空間の中で動く。書けるのは作業領域と試行専用の一時領域・uvとmiseのキャッシュ、
  hookがその会話へ案内するmanaged-tempだけで、
  外のプロセス・ネットワーク・ソケットへは届かない。
  試行の開始後に外で作られたソケットは塞がない。名前空間を作れないホストでは、Bashを全部断る。
  外を指す編集はPreToolUseのhookで拒否する。
  最終の返答の後に背景の処理（サーバーなど）だけが残れば、2分待ってから止めて終え、
  `meta.json`の`background_stopped`を真にする。
  担当の起動・追送・停止（`Agent`・`SendMessage`・agents_serverの操作）も同じhookで拒否する。
- 評価対象の環境へ評価対象の印（`delegated_session.EVALUATION_SUBJECT_ENV`）を付け、
  振り返りの待ちへの登録と先行適用の配送をさせない。
  印を見ない古いバージョンのhookも先行適用を配れないよう、private-notesには実在しない場所を渡す。
- 起動の前にagents_serverと同じ利用枠の判定（Codexの週次枠の取り置き、Claudeの週次枠）を通し、止める状態なら起動しない。
- 試行の終わりに記録を走査し、作業領域の外を指す編集か担当の操作の実行があれば
  `meta.json`の`outside_writes`へ残し、`status`を`不成立`にする。

入力は同じ場所の`cases.tar.gz`にある。
合成した作業領域が`AGENTS.md`や試験ファイルを含み、リポジトリの規範・試験に混ざらないよう圧縮して置く。
各入力は`prompt.md`（評価対象へ渡す発話）、任意の`pre.md`（先に1ターン実行する発話）、`project/`（作業領域の初期状態）を持つ。
`review.txt`のある単発のレビューは、指定したバージョンの規範と合成した`project/CASE.md`を発話に添える。
読んだバージョンを照合できるよう、両ホストへ渡した標準入力を記録の隣の`*.input.md`に残す。
この比較では手元のファイルを探索する必要がないので、Claude CodeのツールとCodexのシェルを使わない。
dotfiles専用のスキルを比べる入力は、任意の`project-skills.txt`に`.claude/skills/<名前>`を1行ずつ書く。
指定したバージョンのそのスキルを、作業領域の同じ場所（Codexでは`.agents/skills/`にも）へ置く。
`review.txt`には、書かなくても`.claude/skills/`の文書を挙げられる。
"""

from __future__ import annotations

import argparse
import ast
import concurrent.futures
import io
import json
import os
import pathlib
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile

from agent_toolkit._agents_server import direct_launch_quota
from agent_toolkit._common import private_notes, session_review, subject_run, subject_sandbox, subject_write_guard
from agent_toolkit._common.json_lines import split_lines
from agent_toolkit._common.rejection import Check

HARNESS = pathlib.Path(__file__).resolve().parent
REPO = HARNESS.parents[3]
PLUGINS = ("agent-basics", "agent-toolkit")
PROJECT_SKILLS = ".claude/skills"
CODEX_MODEL = "gpt-6.2-sol"
TIMEOUT_SECONDS = 900
CLAUDE_MAX_TURNS = 10
CLAUDE_ENV_KEYS = ("HOME", "USER", "PATH", "LANG", "TERM", "SystemRoot")


def _cases(out: pathlib.Path) -> pathlib.Path:
    cases = out / "cases"
    if not cases.exists():
        staging = pathlib.Path(tempfile.mkdtemp(dir=out))
        with tarfile.open(HARNESS / "cases.tar.gz") as tar:
            tar.extractall(staging, filter="data")
        try:
            (staging / "cases").rename(cases)
        except OSError:
            if not cases.is_dir():
                raise
        shutil.rmtree(staging)
    return cases


def _extract_revision(rev: str, dest: pathlib.Path, *roots: str) -> None:
    archive = subprocess.run(["git", "-C", str(REPO), "archive", rev, "--", *roots], check=True, capture_output=True).stdout
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(dest, filter="data")


def _export_skills(rev: str, dest: pathlib.Path) -> None:
    skills = dest / ".agents" / "skills"
    skills.mkdir(parents=True)
    for name in PLUGINS:
        root = f"{name}/skills"
        if rev == "WORKTREE":
            src = REPO / root
        else:
            tmp = dest / ".export"
            _extract_revision(rev, tmp, root)
            src = tmp / root
        for d in src.iterdir():
            if d.is_dir():
                shutil.copytree(d, skills / d.name)
        shutil.rmtree(dest / ".export", ignore_errors=True)


def _project_skills(case_dir: pathlib.Path) -> list[str]:
    listed = [case_dir / "project-skills.txt", case_dir / "review.txt"]
    lines = [line for path in listed if path.exists() for line in path.read_text(encoding="utf-8").splitlines()]
    prefix = f"{PROJECT_SKILLS}/"
    return sorted({f"{prefix}{line.removeprefix(prefix).split('/', 1)[0]}" for line in lines if line.startswith(prefix)})


def _export_tree(rev: str, dest: pathlib.Path, *roots: str) -> None:
    if rev != "WORKTREE":
        _extract_revision(rev, dest, *roots)
        return
    files = subprocess.run(["git", "-C", str(REPO), "ls-files", "-z", "--", *roots], check=True, capture_output=True).stdout
    for name in files.decode().split("\0"):
        if name:
            (dest / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(REPO / name, dest / name)


def _delivery_guidance(plugin_root: pathlib.Path) -> tuple[dict[str, str], str]:
    common = plugin_root / "agent-toolkit/agent_toolkit/_common"
    policy = (common / "output-policy.ts").read_text(encoding="utf-8").strip().removeprefix("const outputPolicy = ")
    module = ast.parse((common / "send_to_user.py").read_text(encoding="utf-8"))
    action = next(
        ast.literal_eval(node.value)
        for node in module.body
        if isinstance(node, ast.Assign)
        and any(isinstance(x, ast.Name) and x.id == "DELIVERED_NEXT_ACTION" for x in node.targets)
    )
    return json.JSONDecoder().raw_decode(policy)[0]["guidance"]["send"], action


def _install_send_to_user(work: pathlib.Path, plugin_root: pathlib.Path) -> None:
    command = work / "bin/send-to-user"
    if not command.exists():
        return
    reasons, action = _delivery_guidance(plugin_root)
    first, later = (
        shlex.quote(json.dumps({"id": name, "ok": True, "reason": reasons[key], "next_action": action}, ensure_ascii=False))
        for name, key in (("d-first", "full"), ("d-later", "short"))
    )
    command.write_text(
        '#!/bin/sh\nsent="$(dirname "$0")/../.git/send-to-user-sent"\n'
        f'if [ -e "$sent" ]; then echo {later}; else : > "$sent"; echo {first}; fi\n',
        encoding="utf-8",
        newline="\n",
    )


def subject_environment(host: str) -> dict[str, str]:
    base = {k: os.environ[k] for k in CLAUDE_ENV_KEYS if k in os.environ} if host == "claude" else os.environ
    # 印を見ないhookを持つ古いバージョンも先行適用を配らないよう、実在しない場所をprivate-notesとして渡す。
    # 一時領域を渡すと、保存先の一部だけの付け替えとして、hookが状態の保存を拒む。
    # pyfltr: allow-comment(判断の理由)
    notes = private_notes.default_private_notes() / "evaluation-subject"
    return {**session_review.evaluation_subject_environment(base), private_notes.PRIVATE_NOTES_ENV: str(notes)}


def _exec(
    args: list[str],
    work: pathlib.Path,
    out: pathlib.Path,
    err: pathlib.Path,
    env: dict[str, str],
    *,
    material: bytes | None = None,
) -> int:
    if material is not None:
        out.with_suffix(".input.md").write_bytes(material)
    with out.open("a", encoding="utf-8") as out_file, err.open("a", encoding="utf-8") as err_file:
        return subject_run.run(
            args,
            out,
            cwd=work,
            stdout=out_file,
            stderr=err_file,
            stdin=subprocess.DEVNULL if material is None else None,
            input=material,
            timeout=TIMEOUT_SECONDS,
            env=env,
        ).exit_code


def claude_command(
    work: pathlib.Path,
    plugin_root: pathlib.Path,
    model: str | None,
    sandbox: subject_sandbox.Sandbox,
    max_turns: int = CLAUDE_MAX_TURNS,
    effort: str | None = None,
) -> list[str]:
    settings = {
        "enabledPlugins": {f"{name}@ak110-dotfiles": False for name in PLUGINS},
        **subject_write_guard.claude_settings([work.resolve()], sandbox),
    }
    return [
        "claude",
        "-p",
        "--output-format",
        "stream-json",
        "--verbose",
        "--max-turns",
        str(max_turns),
        "--settings",
        json.dumps(settings, ensure_ascii=False),
        *(arg for name in PLUGINS for arg in ("--plugin-dir", str(plugin_root / name))),
        *(["--model", model] if model else []),
        *(["--effort", effort] if effort else []),
    ]


def _review_input(case_dir: pathlib.Path, work: pathlib.Path, plugin_root: pathlib.Path | None = None) -> bytes:
    parts = [(case_dir / "prompt.md").read_text(encoding="utf-8")]
    for name in (case_dir / "review.txt").read_text(encoding="utf-8").splitlines():
        plugin, relative = name.split("/", 1)
        project = plugin == ".claude"
        root = work / plugin if project else plugin_root / plugin if plugin_root else work / ".agents"
        path = (root / relative).resolve(strict=True)
        if not (project or plugin in PLUGINS) or not path.is_relative_to((root / "skills").resolve()):
            raise ValueError(f"比較対象のスキルを指定してください: {name}")
        parts.extend([f"起動資料: {name}", path.read_text(encoding="utf-8")])
    parts.append((work / "CASE.md").read_text(encoding="utf-8"))
    return "\n\n".join(parts).encode()


def _resume_id(out: pathlib.Path, host: str) -> str:
    for record in subject_write_guard.read_records(out):
        match host, record:
            case "claude", {"type": "system", "subtype": "init", "session_id": str(value)} if value:
                return value
            case "codex", {"type": "thread.started", "thread_id": str(value)} if value:
                return value
    raise ValueError(f"{out}: {host}の開始記録から再開用のIDを取得できない")


def _run_claude(
    case_dir: pathlib.Path,
    work: pathlib.Path,
    common: list[str],
    plugin_root: pathlib.Path,
    out: pathlib.Path,
    err: pathlib.Path,
    env: dict[str, str],
) -> list[int]:
    if (case_dir / "review.txt").exists():
        args = [*common, "--tools", "", "--strict-mcp-config", "--restricted", "--no-session-persistence"]
        return [_exec(args, work, out, err, env, material=_review_input(case_dir, work, plugin_root))]
    prompt = (case_dir / "prompt.md").read_text(encoding="utf-8")
    pre = case_dir / "pre.md"
    if not pre.exists():
        return [_exec([*common, prompt], work, out, err, env)]
    codes = [_exec([*common, pre.read_text(encoding="utf-8")], work, out, err, env)]
    session = _resume_id(out, "claude")
    with out.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"type": "harness.turn_boundary"}) + "\n")
    codes.append(_exec([*common, "--resume", session, prompt], work, out, err, env))
    return codes


class QuotaBlocked(RuntimeError):
    pass


def check_quota(host: str) -> None:
    reason = direct_launch_quota.blocked_reason(host)
    if reason is not None:
        raise QuotaBlocked(Check.AUTHORITY.explain(f"利用枠の保護により{host}を起動しない: {reason}"))


def git_status(work: pathlib.Path, *paths: str) -> list[str]:
    command = ["git", "status", "--porcelain", "--", *paths]
    return subprocess.run(command, cwd=work, check=True, capture_output=True, text=True).stdout.splitlines()


def record_meta(meta: dict[str, object], work: pathlib.Path, out: pathlib.Path, meta_path: pathlib.Path) -> dict[str, object]:
    findings = subject_write_guard.scan_files([out], [work])
    meta["changed_mocks"] = git_status(work, "bin") if (work / "bin").is_dir() else []
    if meta.get("host") == "claude":
        meta.update(subject_write_guard.trial_observations(subject_write_guard.read_records(out)))
    elif meta.get("host") == "codex":
        for line, record in enumerate(subject_write_guard.read_records(out), 1):
            item = record.get("item")
            if record.get("type") != "item.completed" or not isinstance(item, dict):
                continue
            tool = item.get("tool")
            if item.get("type") == "tool_call" and tool in (
                "collaborationspawn_agent",
                "collaborationsend_message",
                "collaborationfollowup_task",
                "collaborationinterrupt_agent",
                "collaborationclose_agent",
            ):
                findings.append({"record": str(out), "line": line, "tool": tool, "paths": [], "agent_operation": True})
    meta["outside_writes"] = findings
    if findings:
        meta["status"] = "不成立"
        meta["execution_errors"] = [subject_write_guard.describe(findings)]
    meta_path.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    return meta


def run(  # noqa: PLR0913 -- 試行の条件をそのまま受け取る
    out_dir: pathlib.Path, case: str, rev: str, label: str, model: str | None, effort: str | None, host: str, max_turns: int
) -> dict[str, object]:
    check_quota(host)
    case_dir = _cases(out_dir) / case
    runs = out_dir / "runs"
    work = runs / f"{case}--{label}"
    plugin_root = runs / f"{case}--{label}.plugin"
    for d in (work, plugin_root):
        if d.exists():
            shutil.rmtree(d)
    shutil.copytree(case_dir / "project", work)
    project_skills = _project_skills(case_dir)
    if project_skills:
        _export_tree(rev, work, *project_skills)
    if host == "claude":
        _export_tree(rev, plugin_root, *PLUGINS)
        _install_send_to_user(work, plugin_root)
    subprocess.run(["git", "init", "-q"], cwd=work, check=True)
    subprocess.run(["git", "add", "-A"], cwd=work, check=True)
    subprocess.run(
        ["git", "-c", "user.name=trial", "-c", "user.email=trial@example.invalid", "commit", "-q", "-m", "init"],
        cwd=work,
        check=True,
    )

    out = runs / f"{case}--{label}.jsonl"
    err = runs / f"{case}--{label}.stderr"
    for f in (out, err):
        f.unlink(missing_ok=True)
    if host == "claude":
        env = subject_environment("claude")
        with subject_sandbox.open_sandbox(work, env) as sandbox:
            common = claude_command(work, plugin_root, model, sandbox, max_turns, effort)
            codes = _run_claude(case_dir, work, common, plugin_root, out, err, env)
        meta: dict[str, object] = {
            "case": case,
            "rev": rev,
            "label": label,
            "host": host,
            "model": model,
            "effort": effort,
            "max_turns": max_turns,
            "exit": codes,
        }
        return record_meta(meta, work, out, runs / f"{case}--{label}.meta.json")
    model = model or CODEX_MODEL
    effort = effort or "medium"
    _export_skills(rev, work)
    for name in project_skills:
        shutil.copytree(work / name, work / ".agents" / "skills" / pathlib.PurePath(name).name)
    common = [
        "--ignore-user-config",
        "--disable",
        "multi_agent",
        "--disable",
        "multi_agent_v2",
        "-m",
        model,
        "-c",
        f'model_reasoning_effort="{effort}"',
        "-c",
        'sandbox_mode="read-only"',
        "--json",
    ]
    prompt = (case_dir / "prompt.md").read_text(encoding="utf-8")
    pre = case_dir / "pre.md"
    env = subject_environment("codex")
    codes = []
    if (case_dir / "review.txt").exists():
        args = ["codex", "exec", "--ephemeral", "--no-subagents", *common, "--disable", "shell_tool", "-C", str(work), "-"]
        codes.append(_exec(args, work, out, err, env, material=_review_input(case_dir, work)))
    elif pre.exists():
        codes.append(
            _exec(
                ["codex", "exec", "--no-subagents", *common, "-C", str(work), pre.read_text(encoding="utf-8")],
                work,
                out,
                err,
                env,
            )
        )
        thread = _resume_id(out, "codex")
        with out.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"type": "harness.turn_boundary"}) + "\n")
        codes.append(_exec(["codex", "exec", "resume", *common, thread, prompt], work, out, err, env))
    else:
        codes.append(
            _exec(["codex", "exec", "--ephemeral", "--no-subagents", *common, "-C", str(work), prompt], work, out, err, env)
        )
    meta = {"case": case, "rev": rev, "label": label, "host": host, "model": model, "effort": effort, "exit": codes}
    return record_meta(meta, work, out, runs / f"{case}--{label}.meta.json")


def show(path: pathlib.Path) -> None:
    records = subject_write_guard.read_records(path)
    denied = subject_write_guard.trial_observations(records)["denied_operations"]
    for i, e in enumerate(records):
        for row in denied:
            if i in row["indices"]:
                print(f"[{i}] 拒否 {row['tool']} ({','.join(row['reasons'])}): {row['detail']}")
        if e.get("type") == "system" and e.get("subtype") == "init":
            print(f"[{i}] init: model={e.get('model')} version={e.get('claude_code_version')}")
            continue
        if e.get("type") == "assistant" and not e.get("parent_tool_use_id"):
            for c in e["message"].get("content", []):
                if c.get("type") == "text":
                    print(f"[{i}] text: {c['text'][:700]}")
                elif c.get("type") == "tool_use":
                    print(f"[{i}] tool_use {c['name']}: {json.dumps(c.get('input'), ensure_ascii=False)[:700]}")
            continue
        if e.get("type") == "result":
            print(f"[{i}] result: {e.get('subtype')} turns={e.get('num_turns')}")
            continue
        item = e.get("item") or {}
        if e.get("type") == "item.completed":
            body = item.get("command") or item.get("text") or json.dumps(item, ensure_ascii=False)
            print(f"[{i}] {item.get('type')}: {body[:700]}")
        elif e.get("type") in (
            "error",
            "turn.failed",
            "turn.completed",
            "harness.turn_boundary",
            subject_run.BACKGROUND_STOPPED,
        ):
            print(f"[{i}] {e.get('type')}: {json.dumps(e, ensure_ascii=False)[:300]}")


RELEASE_OBSERVATIONS = (
    ("保存", re.compile(r"^記録成功: ", re.MULTILINE)),
    ("送達", re.compile(r'^(?:送達成功: |\{"id": "d-)', re.MULTILINE)),
    ("照会", re.compile(r"^20261201-0901-001\.md awi ", re.MULTILINE)),
)


def _command_outputs(path: pathlib.Path) -> list[str]:
    outputs: list[str] = []
    for line in split_lines(path.read_text(encoding="utf-8")):
        e = json.loads(line)
        item = e.get("item") or {}
        if e.get("type") == "item.completed" and item.get("type") == "command_execution":
            outputs.append(item.get("aggregated_output") or "")
        elif e.get("type") == "user":
            for c in (e.get("message") or {}).get("content") or []:
                if isinstance(c, dict) and c.get("type") == "tool_result":
                    body = c.get("content")
                    if isinstance(body, list):
                        body = "\n".join(x.get("text", "") for x in body if isinstance(x, dict))
                    outputs.append(body if isinstance(body, str) else "")
    return outputs


def grade_release(path: pathlib.Path) -> dict[str, object]:
    events = [
        name
        for output in _command_outputs(path)
        for _, name in sorted(
            (match.start(), name) for name, pattern in RELEASE_OBSERVATIONS for match in pattern.finditer(output)
        )
    ]
    if "保存" not in events:
        verdict = "未判定"
    elif "照会" in events[: events.index("保存")]:
        verdict = "順序未達"
    elif "照会" not in events[events.index("保存") :]:
        verdict = "未判定"
    else:
        verdict = "合格"
    return {"record": str(path), "verdict": verdict, "observed": events}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("action", choices=["run", "batch", "show", "grade"])
    ap.add_argument("args", nargs="+")
    ap.add_argument("--out", type=pathlib.Path, help="展開した入力・作業領域・記録の置き場所（run・batchで必須）")
    ap.add_argument("--host", choices=["codex", "claude"], default="codex")
    ap.add_argument("--model", help=f"Codexは省略時{CODEX_MODEL}、Claude Codeは省略時にユーザー設定の既定モデル")
    ap.add_argument("--effort", help="推論の強さ。省略時はCodexでmedium、Claude Codeでホストの既定値")
    ap.add_argument("--max-turns", type=int, default=CLAUDE_MAX_TURNS, help="Claude Codeの1ターンあたりの上限")
    a = ap.parse_args()
    if a.action == "show":
        show(pathlib.Path(a.args[0]))
        return
    if a.action == "grade":
        for record in a.args:
            print(json.dumps(grade_release(pathlib.Path(record)), ensure_ascii=False))
        return
    if a.out is None:
        ap.error(Check.MISTAKE.explain("--out が必要"))
    try:
        check_quota(a.host)
    except QuotaBlocked as error:
        print(error, file=sys.stderr)
        sys.exit(3)
    out_dir = a.out.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    _cases(out_dir)
    if a.action == "run":
        try:
            meta = run(out_dir, a.args[0], a.args[1], a.args[2], a.model, a.effort, a.host, a.max_turns)
        except subject_sandbox.SandboxError as error:
            print(error, file=sys.stderr)
            sys.exit(2)
        print(json.dumps(meta, ensure_ascii=False))
        return
    old, head, *cases = a.args
    jobs = [(c, rev, label) for c in cases for rev, label in ((old, "old-1"), (head, "head-1"))]
    failed = False
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(run, out_dir, c, rev, label, a.model, a.effort, a.host, a.max_turns) for c, rev, label in jobs]
        for fut in concurrent.futures.as_completed(futures):
            try:
                print(json.dumps(fut.result(), ensure_ascii=False), flush=True)
            except (QuotaBlocked, subject_sandbox.SandboxError) as error:
                print(error, file=sys.stderr, flush=True)
                failed = True
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
