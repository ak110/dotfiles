import sys

import append_progress_log

_HELP = """処理対象WI一覧から、AWIごとの現在の実装commitを短縮OIDのJSON Linesで取得する。

位置引数はMarkdownであり、同じstemのJSONLは対応データの保存先である。
対象worktreeの絶対パスを必須の`--worktree`で指定する。
`--awi`は省略でき、省略時は一覧の関連WI全件（引き継ぎ記録では`--allowed-awi`全件）を取得する。
引き継ぎ記録では`--handoff`と、その記録の対象AWI全件の`--allowed-awi`も渡す。
取得は記録を変更せず、`--completed-step`と`--result`は不要である。
"""


def main(argv: list[str] | None = None) -> int:
    return append_progress_log.main(sys.argv[1:] if argv is None else argv, description=_HELP, retrieval=True)


if __name__ == "__main__":
    raise SystemExit(main())
