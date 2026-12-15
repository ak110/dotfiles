"""実行レビューの起動前の検査と同じ関数で、対象WIの原本から条件表を書き出す。 pyfltr: allow-comment"""

import argparse
import pathlib
import re
import sys

from agent_toolkit._atk.wi import entries as wi_entries
from agent_toolkit._common import private_notes, storage_locations
from agent_toolkit._plan import review_contract

_WI_NAME = re.compile(r"[0-9]{8}-[0-9]{6}-[0-9]{3}\.md")
_HEADER = "| WI | 条件番号 | 区分 | 内容 | 出典 |\n| --- | --- | --- | --- | --- |"
_NOT_NEEDED = (
    "条件表は不要: 対象WIに起動前の検査が条件表を求めるAWI（`type: awi`で`source`を持ち、"
    "`## 適用範囲`・`## 実現性`の無いAWI）が無い。`review_contract`を渡さずに起動できる"
    "（`CI記録`の基準と、計画外の条項がある時は別に作る）"
)


def _cell(text: str) -> str:
    return " ".join(text.split()).replace("|", r"\|")


def _read_originals(names: list[str], manifest: pathlib.Path | None) -> dict[str, tuple[pathlib.Path, str]]:
    if manifest is not None:
        return review_contract.read_wi_originals(manifest, set(names))
    selected, missing = wi_entries.read_named_entries(
        private_notes.default_private_notes(storage_locations.home()),
        [(name, name) for name in names],
        target_repo=None,
    )
    if missing:
        raise ValueError(f"AWI本文を取得できない: {', '.join(missing)}")
    return {path.name: (path, text) for path, _repo, text, _state, _kind in selected}


def _rows(name: str, original: str, reflection_count: int | None) -> list[tuple[str, str, str, str, str]]:
    rows = [
        (f"Q{index}", "原文照合", _cell(passage) or "（空のブロック）", f"引用{index}")
        for index, passage in enumerate(review_contract.quoted_passages(original), 1)
    ]
    if reflection_count is not None:
        excluded = review_contract.excluded_reflections(original)
        for number, item, _label in review_contract.numbered_items(original, "反映内容と反映先"):
            content = _cell(re.sub(r"^(?:[0-9]+[.)]|[-+*]) ", "", item))
            if number in excluded:
                content = f"対象外（原本の「採らないもの:」の項目）: {content}"
            rows.append((f"R{number}", "主要完成状態", content, f"反映内容{number}"))
    rows.extend(
        (str(number), "補足条件", _cell(re.sub(r"^(?:[0-9]+[.)]|[-+*]) ", "", item)), f"完成条件{number}")
        for number, item in review_contract.completion_conditions(original)
    )
    rows.extend(
        (f"A{index}", "主要完成状態", _cell(body) or "（本文なし）", f"追記{index}")
        for index, body in review_contract.unitemized_appendices(original)
    )
    return [(name, *row) for row in rows]


def build_table(originals: dict[str, tuple[pathlib.Path, str]]) -> str | None:
    """検査が条件表を求めなければNone、求めれば検査を通る条件表を返す。 pyfltr: allow-comment"""
    texts = {name: text for name, (_path, text) in originals.items()}
    required = review_contract.condition_requirements(texts)
    if all(reflections is None for _count, reflections in required.values()):
        return None
    lines = [_HEADER]
    for name, (_count, reflections) in required.items():
        lines.extend("| " + " | ".join(row) + " |" for row in _rows(name, texts[name], reflections))
    table = "\n".join(lines) + "\n"
    review_contract.validate(
        table, required, originals=texts, original_paths={name: path for name, (path, _text) in originals.items()}
    )
    return table


def main() -> int:
    parser = argparse.ArgumentParser(
        description="実行レビューの対象WIの原本から、起動前の検査を通る条件表（review_contract）を書き出す"
    )
    parser.add_argument(
        "names",
        nargs="+",
        metavar="WI",
        help=(
            "対象WIのファイル名（計画の関連WIと`WI記録`を合わせた全件。"
            "`WI記録`が計画の関連WIを名指しする部分統合では`WI記録`の全件）。"
        ),
    )
    parser.add_argument(
        "--originals",
        type=pathlib.Path,
        metavar="PATH",
        help="`評価用WI原本`で版を固定して起動する時の、WI名と保存本文の絶対パスのJSON辞書。省くとキューの現行本文を読む。",
    )
    parser.add_argument("--output", type=pathlib.Path, metavar="PATH", help="条件表の保存先の絶対パス。省くと標準出力へ書く。")
    args = parser.parse_args()
    if invalid := [name for name in args.names if not _WI_NAME.fullmatch(name)]:
        parser.error(f"WIのファイル名ではない: {', '.join(invalid)}")
    if args.output is not None and not args.output.is_absolute():
        parser.error("--outputには絶対パスを指定する")
    try:
        table = build_table(_read_originals(list(dict.fromkeys(args.names)), args.originals))
    except (OSError, ValueError) as error:
        print(
            f"条件表を書き出せない: {error}。"
            "原本の番号の重なりや欠けなら原本を直し、検査の拒否なら診断を添えて不具合として扱う",
            file=sys.stderr,
        )
        return 1
    if table is None:
        print(_NOT_NEEDED)
        return 0
    if args.output is None:
        print(table, end="")
    else:
        args.output.write_text(table, encoding="utf-8")
        print(f"条件表を書き出した: {args.output}")
    print(
        "注記: 書き出した表は起動前の検査を通る。原文照合と`A`の行（H3の項目を持たない追記）は内容欄に原本の本文を置いたため、"
        "導いた有効な要求か除外の理由に書き換える。内容欄に`|`を書く時は`\\|`と書く。計画外の条項と判定対象外commitは同じファイルへ足す。"
        "行の区分・条件番号・出典と補足条件の内容は変えない。主要完成状態（`R`の行）は原本の成果を保ったまま、導いた状態や除外理由を足してよい",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
