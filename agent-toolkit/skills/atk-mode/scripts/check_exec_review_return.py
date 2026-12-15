"""実行レビューの担当が返却の前に、受領側と同じ判定を正式原本へ当てる。 pyfltr: allow-comment"""

import argparse
import json
import os
import pathlib
import re
import sys

from agent_toolkit._agents_server.result_contract_exec_review import exec_review_reason
from agent_toolkit._atk.managed_temp.creation import create_session_temp, resolve_session_temp
from agent_toolkit._atk.managed_temp.errors import ManagedTempError
from agent_toolkit._common import delegated_session

_FIXED_TARGET = re.compile(r"^([^ \n]+\.md 固定対象証拠: )([^\n]+)$", re.MULTILINE)


def _write_new(path: pathlib.Path, content: bytes) -> None:
    with path.open("xb") as stream:
        stream.write(content)
    if path.read_bytes() != content:
        raise OSError(f"新規保存したファイルの読み戻しが一致しない: {path}")


def _save_original(session: str, text: str) -> pathlib.Path:
    folder = create_session_temp("exec-review-return", resolve_session_temp(session))
    index = 0

    def copy_fixed_target(match: re.Match[str]) -> str:
        nonlocal index
        source = pathlib.Path(match[2])
        if not source.is_absolute():
            raise ValueError(f"固定対象証拠に絶対パスを指定する: {source}")
        index += 1
        target = folder / f"fixed-target-{index}.txt"
        _write_new(target, source.read_bytes())
        return match[1] + str(target)

    prepared = _FIXED_TARGET.sub(copy_fixed_target, text)
    destination = folder / "result.md"
    _write_new(destination, prepared.encode("utf-8"))
    return destination


def _save_failed(text: str, reason: str) -> int:
    if _FIXED_TARGET.search(text):
        action = "一覧と保存先を復旧して新しい正式原本へ保存する。復旧できなければ不足と再開条件を返す"
    else:
        action = "検証原本を変えずに本文で返す"
    print(f"失敗: 正式原本を新規保存できない: {reason}。{action}", file=sys.stderr)
    return 2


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
    parser.add_argument(
        "original",
        type=pathlib.Path,
        metavar="PATH",
        help="読み取り専用で検査する正式原本、または--saveで保存する返却草稿の絶対パス",
    )
    parser.add_argument("--save", action="store_true", help="検査に通った草稿を自セッションの新規正式原本へ保存する")
    parser.add_argument(
        "--verification-original",
        type=pathlib.Path,
        metavar="PATH",
        action="append",
        default=[],
        help="--save時、当回の検証結果の返却原本の絶対パス。複数なら反復する",
    )
    parser.add_argument("--cwd", default=".", help="レビュー対象のGit作業ツリー（既定はカレントディレクトリ）")
    parser.add_argument("--start-head", default="", help="起動時の入力`開始時のHEAD`（あれば）")
    parser.add_argument("--round", default="1", help="起動時か再レビューの`round`")
    parser.add_argument("--plan", action="append", default=[], help="起動時の入力`計画`の絶対パス（複数なら反復）")
    parser.add_argument("--review-contract", default="", help="起動時と同じ review_contract")
    parser.add_argument("--originals", default="", help="起動時に明示した保存WI原本一覧の絶対パス")
    parser.add_argument("--review-basis", default="", help="起動時の入力 `レビュー基準`")
    parser.add_argument(
        "--wi-record",
        action="append",
        default=[],
        help="起動時の入力 `WI記録` の値（複数のWIは1つの値に空白か読点で並べるか、反復で渡す。反復の値は空白で連結する）",
    )
    parser.add_argument("--rewrite-map", default="", help="再レビューで受けた`rewrite_map`（あれば）")
    args = parser.parse_args(argv)
    if args.verification_original and not args.save:
        parser.error("--verification-originalは--saveと組で指定する")
    try:
        if any(args.original.samefile(path) for path in args.verification_original):
            print("失敗: 検証原本を返却草稿には使えない。自セッションに新しい草稿を用意する", file=sys.stderr)
            return 2
        text = args.original.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        print(f"失敗: 正式原本・返却草稿または検証原本を読めない: {error}", file=sys.stderr)
        return 2
    inputs = {"round": args.round, "開始時のHEAD": args.start_head, "rewrite_map": args.rewrite_map}
    if args.plan:
        inputs["計画"] = args.plan[0] if len(args.plan) == 1 else json.dumps(args.plan, ensure_ascii=False)
    if args.review_contract:
        inputs["review_contract"] = args.review_contract
    if args.originals:
        inputs["評価用WI原本"] = args.originals
        if not (args.plan or args.wi_record):
            parser.error("--originals には起動時の --plan または --wi-record が必要")
    if args.review_basis:
        inputs["レビュー基準"] = args.review_basis
    if args.wi_record:
        inputs["WI記録"] = " ".join(args.wi_record)
    reason = exec_review_reason(text, cwd=str(pathlib.Path(args.cwd).resolve()), inputs=inputs)
    if reason is not None:
        print(f"失敗: {reason}", file=sys.stderr)
        return 1
    if not args.save:
        print("合格: 受領側と同じ判定で受理される")
        return 0

    session = delegated_session.current_conversation_session_id(os.environ)
    if session is None:
        return _save_failed(text, "自セッションを特定できない")
    try:
        destination = _save_original(session, text)
    except (OSError, ValueError, ManagedTempError) as error:
        return _save_failed(text, str(error))
    print("状態: completed")
    print(f"正式原本: {destination}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
