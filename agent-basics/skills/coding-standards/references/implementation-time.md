# 実装の共通基準の仕様と例

プロジェクトに個別のツール指定がない場合に選ぶ言語別の標準ツール対応表を示す。

## 言語横断のツールと構文

| 言語 | 依存管理・ビルド | lint・format・補助ツール |
| --- | --- | --- |
| Python | `uv` | `pyfltr`、`pytilpack` |
| TypeScript | `pnpm`（単発のツール実行は`pnpx`） | `Biome`（Biome未対応ルールが必要な場面に限りESLint・Prettierを併用） |
| Rust | `cargo` | `cargo clippy -D warnings`、`cargo fmt` |
| C# | `dotnet` CLI | `dotnet format`、Roslynアナライザー、`Microsoft.CodeAnalysis.NetAnalyzers` |
| Bash | 該当なし | `shellcheck`、`shfmt` |
| PowerShell | 該当なし | PSScriptAnalyzer |
