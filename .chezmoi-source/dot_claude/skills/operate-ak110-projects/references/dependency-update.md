# 一括依存更新の実装とバージョン指定

一括更新の実体は `Makefile` の `update`、 `Makefile` を持たないプロジェクトでは `mise.toml` の `[tasks.update]` にある。
Cargoの演算子を省いたバージョン指定はキャレット要件として扱われ、上限が暗黙に存在する。
