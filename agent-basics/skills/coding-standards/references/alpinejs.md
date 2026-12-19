# Alpine.js

Alpine.jsの選定と実装でDOMずれ・CSP違反・XSS・FOUCを防ぐ基準を示す（[公式資料](https://alpinejs.dev/start-here)）。

## 適用範囲と状態管理

- 既存HTMLへの軽量な振る舞い追加に使い、画面遷移や大規模状態管理が複雑化する場面ではVueやReact等と比べる。
- 単一コンポーネントの状態は機能境界ごとの`x-data`、再利用や複雑な条件は`Alpine.data()`、共有状態は最小の共通親（親で持てない場合のみ`Alpine.store`）に置く。

## ディレクティブと初期化

- 表示切替のみなら`x-show`、DOM生成・破棄の制御なら`<template>`上の`x-if`を使う。
- `x-for`は単一ルート要素を持つ`<template>`に付け、並び替え・加減が起きるループではDOM再利用による入力値ずれを防ぐため一意な`:key`を指定する。
- scriptに`defer`を付けて登録処理は`alpine:init`内で行い、初期化前のちらつき（FOUC）は`x-cloak`と`[x-cloak] { display: none !important; }`で防ぐ。

## CSP対応とセキュリティ

- `unsafe-eval`を許可できないCSP環境では標準ビルドが動作しないため`@alpinejs/csp`を使い、複雑な式は`Alpine.data()`のメソッドやgetterへ移す。
- XSSを防ぐため信頼できないデータは`x-text`で描画して`x-html`や`insertAdjacentHTML()`へ渡さず、HTML挿入が不可欠な場面はサニタイズ済み文字列に限定する。
  `@alpinejs/csp` 3.17.6では`x-html`とインライン`insertAdjacentHTML()`が使えないため、[公式CSP資料](https://github.com/alpinejs/alpine/blob/5e024b4aa33a39cbbc3cafbf5d52cf2e3be2d040/packages/docs/src/en/advanced/csp.md#html-injection)と実機動作を確かめる。
