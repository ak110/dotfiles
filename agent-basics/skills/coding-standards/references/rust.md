# Rust

本書は、Rustのコードとテストを書く・直す時に、エラーの型の選び方と、単体テスト・統合テストの置き方を誤らないための基準と、その仕様と例を持つ。

## Rustの言語スタイル

- エラーの型は呼び出し側が判別する契約から選ぶ。
  ライブラリの型定義には`thiserror`、アプリケーションのエラー報告には`anyhow`を候補とする。
- `unwrap()`と`expect()`はテストと失敗しないことが自明な箇所に限る。
  テスト専用コードには本番コード向けの`unwrap()`と`expect()`の制限を適用しないが、試験の妥当性は検収する。
- `unsafe`は安全な代替がないときだけ範囲を最小にして使い、安全性の根拠を`// SAFETY:`コメントに書く。
  - 所有権の移動と生ポインタの受け渡しを伴わないWin32・COMの単純な呼び出し（`SendMessageW`、`OpenClipboard`など）では公式資料どおりの引数が根拠になるため、コメントを省いてよい。
  - 生ポインタの読み書き、`ptr::read_unaligned`、`from_raw_parts`・`transmute`などのキャスト、`memmap2::Mmap::map`のようにライフタイム管理の外の前提を要する操作には必ず書く。
    `libloading`経由の呼び出し、手で実装した`Send`・`Sync`、COMオブジェクトの非自明な所有権の移動も同じである。
- 非同期処理では既存の実行環境を使い、新規選定で必要なら`tokio`などを比べる。
  `block_on`は`main`など実行の境界だけで使う。
- 信頼できない外部入力は、`serde`などで境界に必要な形を確かめてから後続へ渡す。
- セキュリティ用途の乱数はOSの乱数源から作る（rand 0.10以降は[`rand::rngs::SysRng`](https://docs.rs/rand/0.10.4/rand/rngs/struct.SysRng.html)、0.9は`rand::rngs::OsRng`）。
- MSRVは`Cargo.toml`の`rust-version`に書く。

## テストコード

### 単体テスト

`#[repr(C)]`の構造体のABI契約（サイズ、フィールドのオフセット）はコンパイル時に検証する（努力目標。`inline const`はRust 1.79以降）。

### 統合テスト

既存の試験基盤で必要な検証ができるなら再利用する。
別の手段が必要なら、表駆動には`rstest`、性質の検証には`proptest`、ベンチマークには`criterion`などを比べる。

## 仕様と例

OSの乱数源のAPIはrand 0.10以降が[`rand::rngs::SysRng`](https://docs.rs/rand/0.10.4/rand/rngs/struct.SysRng.html)、0.9が`rand::rngs::OsRng`。
`inline const`はRust 1.79以降。
