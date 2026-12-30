"""観測の受付とメインの処置結果を保存する。正式WIは生成しない。"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import re
import sys
import uuid
from pathlib import Path
from typing import Any

from agent_toolkit._atk.loop import intake_status
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.next_action import for_error, report
from agent_toolkit._common.state_paths import state_dir
from agent_toolkit._git.remote import canonical_repo
from filelock import FileLock, Timeout

_REQUIRED = {"observation": "起きたこと、気付いた改善点"}
_OPTIONAL = {
    "target_repo": "対象リポジトリの識別子（URLか作業ツリーのパス）",
    "intent": "使う人が果たしたい目的",
    "impact": "起きる害",
    "evidence": "根拠の所在",
    "proposal": "改善案",
    "origin": "見つけた会話か作業",
}
_FIELDS = _REQUIRED | _OPTIONAL
_EXAMPLE = json.dumps({key: f"<{text}>" for key, text in _FIELDS.items()}, ensure_ascii=False, indent=2)
_WI = re.compile(r"\d{8}-\d{6}-\d{3}\.md")
_MAX_BYTES = 16_384


class _IntakeError(ValueError):
    pass


class _SingleEventArgument(argparse.Action):
    def __call__(
        self, parser: argparse.ArgumentParser, namespace: argparse.Namespace, values: Any, option_string: str | None = None
    ) -> None:
        if getattr(namespace, self.dest, None) is not None:
            parser.error(f"{option_string}は1回だけ指定する。")
        setattr(namespace, self.dest, values)


def _repo(value: str, cache: dict[str, str | None]) -> str:
    return canonical_repo(value, cache) or value


def _read_report(path: Path) -> dict[str, str]:
    with path.open("rb") as stream:
        raw = stream.read(_MAX_BYTES + 1)
    if len(raw) > _MAX_BYTES:
        raise _IntakeError("受付入力が16 KiBを超える。必要な観測だけを残す。")
    try:
        report = json.loads(raw.decode("utf-8"))
    except ValueError, RecursionError:
        raise _IntakeError("原稿の形式が不正。UTF-8のJSON原稿に直して受付を再実行する。") from None
    if not isinstance(report, dict):
        raise _IntakeError(f"原稿がJSONのオブジェクトでない。次の形に直す。\n{_EXAMPLE}")
    problems = {
        "足りない項目": [key for key in _REQUIRED if key not in report],
        "空か、文字列でない項目": [
            key for key, value in report.items() if key in _FIELDS and not (isinstance(value, str) and value.strip())
        ],
        "知らない項目": [key for key in report if key not in _FIELDS],
    }
    if found := [f"{label}: {', '.join(keys)}" for label, keys in problems.items() if keys]:
        raise _IntakeError(
            f"原稿の項目を直す。{'。'.join(found)}。"
            f"必須は{', '.join(_REQUIRED)}、任意は{', '.join(_OPTIONAL)}で、値は空でない文字列にする。"
        )
    return {key: value.strip() for key, value in report.items()}


def _load(path: Path) -> dict[str, dict[str, Any]]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except ValueError, RecursionError:
        raise _IntakeError("保存済みの受付記録の形式が不正。そのファイルを残し、破損前の正常な受付記録から復元する。") from None
    if not isinstance(value, dict) or any(not isinstance(row, dict) for row in value.values()):
        raise _IntakeError("受付記録の書式を確認できない。そのファイルを残し、破損前の正常な受付記録から復元する。")
    return value


def _now() -> str:
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def _row(row: dict[str, Any], now: datetime.datetime | None = None) -> dict[str, Any]:
    decision = row.get("decision")
    result = {**row, "captured_at": row.get("captured_at")}
    if isinstance(decision, dict):
        result["decision"] = {**decision, "decided_at": decision.get("decided_at")}
        if now is not None and decision.get("status") == "waiting":
            result["reconsideration_state"] = intake_status.reconsideration(decision, now)[0]
    return result


def _record_event(args: argparse.Namespace, row: dict[str, Any]) -> dict[str, Any]:
    if not intake_status.event_reference(args.event) or not intake_status.event_reference(args.evidence):
        raise _IntakeError("契機と確認済みの根拠は、本文でなく識別子を指定する。")
    decision = row.get("decision")
    condition = decision.get("reconsideration") if isinstance(decision, dict) and decision.get("status") == "waiting" else None
    if (
        not isinstance(condition, dict)
        or condition.get("kind") != "event"
        or condition.get("event") != args.event
        or condition.get("generation") != args.generation
        or re.fullmatch(r"[0-9a-f]{32}", args.generation) is None
    ):
        raise _IntakeError("保留の契機か記録の世代が一致しない。listで現在の条件を確かめる。")
    if intake_status.zoned_time(condition.get("recorded_at")) is None or not intake_status.event_reference(
        condition.get("evidence")
    ):
        condition.update(recorded_at=_now(), evidence=args.evidence)
    return {"id": args.id, "reconsideration": condition}


def _change(args: argparse.Namespace, records: dict[str, dict[str, Any]], repos: dict[str, str | None]) -> dict[str, Any]:
    if args.operation == "capture":
        report = _read_report(args.body_file)
        if "target_repo" in report:
            report["target_repo"] = _repo(report["target_repo"], repos)
        encoded = json.dumps(report, ensure_ascii=False, sort_keys=True).encode("utf-8")
        identifier = hashlib.sha256(encoded).hexdigest()
        records.setdefault(identifier, {"report": report, "captured_at": _now()})
        return {"id": identifier, **_row(records[identifier])}
    if args.operation == "record-event":
        if args.id not in records:
            raise _IntakeError("受付IDを特定できない。listで候補を確かめる。")
        return _record_event(args, records[args.id])
    ids = tuple(dict.fromkeys(args.id))
    if any(identifier not in records for identifier in ids):
        raise _IntakeError("受付IDを特定できない。listで候補を確かめる。")
    targets = {records[identifier]["report"].get("target_repo") for identifier in ids} - {None}
    if len({_repo(target, repos) for target in targets}) > 1:
        raise _IntakeError("異なるリポジトリの候補を同じ処置に含められない。")
    if args.status in {"covered", "registered"}:
        if args.wi is None or _WI.fullmatch(args.wi) is None:
            raise _IntakeError("既存または登録済みの正式WIのファイル名を指定する。")
    elif args.wi is not None:
        raise _IntakeError("この処置には正式WIを指定しない。")
    decision: dict[str, Any] = {"status": args.status, "reason": args.reason.strip(), "wi": args.wi, "decided_at": _now()}
    if not decision["reason"]:
        raise _IntakeError("判断根拠を指定する。")
    if (args.review_at is not None or args.review_event is not None) and args.status != "waiting":
        raise _IntakeError("再開条件は保留にだけ指定する。")
    if args.review_at is not None:
        if (at := intake_status.zoned_time(args.review_at)) is None:
            raise _IntakeError("見直し時刻をゾーン付きISO形式で指定する。")
        decision["reconsideration"] = {"kind": "time", "at": at.isoformat()}
    elif args.review_event is not None:
        if not intake_status.event_reference(args.review_event):
            raise _IntakeError("見直しの契機は本文でなく識別子を指定する。")
        decision["reconsideration"] = {"kind": "event", "event": args.review_event}
    for identifier in ids:
        previous = records[identifier].get("decision")
        if previous and previous["wi"] is not None and previous["wi"] != args.wi:
            raise _IntakeError("別の正式WIへ対応付け済みの候補がある。元の処置を確認する。")
    conditions: dict[str, Any] = {}
    for identifier in ids:
        row = records[identifier]
        replacement = dict(decision)
        previous = row.get("decision")
        if args.status == "waiting" and isinstance(previous, dict) and previous.get("status") == "waiting":
            previous_condition = previous.get("reconsideration")
            requested = decision.get("reconsideration")
            if isinstance(previous_condition, dict) and (
                requested is None
                or requested.get("kind") == previous_condition.get("kind") == "event"
                and requested.get("event") == previous_condition.get("event")
            ):
                replacement["reconsideration"] = previous_condition
        condition = replacement.get("reconsideration")
        if isinstance(condition, dict) and condition.get("kind") == "event" and "generation" not in condition:
            condition = {**condition, "generation": uuid.uuid4().hex}
            replacement["reconsideration"] = condition
        row["decision"] = replacement
        conditions[identifier] = condition
    common = conditions[ids[0]]
    result = {"ids": ids, **decision}
    if not all(condition == common for condition in conditions.values()):
        result.pop("reconsideration", None)
        result["reconsiderations"] = conditions
    elif common is not None:
        result["reconsideration"] = common
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="atk run-script improvement-intake", description=__doc__)
    operations = parser.add_subparsers(dest="operation", required=True, help="保存・照会・処置から操作を選ぶ")
    capture = operations.add_parser(
        "capture",
        help="観測を保存する",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="原稿の項目（値は空でない文字列）:\n"
        + "".join(f"  {key}（{'必須' if key in _REQUIRED else '任意'}）: {text}\n" for key, text in _FIELDS.items())
        + f"\n記入例:\n{_EXAMPLE}",
    )
    capture.add_argument(
        "--body-file", required=True, type=Path, metavar="PATH", help="観測の原稿（UTF-8のJSON。項目は下に示す）"
    )
    listing = operations.add_parser(
        "list", help="観測と処置を1件1行のJSONLで返す", description="受付1件につきJSONを1行出力する。"
    )
    listing.add_argument("--contains", metavar="TEXT", help="JSON行に指定した固定文字列を含む受付だけを返す")
    listing.add_argument(
        "--target-repo",
        help="照会するリポジトリの識別子（URLか作業ツリーのパス。表記によらず同じリポジトリの受付を返す）。省略すると全リポジトリ",
    )
    scope = listing.add_mutually_exclusive_group()
    scope.add_argument("--undecided", action="store_true", help="処置なしと、見直せるか条件を読めない保留を返す")
    scope.add_argument("--open", action="store_true", help="処置なしと保留の全件を返す")
    decide = operations.add_parser("decide", help="メインが確定した処置を保存する")
    decide.add_argument("--id", action="append", required=True, help="処置する受付ID（反復可）")
    decide.add_argument(
        "--status", required=True, choices=("waiting", "discarded", "covered", "registered"), help="確定した処置"
    )
    decide.add_argument("--reason", required=True, help="処置を選んだ根拠")
    decide.add_argument("--wi", help="対応する正式WIのファイル名")
    reconsider = decide.add_mutually_exclusive_group()
    reconsider.add_argument("--review-at", help="保留の見直し時刻（ゾーン付きISO形式）")
    reconsider.add_argument("--review-event", help="保留を見直す出来事の識別子")
    record_event = operations.add_parser("record-event", help="確認済みの契機を、同じ契機を待つ保留に記録する")
    record_event.add_argument("--id", action=_SingleEventArgument, required=True, help="注記する受付ID")
    record_event.add_argument(
        "--generation", action=_SingleEventArgument, required=True, help="listに出る、確認した時点の保留条件の世代"
    )
    record_event.add_argument("--event", action=_SingleEventArgument, required=True, help="起きたことを確認した契機の識別子")
    record_event.add_argument(
        "--evidence", action=_SingleEventArgument, required=True, help="確認した根拠の識別子（本文・資格情報は入れない）"
    )
    args = parser.parse_args(argv)
    path = state_dir() / "improvement-intake.json"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with FileLock(path.with_suffix(".lock"), timeout=10):
            records = _load(path)
            repos: dict[str, str | None] = {}
            if args.operation == "list":
                target = None if args.target_repo is None else _repo(args.target_repo, repos)
                wall_now = datetime.datetime.now(datetime.UTC)
                result = [
                    {"id": identifier, **_row(row, wall_now)}
                    for identifier, row in records.items()
                    if (target is None or ((repo := row["report"].get("target_repo")) and _repo(repo, repos) == target))
                    and (not (args.undecided or args.open) or (row.get("decision") or {}).get("status", "waiting") == "waiting")
                ]
                if args.undecided:
                    actionable = [row for row in result if row.get("reconsideration_state") != "pending"]
                    if omitted := len(result) - len(actionable):
                        print(f"見直し前の保留{omitted}件を省略。保留をすべて含めるには list --open", file=sys.stderr)
                    result = actionable
            else:
                result = [_change(args, records, repos)]
                atomic_write(path, json.dumps(records, ensure_ascii=False), fsync=True)
    except _IntakeError as error:
        print(f"受付または処置を完了できない: {error}", file=sys.stderr)
        return 2
    except Timeout:
        print(f"受付の保存先が使用中。即時通知は継続し、解放後に {args.operation} を同じ引数で実行する。", file=sys.stderr)
        return 2
    except (OSError, ValueError, KeyError, TypeError) as error:
        report(
            f"受付または処置を完了できない: {type(error).__name__}: {error}",
            next_action=for_error(error, hint="入力と状態ディレクトリも確かめる"),
        )
        return 2
    for item in result:
        line = json.dumps(item, ensure_ascii=False)
        if args.operation != "list" or args.contains is None or args.contains in line:
            print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
