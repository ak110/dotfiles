# TypeScript

TypeScriptのコードとテストで型安全の崩壊・未捕捉Promise・カルチャ依存バグを防ぐ基準を示す（Biomeやtypescript-eslint等の診断と併用する）。

## TypeScriptの言語スタイル

- 識別子・拡張子・検索キーなど機械向けの大小文字変換はカルチャ差を防ぐため`toLowerCase()`・`toUpperCase()`を使い、`toLocaleLowerCase()`・`toLocaleUpperCase()`は人間が読む自然言語に限定する。
- 型チェックを無効化する害を防ぐため`any`は使わず、未知の外部値は`unknown`で受けて境界で検証し型を付ける（例: `SettingsSchema.parse(value)`）。
- 内部の未設定値は`undefined`に統一して外部APIの`null`は取込時に`?? undefined`へ変換し、JSONやDBなど`null`と未設定を区別する外部境界へ渡す値だけ`null`を保つ。
- 型注釈はexportする公開境界と推論不能な箇所に限定して他は推論に任せ、型のみの参照は`import type`、名前衝突はnamespace import（`import * as X`）かexport側改名を優先する。
- プロパティは出所を明示するためドット記法で参照する（Svelteの`$props()`分割代入は例外、`agent-basics:coding-standards/references/svelte.md`）。
- 配列変換・抽出は型ガード付きの`map`・`filter`・`flatMap`を優先し、逐次`await`などfor文が必要な処理はfor文で書く。

## 非同期処理とテストコード（vitest）

- 戻り値の`Promise`を意図して待たない場面では`await`忘れと区別するため`void func()`（例外非伝播なら`.catch(...)`併用）で書く（`no-floating-promises`）。
- テストフレームワークは既存採用（新規は`vitest`）に合わせ、`vi.mock()`はファイル先頭へ巻き上げられて実行時変数を参照できない仕様を踏まえて書き、時間依存テストはfake timers等で決定的にして後始末でタイマーとモックを戻す。
