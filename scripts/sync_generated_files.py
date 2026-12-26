"""リポジトリ内の自動生成ファイルを一括同期する。

起動は`uv run --frozen python scripts/sync_generated_files.py`とする。
本スクリプトは`sys.executable`で各生成器を子プロセス起動するため、子が要求するプロジェクト依存を持つ
プロジェクト環境のPythonで起動する。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

from agent_toolkit._atk import secret_values
from agent_toolkit._common import context_policy, task_documents
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import command as git_command

from pytools._internal.common import atomic_write_text

REPO_ROOT = Path(__file__).resolve().parent.parent
QUALITY_TARGETS = (
    ("agent-toolkit/skills/delegate/references/subagent.md", "result", "結果の返却", 2),
    ("agent-toolkit/skills/atk-mode/SKILL.md", "principles", "2つの原則", 2),
    ("agent-toolkit/skills/atk-mode/SKILL.md", "cautions", "原則を当てはめる時の注意", 2),
    ("agent-toolkit/skills/delegate/references/subagent.md", "environment", "任されたディレクトリの開発環境", 3),
    ("agent-toolkit/skills/atk-mode/SKILL.md", "environment", "任されたディレクトリの開発環境", 3),
    ("agent-toolkit/skills/process-wi/references/lane.md", "verification-result", "検証結果の書き方", 3),
    ("agent-toolkit/skills/process-wi/references/lane.md", "review-response", "採否と応答の記録", 3),
    ("agent-toolkit/skills/process-wi/references/lane.md", "pre-check-when", "実装前確認が要る時", 3),
    ("agent-toolkit/skills/implement/SKILL.md", "pre-check-when", "実装前確認が要る時", 3),
)
QUALITY_SKILL = "agent-basics/skills/quality-principles/SKILL.md"
QUALITY_SOURCES = {
    "result": QUALITY_SKILL,
    "principles": QUALITY_SKILL,
    "cautions": QUALITY_SKILL,
    "environment": QUALITY_SKILL,
    "verification-result": "agent-toolkit/skills/exec-review/SKILL.md",
    "review-response": "agent-toolkit/skills/exec-review/references/fix.md",
    "pre-check-when": "agent-toolkit/skills/implement/references/pre-check.md",
}
GENERATORS = (
    "scripts/sync_codex_plugin_manifests.py",
    "scripts/gen_completions.py",
    "scripts/sync_codex_agents.py",
    "scripts/sync_antigravity_plugin.py",
)


def _write(path: Path, text: str) -> None:
    if not atomic_write_text(path, text):
        raise OSError(f"生成物を書き込めない: {path}")


def sync_input_contracts(root: Path = REPO_ROOT) -> None:
    plugin = root / "agent-toolkit"
    updated: dict[Path, str] = {}
    for path, role in task_documents.launch_contract_documents(plugin):
        text = updated.get(path, path.read_text(encoding="utf-8"))
        start = f"<!-- input-contract:{role}:start -->"
        end = f"<!-- input-contract:{role}:end -->"
        if text.count(start) != 1 or text.count(end) != 1 or text.index(start) >= text.index(end):
            raise ValueError(Check.MISTAKE.explain(f"{path}: {role}の入力生成境界が一意でない"))
        source = task_documents.require_role_document(plugin, role)
        body = task_documents.input_contract_body(source)
        before, rest = text.split(start)
        _, after = rest.split(end)
        updated[path] = (
            f"{before}{start}\n"
            f"<!-- 生成元: {source.relative_to(plugin).as_posix()}の入力と継続の宣言。手動編集しない。 -->\n"
            f"{body}\n\n{end}{after}"
        )
    for path, text in updated.items():
        if path.read_text(encoding="utf-8") != text:
            _write(path, text)


def quality_source_path(key: str) -> str:
    return QUALITY_SOURCES[key]


def quality_marker(key: str) -> str:
    return Path(quality_source_path(key)).parent.name


def sync_quality_principles(root: Path = REPO_ROOT) -> None:
    """同梱した本文で判断できるよう生成時に取り込み、配布先ではtoolkit内の本文だけで品質判断を完結させる。
    pyfltr: allow-comment(判断の理由)
    """
    updated: dict[Path, str] = {}
    for relative, key, title, target_level in QUALITY_TARGETS:
        source_path = quality_source_path(key)
        source = (root / source_path).read_text(encoding="utf-8")
        sections: dict[str, tuple[int, str]] = {}
        headings = list(re.finditer(r"^(#{2,}) (.+)$", source, re.MULTILINE))
        for index, heading in enumerate(headings):
            level = len(heading[1])
            end = next((item.start() for item in headings[index + 1 :] if len(item[1]) <= level), len(source))
            sections[heading[2]] = (level, source[heading.end() : end].strip())
        path = root / relative
        text = updated[path] if path in updated else path.read_text(encoding="utf-8")
        level, body = sections[title]

        def shift_heading(match: re.Match[str], shift: int = target_level - level) -> str:
            return "#" * (len(match[1]) + shift)

        body = re.sub(
            r"^(#{2,})(?= )",
            shift_heading,
            body,
            flags=re.MULTILINE,
        )
        start = f"<!-- {quality_marker(key)}:{key}:start -->"
        end = f"<!-- {quality_marker(key)}:{key}:end -->"
        if text.count(start) != 1 or text.count(end) != 1 or text.index(start) >= text.index(end):
            raise ValueError(Check.MISTAKE.explain(f"{relative}: {key}の生成境界が一意でない"))
        before, rest = text.split(start)
        _, after = rest.split(end)
        updated[path] = f"{before}{start}\n<!-- 生成元: {source_path}「{title}」。手動編集しない。 -->\n{body}\n{end}{after}"
    for path, text in updated.items():
        if path.read_text(encoding="utf-8") != text:
            _write(path, text)


def sync_context_settings(root: Path = REPO_ROOT) -> None:
    tokens = context_policy.HOST_FALLBACK_TOKENS
    if tokens % 1000:
        raise ValueError(Check.MISTAKE.explain("Antigravityの設定で表せる千トークン単位を指定してください。"))
    codex = context_policy.CODEX_FALLBACK_TOKENS
    replacements = (
        ("share/claude_settings_json_managed.json", r'("autoCompactWindow": )\d+', str(tokens)),
        (".chezmoi-source/dot_codex/modify_private_config.toml", r'("model_auto_compact_token_limit" )\d+', str(codex)),
        ("share/user.env", r"^(AGY_CLI_AUTO_COMPACT_OVERRIDE=)\d+K$", f"{tokens // 1000}K"),
    )
    updates: dict[Path, str] = {}
    for relative, pattern, value in replacements:
        path = root / relative
        source = path.read_text(encoding="utf-8")
        target, count = re.subn(pattern, r"\g<1>" + value, source, flags=re.MULTILINE)
        if count != 1:
            raise ValueError(Check.MISTAKE.explain(f"{relative}: 安全網の設定箇所が一意でない"))
        if target != source:
            updates[path] = target
    for path, target in updates.items():
        _write(path, target)


def sync_secret_patterns(root: Path = REPO_ROOT) -> None:
    path = root / "agent-toolkit/hooks/secret_patterns.json"
    text = json.dumps(secret_values.general_rules(), ensure_ascii=False, indent=2) + "\n"
    if not path.is_file() or path.read_text(encoding="utf-8") != text:
        _write(path, text)


def run_generator(path: str) -> int:
    return subprocess.run([sys.executable, "-E", path], cwd=REPO_ROOT, check=False).returncode


def _worktree_changes(root: Path) -> dict[str, bytes | str | None]:
    status = git_command.run(
        ["--no-optional-locks", "status", "--porcelain=v1", "-z", "--no-renames", "--untracked-files=all"],
        root,
        env=os.environ,
        check=True,
        stdout=subprocess.PIPE,
        timeout=30,
        recover_stale_lock=False,
    )
    changes: dict[str, bytes | str | None] = {}
    for row in status.stdout.split(b"\0"):
        if not row:
            continue
        relative = os.fsdecode(row[3:])
        path = root / relative
        if path.is_symlink():
            changes[relative] = os.readlink(path)
        elif path.is_file():
            with path.open("rb") as stream:
                changes[relative] = hashlib.file_digest(stream, "sha256").digest()
        else:
            changes[relative] = None
    return changes


def _diagnostic(path: str, message: str) -> None:
    print(f"{path}:0: error: {message}", file=sys.stderr)


def _changes_after_sync(before: dict[str, bytes | str | None]) -> int:
    after = _worktree_changes(REPO_ROOT)
    missing = object()
    changed = sorted(path for path in before.keys() | after.keys() if before.get(path, missing) != after.get(path, missing))
    if not changed:
        return 0
    for path in changed:
        _diagnostic(
            path,
            "同期で生成物を更新。次の操作: uv run --frozen python scripts/sync_generated_files.pyで同期し、"
            "更新された生成物をコミットしてください。",
        )
    print(Check.MISTAKE, file=sys.stderr)
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fail-on-change", action="store_true", help="同期で生成物を更新したときは変更したパスを示して終了1")
    args = parser.parse_args(argv)
    try:
        before = _worktree_changes(REPO_ROOT) if args.fail_on_change else None
    except (OSError, subprocess.SubprocessError) as error:
        return _worktree_check_failed(error)
    try:
        sync_quality_principles()
        sync_input_contracts()
        sync_context_settings()
        sync_secret_patterns()
    except (OSError, KeyError, ValueError) as error:
        _diagnostic(
            "scripts/sync_generated_files.py",
            f"契約本文の同期に失敗: {error}。次の操作: 役割文書か`QUALITY_SOURCES`が挙げるファイルの節と、"
            "配置先の生成境界を修正してください。",
        )
        return 1
    failures: list[str] = []
    for generator in GENERATORS:
        if run_generator(generator) != 0:
            failures.append(generator)
    if failures:
        for path in failures:
            _diagnostic(
                path,
                "生成に失敗。次の操作: この生成器の失敗理由を修正し、"
                "uv run --frozen python scripts/sync_generated_files.pyを再実行してください。",
            )
        return 1
    if before is None:
        return 0
    try:
        return _changes_after_sync(before)
    except (OSError, subprocess.SubprocessError) as error:
        return _worktree_check_failed(error)


def _worktree_check_failed(error: OSError | subprocess.SubprocessError) -> int:
    _diagnostic(
        "scripts/sync_generated_files.py",
        f"同期の差分確認に失敗: {error}。次の操作: Gitで作業ツリーの状態を確認してから同期を再実行してください。",
    )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
