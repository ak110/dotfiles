"""`update-dotfiles`の出力を前の回と比べ、担当が読む点検用の本文を作る。

変更時は、`request`の依頼で実際の担当の返却を確かめる。
毎回出る正常な行の照合を担当に任せると、担当は前の結論を知らず、同じ行を何度も報告するため、照合はここで行う。
正常な行の一覧は、出力が変わるたびに手直しが要るため持たない。 pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import dataclasses
import pathlib
import re
from collections.abc import Iterator, Sequence

_LOG_LINE = re.compile(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d+ run=\S+ ([A-Z]+) (.*)$")
_COMPLETED = re.compile(r"完了: 更新 (\d+) 件 / スキップ \d+ 件 / 失敗 (\d+) 件")
# 使用中のキャッシュの保持や整理の保留は毎回出る正常な行なので、更新と導入の延期だけを選ぶ。
# pyfltr: allow-comment(判断の理由)
_DEFERRED = re.compile(
    r"(?:更新|導入|移行)(?:を|は)[^。]*?(?:延期|見送|保留|スキップ)(?![^。]*。対応不要)|再インストールを[^。]*?延期"
    r"|スキップ。[^。]*(?:導入を再試行|再実行して[^。]*を導入)"
)
_STEP_SECONDS = re.compile(r"^\[\d+/\d+\] (.+) \((\d+(?:\.\d+)?)秒\)$")
_STAGE_SECONDS = re.compile(r"^stage終了: \d+/\d+ (.+?) exit=.*?\bduration=(\d+(?:\.\d+)?)", re.ASCII)
_TOTAL_SECONDS = re.compile(r" 所要(\d+)秒、")
_GIT_RANGE = re.compile(r"^Updating [0-9a-f]+\.\.[0-9a-f]+$")
_GIT_CHANGE = re.compile(r"^(?:Fast-forward$| \S)")
_CHEZMOI_STATUS = re.compile(r"^=== .*chezmoi status\b", re.ASCII)
_CHEZMOI_CHANGE = re.compile(r"^[ ADMR]{2} \S")
_CHEZMOI_DIFF = "chezmoi diffの出力:"
_ALERTS = frozenset({"WARNING", "ERROR", "CRITICAL"})
# 終了コードと失敗の件数は、伏せると変化が消えるため残す。 pyfltr: allow-comment(判断の理由)
_VOLATILE = re.compile(
    r"(?P<kept>(?:exit[ =]|終了|失敗 ?)\d+)"
    r"|(?<![0-9A-Za-z])(?=[0-9a-f]*\d)[0-9a-f]{7,}(?![0-9A-Za-z])"
    r"|(?<=-shared-)\w+"
    r"|\d+"
)


_INLINE_CHARACTERS = 5000
"""2026年12月29日から30日の10回は、9回が3,205〜3,477字、異常の多い1回が6,293字だった。 pyfltr: allow-comment(判断の理由)"""
CLEAN_RESULT = "状態: completed\n異常なし"
_REQUEST = f"""\
点検用の内容だけで次を判定する。
失敗・バージョンの不一致・エラー、前の回にない警告、ツールの更新・導入・移行の延期（新しいものも、続いているものも）、所要時間の顕著な増加（更新した工程の件数の増加で説明できるものは除く）。
延期には、見送り・保留・スキップと書かれた行を含め、既に最新バージョンの時の省略、使用中のキャッシュの保持、整理の保留、「対応不要」の行は除く。
「全文:」のファイルは該当行の前後が必要な時だけ開く。延期の有無を探すためには開かない。
「前の回から続いている警告・エラーと、更新の延期」にある延期は、前回と同じでも必ず報告する。
該当があれば、該当行と前の回との差、操作の案内を返す。操作は実行しない。
該当がなければ、共通の返却書式に代えて次の2行だけをそのまま返す。根拠や確認した値の追記は禁止。
{CLEAN_RESULT}
"""


@dataclasses.dataclass(frozen=True)
class _Line:
    text: str
    alert: bool

    @property
    def key(self) -> str:
        # 使用中のプロセスの列挙のように、同じ句の数だけが変わる行を同じ行とみなす。 pyfltr: allow-comment(判断の理由)
        clauses: list[str] = []
        for clause in _VOLATILE.sub(lambda match: match["kept"] or "#", self.text.strip()).split("、"):
            if not (clause and clauses and clauses[-1].endswith(clause)):
                clauses.append(clause)
        return "、".join(clauses)


@dataclasses.dataclass
class _Seen:
    line: _Line
    count: int = 0


def _lines(output: str) -> Iterator[_Line]:
    skipped: re.Pattern[str] | None = None
    in_diff = False
    for raw in output.splitlines():
        if match := _LOG_LINE.match(raw):
            level, message = match.groups()
            skipped, in_diff = None, message == _CHEZMOI_DIFF
            if not in_diff:
                yield _Line(message if level == "INFO" else f"{level} {message}", level in _ALERTS)
            continue
        if in_diff or not raw.strip() or (skipped is not None and skipped.match(raw)):
            continue
        skipped = _GIT_CHANGE if _GIT_RANGE.match(raw) else _CHEZMOI_CHANGE if _CHEZMOI_STATUS.match(raw) else None
        if skipped is not _GIT_CHANGE:
            yield _Line(raw, False)


def _grouped(output: str) -> dict[str, _Seen]:
    seen: dict[str, _Seen] = {}
    for line in _lines(output):
        seen.setdefault(line.key, _Seen(line)).count += 1
    return seen


def _seconds(output: str) -> dict[str, str]:
    found: dict[str, list[str]] = {}
    if total := _TOTAL_SECONDS.search(output.partition("\n")[0]):
        found["全体"] = [total[1]]
    for line in _lines(output):
        if match := _STEP_SECONDS.match(line.text) or _STAGE_SECONDS.match(line.text):
            found.setdefault(match[1], []).append(f"{float(match[2]):.1f}")
    return {name: "+".join(values) for name, values in found.items()}


def _shown(seen: _Seen) -> str:
    return f"- {seen.line.text.strip()}" + (f"（同じ形が{seen.count}行）" if seen.count > 1 else "")


def _section(title: str, rows: Sequence[str]) -> str:
    return "\n".join([f"## {title}", "", *(rows or ["なし"])])


def is_check(prompt: object) -> bool:
    return isinstance(prompt, str) and prompt.startswith(_REQUEST + "\n")


def request(content: str, path: pathlib.Path) -> str:
    if len(content) > _INLINE_CHARACTERS:
        return f"{_REQUEST}\n点検用の内容のファイル: {path}\n"
    return f"{_REQUEST}\n以下が点検用の内容の全部である。\n\n{content}"


def digest(current: str, newest_first: Sequence[str]) -> str:
    head = current.partition("\n")[0]
    now = _grouped(current.partition("\n")[2])
    before = [_grouped(text.partition("\n")[2]) for text in newest_first]
    known = {key for run in before for key in run}
    fresh = [seen for key, seen in now.items() if key not in known]
    continuing = [seen for key, seen in now.items() if key in known and (seen.line.alert or _DEFERRED.search(seen.line.text))]
    completed = list(dict.fromkeys(match[0] for match in _COMPLETED.finditer(current)))
    seconds = [_seconds(text) for text in (current, *newest_first)]
    names = dict.fromkeys(name for run in seconds for name in run)
    updated = [match[1] if (match := _COMPLETED.search(text)) else "-" for text in (current, *newest_first)]
    timings = [
        f"- 更新した工程の件数: {updated[0]} | {' '.join(updated[1:])}".rstrip(),
        *(
            f"- {name}: {seconds[0].get(name, '-')} | {' '.join(run.get(name, '-') for run in seconds[1:])}".rstrip()
            for name in names
        ),
    ]
    sections = [
        _section("終了の状態", [f"- {head}", *(f"- {line}" for line in completed or ["「完了:」の行がない"])]),
        _section(
            f"前の回（{len(newest_first)}回）になかった行" if newest_first else "今回の出力（比べる前の回がない）",
            [_shown(seen) for seen in fresh],
        ),
        _section("前の回から続いている警告・エラーと、更新の延期", [_shown(seen) for seen in continuing]),
        _section("所要時間（秒。工程: 今回 | 前の回の新しい順、再試行した工程は+でつなぐ）", timings),
    ]
    # 初回や失敗時は完了行が複数の節に出る。件数をツールの延期と取り違えないよう全ての節で省く。
    # pyfltr: allow-comment(判断の理由)
    return _COMPLETED.sub(r"完了: 更新 \1 件 / 失敗 \2 件", "\n\n".join(sections)) + "\n"
