import json
import os

from check_rejection import Check


def main() -> int:
    needs = {name: job.get("result") for name, job in json.loads(os.environ["NEEDS"]).items()}
    # 選ばなかった検査だけは飛ばしてよい。選んだ検査の`skipped`は、前のジョブの失敗か条件の誤りである。
    # pyfltr: allow-comment(判断の理由)
    # `candidate-scope`は、必須チェックを出さない統合候補だけで動く。 pyfltr: allow-comment(連動先)
    unselected = {"candidate-scope"} | {
        name
        for name, selected in {
            "rust-lint": os.environ["RUST"] != "false",
            "browser-e2e-shards": os.environ["BROWSER"] != "false",
            "interleaving": bool(os.environ["INTERLEAVINGS"]),
        }.items()
        if not selected
    }
    print(f"{os.environ['SCOPE_REASON']} 省いた検査: {'、'.join(sorted(unselected)) or 'なし'}")
    failed = {
        name: result
        for name, result in needs.items()
        if result != "success" and not (result == "skipped" and name in unselected)
    }
    if failed or not needs:
        detail = "、".join(f"{name}={result}" for name, result in failed.items()) or "依存ジョブがない"
        print(
            f"::error::必須チェックの依存ジョブが未成功です（{detail}）。依存ジョブのログを確認し、修正後に再実行してください。"
        )
        print(Check.MISTAKE)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
