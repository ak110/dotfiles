# Alpine.js

本書はAlpine.jsを使うかを選ぶ時と、それを使うコードを書く・直す時に、Alpine.jsに固有の誤りを避けて正しく保守しやすい成果物にするための基準と、その仕様と例を持つ。

## 適用範囲の判断

- Alpine.jsは既存のHTMLへの軽い振る舞いの追加に向く。
  画面遷移や大きな状態管理が難しくなるときはVueやReactなどと比べる。

## x-dataとAlpine.data()の使い分け

- `x-data`は機能の境界で分け、1つのコンポーネントで完結する状態を持たせる。
- 同じロジックや条件を再利用する場合、または条件が複雑な場合は`Alpine.data()`へ処理を移す。
- 複数のコンポーネントで状態を共有する場合は、「状態の共有」で置き場所を選ぶ。

## x-ifとx-showの使い分け

- 表示の切り替えだけなら`x-show`、DOMの生成と破棄を制御するときは`x-if`を使い、`x-if`は`<template>`に付ける。

## x-forとkeyの指定

- `x-for`は`<template>`に付け、その直下にルート要素を1つだけ置く。
- 並び替え、挿入、削除が起こりうるループでは、`:key`にIDなどの一意な値を指定する（ないとDOMが再利用され、入力値やイベントリスナーの対応がずれる）。

## CSP対応とセキュリティ

- CSPで`unsafe-eval`を許可できない環境では`@alpinejs/csp`のビルドを使う。
  `nonce`による`strict-dynamic`だけを許し`unsafe-eval`を許さないCSPでも、標準ビルドは動かない。
- CSPビルドはJavaScript式の安全な部分集合だけを解釈するため、複雑なインライン式は`Alpine.data()`の関数やgetterへ移す。
- 信頼できないデータを`x-html`や`$el.insertAdjacentHTML()`へ渡さず、テキストは`x-text`か補間で描画する。
  HTMLを挿入する場合は、ビルドや挿入方法にかかわらず、サニタイズ済みの文字列だけを使う。
- `@alpinejs/csp` 3.17.6では`x-html`を使えず、`x-init`のインライン式から`$el.insertAdjacentHTML()`を呼ぶ書き方も使えない。
  CSPビルドでHTMLの挿入を前提にせず、別の版や呼び出し方の可否は対象の実装か動作で確かめる。

## 初期化のタイミングとFOUC対策

- scriptに`defer`を付け、プラグイン、コンポーネントのデータ、ストアの登録は、初期化の前に発火する`alpine:init`の中で行う。
- 初期化前のDOMが表示される現象（FOUC）は`x-cloak`で防ぎ、CSSに`[x-cloak] { display: none !important; }`を定義する。

## 状態の共有

- 状態と更新のメソッドは、共有するコンポーネントを含む最も狭い範囲に置く。
  共通の親では管理できない共有状態には`Alpine.store`を候補とする。

## 仕様と例

Alpine.js v3系の[公式資料](https://alpinejs.dev/start-here)。
標準ビルドはテンプレート式の評価に`eval`相当の仕組みを使い、CSPビルドは安全な部分集合だけを解釈する。
`@alpinejs/csp` 3.17.6で使えない書き方は、[同版の公式CSP資料「HTML Injection」](https://github.com/alpinejs/alpine/blob/5e024b4aa33a39cbbc3cafbf5d52cf2e3be2d040/packages/docs/src/en/advanced/csp.md#html-injection)を参照する。
