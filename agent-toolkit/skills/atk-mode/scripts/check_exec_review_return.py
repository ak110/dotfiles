"""実行レビューの担当が返却の前に、受領側と同じ判定を正式原本へ当てる。 pyfltr: allow-comment"""

import argparse
import json
import pathlib
import sys

from agent_toolkit._agents_server.result_contract_exec_review import exec_review_reason


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="atk run-script check-exec-review-return",
        description=(
            "実行レビューの正式原本へ、受領側（agents_serverの返却の検査）と同じ判定を当てる。"
            "申告行の形、再発防止観点の走査記録、変わった文章成果物と読者別探索の申告、"
            "初回のレビュー開始時点と起動時の入力、正式の指摘管理表の有無を確かめる。"
            "合格なら終了0で何も変えない。受理されない時は理由を標準エラーへ書き、終了1とする。"
        ),
    )
    parser.add_argument("original", type=pathlib.Path, metavar="PATH", help="保存・読み戻しした正式原本の絶対パス")
    parser.add_argument("--cwd", default=".", help="レビュー対象のGit作業ツリー（既定はカレントディレクトリ）")
    parser.add_argument("--start-head", default="", help="起動時の入力`開始時のHEAD`（あれば）")
    parser.add_argument("--round", default="1", help="起動時か再レビューの`round`")
    parser.add_argument("--plan", action="append", default=[], help="起動時の入力`計画`の絶対パス（複数なら反復）")
    parser.add_argument("--review-contract", default="", help="起動時と同じ review_contract")
    parser.add_argument("--originals", default="", help="起動時に明示した保存WI原本一覧の絶対パス")
    parser.add_argument("--review-basis", default="", help="起動時の入力 `レビュー基準`")
    parser.add_argument("--wi-record", default="", help="起動時の入力 `WI記録`")
    parser.add_argument("--rewrite-map", default="", help="再レビューで受けた`rewrite_map`（あれば）")
    args = parser.parse_args(argv)
    try:
        text = args.original.read_text(encoding="utf-8")
    except OSError, UnicodeDecodeError:
        print(f"失敗: 正式原本{args.original}を読めない", file=sys.stderr)
        return 2
    inputs = {"round": args.round, "開始時のHEAD": args.start_head, "rewrite_map": args.rewrite_map}
    if args.plan:
        inputs["計画"] = args.plan[0] if len(args.plan) == 1 else json.dumps(args.plan, ensure_ascii=False)
    if args.review_contract:
        inputs["review_contract"] = args.review_contract
    if args.originals:
        inputs["評価用WI原本"] = args.originals
        if args.review_basis:
            inputs["レビュー基準"] = args.review_basis
        if args.wi_record:
            inputs["WI記録"] = args.wi_record
        if not (args.plan or args.wi_record):
            parser.error("--originals には起動時の --plan または --wi-record が必要")
    reason = exec_review_reason(text, cwd=str(pathlib.Path(args.cwd).resolve()), inputs=inputs)
    if reason is None:
        print("合格: 受領側と同じ判定で受理される")
        return 0
    print(f"失敗: {reason}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
