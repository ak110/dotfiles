"""候補と判断からレーンの選定を保存し、割当・再開・統合の更新を受け付ける。pyfltr: allow-comment"""

from __future__ import annotations

import argparse
import contextlib
import json
import pathlib
import subprocess
import sys
import typing

import check_selection_unassigned
import selection_contract
import yaml
from agent_toolkit._atk import lane_integration_input, lane_records, selection_validation
from agent_toolkit._atk.selection_resume import NEXT_RESUME_PLAN as _NEXT_RESUME_PLAN
from agent_toolkit._common import next_action as _next_action
from agent_toolkit._plan import locations as _plan_file
from agent_toolkit._plan import selection as _selection
from check_selection_common import (
    _FIX_CONTENT,
    InputError,
    input_error_from,
    load_target_seconds,
)
from check_selection_lanes import (
    _NEXT_CORRECTION,
    _check_estimate_records,
    derive_lane_order,
    process_estimate_warnings,
)
from check_selection_loading import (
    _NEXT_SOURCE_MISMATCH,
    compact_input,
    compact_resumption_count,
    load_inline_addition,
    load_selection,
    validate_compact_transfer,
)
from check_selection_state import (
    _handoff_observations,
    _mark_integrated,
    _observation_record_paths,
    _output_contents,
    _repair_lane_bound,
    _resolve_work_dir,
    _save_selection,
)
from check_selection_verify import check, summary_lines
from selection_merge import (
    TemporaryLaneCollisionError,
    merge_selection,
    reopen_wis,
    transfer_wi,
)

_NEXT_RERUN = "直した後に同じコマンドで確かめる"


class _BlockedWI(typing.TypedDict):
    WI: str
    レーン: str


def _publication_pending(
    selection: dict[str, object], pending: list[_selection.PendingLane], lanes: set[str], wis: set[str]
) -> list[_selection.PendingLane | _BlockedWI]:
    rows = typing.cast(list[dict[str, typing.Any]], _selection.lane_costs(selection))
    costs = {str(row[_selection.LANE_KEY]): row for row in rows}
    if unknown := lanes - costs.keys():
        raise ValueError(f"公開単位のレーンが選定に無い: {sorted(unknown)}")
    items = typing.cast(list[dict[str, object]], _selection.decisions(selection))
    members = {
        str(item[_selection.WI_KEY]): item
        for item in items
        if item[_selection.LANE_KEY] in costs and _selection.lane_owns(item, item[_selection.LANE_KEY])
    }
    if unknown := wis - members.keys():
        raise ValueError(f"公開単位のWIが選定のレーンに無い: {sorted(unknown)}")
    integrated = _selection.integrated_lanes(selection)
    if not lanes and not wis:
        lanes = set(costs)
    by_lane = [row for row in pending if row[_selection.LANE_KEY] in lanes]
    reported = {str(name) for row in by_lane for name in row[_selection.WI_KEY]}
    blocked: list[_selection.PendingLane | _BlockedWI] = [*by_lane]
    visited: set[tuple[str, frozenset[str]]] = set()
    selected_by_lane: dict[str, set[str]] = {}
    for name, item in members.items():
        lane = str(item[_selection.LANE_KEY])
        if lane in lanes:
            selected_by_lane.setdefault(lane, set()).add(name)
    remaining = [(lane, frozenset(names)) for lane, names in selected_by_lane.items()]
    for name in sorted(wis):
        item = members[name]
        owner = str(item[_selection.LANE_KEY])
        remaining.append((owner, frozenset((name,))))
        if name not in reported and not _selection.wi_is_integrated(item, integrated):
            blocked.append({_selection.WI_KEY: name, _selection.LANE_KEY: owner})
            reported.add(name)
    while remaining:
        lane, followers = remaining.pop()
        if (lane, followers) in visited:
            continue
        visited.add((lane, followers))
        for prior in costs[lane].get(_selection.PRIOR_LANES_KEY, []):
            for item in _selection.lane_requirements(selection, prior, set(followers)):
                name, owner = str(item[_selection.WI_KEY]), str(item[_selection.LANE_KEY])
                if name not in reported and not _selection.wi_is_integrated(item, integrated):
                    blocked.append({_selection.WI_KEY: name, _selection.LANE_KEY: owner})
                    reported.add(name)
                for related in dict.fromkeys((prior, owner)):
                    if related in costs:
                        remaining.append((related, frozenset((name,))))
    return blocked


def _lock_transfer(locks: contextlib.ExitStack, output: pathlib.Path, name: str, source: str, destination: str) -> None:
    for path in sorted(_observation_record_paths(output, {source, destination})):
        locks.enter_context(lane_records.lane_locked(path, blocking=False))
        record = json.loads(path.read_text(encoding="utf-8"))
        if (
            record.get("record_path") != str(path)
            or record.get("lane") != path.stem
            or record.get("selection_file") != str(output.resolve())
            or lane_records.recovered(record)
        ):
            raise ValueError(f"移管元または移管先の所有登録が変わった: {path}")
        state = record.get("integration")
        if record["lane"] == source and state and state["phase"] != "finalized":
            manifest = (state.get("input") or {}).get("manifest")
            if manifest is None or name in lane_integration_input.finalization_wis(manifest):
                raise ValueError(f"{name}: 元レーンの統合途中の処置対象は移管できない")


_S = _selection
_EXAMPLES = (
    "  atk run-script pick-wi-check -- <判断入力YAMLの絶対パス> --generate --candidate-file <候補JSONLの絶対パス> "
    "--output <選定原本の保存先の絶対パス> --work-dir <対象worktreeの絶対パス>\n"
    "  atk run-script pick-wi-check -- <選定原本の絶対パス> --merge - --candidate-file <取り直した候補JSONLの絶対パス> "
    "--output <選定原本の絶対パス> --work-dir <対象worktreeの絶対パス> < <追加の判断入力YAMLの絶対パス>"
)
_JUDGMENT_INPUT = f"""実行例（1行目は初回の生成、2行目は既存の選定原本への追加）:

{_EXAMPLES}

初回は判断入力YAMLを位置引数に、追加は既存の選定原本を位置引数に置き、追加の判断入力YAMLを標準入力へ渡す。
候補JSONLはatk wi list --helpの候補取得例を使い、終了0を確認して標準出力だけを保存する。
登録済みの系統では選定先と同じ系統を指定する。

判断入力（--generate --candidate-fileと--merge -へ渡すYAML）:

  {_S.DECISIONS_KEY}:
  - {_S.WI_KEY}: '<WIファイル名>'
    {_S.LANE_KEY}: '<lane-NN。追加の新設はlane-<先頭WIのID>。上流要求だけのWIは「なし」>'
    {_S.MODEL_TYPES_KEY}: {{実装担当: '<engine:model/effort>', 実行レビュー担当: '<engine:model/effort>'}}  # 明示された役割だけ
    上流投入: '<上流要求だけ|混在>'  # 省略時「なし」。なし以外では上流投入先・上流要求も書く
    上流投入先: ['<投入先>']
    上流要求: '<上流要求と対象側の後続作業>'
  {_S.LANE_ORDER_KEY}:
  - {_S.LANE_KEY}: '<lane-NN>'
    {_S.START_DEPENDENCIES_KEY}: ['<成果が着手に必要なレーン>']  # 省略時[]
  公開待ち: {{'<後続WI>': ['<未成立の先行WI>']}}  # 先行WIの公開を明示的に待つ後続だけ
  {_S.OLDER_DEFERRALS_KEY}: {{'<見送った古いWI>': '<先行させる根拠>'}}  # 古い未割当候補を後に回すとき

同じレーンのWIは実行順に並べる。鮮度・{_S.LANE_CANDIDATE_COUNT_KEY}・{_S.STAGE_KEY}・{_S.PRIOR_LANES_KEY}は検査が候補原本から確定するので書かない。
通常は着手できる全候補を割り当てる。先行させるWIだけを今回割り当てるときは、そのWIを--wiで指定する（反復可）。
候補JSONLは加工せず、見送る古い候補と理由を「{_S.OLDER_DEFERRALS_KEY}」に記録する。この欄だけでは割当対象は変わらない。
新設レーンの起点より古い着手可能な未割当の通常AWIに理由がなければ、保存を止めずに警告を標準エラーへ出す。
文字列は単一引用符で囲み、値の'は''と重ねる。候補が0件なら「{_S.DECISIONS_KEY}: []」を渡す。
レーン担当へは、検査に成功して保存した選定YAMLの絶対パスだけを渡す。
{_S.LANE_CANDIDATE_COUNT_KEY}だけが欠落・不正な現形式の原本（--mergeが拒否する）は、元を残して
--repair-lane-bound --work-dir <統合先worktree> --output <別の保存先>で現在の候補から修復する。
統合先worktreeは登録した系統を追跡する作業ツリーで、レーンの作業ツリーは使えない。
割当・統合済み・再開の記録は変えない。
修復先を同じ--work-dirで再検査し、終了0の時だけ元の原本と置き換える。別の欄の不良や旧形式は修復しない。
終了コード: 0は成功（--require-integratedでは全段の統合済み）、1は未達（未統合のレーンと理由を表示）、
2は入力の不備（次の操作を表示）。
"""


def main(argv: list[str] | None = None) -> int:

    parser = argparse.ArgumentParser(
        description=__doc__, epilog=_JUDGMENT_INPUT, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "selection_file",
        type=pathlib.Path,
        metavar="PATH",
        help="--generateでは判断入力YAMLの絶対パス、それ以外の操作では保存済みの選定原本の絶対パス",
    )
    parser.add_argument("--generate", action="store_true", help="対象系統の候補原本から初回の選定を生成する")
    parser.add_argument(
        "--wi", action="append", metavar="WI", help="今回割り当てる対象を限定する（初回生成・現形式の追加。反復可）"
    )
    parser.add_argument("--work-dir", type=pathlib.Path, metavar="DIR", default=None, help="対象リポジトリの絶対パス")
    parser.add_argument("--body-wi", action="append", metavar="WI", help="本文検査するWIファイル名。反復指定可、省略時は全件")
    parser.add_argument(
        "--history", action="store_true", help="保存済み選定の履歴を表示する。実行配分の成立判定や更新と併用しない"
    )
    parser.add_argument(
        "--merge", type=pathlib.Path, metavar="PATH", help="追加選定YAMLのパス。-は追加の判断入力YAMLを標準入力から読む"
    )
    parser.add_argument("--lane-map", type=pathlib.Path, metavar="PATH", help="追加レーンから最終レーンへの対応JSON")
    parser.add_argument("--output", type=pathlib.Path, metavar="PATH", help="全体チェックに成功した選定結果の保存先")
    parser.add_argument("--require-integrated", action="store_true", help="公開前に全レーンの統合完了を読み取り専用で確認する")
    parser.add_argument("--publication-lane", action="append", metavar="LANE", help="公開単位のレーン。先行レーンも確認する")
    parser.add_argument(
        "--publication-wi", action="append", metavar="WI", help="部分統合した公開単位のWI。先行レーンも確認する"
    )
    parser.add_argument(
        "--reopen-wi", action="append", metavar="WI", help="既存WIを元レーンで再開する。--outputと組で反復指定可"
    )
    parser.add_argument(
        "--transfer-wi",
        metavar="WI",
        help="未着手のWIを別の既存レーンへ移す。--to-lane・--output、旧形式では--lane-cost-updatesも指定",
    )
    parser.add_argument("--to-lane", metavar="LANE", help="--transfer-wiの移管先の既存レーン")
    parser.add_argument("--new-plan", action="store_true", help="要求変更による再開。--reopen-wiの対象だけ再開位置をなしへ戻す")
    parser.add_argument(
        "--handoff-observation",
        action="append",
        metavar="WI",
        help=(
            "公開後の観測を統括が引き取るレーン所属WIを記録する。記録したWIはレーンの新しい計画・統合の対象から外れる。"
            "再実装が要るWIには使わず、--reopen-wiで元レーンへ戻す。--outputと組で反復指定可"
        ),
    )
    parser.add_argument(
        "--candidate-file",
        type=pathlib.Path,
        metavar="PATH",
        help="取得済み候補JSONL。初回はPATH、追加は--mergeの意味判断から選定を生成する",
    )
    parser.add_argument(
        "--mark-integrated",
        action="append",
        metavar="LANE",
        help=(
            "検収済みレーンと所属項目の統合状態を記録する。その項目には作業ツリーの状態を前提とする判定を適用しない。反復指定可"
        ),
    )
    parser.add_argument(
        "--mark-integrated-wis",
        metavar="JSON",
        help="指定レーンのうち処置済みのWI名のJSON配列。省略すると指定レーンの全WIを記録する",
    )
    parser.add_argument(
        "--lane-cost-updates", type=pathlib.Path, metavar="PATH", help="最終レーンの確定した秒数と根拠のJSON（統合時だけ）"
    )
    parser.add_argument(
        "--unassigned-ready",
        action="store_true",
        help="着手可能な未割当WIを表示する。--merge -との併用では同じ追加入力で未割当を照合する",
    )
    parser.add_argument(
        "--deferral-record",
        action="append",
        type=pathlib.Path,
        default=[],
        metavar="PATH",
        help="既存の配分延期記録の絶対パス。対象WIを記した行を照合結果から参照する。反復指定可",
    )
    parser.add_argument(
        "--repair-lane-bound",
        action="store_true",
        help=(
            "現形式の欠落・不正なレーン上限の候補数だけを現在の候補から修復して別ファイルに保存する。"
            "--work-dirには登録した系統を追跡する統合先worktree（レーンの作業ツリーは不可）を渡す"
        ),
    )
    args = parser.parse_args(argv)
    if args.repair_lane_bound:
        allowed = {"selection_file", "work_dir", "output", "repair_lane_bound"}
        if (
            args.work_dir is None
            or args.output is None
            or args.selection_file.resolve() == args.output.resolve()
            or any(value for key, value in vars(args).items() if key not in allowed)
        ):
            parser.error("--repair-lane-boundには--work-dirと原本とは別の--outputだけを指定する")
        return _repair_lane_bound(args.selection_file, args.work_dir, args.output)
    if args.unassigned_ready:
        allowed = {"selection_file", "work_dir", "unassigned_ready", "deferral_record"}
        before_addition = args.merge == pathlib.Path("-")
        if before_addition:
            allowed.update(("merge", "wi", "candidate_file"))
        if args.work_dir is None or any(value for key, value in vars(args).items() if key not in allowed):
            parser.error("--unassigned-readyには--work-dirを指定する。追加前の照合には--merge -と追加の候補・対象WIを渡す")
        try:
            check_selection_unassigned.show(
                args.selection_file,
                args.work_dir,
                args.deferral_record,
                judgment=sys.stdin.read() if before_addition else None,
                names=set(args.wi) if args.wi else None,
                candidate_file=args.candidate_file,
            )
        except (OSError, ValueError, subprocess.SubprocessError, _next_action.ActionableError) as error:
            restore = "対象と系統に対応する選定原本・worktree・WIキューを復元し、同じ照合を再実行する"
            if isinstance(error, InputError) and not before_addition:
                _next_action.report(error.reason, next_action=restore)
            else:
                wrapped = input_error_from(error, next_action=restore)
                _next_action.report(wrapped.reason, next_action=wrapped.next_action)
            return 2
        return 0
    if args.deferral_record:
        parser.error("--deferral-recordは--unassigned-readyと組で指定する")
    inline_merge = args.merge == pathlib.Path("-")
    if args.generate and (
        args.output is None
        or any(
            (
                args.history,
                args.require_integrated,
                args.merge,
                args.transfer_wi,
                args.mark_integrated,
                args.reopen_wi,
                args.handoff_observation,
            )
        )
    ):
        parser.error("--generateは--outputと組で指定し、他の更新操作と併用しない")
    if args.wi and not (args.generate or inline_merge):
        parser.error("--wiは--generateまたは--merge -で使う")
    if inline_merge and (args.output is None or args.lane_map is not None):
        parser.error("--merge -は--outputと組で指定し、レーン対応は標準入力のYAMLへ書いてください")
    processed_wis: set[str] | None = None
    if args.mark_integrated_wis is not None:
        error = "--mark-integrated-wisは--mark-integratedと組で、重複のないWI名のJSON配列を指定する"
        try:
            values = json.loads(args.mark_integrated_wis)
        except ValueError:
            parser.error(error)
        if (
            args.mark_integrated is None
            or not isinstance(values, list)
            or not all(isinstance(wi, str) for wi in values)
            or len(values) != len(set(values))
        ):
            parser.error(error)
        processed_wis = set(values)
    other_updates = (
        args.merge,
        args.lane_map,
        args.candidate_file,
        args.mark_integrated,
        args.lane_cost_updates,
        args.body_wi,
        args.transfer_wi,
        args.to_lane,
    )
    if args.handoff_observation is not None and (
        args.output is None or args.reopen_wi is not None or any(value is not None for value in other_updates)
    ):
        parser.error("--handoff-observationは--outputと組で指定し、他の更新操作・--body-wiと併用しない")
    if (args.publication_lane is not None or args.publication_wi is not None) and not args.require_integrated:
        parser.error("--publication-laneと--publication-wiは--require-integratedと組で指定する")
    if args.new_plan and args.reopen_wi is None:
        parser.error("--new-planは--reopen-wiと組で指定する")
    if args.history and (
        args.output is not None
        or args.reopen_wi is not None
        or args.require_integrated
        or any(value is not None for value in other_updates)
    ):
        parser.error("--historyは更新操作・--require-integrated・--body-wiと併用しない")
    if args.require_integrated:
        if args.output is not None or args.reopen_wi is not None or any(value is not None for value in other_updates):
            parser.error("--require-integratedは更新操作・--body-wiと併用しない")
        try:
            selection = load_selection(args.selection_file)
            pending = _publication_pending(
                selection, _selection.pending_lanes(selection), set(args.publication_lane or []), set(args.publication_wi or [])
            )
        except (InputError, ValueError) as error:
            _next_action.report_failure(str(error), next_action=_FIX_CONTENT)
            return 2
        if pending:
            _next_action.report_failure(
                "\n".join(f"未統合: {json.dumps(row, ensure_ascii=False)}" for row in pending),
                preview_reason=f"未統合のレーンが{len(pending)}件ある",
                next_action="未起動・未完了レーンを開始・継続する。延期するWIは理由・解除条件・再開位置を検収する",
            )
            return 1
        if args.publication_wi is not None:
            print("公開単位の全WI・先行レーン統合済み")
        else:
            print("公開単位の全レーン統合済み" if args.publication_lane is not None else "全レーン統合済み")
        return 0
    if args.reopen_wi is not None and (args.output is None or any(value is not None for value in other_updates)):
        parser.error("--reopen-wiは--outputと組で指定し、他の更新操作・--body-wiと併用しない")
    if (args.transfer_wi is not None or args.to_lane is not None) and (
        args.transfer_wi is None
        or args.to_lane is None
        or args.output is None
        or args.reopen_wi is not None
        or any(value is not None for value in (args.merge, args.lane_map, args.candidate_file))
        or args.mark_integrated is not None
        or args.body_wi is not None
    ):
        parser.error("--transfer-wi・--to-lane・--outputは組で指定し、他の更新操作・--body-wiと併用しない")
    if args.candidate_file is not None and (args.mark_integrated is not None or args.output is None):
        parser.error("--candidate-fileは--outputと組で指定し、--mark-integratedと併用しない")
    if args.candidate_file is not None and args.output is not None and args.candidate_file.resolve() == args.output.resolve():
        parser.error("候補原本を選定の保存先に指定できない")
    if args.mark_integrated is not None and (
        args.output is None or any((args.merge, args.lane_map, args.transfer_wi, args.reopen_wi, args.handoff_observation))
    ):
        parser.error("--mark-integratedは--outputと組で指定し、選定を変更する他の操作と併用しない")
    if (
        args.mark_integrated is None
        and args.reopen_wi is None
        and args.transfer_wi is None
        and not inline_merge
        and not (args.output is not None and args.merge is None and args.lane_map is None)
        and any(value is not None for value in (args.merge, args.lane_map, args.output))
        and not all(value is not None for value in (args.merge, args.lane_map, args.output))
    ):
        parser.error("--merge・--lane-map・--outputは組で指定する")
    if args.lane_cost_updates is not None and args.merge is None and args.transfer_wi is None:
        parser.error("--lane-cost-updatesは--merge・--lane-map・--outputまたは--transfer-wiとともに指定する")
    body_wis = set(args.body_wi) if args.body_wi is not None else None

    merged_wis: frozenset[str] = frozenset()
    try:
        original_output = _output_contents(args.output) if args.output is not None else None
    except OSError as error:
        _next_action.report_failure(str(error), next_action="保存先を確認して同じ操作を再実行する")
        return 2
    try:
        work_dir = _resolve_work_dir(args.work_dir)
        candidate_count: int | None = None
        deferral_check: tuple[dict[str, object], dict[str, object]] | None = None
        scoped_names = set(args.wi) if args.wi else None
        reorder = args.output is not None and all(
            value is None
            for value in (
                args.candidate_file,
                args.merge,
                args.mark_integrated,
                args.reopen_wi,
                args.transfer_wi,
                args.handoff_observation,
            )
        )
        if args.generate:
            try:
                selection, candidate_count = compact_input(
                    args.selection_file.read_text(encoding="utf-8"),
                    work_dir,
                    names=scoped_names,
                    candidate_file=args.candidate_file,
                )
                structural, models = selection_validation.structure_errors(selection)
                if structural or models:
                    raise ValueError("\n".join([*models, *structural]))
                derive_lane_order(selection)
                deferral_check = ({}, selection)
            except InputError:
                raise
            except (OSError, ValueError, yaml.YAMLError, subprocess.TimeoutExpired) as error:
                raise input_error_from(error, next_action=_FIX_CONTENT) from error
            reorder = False
        else:
            selection = load_selection(
                args.selection_file,
                candidate_file=args.candidate_file if args.merge is None else None,
                reorder=reorder,
                require_bound=args.merge is not None,
            )
        observation_lanes = (
            _handoff_observations(selection, set(args.handoff_observation)) if args.handoff_observation is not None else set()
        )
        if args.reopen_wi is not None:
            try:
                reopened = reopen_wis(selection, args.reopen_wi, new_plan=args.new_plan)
                if _selection.LANE_ORDER_KEY in reopened:
                    candidate_count = compact_resumption_count(work_dir, selection, reopened, args.reopen_wi)
                selection = reopened
            except (OSError, ValueError, subprocess.TimeoutExpired) as error:
                raise input_error_from(
                    error, next_action="保存済み選定の元WI名と所属を確認して同じ再開操作を実行する"
                ) from error
        transfer_source = None
        if args.transfer_wi is not None:
            assert args.to_lane is not None
            try:
                updates = json.loads(args.lane_cost_updates.read_text(encoding="utf-8")) if args.lane_cost_updates else None
                previous = selection
                selection = transfer_wi(previous, args.transfer_wi, args.to_lane, updates)
                before = typing.cast(list[dict[str, object]], _selection.decisions(previous))
                transfer_source = str(
                    next(item[_selection.LANE_KEY] for item in before if item[_selection.WI_KEY] == args.transfer_wi)
                )
                validate_compact_transfer(work_dir, selection, args.transfer_wi)
                if _selection.LANE_ORDER_KEY in selection and args.to_lane in _selection.integrated_lanes(previous):
                    candidate_count = compact_resumption_count(work_dir, previous, selection, [args.transfer_wi])
            except (OSError, UnicodeError, ValueError) as error:
                raise input_error_from(
                    error,
                    next_action="移管対象・移管先を確かめ、同じ移管操作を再実行する。移管できない種別のWIは元レーンで扱う",
                ) from error
        if args.mark_integrated is not None:
            rows = typing.cast(list[dict[str, object]], _selection.lane_costs(selection))
            unknown = set(args.mark_integrated) - {str(row[_selection.LANE_KEY]) for row in rows}
            if unknown:
                raise InputError(f"統合状態の対象レーンがない: {sorted(unknown)}", next_action=_FIX_CONTENT)
            names = {
                str(item[_selection.WI_KEY])
                for item in typing.cast(list[dict[str, object]], _selection.decisions(selection) or [])
                if any(_selection.lane_owns(item, lane) for lane in args.mark_integrated)
            }
            if processed_wis is not None:
                unknown = set(processed_wis) - names
                if unknown:
                    raise InputError(f"指定レーンに属さないWI: {sorted(unknown)}", next_action=_FIX_CONTENT)
        if args.merge is not None:
            try:
                if _selection.LANE_ORDER_KEY in selection:
                    if not inline_merge or args.lane_cost_updates is not None:
                        raise ValueError("現形式の追加は候補を機械取得する--merge -を使う")
                    addition, candidate_count = compact_input(
                        sys.stdin.read(), work_dir, existing=selection, names=scoped_names, candidate_file=args.candidate_file
                    )
                    mapping = {
                        row[_selection.LANE_KEY]: row[_selection.LANE_KEY]
                        for row in typing.cast(list[dict[str, object]], _selection.lane_costs(addition))
                    }
                elif inline_merge:
                    addition, mapping = load_inline_addition(sys.stdin.read(), selection, work_dir, args.candidate_file)
                else:
                    assert args.lane_map is not None
                    mapping = json.loads(args.lane_map.read_text(encoding="utf-8"))
                    addition = load_selection(
                        args.merge, additional=True, candidate_file=args.candidate_file, existing=selection
                    )
                updates = None
                if args.lane_cost_updates is not None:
                    updates = json.loads(args.lane_cost_updates.read_text(encoding="utf-8"))
                    if not isinstance(updates, dict):
                        raise ValueError("費用更新JSONは最終レーンから補正前後の実装秒数・統合秒数と根拠の5欄への写像とする")
                if candidate_count is None:
                    if args.wi:
                        raise ValueError("旧形式の追加では--wiを使えない")
                    prior_errors = selection_validation.allocation_errors(selection)
                    if prior_errors:
                        raise ValueError("\n".join(error.reason for error in prior_errors))
                    correction_key = _selection.ESTIMATE_CORRECTION_KEY
                    selection_contract.require_shared_wait_basis(addition.get(correction_key))
                    addition_for_estimate = {correction_key: selection.get(correction_key), **addition}
                    for data in (selection, addition_for_estimate):
                        estimate_errors = _check_estimate_records(
                            data, typing.cast(list[dict[str, object]], _selection.lane_costs(data)), validate_execution=False
                        )
                        if estimate_errors:
                            raise ValueError("\n".join(error.reason for error in estimate_errors))
                merged = merge_selection(
                    selection, addition, mapping, updates, derive_order=inline_merge or args.candidate_file is not None
                )
                added_items = typing.cast(list[dict[str, object]], _selection.decisions(addition) or [])
                existing_items = typing.cast(list[dict[str, object]], _selection.decisions(selection) or [])
                merged_wis = frozenset(str(item[_selection.WI_KEY]) for item in added_items) - {
                    str(item[_selection.WI_KEY]) for item in existing_items
                }
                if inline_merge and body_wis is None:
                    body_wis = set(merged_wis)
                if candidate_count is not None:
                    deferral_check = (selection, addition)
                selection = merged
            except TemporaryLaneCollisionError as error:
                raise InputError(
                    str(error), next_action="仮名を既存レーン名と重ならない名前へ付け替えて同じコマンドを再実行する"
                ) from error
            except InputError:
                raise
            except (OSError, ValueError, yaml.YAMLError, subprocess.TimeoutExpired) as error:
                raise input_error_from(
                    error, next_action="追加入力の判断・レーン対応・費用を確かめ、同じ統合操作を再実行してください"
                ) from error
        if args.mark_integrated is not None:
            _mark_integrated(selection, set(args.mark_integrated), processed_wis)
        if candidate_count is not None and _selection.LANE_ORDER_KEY in selection:
            selection[_selection.LANE_CANDIDATE_COUNT_KEY] = candidate_count
        if args.merge is not None:
            structural, models = selection_validation.saved_structure_errors(selection, require_bound=True)
            if structural or models:
                raise InputError("\n".join([*models, *structural]), next_action=_FIX_CONTENT)
        if reorder:
            try:
                derive_lane_order(selection)
            except (KeyError, ValueError) as error:
                raise InputError(str(error), next_action=_FIX_CONTENT) from error
        private_notes = _plan_file.private_notes_root()
        errors = check(
            args.selection_file,
            work_dir,
            private_notes,
            body_wis,
            selection=selection,
            validate_execution=not args.history and args.mark_integrated is None and args.handoff_observation is None,
            merged_wis=merged_wis,
            initial_assignment=args.generate,
        )
    except InputError as error:
        _next_action.report_failure(error.reason, next_action=error.next_action)
        return 2
    if errors:
        actions = list(dict.fromkeys(error.next_action for error in errors))
        _next_action.report_failure(
            "\n".join(error.reason for error in errors),
            preview_reason=f"選定に修正が必要な診断が{len(errors)}件ある",
            next_action="。".join([*actions, _NEXT_RERUN]),
        )
        return 1
    if args.output is not None:
        try:
            if args.merge is not None and not inline_merge and args.output.resolve() == args.merge.resolve():
                raise OSError("追加YAMLを保存先に指定できない")
            with contextlib.ExitStack() as locks:
                if transfer_source is not None:
                    assert args.transfer_wi is not None and args.to_lane is not None
                    _lock_transfer(locks, args.output, args.transfer_wi, transfer_source, args.to_lane)
                _save_selection(
                    args.output,
                    original_output,
                    selection,
                    observation_lanes=observation_lanes,
                )
        except (OSError, ValueError) as error:
            _next_action.report_failure(str(error), next_action="保存先を確認して同じ統合操作を再実行する")
            return 2
        print(f"統合結果: {args.output.resolve()}")
        if deferral_check is not None:
            check_selection_unassigned.warn_older_deferrals(work_dir, *deferral_check)
    # 目標の設定は先行する`check`の呼び出しで検証済みのため、ここでは読込の失敗が起きない。
    if not args.history and args.mark_integrated is None and _selection.LANE_ORDER_KEY not in selection:
        for warning in process_estimate_warnings(
            selection,
            typing.cast(list[dict[str, object]], _selection.lane_costs(selection)),
            load_target_seconds(work_dir),
        ):
            print(f"警告: {warning}", file=sys.stderr)
    if inline_merge:
        decisions = _selection.decisions(selection) or []
        print(f"WI総数: {len(decisions)}")
        print("追加WI: " + "、".join(sorted(merged_wis)))
    else:
        target_seconds = None if _selection.LANE_ORDER_KEY in selection else load_target_seconds(work_dir)
        print("\n".join(summary_lines(selection, body_wis, target_seconds, history=args.history)))
    if candidate_count is not None:
        print(f"対象候補: N={candidate_count}、上限B={_selection.lane_bound(candidate_count)}")
    elif args.merge is not None:
        added_count = len(selection_contract.unfinished_assignment(selection))
        print(f"追加後の上限: N={added_count}、上限B={_selection.lane_bound(added_count)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())


__all__ = [
    "_NEXT_CORRECTION",
    "_NEXT_RESUME_PLAN",
    "_NEXT_SOURCE_MISMATCH",
    "load_selection",
]
