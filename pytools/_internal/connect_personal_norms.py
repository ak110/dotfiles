"""個人の規範とスキルの共通の置き場所を、各CLIが読む場所へつなぐ。

Codex・Antigravity CLI・OpenCodeはスキルの置き場所を自分で読み、OpenCodeの規範は
`pytools/_internal/install_opencode_toolkit.py`が`instructions`へ登録する。 pyfltr: allow-comment(連動先)
"""

import datetime
import logging
import re
from collections.abc import Callable
from pathlib import Path

from pytools._internal import cleanup_paths, common, log_format, post_apply_outcome, setup_codex_links

logger = logging.getLogger(__name__)

RULES = Path(".config/agent-toolkit/rules")
SKILLS = Path(".agents/skills")
_NAME = "agent-toolkit-personal"
_CLAUDE_RULES = Path(".claude/rules")
_CLAUDE_SKILLS = Path(".claude/skills")
_CODEX_AGENTS = Path(".codex/AGENTS.md")
_AGY_RULES = Path(".gemini/config/rules")

# 期限を過ぎたら、`_replace_moved_skill`・`_LEGACY_CODEX_AGENTS`と一緒に消す。 pyfltr: allow-comment(判断の理由)
MOVED_RULES = [
    cleanup_paths.RemovedPath(Path("myprojects-common.md"), datetime.date(2026, 12, 27)),
    cleanup_paths.RemovedPath(Path("myprojects.md"), datetime.date(2026, 12, 27)),
    cleanup_paths.RemovedPath(Path("ssh-peer-hosts.local.md"), datetime.date(2026, 12, 27)),
]
MOVED_SKILLS = [
    cleanup_paths.RemovedPath(Path("apply-followup-ledger"), datetime.date(2026, 12, 27)),
    cleanup_paths.RemovedPath(Path("operate-ak110-projects"), datetime.date(2026, 12, 27)),
]

_CODEX_START = f"<!-- {_NAME}:start ~/{RULES.as_posix()}/からupdate-dotfilesが作る。変更は元のファイルに書く。 -->"
_CODEX_END = f"<!-- {_NAME}:end -->"
_CODEX_BLOCK = re.compile(rf"\n*<!-- {_NAME}:start[^\n]*\n.*\n{re.escape(_CODEX_END)}\n?", re.DOTALL)
_LEGACY_CODEX_AGENTS = re.compile(
    r"\A<!-- dotfilesリポジトリの\.chezmoi-source/dot_codex/AGENTS\.md[^\n]*\n\n<atk-auto [^\n]*\n.*?\n</atk-auto>\n?",
    re.DOTALL,
)


def run() -> post_apply_outcome.PostApplyOutcome:
    home = Path.home()
    notices: list[post_apply_outcome.PostApplyNotice] = []
    failures: list[str] = []
    rules = _read_rules(home, failures)
    connections: dict[str, Callable[[], bool]] = {
        "Claude Codeのスキル": lambda: _connect_claude_skills(home, notices, failures),
        "Claude Codeの規範": lambda: _connect_claude_rules(home, notices, failures),
        "Codexの規範": lambda: _connect_codex_rules(home, rules),
        "Antigravity CLIの規範": lambda: _connect_agy_rules(home, rules),
    }
    changed = False
    for name, connect in connections.items():
        try:
            connected = connect()
        except (OSError, ValueError) as error:
            failures.append(f"{name}: {error}")
            continue
        changed = connected or changed
        logger.info(log_format.format_status(name, "つなぎ直した" if connected else "変更なし"))
    return post_apply_outcome.PostApplyOutcome(
        changed=changed,
        notices=tuple(notices),
        failure=" / ".join(failures) or None,
        next_action=(
            "表示されたパスの権限と文字コード（UTF-8）、使用中のプロセスを確認してupdate-dotfilesを再実行する"
            if failures
            else None
        ),
    )


def _read_rules(home: Path, failures: list[str]) -> dict[str, str]:
    directory = home / RULES
    directory.mkdir(parents=True, exist_ok=True)
    rules: dict[str, str] = {}
    for path in sorted(directory.glob("*.md")):
        try:
            text = path.read_text(encoding="utf-8-sig").strip("\n")
        except (OSError, UnicodeError) as error:
            failures.append(f"規範を読めない: {path}: {error}")
            continue
        if text.strip():
            rules[path.name] = text
    return rules


def _claude_directory(home: Path, relative: Path) -> Path:
    directory = home / relative
    directory.mkdir(parents=True, exist_ok=True)
    # 置き場所の途中がリンクだと、字面から求めた相対リンクが別の場所を指す。 pyfltr: allow-comment(判断の理由)
    return directory.resolve()


def _link_or_notify(dest: Path, source: Path, notices: list[post_apply_outcome.PostApplyNotice], effect: str) -> bool:
    if not dest.exists():
        return setup_codex_links.sync_directory_link(dest, source)
    if not dest.samefile(source):
        notices.append(
            post_apply_outcome.PostApplyNotice(
                f"{log_format.home_short(dest)}が既にあるため、{effect}、"
                "前者を消すか名前を変えて`update-dotfiles`を再実行する。"
            )
        )
    return False


def _connect_claude_skills(home: Path, notices: list[post_apply_outcome.PostApplyNotice], failures: list[str]) -> bool:
    skills = home / SKILLS
    skills.mkdir(parents=True, exist_ok=True)
    claude = _claude_directory(home, _CLAUDE_SKILLS)
    if claude.samefile(skills):
        return False
    sources = {path.name: path for path in sorted(skills.iterdir()) if (path / "SKILL.md").is_file()}
    changed = False
    for name, source in sources.items():
        try:
            changed = _connect_skill(claude / name, source, notices) or changed
        except OSError as error:
            failures.append(f"スキルをつなげない: {claude / name}: {error}")
    for dest in sorted(claude.iterdir()):
        if dest.name not in sources and common.is_link_like(dest) and setup_codex_links.points_to(dest, skills / dest.name):
            common.remove_link_like(dest)
            changed = True
    return changed


def release_skill_links(targets: set[str]) -> None:
    """Windowsのchezmoiは、配布先の途中にジャンクションがあると失敗する（2.74.2で確認）。 pyfltr: allow-comment(外部制約)"""
    claude = Path.home() / _CLAUDE_SKILLS
    names = {Path(target).relative_to(claude).parts[0] for target in targets if Path(target).is_relative_to(claude)}
    for name in names:
        if common.is_link_like(claude / name) and setup_codex_links.points_to(claude / name, Path.home() / SKILLS / name):
            common.remove_link_like(claude / name)


def _connect_skill(dest: Path, source: Path, notices: list[post_apply_outcome.PostApplyNotice]) -> bool:
    aside = dest.with_name(f".{dest.name}.{_NAME}")
    if aside.exists():
        if dest.exists():
            common.remove_tree(aside)
        else:
            aside.rename(dest)
    moved = dest.name in {entry.path.name for entry in MOVED_SKILLS}
    if moved and dest.exists() and not common.is_link_like(dest) and not dest.samefile(source):
        _replace_moved_skill(dest, source, aside)
        return True
    return _link_or_notify(
        dest,
        source,
        notices,
        f"Claude Codeではそちらが使われ、{log_format.home_short(source)}は使われない。このままでよければ対応不要。切り替えるには",
    )


def _replace_moved_skill(dest: Path, source: Path, aside: Path) -> None:
    dest.rename(aside)
    try:
        setup_codex_links.sync_directory_link(dest, source)
    except OSError:
        aside.rename(dest)
        raise
    common.remove_tree(aside)


def _connect_claude_rules(home: Path, notices: list[post_apply_outcome.PostApplyNotice], failures: list[str]) -> bool:
    rules = home / RULES
    claude = _claude_directory(home, _CLAUDE_RULES)
    if claude.samefile(rules):
        return False
    dest = claude / _NAME
    changed = _link_or_notify(
        dest,
        rules,
        notices,
        f"{log_format.home_short(rules)}の個人の規範がClaude Codeに届いていない。届けなくてよければ対応不要。届けるには",
    )
    if not dest.samefile(rules):
        return False
    return cleanup_paths.cleanup_paths(claude, [entry.path for entry in MOVED_RULES], failures=failures) > 0 or changed


def _connect_codex_rules(home: Path, rules: dict[str, str]) -> bool:
    path = home / _CODEX_AGENTS
    current = path.read_text(encoding="utf-8") if path.exists() else ""
    kept = _CODEX_BLOCK.sub("\n", _LEGACY_CODEX_AGENTS.sub("", current)).strip("\n")
    parts = [kept] if kept else []
    if rules:
        parts.append("\n\n".join([_CODEX_START, *(_bounded(name, text) for name, text in rules.items()), _CODEX_END]))
    updated = "\n\n".join(parts) + "\n" if parts else ""
    if updated == current:
        return False
    if updated:
        _write(path, updated)
    else:
        path.unlink()
    return True


def _bounded(name: str, text: str) -> str:
    if text.startswith("<atk-auto "):
        return text
    return f'<atk-auto source="dotfiles" kind="rules" path="~/{RULES.as_posix()}/{name}">\n{text}\n</atk-auto>'


def _connect_agy_rules(home: Path, rules: dict[str, str]) -> bool:
    directory = home / _AGY_RULES
    # `trigger`のない規範をAntigravity CLIは捨てる（1.6.4で確認）。 pyfltr: allow-comment(外部制約)
    expected = {directory / f"{_NAME}-{name}": f"---\ntrigger: always_on\n---\n\n{text}\n" for name, text in rules.items()}
    changed = False
    for path, text in expected.items():
        if path.is_file() and path.read_text(encoding="utf-8") == text:
            continue
        _write(path, text)
        changed = True
    for path in directory.glob(f"{_NAME}-*.md"):
        if path not in expected:
            path.unlink()
            changed = True
    return changed


def _write(path: Path, text: str) -> None:
    if not common.atomic_write_text(path, text, tag="個人の規範"):
        raise OSError(f"書き込みに失敗: {path}")
