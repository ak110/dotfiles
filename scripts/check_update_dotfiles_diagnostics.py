from __future__ import annotations

import os
import pathlib
import re
import sys

from agent_toolkit._common.diagnostic_redaction import redact_secrets
from agent_toolkit._common.rejection import Check


class UpgradeCheckError(RuntimeError):
    pass


_LEGACY_ANTIGRAVITY_UPDATE_WARNING = "Antigravityのプラグインを更新しました。新しいagyセッションで反映を確認してください。"

_CODEX_HOOK_TRUST_NOTICE = (
    "Codexの入力欄で`/hooks`を実行し、agent-toolkitの未信頼・変更済みフックの定義を確認して信頼してください。"
    "その後、そのセッションを終了して新しいセッションを開始してください。"
    "セッションの開始時（SessionStart）に、入口のスキル`agent-toolkit:atk-mode`を起動する案内が届きます。"
    "新しいセッションでエージェントに「起動時にatk-modeを起動する案内を受け取ったか確認して」と尋ねてください。"
)
"""`install_codex_plugins.py`の同名案内の本文。上記と同じ制約により一致を試験する。"""

_INHERITED_JOB_WARNING = (
    "起動元のWindows Jobは離脱を許可していません。起動元のJobの制限を継承して管理サービスを起動しました。"
    "そのJob終了後のサービス生存は保証しません。\n"
    "次の操作: Claude/Codexを起動した端末・IDE・サービスのJob離脱可否を、その起動元の管理者へ確認してください。"
    "確認できない場合は、起動元とこの診断を添えてagent-toolkitの管理者へ問い合わせてください。"
)


_MCP_WARMUP_SUCCESS = re.compile(
    r" run=(?P<run>\S+) INFO +agent-toolkit warmup: "
    r"MCPのinitialize・tools/list・終了(?P<published>・管理サービスの公開)?を確認 \(\d+\.\d秒\): (?P<target>.+)$"
)

_MCP_WARNING_TARGET_SEPARATOR = re.compile(r"(?<=[/\\]agents_server_mcp\.py), ")


def _is_installed_mcp_target(target: str, home: pathlib.Path) -> bool:
    path = pathlib.Path(target)
    if not (path.is_absolute() and path.is_file()):
        return False
    try:
        parts = path.resolve().relative_to(home.resolve()).parts
    except OSError, ValueError:
        return False
    if parts[-2:] != ("agent_toolkit", "agents_server_mcp.py"):
        return False
    if len(parts) == 4 and parts[0] == "dotfiles":
        return parts[1] in {"agent-toolkit", "agent-toolkit-agy"}
    return (
        len(parts) == 8
        and parts[0] in {".claude", ".codex"}
        and parts[1:5] == ("plugins", "cache", "ak110-dotfiles", "agent-toolkit")
    )


def _installed_mcp_job_warning(
    message: str,
    continuation: list[str],
    home: pathlib.Path,
    published_targets: set[str],
    isolated_targets: set[str],
) -> bool:
    targets, separator, warning = message.strip().partition(": ")
    if not separator or "\n".join((warning, *continuation)) != _INHERITED_JOB_WARNING:
        return False
    if (
        len(published_targets) != 1
        or published_targets & isolated_targets
        or not all(_is_installed_mcp_target(target, home) for target in published_targets)
    ):
        return False
    warned = _MCP_WARNING_TARGET_SEPARATOR.split(targets)
    successful_targets = published_targets | isolated_targets
    return len(warned) == len(set(warned)) and all(
        target in successful_targets and _is_installed_mcp_target(target, home) for target in warned
    )


_UV_HARDLINK_FALLBACK = "warning: Failed to hardlink files; falling back to full copy. This may lead to degraded performance."
"""uvがhardlinkできず複製へ切り替えたときの診断。導入は完了しており、更新の失敗ではない。"""

_SHADOWING_INSTALL = re.compile(r"重複ツールの削除: (?P<found>.+?)がmise管理の\S+より先にPATHへあるため、")

_MISSING_RELEASE = re.compile(
    r"(?:atk-launcher|statusline): 対応するCI成果物が見つからない（(?P<tags>[^）]+)）。対象タグのCIと公開の状態を確認する。"
    r"(?:既設のランチャーを維持した。|ランチャーを導入せず、既存のuv経路を使う。|既存のバイナリを維持した。)"
)


_MISSING_PATH_ENTRY = re.compile(r"PATH 整理: ユーザー PATH に存在しないエントリーを検出: \S.* \(展開: (?P<expanded>.+?)\)。")


_UPDATE_LOG_LINE = re.compile(r" run=(?P<run>\S+) (?P<level>[A-Z]+) (?P<message>.*)$")
_PATH_STEP = "ユーザー PATH 整理 (Windows)"
_PATH_STEP_LABEL = re.compile(rf"\[(?P<step_id>\d+/\d+)\] {re.escape(_PATH_STEP)}(?: (?P<duration>\(\d+\.\d+秒\)))?")
_PATH_REPAIR_HINT = "再導入の予定が無ければWindowsの「環境変数」でユーザーのPathからこのエントリーを削除する"
_PATH_ORIGINAL_WARNING = re.compile(_MISSING_PATH_ENTRY.pattern + re.escape(_PATH_REPAIR_HINT))
_PATH_WARNING_SUMMARY = f"警告が出た工程: {_PATH_STEP}。各工程の警告にある原因を解消し、`update-dotfiles`を再実行する"


def _windows_path_summary_indexes(lines: list[str], home: pathlib.Path) -> set[int]:
    states: dict[str, str] = {}
    accepted = set()
    for index, line in enumerate(lines):
        if (match := _UPDATE_LOG_LINE.search(line)) is None:
            continue
        run, level, text = match["run"], match["level"], match["message"].strip()
        state = states.get(run)
        if level == "INFO":
            if (step := _PATH_STEP_LABEL.fullmatch(text)) is not None:
                states.pop(run, None)
                if step["duration"] is not None and index:
                    previous = _UPDATE_LOG_LINE.search(lines[index - 1])
                    if (
                        previous is not None
                        and previous["run"] == run
                        and previous["level"] == "INFO"
                        and previous["message"].strip() == f"[{step['step_id']}] {_PATH_STEP}"
                    ):
                        states[run] = "path"
            elif text.startswith("完了: "):
                if state == "evidence":
                    states[run] = "complete"
                else:
                    states.pop(run, None)
            elif text.startswith(("post-apply開始", "post-apply終了: ", "[")):
                states.pop(run, None)
        elif level == "WARNING":
            if text == _PATH_WARNING_SUMMARY:
                if states.pop(run, None) == "complete":
                    accepted.add(index)
            elif (
                state in {"path", "evidence"}
                and _PATH_ORIGINAL_WARNING.fullmatch(text) is not None
                and _is_expected_log_warning(text, home, "windows")
            ):
                states[run] = "evidence"
    return accepted


def _is_expected_log_warning(
    message: str, home: pathlib.Path, platform_name: str, unpublished_release_tags: frozenset[str] = frozenset()
) -> bool:
    """正常な更新でも出る警告と、検証の隔離環境が作り出す警告だけを個別に許容する。

    許容しない警告はすべて検証失敗とし、警告一般の検出は保つ。
    """
    # 比較用の更新では配布物のバージョンが変わるため、dotfilesユーザー向けの更新案内が毎回出る。
    if message == _LEGACY_ANTIGRAVITY_UPDATE_WARNING:
        return True
    if message == _CODEX_HOOK_TRUST_NOTICE:
        return platform_name != "linux"
    if (match := _MISSING_RELEASE.fullmatch(message)) is not None:
        return set(match["tags"].split(", ")) <= unpublished_release_tags
    # 隔離homeへUSERPROFILE等を差し替えると、ランナー本来のユーザーPATHの`%USERPROFILE%`などを含む項目が
    # 隔離home配下へ展開され、実在しない項目として報告される。展開先が隔離home配下の項目だけを許容する。
    # 検証はmiseを有効化しないPATHで動くため、ランナーに導入済みの同名コマンドがmiseで管理するコマンドより先に見つかる。
    # 隔離home外の導入物への削除案内だけを許容し、隔離home内の導入物（dotfilesが作ったもの）の警告は失敗とする。
    if (match := _SHADOWING_INSTALL.match(message)) is not None:
        found = os.path.normcase(os.path.normpath(match["found"]))
        root = os.path.normcase(os.path.normpath(home))
        return not (found == root or found.startswith(root + os.sep))
    if (match := _MISSING_PATH_ENTRY.match(message)) is not None:
        expanded = os.path.normcase(os.path.normpath(match["expanded"]))
        root = os.path.normcase(os.path.normpath(home))
        return expanded == root or expanded.startswith(root + os.sep)
    return False


def update_log_files(home: pathlib.Path) -> list[pathlib.Path]:
    return sorted(
        path
        for path in home.rglob("update-dotfiles.log*")
        if re.fullmatch(r"update-dotfiles\.log(?:\.[0-9]+)?", path.name) and path.is_file()
    )


def verify_update_logs(
    home: pathlib.Path,
    *,
    stdout: str = "",
    stderr: str = "",
    platform_name: str = "",
    unpublished_release_tags: frozenset[str] = frozenset(),
) -> None:
    """隔離homeの永続ログから、更新が警告として継続した失敗も検出する。"""
    diagnostics: list[str] = []
    logs = {path: path.read_text(encoding="utf-8").splitlines() for path in update_log_files(home)}
    if not logs:
        raise UpgradeCheckError(Check.MISTAKE.explain("更新処理の永続ログが作成されず、警告以上の有無を確認できない"))
    published: dict[str, set[str]] = {}
    isolated: dict[str, set[str]] = {}
    if platform_name == "windows":
        for lines in logs.values():
            for line in lines:
                if (match := _MCP_WARMUP_SUCCESS.search(line)) is not None:
                    records = published if match["published"] else isolated
                    records.setdefault(match["run"], set()).add(match["target"])
    for path, lines in logs.items():
        path_summaries = _windows_path_summary_indexes(lines, home) if platform_name == "windows" else set()
        for index, line in enumerate(lines):
            match = _UPDATE_LOG_LINE.search(line)
            if match is None or match["level"] not in {"WARNING", "ERROR", "CRITICAL"} or index in path_summaries:
                continue
            if match["level"] == "WARNING" and _is_expected_log_warning(
                match["message"].strip(), home, platform_name, unpublished_release_tags
            ):
                continue
            # 失敗したコマンドの出力は次のログ行の前まで続く行へ記録されるため、原因の特定に要る本文として添える。
            continuation: list[str] = []
            for following in lines[index + 1 :]:
                if re.search(r" run=\S+ [A-Z]+ ", following):
                    break
                continuation.append(following)
            diagnostic = "\n".join([f"{path}: {line}", *continuation])
            if match["level"] == "WARNING" and _installed_mcp_job_warning(
                match["message"], continuation, home, published.get(match["run"], set()), isolated.get(match["run"], set())
            ):
                print(
                    redact_secrets(f"同じMCPの起動確認が完了しているため、Job制約を更新自体の失敗と区別する: {diagnostic}"),
                    file=sys.stderr,
                )
                continue
            diagnostics.append(diagnostic)
    # severityを明示するCLIの診断だけを拾い、進捗や説明中の単語を誤検出しない。
    for stream, output in (("stdout", stdout), ("stderr", stderr)):
        for line in output.splitlines():
            if line.strip() == _UV_HARDLINK_FALLBACK:
                continue
            if re.match(r"\s*(?:warning|error|critical):\s|\s*\[(?:WARNING|ERROR|CRITICAL)\]\s", line, re.IGNORECASE):
                diagnostics.append(f"{stream}: {line}")
    if diagnostics:
        raise UpgradeCheckError(Check.MISTAKE.explain("更新処理が警告以上を記録した:\n" + "\n".join(diagnostics)))
