"""委譲先へ渡す起動の本文を`skills/delegate/references/subagent.md`から切り出し、起動条件ごとに組み立てる。"""

from __future__ import annotations

import functools
import logging
import os
import pathlib
import re
import shlex
import sys

from agent_toolkit._agents_server import session_errors
from agent_toolkit._agents_server.context_deliveries import ContextDeliveries, ContextPrefix, Source
from agent_toolkit._agents_server.state import LaunchKind
from agent_toolkit._common import (
    delegated_session,
    message_format,
    plugin_environment,
    plugin_roots,
    runtime_environment,
    task_documents,
)

# ベース指示の公開入力契約と再検証はdocs/development/audit-records.mdの
# 「agent-toolkit/agent_toolkit/_agents_server/launch_prompts.py：委譲先のベース指示：2026年10月23日」にある。


PLUGIN_ROOT = pathlib.Path(__file__).resolve().parents[2]


SUBAGENT_PLAYBOOK = PLUGIN_ROOT / "skills/delegate/references/subagent.md"
"""全modeと全backendの起動の本文の原本。見出しと標識で節を切り出す。"""


NOTICE_HEADING = message_format.DELEGATE_NOTICE_HEADING
CONSTRAINTS_HEADING = "硬い制約"
IMMEDIATE_NOTICE_HEADING = "確認事項の即時通知"
CLAUDE_AGENT_NOTICE_HEADING = "Claude CodeのAgentツールで委譲された場合"
SERVER_NOTICE_HEADING = "agents_serverで委譲された場合"
ROLES_HEADING = "起動の種類ごとの役割"
AUTO_RESUME_HEADING = "自動再開"
ROLE_HEADINGS: dict[LaunchKind, str] = {"delegate": "通常の委譲", "explore": "探索", "shell": "実行", "write": "書込"}
RESULT_CONTRACT_START = "<!-- subagent-result-contract:start -->"
RESULT_CONTRACT_END = "<!-- subagent-result-contract:end -->"

CODEX_COMPLETION_GUIDANCE = (
    "許可された次の操作があるなら提案で止めず、要求を満たす検証まで行ってください。"
    "戻せる選択は前提を短く示して進め、ユーザーの判断・認可か、担当内で補えない外部の前提を委譲元へ渡してください。"
)


EXPLORE_CAPABILITIES = (
    "explore: 全文読取と所在探索を完成条件で分ける。"
    "出力が切り詰められたら、対象や範囲を分けて末尾まで取り直す。"
    "対象ごとに取得した根拠が結果を裏付けるか確かめる。未読や省略を不在・件数・網羅性の根拠にせず、未確認を残して完了としない。"
    "行数は取得単位の選択にだけ使い、本文の有無・内容・読了は読んだ本文で判定する。"
    "読む前に空かだけ確かめる場合はwc -cかtest -sを使う。"
    "wc -lは改行文字の数であり、改行で終わらない最終行を数えない。"
    "最後の取得範囲はsed -n '<開始行>,$p' -- <絶対パス>のように末尾まで指定する。"
    "外部の前提が不足する単位は、試した許可済みの代替手段と各結果を返す。環境作成・権限拡大・再委譲は禁止。"
    "確定した操作はshell、自由な判断を伴う書込はdelegateへ渡す。"
    "shellとdelegateは書込を拒否せず、対象と許可する操作は委譲元が定める。"
    "全backendでGitの読取照会（git grep・git show・git diff）、本文・属性検索（rg・find）、"
    "標準の読取（ハーネスのRead、cat、sed -n '<開始行>,<終了行>p' -- <絶対パス>、JSONはjq）と"
    "pyfltr grepなどの読取コマンドを使える。"
    "cat・sed・jqはPOSIXシェル向け。シェルを指定しないコマンドがPowerShellで動くなら全文は"
    "Get-Content -LiteralPath '<絶対パス>' -Encoding utf8 -ErrorAction Stopで読み、"
    "行範囲には | Select-Object -Skip <開始行-1> -First <行数>を続ける。"
    "Codexの出力の上限と取り直しはagent-toolkit:host-codex/SKILL.md「出力の上限と省略時の取り直し」に従う。"
    "対象成果物・委譲入力・ユーザーデータは読むだけにし、作成・変更・削除は禁止。"
    "起動の通知が示す自分の作業契約の1ファイルと、依頼が絶対パスで名指しした記録先への書き込みは、この禁止に含まない。"
    "実行環境が管理するキャッシュ・状態・保存出力はこの変更禁止対象と区別する。"
)
"""探索の起動の本文へ「探索」の節に続けて加える、読取の手段と完遂の条件。"""


NORMATIVE_ELEMENT = message_format.AUTO_INSERTED_ELEMENT


NORMATIVE_SOURCE = "agent-toolkit"


def _normative(body: str, *, kind: str) -> str:
    return message_format.auto_message(body, source=NORMATIVE_SOURCE, kind=kind)


def _missing(what: str) -> session_errors.ActionableRuntimeError:
    """原本の欠落を、空の本文で起動する代わりに起動の失敗として返す。"""
    return session_errors.ActionableRuntimeError(
        f"起動の本文の原本`{SUBAGENT_PLAYBOOK}`に{what}",
        next_action="原本の見出しと標識を直すか、agent-toolkitの配布物を更新してから起動し直す",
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


def result_contract() -> str:
    text = "\n".join(_playbook_lines())
    if text.count(RESULT_CONTRACT_START) != 1 or text.count(RESULT_CONTRACT_END) != 1:
        raise _missing(f"標識`{RESULT_CONTRACT_START}`と`{RESULT_CONTRACT_END}`が1組だけ無い")
    body = text.split(RESULT_CONTRACT_START, 1)[1].split(RESULT_CONTRACT_END, 1)[0].strip()
    if not body:
        raise _missing(f"標識`{RESULT_CONTRACT_START}`の区間が空である")
    return body


def base_instructions() -> str:
    return _body(2, NOTICE_HEADING)


def _hard_constraints() -> str:
    """役割によらず全modeへ渡す硬い制約の節を、見出しごと返す。"""
    return f"## {CONSTRAINTS_HEADING}\n\n{_body(2, CONSTRAINTS_HEADING)}"


def launch_prompt(kind: LaunchKind, *, notice_in_base: bool = False) -> str:
    """軽量起動では「委譲時の厳守事項」から「作業対象と認可」だけを渡す。  pyfltr: allow-comment"""
    if kind == "delegate":
        notice = _section(2, IMMEDIATE_NOTICE_HEADING)
        claude_agent = _section(3, CLAUDE_AGENT_NOTICE_HEADING, within=notice)
        server = _section(3, SERVER_NOTICE_HEADING, within=notice)
        if claude_agent[1] > server[0]:
            raise _missing(f"「{CLAUDE_AGENT_NOTICE_HEADING}」が「{SERVER_NOTICE_HEADING}」の前に無い")
        server_body = "\n".join(_playbook_lines()[server[0] + 1 : server[1]]).partition(RESULT_CONTRACT_START)[0]
        if not server_body.strip():
            raise _missing(f"「{SERVER_NOTICE_HEADING}」の本文が無い")
        excluded = [_section(2, ROLES_HEADING), claude_agent]
        if notice_in_base:
            excluded.append(_section(2, NOTICE_HEADING))
        lines = (line for index, line in enumerate(_playbook_lines()) if not any(a <= index < b for a, b in excluded))
        whole = "\n".join(lines).strip()
        return _normative(f"{whole}\n\n{_role_body(ROLE_HEADINGS[kind])}", kind=kind)
    role = _role_body(ROLE_HEADINGS[kind])
    if kind == "explore":
        role += f"\n\n{EXPLORE_CAPABILITIES}"
    scope = _body(3, "作業対象と認可", within=_section(2, "委譲時の厳守事項"))
    sections = [_hard_constraints(), scope, role, result_contract()]
    if not notice_in_base:
        sections.insert(0, base_instructions())
    return _normative("\n\n".join(sections), kind=kind)


def auto_resume_notice() -> str:
    """同じsessionの自動再開を実際に行うbackend（ClaudeとCodex）だけが起動時の指示へ加える本文。

    自動再開は、backendが子の起動結果を追跡集合へ接続していることで成立する。
    """
    return _normative(_role_body(AUTO_RESUME_HEADING), kind="auto-resume")


ADVICE_REQUEST_NOTICE = _normative(
    "この委譲先は、自分を起動した直上の委譲元へ技術的な助言を依頼できる。\n"
    "助言依頼を出す条件と手順は`agent-toolkit:delegate/SKILL.md`「助言の依頼と応答」にある。"
    "助言依頼を検討するときに、この資料の全文を読め。",
    kind="advice-request",
)


# Antigravity backendはイベントから子の起動結果を追跡集合へ登録しないため、子の終了による自動再開を保証できない。
# 自動再開の能力を伝える代わりに、backendを問わず成立する公開待機で同じ実行中に結果を回収させる。
PUBLIC_WAIT_NOTICE = _normative(
    "この実行環境では、委譲先の終了後に同じセッションが自動再開される保証は無い。\n"
    "`agents_server`で起動した委譲先の結果は、ターンを終える前に`atk agents wait`で回収する。"
    "`atk agents wait`は登録済みsessionの終了を待ち、終了したsessionの結果を返す。\n"
    "`待機中: <実行識別子>`でターンを終えない。結果が不要な委譲先は`kill`で破棄してから終える。\n"
    "自分が裏で動かした処理（検証コマンドなど）は、終わると完了の知らせで同じターンが再開する。"
    "その終わりを`manage_task`で繰り返し確かめない。"
    "ほかに進める作業がなければ、`schedule`で期限を1つ置き、待つ処理を1行で書いてツールを呼ばずに応答を終える。"
    "期限で再開したときだけ、状態を1回確かめる。",
    kind="public-wait",
)


FOCUSED_READING_ROLES = frozenset(
    {"add-wi", "process-loop-audit", "reader-fit-review", "uwi-question-review", "wi-draft-review"}
)
"""記録と文書を読むだけの役割。  pyfltr: allow-comment

コードを書く・確かめる`exec`と`exec-review`は、文の出所の案内が勧めていないので含めない。
"""


FOCUSED_READING_NOTICE = (
    "Keep each tool output small. Use narrow search terms and print only the few lines or the one section you need. "
    "Widen only if the first look misses. The reader sees only your final answer, not your research, "
    "so anything you found and left out is lost to them."
)
"""効果を比べた文面そのものを使うため、原文の英語のまま渡す。  pyfltr: allow-comment

観測と再検証はdocs/development/audit-records-agents-server.mdの
「agent-toolkit/agent_toolkit/_agents_server/launch_prompts.py：読む範囲を限定する文：2026年12月22日」にある。
"""


def _reads_focused(host: str, role_document: pathlib.Path | None) -> bool:
    if host != "claude" or role_document is None:
        return False
    return role_document.name.removesuffix(task_documents.TASK_DOCUMENT_SUFFIX) in FOCUSED_READING_ROLES


LIGHTWEIGHT_LAUNCH_KINDS = frozenset({"explore", "shell", "write"})


def python_runtime_instructions() -> str:
    """プロジェクト文書を省くCodex・Claudeの軽量起動へ、実在するPythonの起動部分を渡す。  pyfltr: allow-comment

    固定の`python`やLinuxの名前を使える前提を置かない。alias・パッケージ・wrapperの新設は、ホストの永続状態と管理対象を増やすため採らない。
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
"""Codexの1回の取得で全文が届く区間の目安（改行込み）。既定の出力上限に余裕を持たせた値。  pyfltr: allow-comment

1行でこれを超える資料と、版を確かめられない配布物には区間を示さず、通常の取得手順に任せる。
全文の一律配送や役割ごとの固定行番号は、不要な読込と版のずれを生むため採らない。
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
    """実体のパスと版の組で直近8件だけを覚え、起動ごとの本文走査と世代交代による記憶の増加を避ける。  pyfltr: allow-comment"""
    entries = []
    for path in sorted((root / "skills").glob("*/SKILL.md")):
        ends = _reading_ends(path)
        if ends:
            entries.append(f"{path.parent.name}:" + ",".join(map(str, ends)))
    return " ".join(entries)


def _reading_notice(toolkit: pathlib.Path, basics: pathlib.Path) -> str:
    lines = [
        "初読は短い資料・契約・原稿・CLI出力も各1件ずつ別のfunctions.execで取得する。"
        "長いskills/*/SKILL.mdの区間末尾行を示す。1行目から各末尾まで順に、"
        "次はその翌行から別セルで読む。指定節だけなら必要部分に限り、既に届いた本文は除く。"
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
    start = pathlib.Path(project)
    root = next((path for path in (start, *start.parents) if (path / ".git").exists()), start)
    for directory in (start, *start.parents):
        try:
            for path in sorted((directory / ".claude/skills").glob("*/SKILL.md")):
                found.setdefault(path.parent.name, path)
        except OSError as exc:
            _LOG.warning("プロジェクトのスキルを列挙できません: %s: %s", directory, exc)
        if directory == root:
            break
    if not found:
        return ""
    return "\n".join(
        [
            "プロジェクトのスキルは次のSKILL.mdにある。依頼が名指ししたか作業が該当するスキルは、"
            "プラグインのrootではなくこの絶対パスから読んで従う。",
            *(f"{name}: {path}" for name, path in sorted(found.items())),
        ]
    )


def plugin_resource_instructions(
    toolkit_root: pathlib.Path,
    host: str,
    project: str,
    *,
    starting: bool = False,
    launch_kind: LaunchKind = "delegate",
    role_document: pathlib.Path | None = None,
) -> str:
    if not toolkit_root.is_dir() or not (toolkit_root / "skills").is_dir():
        raise plugin_roots.PluginRootError(f"agent-toolkitの実在するskillsを確認できません: {toolkit_root}")
    basics_root = plugin_roots.resolve_plugin_root("agent-basics", toolkit_root, host, project)
    # Claude以外はbackendが保持済みtoolkit rootを既に案内する。
    toolkit_notice = f"agent-toolkit plugin root: {toolkit_root}\n" if host == "claude" else ""
    completion = "\n\n" + CODEX_COMPLETION_GUIDANCE if starting and host == "codex" else ""
    if starting and host == "codex" and launch_kind == "delegate":
        completion += "\n\n" + _reading_notice(toolkit_root, basics_root)
    # CodexとAntigravityは`.claude/skills/`を自動で読まない。ClaudeとOpenCodeは自分で見つける。  pyfltr: allow-comment
    if starting and host in {"codex", "agy"} and launch_kind == "delegate" and (skills := _project_skills_notice(project)):
        completion += "\n\n" + skills
    # 送った依頼を読む処理は先頭がこの案内であることを前提にするため、別の要素にせず案内の先頭へ置く。  pyfltr: allow-comment
    focused = f"{FOCUSED_READING_NOTICE}\n\n" if starting and _reads_focused(host, role_document) else ""
    resources = _normative(
        focused + toolkit_notice + plugin_roots.agent_basics_runtime_notice(basics_root, host) + "\n"
        "`agent-basics:`で始まる品質資料はagent-basicsのroot、"
        "`agent-toolkit:`のスキルと実行基盤の内部資源はagent-toolkitのrootから読んでください。"
        "それぞれの実在する絶対パスを使い、他方のバージョンからcacheパスを組み立てないでください。" + completion,
        kind="plugin-resources",
    )
    caller = caller_runtime_instructions(toolkit_root)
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
    """委譲先の入力へ前置する案内は、送達の判定を経るようにこの関数からだけ組み立てる。  pyfltr: allow-comment"""
    text = plugin_resource_instructions(
        toolkit_root, host, project, starting=starting, launch_kind=launch_kind, role_document=role_document
    )
    recorded = plugin_resource_instructions(toolkit_root, host, project) if starting else None
    return deliveries.prefix(source, text, recorded=recorded, required=required)


def caller_runtime_instructions(toolkit_root: pathlib.Path) -> str | None:
    """委譲元の`atk`が委譲先のCLIと異なるバージョンのとき、委譲元の起動部分を伝える本文を返す。

    受付中の管理サービスの世代は委譲元のCLIとバージョンが異なる場合がある。委譲元が自分のCLIでやり直す検査を
    委譲先が別のバージョンのCLIで行うと結果が一致しないため、その検査に使う起動部分を伝える。
    接続元CLIのバージョンを確認できないときも、委譲先のCLIの結果だけでは委譲元の合否を決めさせない。
    委譲先から起動された接続は管理サービスと同じ配布物を案内されるため対象外とし、転送を介さない直接起動は
    接続元と同じ配布物で動くため対象外とする。
    pyfltr: allow-comment
    """
    caller = runtime_environment.current()
    if caller is None or delegated_session.is_delegated(caller.environment):
        return None
    value = caller.environment.get(delegated_session.CALLER_PLUGIN_ROOT_ENV)
    caller_root = pathlib.Path(value) if value else None
    caller_version = (
        plugin_roots.installed_plugin_version(caller_root, "agent-toolkit")
        if caller_root is not None and caller_root.is_absolute()
        else None
    )
    server_version = plugin_roots.installed_plugin_version(toolkit_root, "agent-toolkit")
    if caller_version is None:
        command, _argument_note = plugin_environment.launcher_command(toolkit_root)
        return _normative(
            "委譲元のCLIのバージョンは不明であり、"
            f"この委譲先の配布物（バージョン {server_version or '不明'}、起動部分: {command}）と異なる場合がある。\n"
            "委譲元がやり直す検査（WI原稿のdry-run、保存時の書式の検査など）は、"
            "委譲元がその作業で使うと明示した起動部分で実行するか、委譲元が同じ原稿・引数で実行した結果を使え。"
            "委譲先の起動部分での結果だけで合否を確定したり、原稿を差し戻したりしてはいけない。\n"
            "委譲元のCLIでの結果を得られなければ、CLIの判定は未確認とし、"
            "委譲元へ、その作業の起動部分で再実行するサブコマンド・引数と原稿の絶対パスを返せ。",
            kind="caller-runtime",
        )
    if caller_root is None or caller_version == server_version:
        return None
    command, _argument_note = plugin_environment.launcher_command(caller_root)
    comparison = (
        f"この委譲先の配布物（バージョン {server_version}）とはバージョンが異なる。"
        if server_version is not None
        else "この委譲先の配布物とバージョンが同じか確認できない。"
    )
    return _normative(
        f"委譲元のCLIのバージョンは {caller_version}（起動部分: {command}）であり、{comparison}\n"
        "委譲元がやり直す検査（WI原稿のdry-run、保存時の書式の検査など）の合否は、委譲元の起動部分で実行した結果で決めよ。"
        "委譲先の結果は比較にだけ使い、異なった時は両方のバージョンと結果を返せ。"
        "委譲元の起動部分で実行できなければ、CLIの判定は未確認とし、委譲元へ再実行に必要なサブコマンド・引数を返せ。",
        kind="caller-runtime",
    )


_LOG = logging.getLogger("agent-toolkit.agents-server.state")
