"""人やエージェントに見せる時刻は実行環境ごとの整形関数を通し、表示用の書式を各所で自作しない。

整形関数は、Pythonが`agent_toolkit/_common/display_time.py`、hookが`hooks/display_time.ts`、
atk serveの画面が`_atk/serve/static/common.js`の`formatDisplayTime`である。
JSONには時差付きのローカル時刻を使う。外部仕様や照合でUTCを要する箇所だけ理由を記す。  pyfltr: allow-comment
"""

import pathlib
import re

import pytest

from scripts.verification_scan_rules import scan_files

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_FORMATTERS = frozenset({"agent-toolkit/agent_toolkit/_common/display_time.py", "agent-toolkit/hooks/display_time.ts"})
_STRFTIME = re.compile(r"strftime\(\s*([\"'])(?P<format>[^\"']*)\1")
_PATTERNS = (
    ("UTCの文字列化", re.compile(r"^(?=.*\b(?:datetime\.UTC|timezone\.utc)\b)(?=.*\.(?:isoformat|strftime)\()")),
    ("f-stringへのisoformat()の埋め込み", re.compile(r"\b[rR]?[fF][rR]?([\"'])(?:(?!\1).)*\{[^{}]*\.isoformat\(")),
    ("UTCのtoISOString()の利用", re.compile(r"\.toISOString\(\)")),
    ("整形関数の外のIntl.DateTimeFormat", re.compile(r"Intl\.DateTimeFormat")),
    ("整形関数の外のtoLocale*String", re.compile(r"\.toLocale(?:Date|Time)?String\(")),
    ("タイムゾーン表記の書式", re.compile(r"%[zZ]")),
    ("表示用でないISOを返すresets_at_iso()の利用", re.compile(r"\.resets_at_iso\(\)")),
)
_ALLOWED = (
    (
        "agent-toolkit/agent_toolkit/_common/session_registry.py",
        "datetime.datetime.now(datetime.UTC).isoformat()",
        "所有と解放を照合するレジストリの保存形式。表示時に変換する",
    ),
    (
        "agent-toolkit/agent_toolkit/_atk/wi/attachments.py",
        "stamp = now.astimezone(datetime.UTC).isoformat",
        "旧版も読み取る履歴の区切り。表示時に変換する",
    ),
    (
        "agent-toolkit/agent_toolkit/_atk/serve/static/settings_overrides.js",
        "new Date(until.value).toISOString()",
        "ブラウザーから別の時間帯のホストへ一時設定の期限を渡すAPI引数",
    ),
    (
        "agent-toolkit/agent_toolkit/_agents_server/logging_config.py",
        '"%Y-%m-%dT%H-%M-%S"',
        "Claude CodeがUTCで付ける接続ログ名と照合",
    ),
    ("agent-toolkit/agent_toolkit/_atk/serve/static/common.js", "Intl.DateTimeFormat", "画面の整形関数formatDisplayTime"),
    (
        "agent-toolkit/hooks/usage_limit_resume.ts",
        'new Intl.DateTimeFormat("en-CA", { timeZone: zone })',
        "TZのIANA名の妥当性確認",
    ),
    ("agent-toolkit/agent_toolkit/_atk/serve/static/sessions_detail.js", ".toLocaleString()", "数値の桁区切り"),
    ("agent-toolkit/agent_toolkit/_atk/weekly_schedule.py", "slot.isoformat()", "予定の識別キー"),
    ("agent-toolkit/agent_toolkit/_atk/wi/archive_writer.py", "--before={cutoff.isoformat()}", "git rev-listに渡す履歴の期限"),
    ("agent-toolkit/agent_toolkit/_atk/wi/entries.py", "- 処理日時:", "WI本文の処理日時は読み直す機械向けの値"),
    (
        "agent-toolkit/agent_toolkit/_atk/wi/github_submission_approval.py",
        "- 処理日時:",
        "WI本文の処理日時は読み直す機械向けの値",
    ),
    ("agent-toolkit/agent_toolkit/_atk/plans_storage.py", '"%Y/%m/%d"', "計画の保存先ディレクトリの年・月"),
    ("agent-toolkit/agent_toolkit/_plan/locations.py", '"%Y/%m"', "計画の保存先ディレクトリの年・月との照合"),
    ("agent-toolkit/agent_toolkit/_atk/wi/alerts.py", '"%Y-%m-%dT%H:%M:%SZ"', "外部APIの引数"),
    ("agent-toolkit/agent_toolkit/_atk/research_feed.py", '"%Y-%m-%dT%H:%M:%SZ"', "外部APIの引数"),
    ("agent-toolkit/agent_toolkit/_common/send_misdetection.py", '"%Y-%m-%dT%H:%M:%S"', "行頭の時刻を集計が読むログ"),
    ("agent-toolkit/agent_toolkit/_hooks/stop_session.py", '"%Y-%m-%dT%H:%M:%S"', "行頭の時刻を集計が読むログ"),
    ("agent-toolkit/skills/atk-mode/scripts/session_ci_first_runs.py", '"%Y-%m-%dT%H:%M:%SZ"', "外部APIの引数"),
    ("agent-toolkit/agent_toolkit/_agents_server/claude_messages.py", "resets_at_iso()", "APIエラーの状態の欄"),
    ("agent-toolkit/agent_toolkit/_agents_server/codex_reset.py", "resets_at_iso()", "応答のusageLimitと状態の欄"),
    ("agent-toolkit/agent_toolkit/_agents_server/resume_waits.py", "resets_at_iso()", "応答のusageLimitと状態の欄"),
    ("pytools/desktop_commander_mcp/server.py", '"%Y-%m-%dT%H:%M:%S%z"', "時刻と重大度で絞るログの行頭"),
    ("pytools/git_justify.py", '"%Y-%m-%d %H:%M:%S"', "git filter-branchへ渡すコミット日時"),
)


# `_PATTERNS`と`_STRFTIME`のいずれかに当たる行が必ず持つ語。全行へ全パターンを当てる時間を省く。  pyfltr: allow-comment
_CANDIDATE = re.compile(r"strftime|isoformat|toISOString|Intl\.|\.toLocale|%[zZ]|resets_at_iso")


def _violations(relative: str, text: str) -> list[str]:
    if relative in _FORMATTERS:
        return []
    found = []
    if _CANDIDATE.search(text) is None:
        return found
    for number, line in enumerate(text.splitlines(), start=1):
        if _CANDIDATE.search(line) is None:
            continue
        reasons = [label for label, pattern in _PATTERNS if pattern.search(line)]
        # ファイル名に使えない`:`・`/`・空白を含む書式は表示用とみなす。 pyfltr: allow-comment
        reasons += ["区切り記号付きのstrftime" for match in _STRFTIME.finditer(line) if re.search(r"[:/ ]", match["format"])]
        if reasons and not any(path == relative and word in line for path, word, _reason in _ALLOWED):
            found.append(f"{relative}:{number}: {'、'.join(reasons)}: {line.strip()}")
    return found


def test_display_time_goes_through_the_formatter() -> None:
    violations = []
    for path in scan_files(__file__):
        relative = path.relative_to(_ROOT).as_posix()
        violations.extend(_violations(relative, path.read_text(encoding="utf-8")))
    assert not violations, "人やエージェントに見せる時刻は整形関数を通す:\n" + "\n".join(violations)


@pytest.mark.parametrize(
    "line",
    [
        '"time": datetime.datetime.now(datetime.UTC).isoformat()',
        "until: until.value ? new Date(until.value).toISOString() : null",
        "stamp = datetime.now(timezone.utc).strftime('%Y%m%d')",
        "stamp = now.astimezone(datetime.UTC).strftime('%Y%m%d')",
        'message = f"再開予定: {resets_at.isoformat()}"',
        "$.ui.status(`再開予定: ${new Date(resetsAt).toISOString()}`);",
        'const text = new Intl.DateTimeFormat("ja-JP").format(date);',
        "cell.textContent = date.toLocaleString();",
        'label = moment.strftime("%Y/%m/%d %H:%M")',
        'label = moment.strftime("%Y-%m-%d%z")',
        'resets = self.resets_at_iso() or "不明"',
    ],
)
def test_self_made_display_formats_are_detected(line: str) -> None:
    assert _violations("agent-toolkit/agent_toolkit/example.py", line)


@pytest.mark.parametrize(
    "line",
    [
        'record = {"started_at": now.astimezone().isoformat()}',
        'stamp = now.strftime("%Y%m%d-%H%M%S")',
    ],
)
def test_machine_values_are_not_detected(line: str) -> None:
    assert not _violations("agent-toolkit/agent_toolkit/example.py", line)
