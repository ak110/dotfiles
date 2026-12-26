from __future__ import annotations

import argparse
import datetime
import json
import pathlib
import subprocess
import sys

from agent_toolkit._atk import review_quality_sources
from agent_toolkit._common import atomic_file, review_quality, session_review


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="atk run-script process-loop-quality", description="保存済みの品質判定を期間で比較する"
    )
    stages = parser.add_subparsers(dest="stage", required=True, help="候補の抽出、判定結果の保存、期間の集計を選ぶ")
    prepare = stages.add_parser("prepare")
    prepare.add_argument("--manifest", type=pathlib.Path, metavar="PATH", required=True, help="振り返りバッチの実行記録")
    prepare.add_argument("--since", required=True, help="候補を取得する最も早い時刻。時差付きISO 8601")
    prepare.add_argument("--output", type=pathlib.Path, metavar="PATH", required=True, help="候補と欠測を書き出すJSONファイル")
    finalize = stages.add_parser(
        "record",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "判定JSONの書式（agent_toolkit/_common/review_quality.pyのObservationとDecision）:\n"
            "  observations: 観測した区間と、資料ごとの確認範囲・欠測。採用件数は自動で数えるのでadoptedは書かない。\n"
            "  decisions: 判定のidごとの結果。候補のIDをevidenceに入れる。\n"
            "    不備と確かめたものはaxesにincomplete-wiを入れ、wiに元のAWIのファイル名を書く。\n"
            "    1つの候補に同じ評価区分の別々の指摘がある時は、判定を分け、partsに{候補のID: 候補の中の位置}を書く。\n"
            "    前回の未確定分（pending）を再判定する時は、idを変えずにatを新しい判定時刻にする。"
        ),
    )
    finalize.add_argument("--prepared", type=pathlib.Path, metavar="PATH", required=True, help="prepareが生成した候補JSON")
    finalize.add_argument(
        "--judgments", type=pathlib.Path, metavar="PATH", required=True, help="観測範囲と候補の判定を記したJSON"
    )
    finalize.add_argument(
        "--output", type=pathlib.Path, metavar="PATH", required=True, help="検査済みの判定を保存するprocess-loop-quality.json"
    )
    summarize = stages.add_parser("summary")
    summarize.add_argument(
        "--notes", type=pathlib.Path, metavar="DIR", required=True, help="振り返り報告が保存されたprivate-notes"
    )
    summarize.add_argument("--since", required=True, help="集計期間に含める開始時刻。時差付きISO 8601")
    summarize.add_argument("--until", required=True, help="集計期間に含めない終了時刻。時差付きISO 8601")
    summarize.add_argument("--include", type=pathlib.Path, metavar="PATH", help="報告の保存前だけ集計に加える今回の判定JSON")
    args = parser.parse_args(argv)
    try:
        if args.stage == "prepare":
            since = datetime.datetime.fromisoformat(args.since)
            if since.tzinfo is None:
                raise ValueError("開始時刻はタイムゾーン付きで指定する")
            writer = session_review.BatchWriter(args.manifest)
            manifest = writer.load()
            notes = session_review.resolve_report_notes(manifest.report_notes)
            saved = review_quality_sources.reports(notes)
            document = review_quality_sources.candidates(notes, manifest.prepared, saved, since.astimezone().isoformat())
            document["id"] = manifest.run_id
            atomic_file.atomic_write(args.output, json.dumps(document, ensure_ascii=False, indent=2) + "\n")
            writer.record_report_step("quality-prepared", {"notes_revision": document["notes_revision"]})
            print(args.output)
        elif args.stage == "record":
            prepared = json.loads(args.prepared.read_text(encoding="utf-8"))
            judgments = json.loads(args.judgments.read_text(encoding="utf-8"))
            data = review_quality.QualityBatch.model_validate(
                {
                    **judgments,
                    "id": prepared["id"],
                    "notes_revision": prepared["notes_revision"],
                }
            )
            if not data.observations:
                raise ValueError("件数が0件でも観測した区間と追跡範囲を記録する")
            present = {evidence for row in data.decisions for evidence in row.evidence}
            if missing := {item["id"] for item in prepared["candidates"]} - present:
                raise ValueError(f"判定・未確定の記録が無い候補: {len(missing)}件")
            if prepared["gaps"] and not set(prepared["gaps"]).issubset(
                {gap for observation in data.observations for gap in observation.gaps}
            ):
                raise ValueError("準備で見つかった観測の欠落を観測記録に残す")
            review_quality.current_decisions([data])
            if args.output.name != review_quality_sources.ATTACHMENT:
                raise ValueError(f"報告への添付名を {review_quality_sources.ATTACHMENT} にする")
            atomic_file.atomic_write(args.output, data.model_dump_json(indent=2) + "\n")
            print(args.output)
        else:
            saved = review_quality_sources.reports(args.notes)
            if args.include:
                saved.append(review_quality.QualityBatch.model_validate_json(args.include.read_text(encoding="utf-8")))
            since = datetime.datetime.fromisoformat(args.since)
            until = datetime.datetime.fromisoformat(args.until)
            if since.tzinfo is None or until.tzinfo is None or since >= until:
                raise ValueError("タイムゾーン付きの開始時刻と、それより後の終了時刻を指定する")
            cohort = review_quality_sources.adoptions(args.notes, since, until)
            summary = review_quality.summarize(saved, since, until, cohort=cohort)
            print(json.dumps(summary, ensure_ascii=False, indent=2))
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        print(f"失敗: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
