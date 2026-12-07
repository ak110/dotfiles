# Alpine.jsの仕様と例

Alpine.js v3系の[公式資料](https://alpinejs.dev/start-here)。
標準ビルドはテンプレート式の評価に`eval`相当の仕組みを使い、CSPビルドは安全な部分集合だけを解釈する。
CSPビルドでは`$el.insertAdjacentHTML()`を利用できない。
