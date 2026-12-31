import argparse
import json
import math
import pathlib
import re
import time

from agent_toolkit._atk import outcome
from agent_toolkit._common import wait_schedule

_POLL_SECONDS = 1.0
_TAIL_BYTES = 4096
_EXIT_LINE = re.compile(r"\[(?:exited with code (?P<code>-?\d+)|killed)\]")


def build_parser(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "output_files",
        nargs="*",
        type=pathlib.Path,
        metavar="OUTPUT_FILE",
        help="起動の結果が示したバックグラウンド実行の出力ファイルの絶対パス。反復可。省略時は期限だけで返る。",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        metavar="SECONDS",
        help="待機上限（秒）。省略時と`atk agents wait`の待機上限より長い指定は、その上限に収める。",
    )
    parser.set_defaults(subparser=parser)


def _ending(path: pathlib.Path) -> dict[str, object] | None:
    try:
        with path.open("rb") as stream:
            stream.seek(0, 2)
            stream.seek(max(0, stream.tell() - _TAIL_BYTES))
            tail = stream.read().decode("utf-8", errors="replace")
    except OSError:
        return None
    lines = [line for line in tail.splitlines() if line.strip()]
    if not lines or (match := _EXIT_LINE.fullmatch(lines[-1].strip())) is None:
        return None
    # 上限の時間か停止の操作で止められた処理には、終了コードがない。 pyfltr: allow-comment(外部制約)
    return {"exit_code": None, "killed": True} if match["code"] is None else {"exit_code": int(match["code"])}


def dispatch(args: argparse.Namespace) -> int:
    if args.timeout is not None and (not math.isfinite(args.timeout) or args.timeout < 0):
        args.subparser.error("--timeoutには有限の0以上の秒数を指定してください。")
    for path in args.output_files:
        if not path.is_absolute() or not path.is_file():
            args.subparser.error(f"出力ファイルには実在するファイルの絶対パスを指定してください: {path}")
    limit = wait_schedule.get_cli_wait_timeout("main")
    deadline = time.monotonic() + (limit if args.timeout is None else min(args.timeout, limit))
    while True:
        for path in args.output_files:
            ending = _ending(path)
            if ending is not None:
                print(json.dumps({"output_file": str(path), **ending}, ensure_ascii=False))
                return 0
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            outcome.report_failure(
                "待機時間が終了した（指定した出力ファイルは未終了）",
                next_action="対象が未終了で期日の義務も無ければ、同じコマンドを再発行する",
            )
            return 3
        time.sleep(min(_POLL_SECONDS, remaining))
