from __future__ import annotations

import argparse
import dataclasses
import json
import pathlib
import sqlite3
import typing

from agent_toolkit._atk import (
    help_text,
    lane_batch,
    lane_integration,
    lane_integration_input,
    lane_judgment,
    lane_merge_queue,
    lane_push,
    lane_records,
    lane_result,
    lane_treatments,
    outcome,
    verification_records,
)
from agent_toolkit._atk.lane_integration_steps import EMPTY_RANGE_KEY, integration_records, verification_summary
from agent_toolkit._common import diagnostic_redaction, state_paths
from agent_toolkit._common.next_action import ActionableError, for_error
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import remote as git_remote
lazy from agent_toolkit._atk import publisher_gate
lazy from agent_toolkit._atk.loop import lane_review_rounds

_TARGET_ADVANCE_LIMIT = 5

_CONTINUED_KEY = "continued"


def build_parser(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--lane", help="レーンの割当識別子か表示番号（lane-NN）。レーンの作業ツリーの中では要らない。", metavar="LANE"
    )
    parser.add_argument(
        "--repo", type=pathlib.Path, help="統合先worktreeの絶対パス。同じ--laneが複数のリポジトリにある時だけ指定する。"
    )
    for option, dest, metavar, text in (
        (
            "--adopt",
            "adopt",
            "WI[=COMMIT]",
            "WI:の行を持つコミットがないWI（調査だけのWI、ほかのコミットで済んだWI）か、途中成果の残りを終えたWIを採用する。",
        ),
        ("--reject", "reject", "WI=REASON", "不採用にするWIと理由。"),
        (
            "--return",
            "return_wi",
            "WI[=UPSTREAM]",
            "差し戻すWI。上流のWI（コンマ区切り）を渡すと、それを待つ依存を付けてから戻す。",
        ),
        (
            "--continue",
            "continue_wi",
            "WI",
            "処理中のまま同じレーンで続けるWI。ブランチで渡す時はコミットのないWIだけ。",
        ),
        ("--leave", "leave", "WI", "手放して`inbox`へ戻すWI。"),
        ("--note", "note", "WI=TEXT", "採用のメモ。採用に決まるWIなら--adoptなしで付けられる。省くと定型の文を記録する。"),
        ("--note-file", "note_file", "WI=PATH", "採用のメモか不採用の理由を書いたファイル。"),
    ):
        parser.add_argument(option, dest=dest, action="append", metavar=metavar, help=f"{text}反復できる。")
    parser.add_argument(
        "--answer-dispositions",
        metavar="JSON",
        help=(
            "回答済みのUWIを--adoptか--rejectで閉じる時に、ファイル名ごとに反映先（artifact。AWI名だけでは断り、反映箇所と判断も1行で書く）か保存対象外の理由（reason）と、"
            "読んだ最後のユーザーの投稿のID（post）を指定する。足りなければ、何も変える前に投稿と再実行の形を示す。"
        ),
    )
    parser.add_argument(
        "--reviewed-head",
        metavar="OID",
        help=f"検証とレビューを確かめた今の先端。実行レビューの結果と先端の差で止まった時だけ渡す。"
        f"{help_text.REVIEWED_HEAD_RULE}",
    )
    parser.add_argument(
        "--result",
        type=pathlib.Path,
        metavar="PATH",
        help="ブランチで渡す時にWIへ書く、実装・検証・レビューの結果のファイル。省くとコミットの件名を書く。",
    )
    parser.add_argument(
        "--check-only",
        action="store_true",
        help="何も変えずに、渡し方（route）、WIごとの扱い、渡せるかを確かめる（稼働中の担当は、本実行だけが確かめる）。",
    )
    parser.add_argument(
        "--push",
        action="store_true",
        help="ブランチをプッシュして渡す。GitLabのマージトレインなど、プロジェクトの手順書が自前の取り込みを定める時に付ける。",
    )
    parser.add_argument(
        "--together",
        metavar="REASON",
        help=f"マージキューへ渡すブランチに、互いに関係のないWIを{lane_batch.LIMIT + 1}件以上載せる理由。WIにも残る。",
    )
    parser.add_argument(
        "--run-verification",
        nargs="?",
        const="",
        metavar="COMMAND",
        help=(
            "統合時の検証（[tool.agent-toolkit.lane-integration]の設定）をこのコマンドの中で実行する。"
            "設定のないプロジェクトでは、実行するコマンドを1つの引数で渡す。ブランチで渡す時は使えない。"
        ),
    )
    parser.add_argument(
        "--verification-record",
        action="append",
        type=pathlib.Path,
        default=[],
        metavar="PATH",
        help=(
            "レーンで合格した`atk run-script verify-command`の`record_path`。"
            "取り込んだ先端と同じコミットの合格なら結果の`verification_records`に残り、公開担当が再検証を省ける。反復できる。"
        ),
    )
    parser.add_argument(
        "--writer-session",
        action="append",
        default=None,
        metavar="ID",
        help="レーンの作業ツリーへ書き込む稼働中の担当のうち、渡すことに合意した会話のID。反復できる。",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help=(
            "コマンドの誤判定の時に、レビュー後の差、WI: の行の不足、稼働中の担当の検査を警告にして続ける。"
            "未コミットの変更、統合先の前進、ほかのセッションの所有、リポジトリの検証の失敗は外れない。"
        ),
    )
    parser.add_argument("--reason", metavar="TEXT", default=None, help="--forceを使う理由。")
    parser.set_defaults(session_id=None)


def registration(lane: str | None, repo: pathlib.Path | None) -> pathlib.Path:
    if lane is not None:
        return lane_records.find_lane(lane, repo.resolve() if repo else None)
    here = pathlib.Path.cwd().resolve()
    found = [
        pathlib.Path(row["record_path"])
        for row in lane_records.list_resources()["records"]
        if not lane_records.recovered(row["record"])
        and isinstance(worktree := row["record"].get("worktree"), str)
        and here.is_relative_to(pathlib.Path(worktree).resolve())
    ]
    if len(found) == 1:
        return found[0]
    raise ActionableError(
        Check.MISTAKE.explain(f"ここ（{here}）はレーンの作業ツリーではないため、対象のレーンが決まらない"),
        next_action="レーンの作業ツリーの中で実行するか、`atk lane submit --lane <名前>`で指定する"
        "（名前は`atk lane list --summary`が示す）",
    )


def _same_review(tree: pathlib.Path, reviewed: str, head: str, target: str) -> bool:
    if reviewed == head:
        return True
    try:
        base = lane_records.git(tree, "merge-base", target, head)
        merged = lane_records.git(tree, "merge-tree", "--write-tree", reviewed, base)
        return merged.splitlines()[0] == lane_records.git(tree, "rev-parse", f"{head}^{{tree}}")
    except ValueError:
        return False


def _automatic_merge(tree: pathlib.Path, commit: str) -> bool:
    parents = lane_records.git(tree, "rev-list", "--parents", "-n1", commit).split()[1:]
    if len(parents) != 2:
        return False
    try:
        merged = lane_records.git(tree, "merge-tree", "--write-tree", *parents)
    except ValueError:
        return False
    return merged == lane_records.git(tree, "rev-parse", f"{commit}^{{tree}}")


def _unreviewed(tree: pathlib.Path, reviewed: typing.Iterable[str], head: str, target: str) -> list[str]:
    """WIごとに別の作業ツリーでレビューを受けて合流したレーンを、合流のたびに止めないために使う。
    pyfltr: allow-comment(判断の理由)
    """
    covered = []
    for commit in reviewed:
        try:
            if lane_records.is_ancestor(tree, commit, head):
                covered.append(commit)
        except ValueError:
            continue
    listed = lane_records.git(tree, "rev-list", head, f"^{target}", *(f"^{commit}" for commit in covered))
    return [commit for commit in listed.splitlines() if not _automatic_merge(tree, commit)]


def _check_review(record: dict[str, typing.Any], tree: pathlib.Path, head: str, target: str, given: str | None) -> str | None:
    if given is not None:
        try:
            reviewed = lane_records.git(tree, "rev-parse", "--verify", f"{given}^{{commit}}")
        except ValueError:
            return f"--reviewed-headのコミットが見つからない: {given}"
        heads, basis = [reviewed], "--reviewed-headに渡したコミット"
    else:
        started = record.get("lane_started_at")
        heads = lane_review_rounds.reviewed_heads(
            state_paths.state_dir(),
            record["lane"],
            tree,
            lane_integration_input.lane_started_at(started) if started is not None else None,
        )
        if not heads:
            return "レーンの実行レビューの結果から、レビューした先端を1つに決められない"
        basis = "実行レビューの対象"
    if _same_review(tree, heads[0], head, target) or not (unreviewed := _unreviewed(tree, heads, head, target)):
        return None
    try:
        if len(heads) > 1:
            stat = lane_records.git(
                tree,
                *("-c", "core.quotePath=false", "log", "--no-walk", "--remerge-diff", "--stat", "--format=%h %s"),
                *unreviewed,
            )
        else:
            stat = lane_records.git(tree, "-c", "core.quotePath=false", "diff", "--stat", heads[0], head)
    except ValueError as error:
        stat = str(error)
    return f"{basis}（{'、'.join(heads)}）の後に、レーンの変更が変わっている:\n{stat}"


def _pushes(args: argparse.Namespace, record: dict[str, typing.Any], tree: pathlib.Path) -> bool:
    if args.push or lane_merge_queue.settings(tree, f"refs/heads/{record['base_branch']}") is not None:
        return True
    repo = git_remote.resolve_repo_identifier(record["repo"])
    return repo is not None and not publisher_gate.can_publish(repo)


def _integrate(request: lane_integration.Request, callers: frozenset[str], head: str) -> dict[str, typing.Any]:
    for _ in range(_TARGET_ADVANCE_LIMIT):
        result = lane_integration.integrate(request, callers, head)
        if "target_advanced" not in result:
            break
        # 進んだ統合先の取り込みは、担当が確かめた先端に含まれない。 pyfltr: allow-comment(判断の理由)
        request = dataclasses.replace(request, confirmed=False)
        # 作業ツリーの先端は読み直さない。その間にほかの担当が足したコミットは、確かめていない。
        # pyfltr: allow-comment(判断の理由)
        head = result["new_head"]
    return result


def submit(
    args: argparse.Namespace, callers: frozenset[str], *, notify: typing.Callable[[str], object]
) -> dict[str, typing.Any]:
    if not args.force and args.reason is not None:
        raise ValueError(Check.MISTAKE.explain("--reasonは--forceと併せて指定する"))
    path = registration(args.lane, args.repo)
    # 仕上がりの記録を保存するまで、ほかの会話にレーンを回収させない。 pyfltr: allow-comment(判断の理由)
    operation = f"{lane_records.SUBMITTING}の事前の確認" if args.check_only else lane_records.SUBMITTING
    with lane_records.lane_locked(path, operation=operation):
        result = _submit(args, callers, path)
    # 知らせを受けた委譲元がこのレーンをすぐ操作しても断られないよう、排他を離してから送る。 pyfltr: allow-comment(判断の理由)
    if continued := result.pop(_CONTINUED_KEY, None):
        _notify_integrated(result["report"], continued, notify)
    return result


def _notify_integrated(report: str, continued: typing.Sequence[str], notify: typing.Callable[[str], object]) -> None:
    body = (
        f"取り込み完了\n報告: {report}\n"
        f"途中の取り込みである。{'、'.join(continued)}の残りを同じ担当が同じレーンで続けるため、このレーンは回収しない。"
    )
    try:
        notify(body)
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
        outcome.report_warning(
            f"取り込みは完了したが、委譲元へ知らせられなかった: {diagnostic_redaction.exception_excerpt(error)}",
            next_action=for_error(error, known="`atk agents notify`で、取り込み完了・`報告:`の行・続けるWIを委譲元へ伝える"),
        )


def _submit(args: argparse.Namespace, callers: frozenset[str], path: pathlib.Path) -> dict[str, typing.Any]:
    record = json.loads(path.read_text(encoding="utf-8"))
    tree = lane_records.require_worktree(record)
    head = lane_records.git(tree, "rev-parse", "HEAD")
    chosen, answers = lane_treatments.requested(args), lane_treatments.answers_of(args.answer_dispositions)
    text = args.result.read_text(encoding="utf-8") if args.result is not None else None
    request = lane_integration.Request(
        path,
        chosen,
        answers,
        check_only=args.check_only,
        writer_sessions=tuple(args.writer_session or ()),
        run_verification=args.run_verification,
        force=args.force,
        reason=(args.reason or "").strip() or None,
    )
    target = f"refs/heads/{record['base_branch']}"
    if lane_integration.in_progress(record, tree):
        result = lane_integration.integrate(request, callers, head)
        if lane_records.is_ancestor(tree, head, target):
            return _checked(result, None) if args.check_only else _integrated(path, record, result, args.verification_record)
        record = json.loads(path.read_text(encoding="utf-8"))
    pushes = _pushes(args, record, tree)
    if pushes and args.run_verification is not None:
        raise ActionableError(
            Check.MISTAKE.explain("ブランチで渡すリポジトリでは、--run-verificationの検証は実行されない"),
            next_action="要る検証をレーンの作業ツリーで先に実行し、`--run-verification`を外して再実行する",
        )
    base = lane_push.published_base(tree, record["base_branch"]) if pushes else target
    warnings: list[str] = []
    review = None if lane_records.is_ancestor(tree, head, base) else _check_review(record, tree, head, base, args.reviewed_head)
    # レビューを頼む前の事前の確認では、まだレビューがないことを理由に止めない。 pyfltr: allow-comment(判断の理由)
    if review is not None and not args.check_only:
        if not args.force:
            raise ActionableError(
                Check.MISTAKE.explain(review),
                next_action=(
                    f"変わった分の実行レビューを受けるか、次に当たると確かめたら`--reviewed-head {head}`を足して再実行する。"
                    f"{help_text.REVIEWED_HEAD_RULE}"
                ),
            )
        warnings.append(f"{review}（--forceにより続行した）")
    if pushes:
        handoff = lane_push.Request(
            path,
            base,
            chosen,
            answers,
            text,
            args.check_only,
            request.writer_sessions,
            args.force,
            warnings,
            (args.together or "").strip() or None,
        )
        pushed = lane_push.push(handoff, callers, head)
        output = _output(record, "submitted", pushed["head"], pushed.get("treatments", []), branch=pushed["merge_branch"])
        if args.check_only:
            output["route"] = lane_judgment.Route.BRANCH.value
            if "waiting" in pushed:
                output["waiting"] = pushed["waiting"]
            return _checked(output, review)
        output["report"] = report = _save(path, output)
        continued = lane_treatments.of(pushed.get("chosen", []), {"continue"})
        output["next_action"] = _next_action("取り込み待ち", report, continued)
        if continued:
            output["next_action"] += (
                "。コミットを渡す提出は、渡したブランチが統合先に入るまで断られる。"
                "コミットのないWIを終えるだけの提出（`--adopt`など）は、待たずに実行できる。"
                "ブランチがマージキューから戻されたら、先に`atk wi start-processing`で着手し直して直す"
            )
        return _warned(output, warnings, request)
    confirmed = args.reviewed_head is not None and head.startswith(args.reviewed_head)
    result = _integrate(dataclasses.replace(request, confirmed=confirmed), callers, head)
    if args.check_only:
        return _checked(result, review)
    if result["phase"] != "finalized":
        return result
    result["bypass_warnings"] = [*warnings, *result.get("bypass_warnings", [])]
    return _integrated(path, record, result, args.verification_record)


def _output(
    record: dict[str, typing.Any], phase: str, head: str, treatments: typing.Sequence[str], **values: typing.Any
) -> dict[str, typing.Any]:
    return {"lane_id": record["lane"], "phase": phase, "head": head, **values, "treatments": list(treatments)}


def _save(path: pathlib.Path, output: dict[str, typing.Any]) -> str:
    return str(lane_result.save(path, lane_result.LaneResult.model_validate(output)))


def _checked(output: dict[str, typing.Any], review: str | None) -> dict[str, typing.Any]:
    values = {"check_only": True, **{key: value for key, value in output.items() if key != "phase"}}
    return values | ({"review": review} if review is not None else {})


def _warned(output: dict[str, typing.Any], warnings: list[str], request: lane_integration.Request) -> dict[str, typing.Any]:
    return output | ({"bypass_warnings": warnings, "bypass_reason": request.reason} if warnings else {})


def _integrated(
    path: pathlib.Path,
    record: dict[str, typing.Any],
    state: dict[str, typing.Any],
    verified: typing.Sequence[pathlib.Path],
) -> dict[str, typing.Any]:
    head = state.get("new_head") or state["old_head"]
    described = [
        f"{row['name']}: {lane_treatments.LABELS[row['treatment']]}"
        + (f"（コミット {row['commit']}）" if "commit" in row else "")
        for row in state["input"]["wis"]
    ]
    output = _output(
        record, "integrated", head, described, branch=record["base_branch"], integrated_head=state["integrated_head"]
    )
    # 統合先を取り込んで先端が変わると、レーンで合格した記録は公開に使えない。 pyfltr: allow-comment(判断の理由)
    records = [
        str(record_path.resolve())
        for record_path in (*verified, *integration_records(state))
        if not verification_records.problem(record_path, state["integrated_head"])
    ]
    if records:
        output["verification_records"] = records
    output["report"] = report = _save(path, output)
    if lines := verification_summary(state):
        output = {"verification_summary": lines, **output}
    if EMPTY_RANGE_KEY in state:
        output[EMPTY_RANGE_KEY] = state[EMPTY_RANGE_KEY]
    if skipped := (state.get("results") or {}).get("verification-skipped"):
        output["verification_skipped"] = skipped["skipped"]
    if state.get("bypass_warnings"):
        output.update(bypass_warnings=state["bypass_warnings"], bypass_reason=state.get("bypass_reason"))
    continued = lane_treatments.of(state["input"]["wis"], {"continue"})
    output["next_action"] = _next_action("取り込み完了", report, continued)
    if continued:
        output[_CONTINUED_KEY] = continued
    return output


def _next_action(result: str, report: str, continued: typing.Sequence[str]) -> str:
    if continued:
        return f"{'、'.join(continued)}の残りを同じレーンで実装し、レビューの後にもう一度`atk lane submit`を実行する"
    return f"応答の最後に`{result}`と`報告: {report}`の2行を返して終える"
