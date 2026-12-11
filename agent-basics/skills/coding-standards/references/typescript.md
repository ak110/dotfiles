# TypeScript

本書は、TypeScriptのコードとテストを書く・直す時に、型の境界での検証、値がない状態の表し方、待たない`Promise`、テストのタイマーとモックの扱いを誤らないための基準と、その仕様と例を持つ。

Biomeやtypescript-eslintなどの検査が導入済みなら、その診断に従う。

## TypeScriptの言語スタイル

- 識別子、拡張子、検索キーなど機械向けの大小文字変換には`toLowerCase()`・`toUpperCase()`を使う。
  `toLocaleLowerCase()`・`toLocaleUpperCase()`は人が読む自然言語に限る。
- `any`を使わず、型の分からない値は`unknown`で受けて境界で検証して型を付ける（例: `SettingsSchema.parse(value)`）。
- 内部で値がない状態は`undefined`に統一する。
  外部APIが返す`null`は内部へ取り込むときに`?? undefined`で変換する。
  JSONやDBへの保存など、`null`と未設定を区別する境界へ渡す値は`null`のまま保つ。
- 型注釈はexportする公開境界と推論で型が読み取れない箇所に限り、他は推論に任せる。
- 名前の衝突はnamespace import（`import * as X`）かexport側の名前で避け、importの別名は他に手段がないときだけ使う。
- 型だけを参照するときは`import type`を使う。
- オブジェクトのプロパティはドット記法で参照し、値の出どころを明示する。
  Svelteの`$props()`の分割代入による宣言は例外とする（`agent-basics:coding-standards/references/svelte.md`）。
- 配列の変換と抽出はfor文より`map`、`filter`、`flatMap`を使い、`filter`には型ガードを付けて後続の推論を保つ。
  順に`await`するループなど、for文でしか書けない処理は例外とする。

## 非同期処理

- 戻り値の`Promise`を意図して待たないときは`void func()`と書き、`await`の書き忘れと区別する（typescript-eslintの`no-floating-promises`）。
  例外を外へ伝えない設計では、あわせて`.catch(...)`を付ける。

## テストコード（vitest）

- テストフレームワークは既存のものに合わせ、新しく選ぶときは`vitest`とする。
- `vi.mock()`はファイルの先頭へ巻き上げられるため、実行時の変数を参照できない。
- 時間の経過に依存するテストはfake timersなどで結果を一意にし、使ったタイマーとモックはテストの後で戻す。

## 仕様と例

実行時に値を検証する境界の例は`SettingsSchema.parse(value)`。
`vi.mock()`はファイルの先頭へ巻き上げられ、実行時の変数を参照できない。
