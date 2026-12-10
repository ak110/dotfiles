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
    parser = argparse.ArgumentParser(description="保存済みの品質判定を期間で比較する")
    stages = parser.add_subparsers(dest="stage", required=True, help="候補の準備、判定の保存、保存済み報告の期間比較。")
    prepare = stages.add_parser("prepare", help="今回確認する品質候補を抽出する。")
    prepare.add_argument("--manifest", type=pathlib.Path, required=True, metavar="PATH", help="今回の振り返りのmanifest。")
    prepare.add_argument("--since", required=True, metavar="DATETIME", help="初回の観測開始時刻（タイムゾーン付き）。")
    prepare.add_argument("--output", type=pathlib.Path, required=True, metavar="PATH", help="候補JSONの保存先。")
    finalize = stages.add_parser("record", help="今回の判定を報告に添付できる形式で保存する。")
    finalize.add_argument("--prepared", type=pathlib.Path, required=True, metavar="PATH", help="prepareが保存した候補JSON。")
    finalize.add_argument("--judgments", type=pathlib.Path, required=True, metavar="PATH", help="今回の観測と判定のJSON。")
    finalize.add_argument("--output", type=pathlib.Path, required=True, metavar="PATH", help="報告に添付する判定結果の保存先。")
    summarize = stages.add_parser("summary", help="保存した報告から指定期間を再集計する。")
    summarize.add_argument(
        "--notes", type=pathlib.Path, required=True, metavar="DIR", help="振り返り報告を保存したprivate-notes。"
    )
    summarize.add_argument(
        "--since", required=True, metavar="DATETIME", help="比較期間の開始時刻（タイムゾーン付き、当時刻を含む）。"
    )
    summarize.add_argument(
        "--until", required=True, metavar="DATETIME", help="比較期間の終了時刻（タイムゾーン付き、当時刻を含まない）。"
    )
    summarize.add_argument("--include", type=pathlib.Path, metavar="PATH", help="保存前の今回の判定結果を含める時の入力パス。")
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
            document = review_quality_sources.candidates(notes, manifest.prepared, saved, since.isoformat())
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
            if args.output.name != review_quality_sources.ATTACHMENT:
                raise ValueError(f"報告への添付名を {review_quality_sources.ATTACHMENT} にする")
            atomic_file.atomic_write(args.output, data.model_dump_json(indent=2) + "\n")
            print(args.output)
        else:
            saved = review_quality_sources.reports(args.notes)
            if args.include:
                saved.append(review_quality.QualityBatch.model_validate_json(args.include.read_text(encoding="utf-8")))
            summary = review_quality.summarize(
                saved, datetime.datetime.fromisoformat(args.since), datetime.datetime.fromisoformat(args.until)
            )
            print(json.dumps(summary, ensure_ascii=False, indent=2))
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        print(f"失敗: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
