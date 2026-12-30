"""個人の規範とスキルの共通の置き場所を、各CLIが読む場所へつなぐ。

Codex・Antigravity CLI・OpenCodeは、スキルの置き場所を自分で読む。 pyfltr: allow-comment(外部制約)
"""

import datetime
import hashlib
import logging
import re
import uuid
from collections.abc import Callable
from pathlib import Path

from agent_toolkit._common import host_homes

from pytools._internal import (
    cleanup_paths,
    common,
    install_opencode_toolkit,
    log_format,
    post_apply_outcome,
    removal_registry,
    setup_codex_links,
)

logger = logging.getLogger(__name__)

RULES = Path(".agents/rules")
SKILLS = Path(".agents/skills")
_NAME = "agent-toolkit-personal"
_CLAUDE_RULES = Path("rules")
_CLAUDE_SKILLS = Path("skills")
_CODEX_AGENTS = Path(".codex/AGENTS.md")
_AGY_RULES = Path(".gemini/config/rules")

# 期限を過ぎたら、`OLD_RULES`・`_distributed_skill`・`_LEGACY_CODEX_AGENTS`を使う処理と一緒に消し、
# 端末に残る写し`_OLD_COPIES`を`removed_paths`へ登録する。 pyfltr: allow-comment(判断の理由)
OLD_RULES = Path(".config/agent-toolkit/rules")
_OLD_COPIES = "agent-toolkit-copies-do-not-edit"
MOVED_RULES = [
    cleanup_paths.RemovedPath(Path("myprojects-common.md"), datetime.date(2026, 12, 28)),
    cleanup_paths.RemovedPath(Path("myprojects.md"), datetime.date(2026, 12, 28)),
    cleanup_paths.RemovedPath(Path("ssh-peer-hosts.local.md"), datetime.date(2026, 12, 28)),
]
MOVED_SKILLS = [
    cleanup_paths.RemovedPath(Path("apply-followup-ledger"), datetime.date(2026, 12, 27)),
    cleanup_paths.RemovedPath(Path("operate-ak110-projects"), datetime.date(2026, 12, 27)),
]

# masterの第一親fb3387d79e〜e559c5168cと移行直前のe4260217c9の親。 pyfltr: allow-comment(判断の理由)
# ssh-peer-hosts.local.mdは私用3ホストとその他の出力。 pyfltr: allow-comment(判断の理由)
_SKILL_FILES = {
    "apply-followup-ledger": {
        "SKILL.md": {"82cffc31630a0f89939c0c5dc2534c0251025a81afb3475416cb54cfb0d7b3ab"},
        "agents/openai.yaml": {"25edc5be7b887945ceb799a58e995e538b97235d65fd5628fe10c784ce971737"},
        "references/followup-ledger-reviews-runtime.md": {
            "7fe8ad09da85ce5f99c5e4d350506d8c63359d1e8cdbd34a4dc34cd1dfa887bf",
            "c2a3b7fab7f452d371197d7355fbd1614405cd3457b57e751d82cae81495fc94",
            "c80796736cad4a9b95b61c388f8c832ec82feb29271d771aac8d995d7ef887eb",
        },
        "references/followup-ledger-reviews.md": {
            "ae8ed6892411370e1bf8bd12cd9dc01ba910923a536bb9a04787e2fce89f934e",
            "d6e1e38eb64990cb3dd22bded8732a18652571bfbfba44ca0339e3fe8a341d63",
        },
        "references/followup-ledger-settings-dependencies.md": {
            "6d5901a428044d910f0ee03965e8dc6f37c91578dd5bd0b2496e88d1d839ec2d",
            "be6ce44241c19ffb68872cff4153d9e32487a8104abb4d4521f3ca2d4b7f7329",
            "dde905c8f9656dc571d60c21f3646cc038dfb9220092af552da9eb338a7cd315",
        },
        "references/followup-ledger-settings-markdown.md": {"12944ce6592abefbc65bd36f8d2238521fc59fa6c1248d6221812708d3315de1"},
        "references/followup-ledger-settings-skills.md": {"74051f228e716e574bac03c00e905ed732e08aa675bd3885b81efa1452b4b921"},
        "references/followup-ledger-settings-testing.md": {
            "0fa29b34747b72e8851d9189fd9b67235445b92fe5f1fde48294a05a64fdf531",
            "1fcdac8a15d9bc998b2ac013c6fe9af12bb97d1554f099c0f28ab3437bed4ac6",
        },
        "references/followup-procedure.md": {"94764f7c001dd15ce25df1d339518c0ac50a82def5b04a7b67cb44897d3128d4"},
    },
    "operate-ak110-projects": {
        "SKILL.md": {
            "11e9bf5b2e65ebb28367192493f8eb101c8fa36fd6c1976e921f689d8dc7ddee",
            "2a0a4593c6c251a19d52102b9c1a09f410d4faa28b1e635b1800ce16ada3702b",
            "3adace7e8cd4f6457820ff463be5bc153fad376113844dcb919cd4dc152a4d5e",
            "9517b37639a8b2a92186eb96b4b95fb5949ebe542c811f5d4997e115e7ac67de",
            "fecaa84903fc8242703ebed3fed2b6d80a19ddd0d26a3154ebaba323794110ac",
        },
        "references/ci-and-tooling.md": {
            "01210a0e39c822130a79ac93b79454d2116cd23808627525464c49901da7c4d8",
            "6799e4e150bb3b8aa03d5e772f17046cd7bab8413fdfffa8757305b91904da23",
        },
        "references/doc-structure.md": {
            "25269940389fcdfbce27e2a0adf313a2fa98878667f03a5788bc3c453ae25241",
            "6e4071b12344da1f633fcaa632e5543a3ac1497fd8afcc8c3d049330da90c933",
        },
        "references/project-synchronization.md": {
            "51df8ff454c1077c9a1682fb783835f615430bc372e85ba82c7b5ff2787a0b05",
            "c3d26c94e1fb0e62a76c16d589fec6b48fe0c65cf0360436026d32def2e0e640",
        },
        "references/release-operations.md": {
            "85a8cd0fb0d1652a41b0b431338ef9fe8fd8371bbfe1fa085edebc0f0142f0f4",
            "ee939172ec6059639d7c2021a670304d8f0cd89bb378aff2ac54fa85d416bcd1",
        },
        "references/ssh-peer-hosts.local.md": {
            "01ba4719c80b6fe911b091a7c05124b64eeece964e09c058ef8f9805daca546b",
            "83e8d04157dd7e50b2cee52ff09288931d56f410f44f4f7de40be5d465ec07d1",
            "8f746f6a4671f54273c108a49d28c8caca857e9e0d1f01d6b52d95aee09738e8",
            "a5abc078995ac39828f23983fce932e3a21aa14d480bdc5e65bd21135bf1a208",
            "f01ea9ce941747f06365b4d24a2889d0566828c6e18108f11a419048bcef9a2b",
            "fdd5453f793f5f3ff4ddcb84eb53d629251cfba5a8501afea687a93067b58e11",
        },
    },
}

_START = f"<!-- {_NAME}:start ~/{RULES.as_posix()}/からupdate-dotfilesが作る。変更は元のファイルに書く。 -->"
_END = f"<!-- {_NAME}:end -->"
_CODEX_BLOCK = re.compile(rf"^<!-- {_NAME}:start[^\n]*\n.*?^{re.escape(_END)}$", re.DOTALL | re.MULTILINE)
_LEGACY_CODEX_AGENTS = re.compile(
    r"\A<!-- dotfilesリポジトリの\.chezmoi-source/dot_codex/AGENTS\.md[^\n]*\n\n<atk-auto [^\n]*\n.*?\n</atk-auto>\n?",
    re.DOTALL,
)


def run() -> post_apply_outcome.PostApplyOutcome:
    home = Path.home()
    notices: list[post_apply_outcome.PostApplyNotice] = []
    failures: list[str] = []
    (home / RULES).mkdir(parents=True, exist_ok=True)
    changed = _copy_old_rules(home, notices, failures)
    rules = read_rules(home, failures)
    connections: dict[str, Callable[[], bool]] = {
        "Claude Codeのスキル": lambda: _connect_claude_skills(home, notices, failures),
        "Claude Codeの規範": lambda: _connect_claude_rules(home, notices, failures),
    }
    if not failures:
        connections["Codexの規範"] = lambda: _connect_codex_rules(home, rules)
        connections["Antigravity CLIの規範"] = lambda: _connect_agy_rules(home, rules)
        connections["OpenCodeの規範"] = lambda: _connect_opencode_rules(rules)
    for name, connect in connections.items():
        try:
            connected = connect()
        except (OSError, ValueError) as error:
            failures.append(f"{name}: {error}")
            continue
        changed = connected or changed
        logger.info(log_format.format_status(name, "つなぎ直した" if connected else "変更なし"))
    if not failures:
        changed = _remove_moved_rules(home, failures) or changed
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


def read_rules(home: Path, failures: list[str]) -> dict[str, str]:
    rules: dict[str, str] = {}
    for name, path in _rule_files(home / RULES, failures).items():
        try:
            text = path.read_text(encoding="utf-8-sig").strip("\n")
        except (OSError, UnicodeError) as error:
            failures.append(f"規範を読めない: ~/{_original(name)}: {error}")
            continue
        if text.strip():
            rules[name] = text
    return rules


def sections(rules: dict[str, str]) -> list[str]:
    return [
        text
        if text.startswith("<atk-auto ")
        else f'<atk-auto source="dotfiles" kind="rules" path="~/{_original(name)}">\n{text}\n</atk-auto>'
        for name, text in rules.items()
    ]


def _rule_files(directory: Path, failures: list[str]) -> dict[str, Path]:
    found: dict[str, Path] = {}
    seen: set[Path] = set()

    def unreadable(error: OSError) -> None:
        failures.append(f"規範のディレクトリを読めない: {error}")

    # Claude Codeと同じくリンクの先も読む。循環しないよう、同じ実体は1回だけ入る。 pyfltr: allow-comment(外部制約)
    for parent, directories, names in directory.walk(on_error=unreadable, follow_symlinks=True):
        real = parent.resolve()
        if real in seen:
            directories.clear()
            continue
        seen.add(real)
        directories.sort()
        found.update(
            {(parent / name).relative_to(directory).as_posix(): parent / name for name in names if name.endswith(".md")}
        )
    return dict(sorted(found.items()))


def _original(name: str) -> str:
    copied = name.removeprefix(f"{_OLD_COPIES}/")
    return f"{(RULES if copied == name else OLD_RULES).as_posix()}/{copied}"


def _has_old_rules(home: Path) -> bool:
    old = home / OLD_RULES
    return old.is_dir() and not old.samefile(home / RULES)


# 移行直前（52f2a4af25の親）の配布物。テンプレートはstheno、circe、euryaleの出力順。 pyfltr: allow-comment(判断の理由)
_DISTRIBUTED = {
    "myprojects-common.md": {"6f9645b1c0f9c61cf2348c58f4736dcf4b9f67c3d8092960743d57eb9a2c017d"},
    "myprojects.md": {
        "ea8a3f6208b16dddbb74d5e45663acdb244788aa0914a5c3068a68e3b539f7fc",
        "2cdd02f6b5d70aa69490fba50f41ea9306879cbda5c502970339b7bc9cc787b3",
        "51864132bfb9b3be2ce7427f3964526118af1b999f7074bc2e720c0f51137630",
    },
    "ssh-peer-hosts.local.md": {
        "659725e88f141316b33213218e9cf2f2b16ece29fa52358671485b38ad9923cb",
        "01a49758a6a8645167fe11b8e67b883f25e6a4818a4ed4c41da8dd843e819c05",
        "5f3cb26abb62e0797f55ce4c5f69eff613040580539a548ff9be77555f4bbbb9",
    },
}


def _distributed(path: Path, name: Path) -> bool:
    return (
        not path.is_symlink()
        and path.is_file()
        and hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest() in _DISTRIBUTED[name.name]
    )


def _moved_rules(home: Path, directory: Path) -> list[Path]:
    return [
        entry.path
        for entry in MOVED_RULES
        if (new := home / RULES / entry.path).is_file()
        and _distributed(old := directory / entry.path, entry.path)
        and not old.samefile(new)
    ]


def _clean_distributed(home: Path, directory: Path, failures: list[str]) -> bool:
    changed = False
    for name in _moved_rules(home, directory):
        old = directory / name
        aside = directory / f".{name}.{uuid.uuid4().hex}"
        try:
            old.rename(aside)
            if _distributed(aside, name):
                aside.unlink()
                changed = True
            elif not old.exists():
                old.hardlink_to(aside)
                aside.unlink()
                failures.append(f"移行中に内容が変わったため残した: {old}")
            else:
                failures.append(f"移行中に別の規範ができたため両方を残した: {old}、{aside}")
        except OSError as error:
            failures.append(f"旧い規範の片付けに失敗: {old}、退避先: {aside}: {error}")
    return changed


def _copy_old_rules(home: Path, notices: list[post_apply_outcome.PostApplyNotice], failures: list[str]) -> bool:
    rules = home / RULES
    copies = rules / _OLD_COPIES
    unread: list[str] = []
    remaining: dict[str, Path] = {}
    if _has_old_rules(home):
        moved = {path.as_posix() for path in _moved_rules(home, home / OLD_RULES)}
        # 新しい場所からのリンクで届く実体と、新しい場所の中の実体は、写すと二重になる。 pyfltr: allow-comment(判断の理由)
        delivered = {path.resolve() for name, path in _rule_files(rules, unread).items() if not name.startswith(_OLD_COPIES)}
        remaining = {
            name: path
            for name, path in _rule_files(home / OLD_RULES, unread).items()
            if name not in moved and path.resolve() not in delivered and not path.resolve().is_relative_to(rules.resolve())
        }
    covered = [name for name in remaining if (rules / name).exists()]
    expected = {copies / name: path for name, path in remaining.items() if name not in covered}
    if expected:
        expiry = removal_registry.expiry_date(MOVED_RULES[0].registered)
        notices.append(
            post_apply_outcome.PostApplyNotice(
                f"旧い場所~/{OLD_RULES.as_posix()}に残る個人の規範は、"
                f"{expiry.year}年{expiry.month}月{expiry.day}日を過ぎると届かなくなる（ファイルは残る）。"
                f"参照するファイルと一緒に~/{RULES.as_posix()}へ移して`update-dotfiles`を再実行する。"
                "`plugins/`から配るものは、配布元を`.chezmoi-source/dot_agents/rules/`へ移し、旧い場所のファイルを消す。"
                f"対象: {'、'.join(name for name in remaining if name not in covered)}"
            )
        )
    if covered:
        notices.append(
            post_apply_outcome.PostApplyNotice(
                f"~/{RULES.as_posix()}に同じ名前の規範があるため、旧い場所~/{OLD_RULES.as_posix()}の方は届いていない。"
                "中身を比べ、要る内容を新しい方へ入れてから、旧い方を消して`update-dotfiles`を再実行する。"
                "`plugins/`が旧い場所へ配っているなら、配布元も`.chezmoi-source/dot_agents/rules/`へ移す。"
                f"対象: {'、'.join(covered)}"
            )
        )
    failures.extend(unread)
    try:
        # 旧い場所の一部を読めない時は、前の写しを残して届け続ける。 pyfltr: allow-comment(判断の理由)
        changed = not unread and _remove_other_copies(copies, expected)
        for copy, source in expected.items():
            data = source.read_bytes()
            if copy.is_file() and copy.read_bytes() == data:
                continue
            if not common.atomic_write_bytes(copy, data, tag="個人の規範"):
                raise OSError(f"書き込みに失敗: {copy}")
            changed = True
    except OSError as error:
        failures.append(f"旧い場所の規範: {error}")
        return True
    return changed


def _remove_other_copies(copies: Path, expected: dict[Path, Path]) -> bool:
    changed = False
    for path in [*sorted(copies.rglob("*"), reverse=True), copies]:
        if path.is_file() and path not in expected:
            path.unlink()
            changed = True
        elif path.is_dir() and not any(path.iterdir()):
            path.rmdir()
    return changed


def _remove_moved_rules(home: Path, failures: list[str]) -> bool:
    if not _has_old_rules(home):
        return False
    old = home / OLD_RULES
    changed = _clean_distributed(home, old, failures)
    cleanup_paths.cleanup_empty_dirs(old.parent, [Path(old.name)], failures=failures)
    return changed


def _claude_directory(home: Path, relative: Path) -> Path:
    directory = host_homes.claude_config_dir(home=home) / relative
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
    claude = host_homes.claude_config_dir() / _CLAUDE_SKILLS
    names = {Path(target).relative_to(claude).parts[0] for target in targets if Path(target).is_relative_to(claude)}
    for name in names:
        if common.is_link_like(claude / name) and setup_codex_links.points_to(claude / name, Path.home() / SKILLS / name):
            common.remove_link_like(claude / name)


def _distributed_skill(directory: Path, name: str, *, remove: bool = False) -> bool:
    if common.is_link_like(directory) or not directory.is_dir() or (not remove and not (directory / "SKILL.md").is_file()):
        return False
    files = _SKILL_FILES[name]
    directories = {Path(path).parent.as_posix() for path in files}

    def matches(parent: Path, *, delete: bool) -> bool:
        for path in sorted(parent.iterdir()):
            relative = path.relative_to(directory).as_posix()
            if common.is_link_like(path):
                return False
            if path.is_dir():
                if relative not in directories or not matches(path, delete=delete):
                    return False
            elif (
                relative not in files
                or not path.is_file()
                or hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest() not in files[relative]
            ):
                return False
            elif delete:
                path.unlink()
        if delete:
            parent.rmdir()
        return True

    return matches(directory, delete=False) and (not remove or matches(directory, delete=True))


def _connect_skill(dest: Path, source: Path, notices: list[post_apply_outcome.PostApplyNotice]) -> bool:
    moved = dest.name in {entry.path.name for entry in MOVED_SKILLS}
    aside = dest.with_name(f".{dest.name}.{_NAME}")
    changed = False
    if moved and aside.exists() and not dest.exists() and not common.is_link_like(dest):
        aside.rename(dest)
        changed = True
    if (
        moved
        and not aside.exists()
        and not common.is_link_like(aside)
        and _distributed_skill(dest, dest.name)
        and not dest.samefile(source)
    ):
        dest.rename(aside)
        try:
            setup_codex_links.sync_directory_link(dest, source)
        except OSError:
            if not dest.exists() and not common.is_link_like(dest):
                aside.rename(dest)
            raise
        changed = True
    if moved and aside.exists():
        if (
            common.is_link_like(dest)
            and dest.exists()
            and dest.samefile(source)
            and _distributed_skill(aside, dest.name, remove=True)
        ):
            changed = True
        else:
            notices.append(
                post_apply_outcome.PostApplyNotice(f"スキルの退避先を残しました。{aside}と{dest}の内容を確認してください。")
            )
    return (
        _link_or_notify(
            dest,
            source,
            notices,
            f"Claude Codeではそちらが使われ、{log_format.home_short(source)}は使われない。このままでよければ対応不要。切り替えるには",
        )
        or changed
    )


def _connect_claude_rules(home: Path, notices: list[post_apply_outcome.PostApplyNotice], failures: list[str]) -> bool:
    rules = home / RULES
    claude = _claude_directory(home, _CLAUDE_RULES)
    if claude.samefile(rules):
        return False
    dest = claude / _NAME
    if common.is_link_like(dest) and setup_codex_links.points_to(dest, home / OLD_RULES) and _has_old_rules(home):
        common.remove_link_like(dest)
    changed = _link_or_notify(
        dest,
        rules,
        notices,
        f"{log_format.home_short(rules)}の個人の規範がClaude Codeに届いていない。届けなくてよければ対応不要。届けるには",
    )
    if not dest.samefile(rules):
        return False
    return _clean_distributed(home, claude, failures) or changed


def _connect_codex_rules(home: Path, rules: dict[str, str]) -> bool:
    path = home / _CODEX_AGENTS
    current = path.read_text(encoding="utf-8") if path.exists() else ""
    kept = _LEGACY_CODEX_AGENTS.sub("", current)
    block = "\n\n".join([_START, *sections(rules), _END]) if rules else ""
    updated, replaced = _CODEX_BLOCK.subn(lambda _: block, kept, count=1)
    if not replaced and block:
        updated = "\n\n".join(filter(None, (kept.rstrip("\n"), block)))
    updated = updated.rstrip("\n")
    if updated:
        updated += "\n"
    if updated == current:
        return False
    if updated:
        _write(path, updated)
    else:
        path.unlink()
    return True


def _connect_agy_rules(home: Path, rules: dict[str, str]) -> bool:
    directory = home / _AGY_RULES
    # `trigger`のない規範をAntigravity CLIは捨てる（1.6.4で確認）。 pyfltr: allow-comment(外部制約)
    # 直下のファイルしか読まないため、相対パスを、重ならない1つのファイル名にする。 pyfltr: allow-comment(外部制約)
    expected = {
        directory / f"{_NAME}-{name.replace('%', '%25').replace('/', '%2F')}": (f"---\ntrigger: always_on\n---\n\n{text}\n")
        for name, text in rules.items()
    }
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


def _connect_opencode_rules(rules: dict[str, str]) -> bool:
    directory = install_opencode_toolkit.config_dir()
    if not directory.is_dir():
        return False
    return install_opencode_toolkit.sync_instructions(
        directory,
        directory / f"{_NAME}.md",
        "\n\n".join([_START, *sections(rules), _END]) + "\n",
        replaced=f"~/{OLD_RULES.as_posix()}/*.md",
    )


def _write(path: Path, text: str) -> None:
    if not common.atomic_write_text(path, text, tag="個人の規範"):
        raise OSError(f"書き込みに失敗: {path}")
