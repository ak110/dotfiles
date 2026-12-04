from __future__ import annotations

import argparse
import json
import os
import pathlib
import sys

from agent_toolkit._atk import outcome
from agent_toolkit._atk.loop import judgments
from agent_toolkit._atk.run_skill_state import RUN_ID_ENV
from agent_toolkit._common import skill_modes

_RESUBMIT = (
    "誤りを直した結果を同じコマンドで出し直す。形は`atk wi process-loop decision-submit --judgment <ID> --schema`で確かめる"
)


def build_decision_submit_parser(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--judgment", required=True, metavar="ID", help="担当する判断の識別子。")
    operation = parser.add_mutually_exclusive_group(required=True)
    operation.add_argument("--file", metavar="PATH", help="結果のJSONを書いたUTF-8のファイル。`-`は標準入力から読む。")
    operation.add_argument("--schema", action="store_true", help="入力の所在と結果のJSON Schemaを表示する。")


def cmd_decision_submit(args: argparse.Namespace) -> int:
    assigned = os.environ.get(skill_modes.PROCESS_LOOP_JUDGMENT_ENV)
    if assigned and assigned != args.judgment:
        outcome.report_failure(
            f"この会話が担当する判断は{assigned}で、{args.judgment}の結果は出せない",
            next_action=f"--judgment {assigned}を指定する",
        )
        return 2
    try:
        if args.schema:
            source = judgments.read_input(args.judgment)
            print(
                json.dumps(
                    {
                        "judgment_id": args.judgment,
                        "kind": source.kind,
                        "input": str(judgments.input_path(args.judgment)),
                        "result_schema": judgments.result_schema(source.kind),
                    },
                    ensure_ascii=False,
                )
            )
            return 0
        text = sys.stdin.read() if args.file == "-" else pathlib.Path(args.file).read_text(encoding="utf-8")
    except judgments.DecisionError as error:
        outcome.report_failure(str(error), next_action=_RESUBMIT)
        return 1
    except OSError as error:
        outcome.report_failure(f"結果のファイルを読めない: {error}", next_action="--fileへ実在するファイルを指定する")
        return 1
    try:
        path = judgments.submit(args.judgment, text, run_id=os.environ.get(RUN_ID_ENV) or None)
    except judgments.DecisionError as error:
        outcome.report_failure(str(error), next_action=_RESUBMIT)
        return 1
    except OSError as error:
        outcome.report_failure(
            f"判断{args.judgment}の結果を保存できない（{judgments.result_path(args.judgment)}）: {error}",
            next_action="保存先の権限と空き容量を確かめ、同じコマンドを再実行する",
        )
        return 1
    print(json.dumps({"judgment_id": args.judgment, "result": str(path)}, ensure_ascii=False))
    return 0
