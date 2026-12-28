from __future__ import annotations

import argparse
import json
import pathlib
import subprocess
import sys
from collections.abc import Sequence

from agent_toolkit._atk import lane_publication, lane_records, publication_mark
from agent_toolkit._atk.outcome import report_failure
from agent_toolkit._common.next_action import ActionableError, for_error
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import command as git_command
from agent_toolkit._git import remote as git_remote

_ERRORS = (OSError, ValueError, subprocess.SubprocessError)
_RERUN = "同じ引数で再実行する（公開先に候補が入っていれば、送らずに終わる）"


def _published_head(work: pathlib.Path, ref: str, candidate: str) -> str | None:
    head = git_remote.remote_ref_head(work, "origin", ref, timeout=lane_records.TIMEOUT)
    if head is None or head == candidate:
        return head
    if git_command.run(["cat-file", "-e", f"{head}^{{commit}}"], work, capture_output=True, check=False).returncode:
        lane_records.git(work, "fetch", "--no-tags", "--no-write-fetch-head", "origin", ref)
    return head if lane_records.is_ancestor(work, candidate, head) else None


def _require_verified(paths: Sequence[pathlib.Path], candidate: str) -> None:
    expected = {
        **{"git_head": candidate, "git_status": [], "child_exit_code": 0, "wrapper_exit_code": 0},
        **{"timed_out": False, "signal": None, "failure": None},
    }
    for path in paths:
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(record, dict):
                raise ValueError("JSONのオブジェクトではない")
            problem = "、".join(
                f"{key}は{record.get(key, 'なし')}（要る値: {value}）"
                for key, value in expected.items()
                if key not in record or record[key] != value
            )
        except (OSError, ValueError) as error:
            problem = str(error)
        if problem:
            raise ActionableError(
                Check.DATA.explain(f"候補{candidate}の検証の合格を、記録{path}で確かめられない: {problem}"),
                next_action="候補をチェックアウトした未コミットの変更のない作業ツリーで"
                "`atk run-script verify-command -- <プロジェクトの検証コマンド>`を実行し、"
                "合格した結果の`record_path`を--verificationへ渡す",
            )


def _push(work: pathlib.Path, ref: str, expected: str, candidate: str) -> str:
    target = [f"--force-with-lease={ref}:{expected}", "origin", f"{candidate}:{ref}"]

    def run(*options: str) -> tuple[int, str]:
        result = git_command.run(
            ["push", "--no-follow-tags", "--porcelain", *options, *target], work, capture_output=True, text=True, check=False
        )
        output = f"{result.stdout.strip()}\n{result.stderr.strip()}"
        return result.returncode, f"git push{' --dry-run' if options else ''}が終了{result.returncode}: {output}"

    code, output = run("--dry-run")
    if code:
        raise ValueError(output)
    _, output = run()
    # 応答を失っても届いている場合があるので、合否はプッシュの終了コードでなく公開先の先端で決める。
    # pyfltr: allow-comment(判断の理由)
    if (head := _published_head(work, ref, candidate)) is None:
        raise ValueError(output)
    return head


def _publish(args: argparse.Namespace) -> int:
    ref = f"refs/heads/{args.destination or args.branch}"
    target = {"repository": args.repository, "ref": ref, "base": args.base, "candidate": args.candidate}
    try:
        work: pathlib.Path = args.work_dir.resolve(strict=True)
        publication_mark.begin(work)
        lane_publication._check_origin(work, args.repository, args.branch)
        head = _published_head(work, ref, args.candidate) if lane_publication._OID.fullmatch(args.candidate) else None
    except _ERRORS as error:
        report_failure(f"公開を始められない: {error}", next_action=for_error(error, hint=f"直した後は、{_RERUN}"))
        return 1
    if head is not None:
        print(json.dumps({**target, "published_head": head, "sent": False}, ensure_ascii=False))
        return 0
    try:
        _require_verified(args.verification, args.candidate)
        checked = lane_publication.check(args)
    except _ERRORS as error:
        lane_publication.report_check_failure(error)
        return 1
    try:
        head = _push(work, ref, "" if args.destination_absent else args.base, args.candidate)
    except _ERRORS as error:
        report_failure(
            f"候補の送信を確かめられない: {error}",
            next_action=f"診断を解消し、{_RERUN}。公開先が進んでいたら、公開先を取り込んだ候補を検収し直して公開する",
        )
        return 1
    print(json.dumps({**checked, "published_head": head, "sent": True}, ensure_ascii=False))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="atk run-script publish-candidate",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description="候補の検証の合格と、公開範囲のWIが全て処置を終えていることを確かめ、指定した完全OIDだけを公開先へプッシュする。\n"
        "公開先の先端が--baseから動いていれば送らない。CIの待機とレーンの回収は行わない。\n"
        "終了0は公開先が候補を含むこと、1はそれを確かめられないことを示す。\n"
        "結果のJSONの`sent`は、この実行で送った時にtrue、既に入っていた時にfalseになる。",
        epilog="実行例（取得済みのorigin/<branch>から、統合先と同じブランチへ送る）:\n"
        "  atk run-script publish-candidate -- --work-dir <作業ツリー> --repository <ホスト/所有者/名前> --branch <branch> "
        "--base <origin/<branch>の完全OID> --candidate <公開する完全OID> --verification <検証の記録>",
    )
    lane_publication.add_arguments(parser)
    parser.add_argument(
        "--verification",
        type=pathlib.Path,
        metavar="PATH",
        action="append",
        required=True,
        help="候補で実行した`atk run-script verify-command`の結果の`record_path`（複数指定可。全てが候補の合格を示す時だけ送る）",
    )
    args = lane_publication.parse_arguments(parser, argv)
    try:
        return _publish(args)
    finally:
        publication_mark.end()


if __name__ == "__main__":
    sys.exit(main())
