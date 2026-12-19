import argparse
import json
import os
from typing import Any

from check_rejection import Check


def linux_attempt_succeeded(needs: dict[str, Any], attempt: str) -> bool:
    return bool(
        attempt
        and {"common-ci-owner", "test-linux-upgrade", "test-linux-install"} == needs.keys()
        and all(
            (needs[job].get("outputs") or {}).get("attempt") == attempt for job in ("test-linux-upgrade", "test-linux-install")
        )
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="共通CIの依存jobの結果を判定する")
    parser.add_argument("--linux", action="store_true", help="Linuxの実処理が両方とも同じattemptで成功したことも確認する")
    args = parser.parse_args()
    if os.environ["OWNS"] == "false":
        print(os.environ["OWNER_REASON"])
        return 0
    needs = json.loads(os.environ["NEEDS"])
    if os.environ["OWNS"] != "true" or not needs or any(job.get("result") != "success" for job in needs.values()):
        print("::error::必須checkの依存jobが未成功です。依存jobのログを確認し、修正後に再実行してください。")
        print(Check.MISTAKE)
        return 1
    if args.linux and not linux_attempt_succeeded(needs, os.environ.get("GITHUB_RUN_ATTEMPT", "")):
        print("::error::同じ試行でのLinux更新と新規導入の成功を確認できません。修正後は全jobを実行してください。")
        print(Check.MISTAKE)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
