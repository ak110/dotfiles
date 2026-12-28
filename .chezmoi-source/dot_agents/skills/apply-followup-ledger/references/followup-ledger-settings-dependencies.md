# 追従一覧：依存と開発ツール

## Pythonの長い文字列とコメントの幅だけでコミットを止めない

- 項目ID: ruff-ignore-line-too-long
- 実施日: 2026年12月
- 内容: Ruffの`E501`（1行の幅の超過）をチェックの対象から外し、コードの折り返しは`ruff format`の`line-length`に任せる
- 理由: 整形で折り返せない文字列とコメントだけでコミットが止まり、文を割るか言い換えるだけの直しが繰り返される
- 当てはまる条件: Pythonコードを`ruff format`で整形し、Ruffの規則選択に`E501`が含まれる
- 適用方法: `[tool.ruff.lint]`の`ignore`へ`E501`を足し、`E501`だけのために付けた`noqa`の印を消す
- 参照先: `github.com/ak110/dotfiles`の`pyproject.toml`
- 適用済みの見分け方: 幅を超える文字列だけの行が`ruff check`を通り、幅を超えるコードが`ruff format`で折り返される
