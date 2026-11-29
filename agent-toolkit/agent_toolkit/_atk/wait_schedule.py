import argparse
import json

from agent_toolkit._common import periodic_recheck as _periodic_recheck
from agent_toolkit._common import wait_schedule as _wait_schedule


def build_parser(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--prompt-only", action="store_true", help=argparse.SUPPRESS)


def dispatch(args: argparse.Namespace) -> int:
    if args.prompt_only:
        print(json.dumps(_periodic_recheck.PERIODIC_RECHECK_PROMPT, ensure_ascii=False))
        return 0
    schedule = _wait_schedule.get_schedule("main")
    print(json.dumps({"cron": schedule, "prompt": _periodic_recheck.PERIODIC_RECHECK_PROMPT}, ensure_ascii=False))
    return 0
