from __future__ import annotations

import argparse
import datetime
import json
import pathlib
import subprocess
import sys
from collections import Counter

from agent_toolkit._atk import review_quality_sources
from agent_toolkit._common import atomic_file, review_quality, session_review


def _format_counts(counts: dict[str, int]) -> str:
    return "・".join(f"{key} {count}件" for key, count in sorted(counts.items()) if count > 0)


def _candidate_references(item: dict[str, object]) -> tuple[str, ...]:
    refs: list[str] = []
    location = item.get("location")
    if isinstance(location, dict):
        record = location.get("record")
        line = location.get("line")
        if isinstance(record, str) and record:
            refs.append(f"{record}:{line}" if line is not None else record)
    evidence = item.get("evidence")
    if isinstance(evidence, str) and evidence and evidence not in refs:
        refs.append(evidence)
    if not refs:
        wi = item.get("wi")
        if isinstance(wi, str) and wi:
            refs.append(wi)
        else:
            refs.append(f"candidate:{item['id']}")
    return tuple(refs)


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
            "    調べて決められなかったものはstatusをunknownにし、手を付けていない候補は判定を省いてよい（自動で未確定として保存し、対象外とした件数は観測のgapsへ残す）。\n"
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
            auto_gaps: list[str] = []
            existing_gaps = {gap for observation in data.observations for gap in observation.gaps}
            for gap in prepared.get("gaps") or ():
                if gap not in existing_gaps and gap not in auto_gaps:
                    auto_gaps.append(gap)
            unreviewed = [item for item in prepared["candidates"] if item["id"] not in present]
            auto_decisions: list[review_quality.Decision] = []
            if unreviewed:
                by_kind = Counter(str(item.get("kind") or "unknown") for item in unreviewed)
                note = f"未確認の候補: {len(unreviewed)}件（{_format_counts(dict(by_kind))}）"
                if note not in existing_gaps:
                    auto_gaps.append(note)
                stamp = max(obs.until for obs in data.observations)
                used_ids = {row.id for row in data.decisions}
                prefix = str(prepared["id"])[:8]
                for item in unreviewed:
                    candidate_id = str(item["id"])
                    decision_id = f"{prefix}-{candidate_id[:16]}"
                    if decision_id in used_ids:
                        decision_id = f"{prefix}-{candidate_id}"
                    used_ids.add(decision_id)
                    auto_decisions.append(
                        review_quality.Decision(
                            id=decision_id,
                            at=stamp,
                            observed_at=stamp,
                            status="unknown",
                            evidence=(candidate_id,),
                            references=_candidate_references(item),
                        )
                    )
            filtered_out = {k: int(v) for k, v in (prepared.get("filtered_out") or {}).items() if int(v) > 0}
            if filtered_out:
                note = f"対象外とした候補: {sum(filtered_out.values())}件（{_format_counts(filtered_out)}）"
                if note not in existing_gaps:
                    auto_gaps.append(note)
            if auto_gaps or auto_decisions:
                updates: dict[str, object] = {}
                if auto_gaps:
                    first = data.observations[0]
                    updated_first = first.model_copy(update={"gaps": (*first.gaps, *auto_gaps)})
                    updates["observations"] = (updated_first, *data.observations[1:])
                if auto_decisions:
                    updates["decisions"] = (*data.decisions, *auto_decisions)
                data = data.model_copy(update=updates)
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
            filtered_saved, filtered_unknowns = review_quality_sources.filter_saved_batches(
                args.notes, saved, since=since, until=until
            )
            summary = review_quality.summarize(filtered_saved, since, until, cohort=cohort, filtered_unknowns=filtered_unknowns)
            print(json.dumps(summary, ensure_ascii=False, indent=2))
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        print(f"失敗: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
