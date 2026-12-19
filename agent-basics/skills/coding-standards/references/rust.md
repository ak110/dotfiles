# Rust

Rustのコードとテストでパニック・未定義動作・非同期ランタイム閉塞を防ぐ基準を示す。

## Rustの言語スタイル

- エラー型は呼出側の判別契約に合わせ（ライブラリは`thiserror`、アプリ報告は`anyhow`を候補とし）、MSRVは`Cargo.toml`の`rust-version`に明記する。
- 本番コードでのパニック終了を防ぐため、`unwrap()`と`expect()`はテストコードと失敗しないことが自明な箇所に限定し、失敗しうる処理は`Result`・`Option`で扱う。
- `unsafe`は未定義動作を防ぐため安全な代替がない最小範囲に限定し、`// SAFETY:`コメントへ安全性の根拠を書く。
  生ポインタ操作・`read_unaligned`・`from_raw_parts`・`transmute`・`Mmap::map`・`libloading`・手動`Send`/`Sync`・非自明なCOM所有権移動では必須とする。
  所有権移動や生ポインタを伴わない単純なWin32・COM呼び出しは公式引数仕様を根拠に省いてよい。
- 非同期処理は既存ランタイム（新規は`tokio`等）を使い、ワーカースレッド閉塞を防ぐため`block_on`は`main`等の実行境界だけで使う。
- 信頼できない外部入力は`serde`等で境界検証し、セキュリティ乱数はOS乱数源（rand 0.10以降は[`rand::rngs::SysRng`](https://docs.rs/rand/0.10.4/rand/rngs/struct.SysRng.html)、0.9は`OsRng`）を使う。

## テストコード

- `#[repr(C)]`構造体のABI契約（サイズ・オフセット）は可能な範囲でコンパイル時に検証し（`inline const`はRust 1.79以降）、統合テストは既存基盤を再利用しつつ必要に応じて`rstest`・`proptest`・`criterion`を比べる。
