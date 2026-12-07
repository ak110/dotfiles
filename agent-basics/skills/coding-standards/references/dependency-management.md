# 依存管理の仕様と例

## 配布物のバージョン指定の検証

起動形の例: `uvx --exclude-newer "<配布する待機期間>" --from '<変更後のバージョン指定>' <コマンド> --version`。

`uvx`、`uv tool install`、`uv run --script`、`uv run --no-project --with`はプロジェクトの`[tool.uv]`・ロックファイルを用いず、ユーザー設定で解決する。

## 公開待機設定

設定名の例はuvの`exclude-newer`、pnpmの`minimum-release-age`、miseの`minimum_release_age`。
pnpm 12.22.0では`PNPM_CONFIG_<KEY>`が`pnpm-workspace.yaml`より優先され、`NPM_CONFIG_*`は読まれない。
