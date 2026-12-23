"""リポジトリ内の自動生成ファイルを一括同期する。

起動は`uv run --frozen python scripts/sync_generated_files.py`とする。
本スクリプトは`sys.executable`で各生成器を子プロセス起動するため、子が要求するプロジェクト依存を持つ
プロジェクト環境のPythonで起動する。
"""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import subprocess
import sys
from pathlib import Path

from agent_toolkit._common import context_policy, task_documents
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import command as git_command

from pytools._internal.common import atomic_write_text

REPO_ROOT = Path(__file__).resolve().parent.parent
QUALITY_TARGETS = (
    ("agent-toolkit/skills/delegate/references/subagent.md", "result", "結果の返却", 2),
    ("agent-toolkit/skills/atk-mode/SKILL.md", "principles", "9つの原則", 2),
    ("agent-toolkit/skills/process-wi/references/lane.md", "verification-result", "検証結果の書き方", 3),
    ("agent-toolkit/skills/process-wi/references/lane.md", "review-response", "採否と応答の記録", 3),
)
QUALITY_SKILL = "agent-basics/skills/quality-principles/SKILL.md"
QUALITY_SOURCES = {
    "result": QUALITY_SKILL,
    "principles": QUALITY_SKILL,
    "verification-result": "agent-toolkit/skills/verify-changes/SKILL.md",
    "review-response": "agent-toolkit/skills/exec-review/references/fix.md",
}
GENERATORS = (
    "scripts/sync_codex_plugin_manifests.py",
    "scripts/gen_completions.py",
    "scripts/sync_codex_agents.py",
    "scripts/sync_antigravity_plugin.py",
)
RETURN_TARGETS = (
    ("exec", "skills/delegate/roles/exec.parent.md", "レーン担当の返却契約", 2),
    ("exec-review", "skills/delegate/roles/exec-review.parent.md", "実行レビューの返却契約", 2),
    ("reader-fit-review", "skills/delegate/roles/reader-fit-review.parent.md", "読者別探索の返却契約", 2),
    ("wi-draft-review", "skills/delegate/roles/wi-draft-review.parent.md", "投入前レビューの返却契約", 2),
    ("uwi-question-review", "skills/draft-wi/references/draft-uwi.md", "質問の事前判定の返却契約", 3),
    ("add-wi", "skills/delegate/roles/add-wi.parent.md", "WI投入担当の返却契約", 2),
    ("copilot-review-audit", "skills/process-wi/references/review-audit.md", "監査担当の返却契約", 3),
    ("refine-prompt", "skills/refine-prompt/SKILL.md", "評価担当の返却契約", 3),
    ("defect-investigation", "skills/delegate/references/investigation-delegation.md", "調査担当の返却契約", 3),
    ("external-write-review", "skills/review-external-writes/SKILL.md", "投稿前レビューの返却契約", 3),
    ("bulk-replace-review", "skills/delegate/roles/bulk-replace-review.parent.md", "一括置換後レビューの返却契約", 2),
    ("ui-ux-review", "skills/delegate/roles/ui-ux-review.parent.md", "UI/UXレビューの返却契約", 2),
    ("publication", "skills/delegate/roles/publication.parent.md", "公開担当の返却契約", 2),
    ("usage-trial", "skills/delegate/roles/usage-trial.parent.md", "使い手の試行の返却契約", 2),
    ("process-loop-audit", "skills/delegate/roles/process-loop-audit.parent.md", "監査役の返却契約", 2),
    ("allocation-review", "skills/delegate/references/allocation.md", "期間配分の見直し担当の返却契約", 3),
    ("allocation-reset-check", "skills/delegate/references/allocation.md", "リセット権の判断の確認担当の返却契約", 3),
)

RETURN_SOURCES = {"exec": "skills/delegate/references/exec-worker.md"}


def _return_body(source: str, role: str) -> str:
    """フェンス外の見出し境界で出力節全体を抽出する。"""
    lines: list[str] = []
    selected = False
    fence = ""
    found = 0
    for line in source.splitlines():
        marker = re.match(r"^(`{3,}|~{3,})", line)
        if marker:
            if not fence:
                fence = marker[1]
            elif marker[1][0] == fence[0] and len(marker[1]) >= len(fence):
                fence = ""
        if not fence and line == "## 出力":
            selected = True
            found += 1
            continue
        if not fence and re.match(r"^#{1,2} ", line):
            selected = False
        if selected:
            lines.append(line)
    if found != 1:
        raise ValueError(Check.MISTAKE.explain(f"{role}: 出力節がない"))
    return "\n".join(lines).strip()


def sync_return_contracts(root: Path = REPO_ROOT) -> None:
    """役割の正本から既存の呼出側文書へ返却契約だけを同期する。"""
    plugin = root / "agent-toolkit"
    updated: dict[Path, str] = {}
    for role, relative, title, level in RETURN_TARGETS:
        separate = RETURN_SOURCES.get(role)
        source = plugin / separate if separate else task_documents.require_role_document(plugin, role)
        path = plugin / relative
        body = _return_body(source.read_text(encoding="utf-8"), role)
        task_documents.require_caller_facing(body, source, "「出力」")
        # コード例の見出しは出力リテラルなので、フェンス外だけ階層を変える。
        lines = []
        fenced = False
        for line in body.splitlines():
            if line.startswith("```"):
                fenced = not fenced
            if not fenced and re.match(r"^#{3,} ", line):
                line = "#" * (level - 2) + line
            lines.append(line)
        body = "\n".join(lines)

        def relocate(match: re.Match[str], source: Path = source, path: Path = path) -> str:
            value = match[1]
            reference, separator, heading = value.partition("#")
            if reference.startswith(("/", "${")) or ":" in reference:
                return match[0]
            target = root / reference if reference.startswith("agent-toolkit/") else source.parent / reference
            if not target.is_file():
                return match[0]
            return "`" + Path(os.path.relpath(target, path.parent)).as_posix() + separator + heading + "`"

        body = re.sub(r"`([^`\n]+\.md(?:#[^`\n]*)?)`", relocate, body)

        def relocate_link(match: re.Match[str], source: Path = source, path: Path = path) -> str:
            """リンク先だけを相対化し、ラベルと節の指定を保つ。"""
            return relocate_path(match[0], source, path)

        body = re.sub(
            r"(?<=\]\()([^\s()]+\.md(?:#[^\s()]*)?)(?=\))",
            relocate_link,
            body,
        )
        start = f"<!-- return-contract:{role}:start -->"
        end = f"<!-- return-contract:{role}:end -->"
        text = updated.get(path, path.read_text(encoding="utf-8"))
        if text.count(start) != 1 or text.count(end) != 1:
            raise ValueError(Check.MISTAKE.explain(f"{relative}: {role}の生成境界が一意でない"))
        before, rest = text.split(start)
        _, after = rest.split(end)
        updated[path] = (
            f"{before}{start}\n<!-- 生成元: {source.relative_to(plugin).as_posix()}「出力」。手動編集しない。 -->\n"
            f"{'#' * level} {title}\n\n{body}\n{end}{after}"
        )
    for path, text in updated.items():
        if path.read_text(encoding="utf-8") != text:
            atomic_write_text(path, text)


def sync_input_contracts(root: Path = REPO_ROOT) -> None:
    """起動対象の宣言から全入力一覧を同期し、境界不正時は書き込まない。"""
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
            atomic_write_text(path, text)


def relocate_path(reference: str, source: Path, target: Path) -> str:
    """Markdownリンクの相対参照を配置先から解決できる形にする。"""
    name, separator, heading = reference.partition("#")
    if name.startswith(("/", "${")) or ":" in name:
        return reference
    return Path(os.path.relpath(source.parent / name, target.parent)).as_posix() + separator + heading


def quality_source_path(key: str) -> str:
    return QUALITY_SOURCES[key]


def quality_marker(key: str) -> str:
    return Path(quality_source_path(key)).parent.name


def sync_quality_principles(root: Path = REPO_ROOT) -> None:
    """正本の指定節だけを、既存の配置先へ同期する。

    同梱した本文で判断できるよう生成時に取り込み、配布先ではtoolkit内の本文だけで品質判断を完結させる。
    後続のCodex・Antigravity生成は更新後の本文を使う。
    pyfltr: allow-comment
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
            """配置先の見出し階層へそろえる。"""
            return "#" * (len(match[1]) + shift)

        body = re.sub(
            r"^(#{2,})(?= )",
            shift_heading,
            body,
            flags=re.MULTILINE,
        )
        start = f"<!-- {quality_marker(key)}:{key}:start -->"
        end = f"<!-- {quality_marker(key)}:{key}:end -->"
        if text.count(start) != 1 or text.count(end) != 1:
            raise ValueError(Check.MISTAKE.explain(f"{relative}: {key}の生成境界が一意でない"))
        before, rest = text.split(start)
        _, after = rest.split(end)
        updated[path] = f"{before}{start}\n<!-- 生成元: {source_path}「{title}」。手動編集しない。 -->\n{body}\n{end}{after}"
    for path, text in updated.items():
        if path.read_text(encoding="utf-8") != text:
            atomic_write_text(path, text)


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
        atomic_write_text(path, target)


def run_generator(path: str) -> int:
    """個別生成器を現在のPythonで実行する。"""
    return subprocess.run([sys.executable, "-E", path], cwd=REPO_ROOT, check=False).returncode


def _worktree_changes(root: Path) -> dict[str, bytes | str | None]:
    """状態の差分だけでは書き換え前後とも変更済みのファイルを判別できない。  pyfltr: allow-comment"""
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
            "更新された生成物をcommitしてください。",
        )
    print(Check.MISTAKE, file=sys.stderr)
    return 1


def main(argv: list[str] | None = None) -> int:
    """全生成器を固定順で実行し、失敗を集約する。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fail-on-change", action="store_true", help="同期で生成物を更新したときは変更したパスを示して終了1")
    args = parser.parse_args(argv)
    try:
        before = _worktree_changes(REPO_ROOT) if args.fail_on_change else None
    except (OSError, subprocess.SubprocessError) as error:
        return _worktree_check_failed(error)
    try:
        sync_quality_principles()
        sync_return_contracts()
        sync_input_contracts()
        sync_context_settings()
    except (OSError, KeyError, ValueError) as error:
        _diagnostic(
            "scripts/sync_generated_files.py",
            f"契約本文の同期に失敗: {error}。次の操作: 正本の節と配置先の生成境界を修正してください。",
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
