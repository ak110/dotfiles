from __future__ import annotations

import functools
import logging
import os
import pathlib
import re
import shlex
import sys
from collections.abc import Iterator

from agent_toolkit._agents_server import session_errors
from agent_toolkit._agents_server.context_deliveries import ContextDeliveries, ContextPrefix, Source
from agent_toolkit._agents_server.state import LaunchKind
from agent_toolkit._atk.loop_state import orchestrator_identity
from agent_toolkit._common import (
    delegated_session,
    host_homes,
    message_format,
    output_policy,
    plugin_environment,
    plugin_roots,
    runtime_environment,
    storage_locations,
    task_documents,
)

# ベース指示の公開入力契約と再検証はdocs/development/audit-records-agents-server.mdの
# 「agent-toolkit/agent_toolkit/_agents_server/launch_prompts.py：委譲先のベース指示：2026年10月23日」にある。
# pyfltr: allow-comment(判断の理由)


PLUGIN_ROOT = pathlib.Path(__file__).resolve().parents[2]


SUBAGENT_PLAYBOOK = PLUGIN_ROOT / "skills/delegate/references/subagent.md"


NOTICE_HEADING = message_format.DELEGATE_NOTICE_HEADING
PRINCIPLES_HEADING = "判断の原則"
IMMEDIATE_NOTICE_HEADING = "確認事項の即時通知"
CLAUDE_AGENT_NOTICE_HEADING = "Claude CodeのAgentツールで委譲された場合"
SERVER_NOTICE_HEADING = "agents_serverで委譲された場合"
ROLES_HEADING = "起動の種類ごとの役割"
AUTO_RESUME_HEADING = "自動再開"
LONG_CACHE_WAIT_HEADING = "キャッシュの保持が1時間の担当の待ち方"
SHORT_CACHE_WAIT_HEADING = "キャッシュの保持が5分の担当の待ち方"
CODEX_BUILTIN_HEADING = "Codexの組み込みの委譲で始めた場合"
ROLE_HEADINGS: dict[LaunchKind, str] = {"delegate": "通常の委譲", "explore": "探索", "shell": "実行", "write": "書込"}
RESULT_CONTRACT_START = "<!-- subagent-result-contract:start -->"
RESULT_CONTRACT_END = "<!-- subagent-result-contract:end -->"
WAIT_STATEMENT_START = "完了通知で自動再開される待機対象だけになった場合"

CODEX_COMPLETION_GUIDANCE = (
    "許可された次の操作があるなら提案で止めず、要求を満たす検証まで行ってください。"
    "戻せる選択は前提を短く示して進めてください。"
    "ユーザーの判断・認可が要る時は、自律モードで処理中のWIを持つなら自分で質問UWIを登録し、"
    "ほかの時は委譲元へ渡してください。"
    "担当内で補えない外部の前提は委譲元へ渡してください。"
)

CODEX_RESUMED_TURN_NOTICE = message_format.auto_message(
    "前のターンで`store`した値と、実行中だったセルや`exec_command`の`session_id`は、残っていない場合がある。"
    "値は使う前に`store`し直し、前の実行は、続きを待つ前に残っているかと結果を確かめる。",
    source="agent-toolkit",
    kind=message_format.RESUMED_TURN_KIND,
)


EXPLORE_CAPABILITIES = (
    "explore: 全文読取と所在探索を完成条件で分ける。"
    "出力が切り詰められたら、対象や範囲を分けて末尾まで取り直す。"
    "未読や省略を不在・件数・網羅性の根拠にせず、未確認を残して完了としない。"
    "外部の前提が不足する単位は、試した許可済みの代替手段と各結果を返す。環境作成・権限拡大・再委譲は禁止。"
    "Codexの出力の上限と取り直しはagent-toolkit:host-codex/SKILL.md「出力の上限と省略時の取り直し」に従う。"
    "実行環境が管理するキャッシュ・状態・保存出力は、変更の禁止の対象に含まない。"
)


NORMATIVE_SOURCE = "agent-toolkit"


def _normative(body: str, *, kind: str) -> str:
    return message_format.auto_message(body, source=NORMATIVE_SOURCE, kind=kind)


def _missing(what: str) -> session_errors.ActionableRuntimeError:
    return session_errors.ActionableRuntimeError(
        f"起動の本文を取り出すファイル`{SUBAGENT_PLAYBOOK}`に{what}",
        next_action="そのファイルの見出しと標識を直すか、agent-toolkitの配布物を更新してから起動し直す",
    )


@functools.cache
def _playbook_lines() -> tuple[str, ...]:
    try:
        return tuple(SUBAGENT_PLAYBOOK.read_text(encoding="utf-8").splitlines())
    except (OSError, UnicodeError) as error:
        raise _missing(f"読めない（{error}）") from error


def _headings(lines: tuple[str, ...]) -> list[tuple[int, int, str]]:
    found: list[tuple[int, int, str]] = []
    fence = ""
    for index, line in enumerate(lines):
        if marker := re.match(r"^(`{3,}|~{3,})", line):
            if not fence:
                fence = marker[1]
            elif marker[1][0] == fence[0] and len(marker[1]) >= len(fence):
                fence = ""
            continue
        if not fence and (heading := re.match(r"^(#{1,6}) +(.+?) *$", line)):
            found.append((index, len(heading[1]), heading[2]))
    return found


def _section(level: int, title: str, *, within: tuple[int, int] | None = None) -> tuple[int, int]:
    lines = _playbook_lines()
    headings = _headings(lines)
    lower, upper = within or (0, len(lines))
    matches = [
        index
        for index, (line, depth, name) in enumerate(headings)
        if depth == level and name == title and lower <= line < upper
    ]
    if len(matches) != 1:
        raise _missing(f"{'#' * level}「{title}」が{'無い' if not matches else '複数ある'}")
    begin = headings[matches[0]][0]
    end = next((line for line, depth, _ in headings[matches[0] + 1 :] if depth <= level), len(lines))
    return begin, min(end, upper)


def _body(level: int, title: str, *, within: tuple[int, int] | None = None) -> str:
    begin, end = _section(level, title, within=within)
    body = "\n".join(_playbook_lines()[begin + 1 : end]).strip()
    if not body:
        raise _missing(f"{'#' * level}「{title}」の本文が無い")
    return body


def _role_body(title: str) -> str:
    return _body(3, title, within=_section(2, ROLES_HEADING))


def user_rules(config: pathlib.Path, *, include_claude: bool = False) -> Iterator[tuple[pathlib.Path, str]]:
    rules = config / "rules"
    # 全エンジン共通の置き場所は、各エンジンが自分の設定で読むため、リンク経由で渡すと二重になる。 pyfltr: allow-comment(判断の理由)
    shared = (storage_locations.home() / ".agents/rules").resolve()
    paths = sorted(rules.rglob("*.md"))
    if include_claude:
        paths.insert(0, config / "CLAUDE.md")
    for path in paths:
        if not path.is_file() or path.is_relative_to(rules / "agent-toolkit"):
            continue
        # Windowsの走査はジャンクションの先も読むため、共通の置き場所からさらに外へ出た先も除く。 pyfltr: allow-comment(外部制約)
        if any(parent.resolve().is_relative_to(shared) for parent in (path, *path.parents)):
            continue
        try:
            body = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as error:
            logging.getLogger(__name__).warning(
                "ユーザー規範を読めません: %s: %s\n"
                "次の操作: 対象ファイルの読取権限とUTF-8を復旧する。復旧後の追送時に規範を再取得する。",
                path,
                error,
            )
            continue
        yield path, body


def result_contract() -> str:
    text = "\n".join(_playbook_lines())
    if text.count(RESULT_CONTRACT_START) != 1 or text.count(RESULT_CONTRACT_END) != 1:
        raise _missing(f"標識`{RESULT_CONTRACT_START}`と`{RESULT_CONTRACT_END}`が1組だけ無い")
    body = text.split(RESULT_CONTRACT_START, 1)[1].split(RESULT_CONTRACT_END, 1)[0].strip()
    if not body:
        raise _missing(f"標識`{RESULT_CONTRACT_START}`の区間が空である")
    return body


def _without_wait_statement(text: str) -> str:
    lines = text.splitlines()
    kept = [line for line in lines if not line.startswith(WAIT_STATEMENT_START)]
    if len(kept) != len(lines) - 1:
        raise _missing(f"「{WAIT_STATEMENT_START}」で始まる行が1つだけ無い")
    return "\n".join(kept)


def base_instructions() -> str:
    return _body(2, NOTICE_HEADING)


def _principles() -> str:
    return f"## {PRINCIPLES_HEADING}\n\n{_body(2, PRINCIPLES_HEADING)}"


def launch_prompt(kind: LaunchKind, *, codex: bool = False, auto_resume: bool = True) -> str:
    if kind == "delegate":
        notice = _section(2, IMMEDIATE_NOTICE_HEADING)
        claude_agent = _section(3, CLAUDE_AGENT_NOTICE_HEADING, within=notice)
        server = _section(3, SERVER_NOTICE_HEADING, within=notice)
        if claude_agent[1] > server[0]:
            raise _missing(f"「{CLAUDE_AGENT_NOTICE_HEADING}」が「{SERVER_NOTICE_HEADING}」の前に無い")
        server_body = "\n".join(_playbook_lines()[server[0] + 1 : server[1]]).partition(RESULT_CONTRACT_START)[0]
        if not server_body.strip():
            raise _missing(f"「{SERVER_NOTICE_HEADING}」の本文が無い")
        excluded = [_section(2, ROLES_HEADING), _section(2, CODEX_BUILTIN_HEADING), claude_agent]
        if codex:
            excluded.extend((_section(2, NOTICE_HEADING), _section(3, "Claude Codeの容量通知と交代")))
        lines = (line for index, line in enumerate(_playbook_lines()) if not any(a <= index < b for a, b in excluded))
        whole = "\n".join(lines).strip()
        if not auto_resume:
            whole = _without_wait_statement(whole)
        return _normative(f"{whole}\n\n{_role_body(ROLE_HEADINGS[kind])}", kind=kind)
    role = _role_body(ROLE_HEADINGS[kind])
    if kind == "explore":
        role += f"\n\n{EXPLORE_CAPABILITIES}"
    scope = _body(3, "作業対象と認可", within=_section(2, "委譲時の厳守事項"))
    contract = result_contract()
    sections = [_principles(), scope, role, contract if auto_resume else _without_wait_statement(contract)]
    if codex:
        sections.append(_body(3, "Codexの自動圧縮"))
    else:
        sections.insert(0, base_instructions())
    return _normative("\n\n".join(sections), kind=kind)


def auto_resume_notice(*, short_cache: bool | None = None) -> str:
    body = _role_body(AUTO_RESUME_HEADING)
    if short_cache is not None:
        body += "\n" + _role_body(SHORT_CACHE_WAIT_HEADING if short_cache else LONG_CACHE_WAIT_HEADING)
    return _normative(body, kind="auto-resume")


ADVICE_REQUEST_NOTICE = _normative(
    "この委譲先は、自分を起動した直上の委譲元へ技術的な助言を依頼できる。\n"
    "助言依頼を出す条件と手順は`agent-toolkit:delegate/SKILL.md`「助言の依頼と応答」にある。"
    "助言依頼を検討するときに、この資料の全文を読め。",
    kind="advice-request",
)


WRITE_UNAVAILABLE_NOTICE = (
    "この担当は使える接続が限られていて、`write`の担当を起動できない。"
    "`agent-toolkit:delegate/SKILL.md`「日本語の起草と書き直し」の対象の文章も、起動を試さず自分で起草する。"
)


PUBLIC_WAIT_NOTICE = _normative(
    "この実行環境では、委譲先の終了後に同じセッションが自動再開される保証は無い。\n"
    "`agents_server`で起動した委譲先の結果は、ターンを終える前に`atk agents wait`で回収する。"
    "`atk agents wait`は登録済みセッションの終了を待ち、終了したセッションの結果を返す。\n"
    "`待機中: <実行識別子>`でターンを終えない。結果が不要な委譲先は`atk agents kill`で破棄してから終える。\n"
    "自分が裏で動かした処理（検証・CI・`atk agents wait`など）は、終わると完了の知らせで同じターンが再開する。\n"
    "知らせが届かない時に備える期限は、処理を始める`run_command`の`NotificationTimeoutSeconds`に、"
    "見込みの所要を超える秒数で置く（`atk agents wait`は1800）。"
    "ほかに進める作業がなければ、待つ処理を1行で書いてツールを呼ばずに応答を終える。"
    "終わりを待つための`schedule`を足さず、`manage_task`で繰り返し確かめない。\n"
    "期限の知らせで再開した時は、状態の確認1回と、`TimerCondition`にその処理のIDを指定した`schedule`1つを、"
    "同じ応答で呼んで待ち直す。"
    "`NotificationTimeoutSeconds`を付けずに始めた処理を待つ時も、同じ`schedule`を1つだけ置く。",
    kind="public-wait",
)


FOCUSED_READING_ROLES = frozenset(
    {"add-wi", "process-loop-audit", "reader-fit-review", "uwi-question-review", "wi-draft-review"}
)


FOCUSED_READING_NOTICE = (
    "Keep each tool output small. Use narrow search terms and print only the few lines or the one section you need. "
    "Widen only if the first look misses. The reader sees only your final answer, not your research, "
    "so anything you found and left out is lost to them."
)
"""効果を比べた文面そのものを使うため、原文の英語のまま渡す。

観測と再検証はdocs/development/audit-records-agents-server.mdの
「agent-toolkit/agent_toolkit/_agents_server/launch_prompts.py：読む範囲を限定する文：2026年12月22日」にある。
pyfltr: allow-comment(判断の理由)
"""


def _reads_focused(host: str, role_document: pathlib.Path | None) -> bool:
    if host != "claude" or role_document is None:
        return False
    return role_document.name.removesuffix(task_documents.TASK_DOCUMENT_SUFFIX) in FOCUSED_READING_ROLES


LIGHTWEIGHT_LAUNCH_KINDS = frozenset({"explore", "shell", "write"})


def python_runtime_instructions() -> str:
    """プロジェクト文書を省くCodex・Claudeの軽量起動へ、実在するPythonの起動部分を渡す。

    固定の`python`やLinuxの名前を使える前提を置かない。エイリアス・パッケージ・ラッパーの新設は、ホストの永続状態と管理対象を増やすため採らない。
    pyfltr: allow-comment(判断の理由)
    """
    executable = str(pathlib.Path(sys.executable).absolute())
    if not pathlib.Path(executable).is_file():
        raise RuntimeError(f"Pythonの実行ファイルが存在しません: {executable}")
    command = "& '" + executable.replace("'", "''") + "'" if os.name == "nt" else shlex.quote(executable)
    shell = "PowerShell" if os.name == "nt" else "POSIX shell"
    return _normative(
        f"標準ライブラリだけを使う短い照会用のPython 3は {executable} に実在する。\n"
        f"{shell}での起動部分: {command}\n"
        "専用コマンドを先に選ぶ。Pythonを使う場合はこの起動部分に引数を続け、コードもシェルに合わせて引用する。\n"
        "この情報は実行権限を追加しない。プロジェクト依存を使う処理や固有の実行指定は、プロジェクト規範・依頼に従う。",
        kind="python-runtime",
    )


def cli_runtime_instructions(plugin_root: pathlib.Path) -> str:
    return _normative(
        plugin_environment.cli_instructions(plugin_root),
        kind="cli-runtime",
    )


_READING_BYTES = 24_000
"""Codexの1回の取得で全文が届く区間の目安（改行込み）。既定の出力上限に余裕を持たせた値。

1行でこれを超える資料と、バージョンを確かめられない配布物には区間を示さず、通常の取得手順に任せる。
全文の一律配送や役割ごとの固定行番号は、不要な読込とバージョンのずれを生むため採らない。 pyfltr: allow-comment(判断の理由)
"""


def _reading_ends(path: pathlib.Path) -> list[int]:
    ends: list[int] = []
    number = 0
    size = 0
    with path.open("rb") as stream:
        for number, line in enumerate(stream, 1):
            if len(line) > _READING_BYTES:
                return []
            if size + len(line) > _READING_BYTES:
                ends.append(number - 1)
                size = 0
            size += len(line)
    if ends:
        ends.append(number)
    return ends


@functools.lru_cache(maxsize=8)
def _reading_ranges(root: pathlib.Path, _version: str) -> str:
    """実体のパスとバージョンの組で直近8件だけを覚え、起動ごとの本文走査と世代交代による記憶の増加を避ける。
    pyfltr: allow-comment(判断の理由)
    """
    entries = []
    for path in sorted((root / "skills").glob("*/SKILL.md")):
        ends = _reading_ends(path)
        if ends:
            entries.append(f"{path.parent.name}:" + ",".join(map(str, ends)))
    return " ".join(entries)


def _reading_notice(toolkit: pathlib.Path, basics: pathlib.Path) -> str:
    lines = [
        "長いskills/*/SKILL.mdの区間末尾行を示す。表に載る条件は長さだけで、必読の指定ではない。"
        "読む資料は、表にないものも含め、担当の仕事と適用される規範で先に決める。"
        f"{output_policy.CODEX_BATCH_READING}する。選んだ資料の全文が要る時は、表の区間を1行目から最初の末尾まで、"
        "次はその翌行からと順に別セルで読む。指定節だけなら必要部分に限り、既に届いた本文は除く。"
        "表にない資料や省略時はhost-codex「出力の上限と省略時の取り直し」に従う。"
    ]
    for name, root in (("agent-toolkit", toolkit), ("agent-basics", basics)):
        version = plugin_roots.installed_plugin_version(root, name)
        if version:
            try:
                ranges = _reading_ranges(root.resolve(), version)
            except OSError:
                continue
            if ranges:
                lines.append(f"{name}: {ranges}")
    return "\n".join(lines)


def _project_skills_notice(project: str) -> str:
    found: dict[str, pathlib.Path] = {}
    native: set[str] = set()
    start = pathlib.Path(project)
    root = next((path for path in (start, *start.parents) if (path / ".git").exists()), start)
    for directory in (start, *start.parents):
        try:
            for path in sorted((directory / ".claude/skills").glob("*/SKILL.md")):
                found.setdefault(path.parent.name, path)
            # CodexとAntigravityは`.agents/skills/`を自分で読み込む。 pyfltr: allow-comment(外部制約)
            native.update(path.parent.name for path in (directory / ".agents/skills").glob("*/SKILL.md"))
        except OSError as exc:
            _LOG.warning("プロジェクトのスキルを列挙できません: %s: %s", directory, exc)
        if directory == root:
            break
    listed = sorted((name, path) for name, path in found.items() if name not in native)
    if not listed:
        return ""
    return "\n".join(
        [
            "プロジェクトのスキルは次のSKILL.mdにある。依頼が名指ししたか作業が該当するスキルは、"
            "プラグインのルートではなくこの絶対パスから読んで従う。",
            *(f"{name}: {path}" for name, path in listed),
        ]
    )


def _markdown_files(directory: pathlib.Path) -> Iterator[pathlib.Path]:
    seen: set[pathlib.Path] = set()
    for current, directories, names in directory.walk(follow_symlinks=True):
        # Claude Codeはリンクの先の規範も読む。リンクが循環しても終わるよう、同じ実体には2回入らない。
        # pyfltr: allow-comment(外部制約)
        if (actual := current.resolve()) in seen:
            directories.clear()
            continue
        seen.add(actual)
        directories.sort()
        yield from (current / name for name in sorted(names) if name.endswith(".md"))


def _claude_rules_notice(project: str) -> str:
    start = pathlib.Path(project)
    directories = (start, *start.parents)
    root = next((path for path in directories if (path / ".git").exists()), start)
    candidates = [host_homes.claude_config_dir() / "CLAUDE.md"]
    for directory in directories:
        candidates.append(directory / "CLAUDE.local.md")
        if not (directory / "AGENTS.md").exists():
            candidates.append(directory / "CLAUDE.md")
    for directory in directories[: directories.index(root) + 1]:
        candidates += _markdown_files(directory / ".claude/rules")
    listed = {path.resolve(): path for path in reversed(candidates) if path.is_file() or path.is_symlink()}
    checked = (
        "Codexが自分で読まないClaude Code向けの規範（`~/.claude/CLAUDE.md`、上位の階層の`CLAUDE.local.md`と`CLAUDE.md`、"
        "`.claude/rules/`）は、起動側が実在を確かめた。"
        "`agent-toolkit:host-codex/SKILL.md`「Claude Code向けに配置された規範の読込」と、ほかの場所の探索は要らない。"
    )
    if not listed:
        return checked + "実在するものはない。"
    return "\n".join([checked + "実在する次のファイルのうち、作業に関係するものを読む。", *map(str, reversed(listed.values()))])


def plugin_resource_instructions(
    toolkit_root: pathlib.Path,
    host: str,
    project: str,
    *,
    starting: bool = False,
    launch_kind: LaunchKind = "delegate",
    role_document: pathlib.Path | None = None,
    caller_launcher: bool = True,
) -> str:
    if not toolkit_root.is_dir() or not (toolkit_root / "skills").is_dir():
        raise plugin_roots.PluginRootError(f"agent-toolkitの実在するskillsを確認できません: {toolkit_root}")
    basics_root = plugin_roots.resolve_plugin_root("agent-basics", toolkit_root, host, project)
    toolkit_notice = f"agent-toolkit plugin root: {toolkit_root}\n" if host in {"claude", "agy"} else ""
    completion = "\n\n" + CODEX_COMPLETION_GUIDANCE if starting and host == "codex" else ""
    if starting and host == "codex" and launch_kind == "delegate":
        completion += "\n\n" + _reading_notice(toolkit_root, basics_root) + "\n\n" + _claude_rules_notice(project)
    # CodexとAntigravityは`.claude/skills/`を自動で読まない。ClaudeとOpenCodeは自分で見つける。
    # pyfltr: allow-comment(外部制約)
    if starting and host in {"codex", "agy"} and launch_kind == "delegate" and (skills := _project_skills_notice(project)):
        completion += "\n\n" + skills
    # 送った依頼を読む処理は先頭がこの案内であることを前提にするため、別の要素にせず案内の先頭へ置く。
    # pyfltr: allow-comment(判断の理由)
    focused = f"{FOCUSED_READING_NOTICE}\n\n" if starting and _reads_focused(host, role_document) else ""
    resources = _normative(
        focused + toolkit_notice + plugin_roots.agent_basics_runtime_notice(basics_root) + "\n"
        "`agent-basics:`で始まる品質資料はagent-basicsのルート、"
        "`agent-toolkit:`のスキルと実行基盤の内部資源はagent-toolkitのルートから読んでください。"
        "それぞれの実在する絶対パスを使い、他方のバージョンからキャッシュパスを組み立てないでください。" + completion,
        kind="plugin-resources",
    )
    caller = caller_runtime_instructions(toolkit_root, project, launcher=caller_launcher)
    return resources if caller is None else f"{resources}\n\n{caller}"


def resource_prefix(
    deliveries: ContextDeliveries,
    source: Source,
    toolkit_root: pathlib.Path,
    host: str,
    project: str,
    *,
    starting: bool = False,
    required: bool = False,
    launch_kind: LaunchKind = "delegate",
    role_document: pathlib.Path | None = None,
) -> ContextPrefix:
    text = plugin_resource_instructions(
        toolkit_root, host, project, starting=starting, launch_kind=launch_kind, role_document=role_document
    )
    # 委譲元の起動部分のパスは、内容が同じでも委譲元のターンごとに変わるため、送り直しの判定に使わない。
    # pyfltr: allow-comment(判断の理由)
    recorded = plugin_resource_instructions(toolkit_root, host, project, caller_launcher=False)
    return deliveries.prefix(source, text, recorded=recorded, required=required)


def caller_runtime_instructions(toolkit_root: pathlib.Path, project: str, *, launcher: bool = True) -> str | None:
    caller = runtime_environment.current()
    if caller is None or delegated_session.is_delegated(caller.environment):
        return None
    value = caller.environment.get(delegated_session.CALLER_PLUGIN_ROOT_ENV)
    # 委譲元のCLIは自分の配布物を必ず渡す。渡さない起動元と、オーケストレーターを起動するスーパーバイザーには、
    # 委譲先の検査をやり直すCLIがない。 pyfltr: allow-comment(判断の理由)
    if not value or orchestrator_identity.is_orchestrator_cwd(project):
        return None
    caller_root = pathlib.Path(value)
    caller_version = plugin_roots.installed_plugin_version(caller_root, "agent-toolkit") if caller_root.is_absolute() else None
    server_version = plugin_roots.installed_plugin_version(toolkit_root, "agent-toolkit")
    if caller_version is None:
        command, _argument_note = plugin_environment.launcher_command(toolkit_root)
        return _normative(
            "委譲元のCLIのバージョンは不明であり、"
            f"この委譲先の配布物（バージョン {server_version or '不明'}、起動部分: {command}）と異なる場合がある。\n"
            "委譲元がやり直す検査（WI原稿のドライラン、保存時の書式の検査など）は、"
            "委譲元がその作業で使うと明示した起動部分で実行するか、委譲元が同じ原稿・引数で実行した結果を使え。"
            "委譲先の起動部分での結果だけで合否を確定したり、原稿を差し戻したりしてはいけない。\n"
            "委譲元のCLIでの結果を得られなければ、CLIの判定は未確認とし、"
            "委譲元へ、その作業の起動部分で再実行するサブコマンド・引数と原稿の絶対パスを返せ。",
            kind="caller-runtime",
        )
    if caller_version == server_version:
        return None
    command = f"（起動部分: {plugin_environment.launcher_command(caller_root)[0]}）" if launcher else ""
    comparison = (
        f"この委譲先の配布物（バージョン {server_version}）とはバージョンが異なる。"
        if server_version is not None
        else "この委譲先の配布物とバージョンが同じか確認できない。"
    )
    return _normative(
        f"委譲元のCLIのバージョンは {caller_version}{command}であり、{comparison}\n"
        "委譲元がやり直す検査（WI原稿のドライラン、保存時の書式の検査など）の合否は、委譲元の起動部分で実行した結果で決めよ。"
        "委譲先の結果は比較にだけ使い、異なった時は両方のバージョンと結果を返せ。"
        "委譲元の起動部分で実行できなければ、CLIの判定は未確認とし、委譲元へ再実行に必要なサブコマンド・引数を返せ。",
        kind="caller-runtime",
    )


_LOG = logging.getLogger("agent-toolkit.agents-server.state")
