# Tailwind CSS

Tailwind CSS v4（[公式資料](https://tailwindcss.com/docs)）の設定とクラス指定でビルド欠落やスタイル二重管理を防ぐ基準を示す。

## セットアップ（v4のCSSファースト設定）

- エントリポイントCSSで`@import "tailwindcss";`（接頭辞は`prefix(tw)`）を使い、新規設定では`tailwind.config.js`を作らずCSSの`@theme`で指定する。
  パレット全置換は`--color-*: initial;`、ダークモード変更は`@custom-variant dark (&:where(.dark, .dark *));`、既存JS設定読込は`@config`を使う。

## ユーティリティ運用とクラス指定

- スタイルはユーティリティクラスで指定して反復UIはコンポーネントへまとめ、二重管理やビルド遅延を防ぐため`@apply`の多用を避ける（別バンドルの`<style>`等では`@reference`不要な`var(--color-blue-500)`等のCSS変数参照を選ぶ）。
- 繰り返す任意値（`w-[123px]`等）はトークン化し、詳細度競合はセレクターや読込順で解決して`!important`の常用を避け、クラス並び順はフォーマッター（`prettier-plugin-tailwindcss`等）に任せる。
- Tailwindはビルド時にソース文字列を静的に走査するため、CSS未生成の害を防ぐよう文字列結合でクラス名を組み立てず条件分岐や対応表でも`bg-red-600`のような完全なクラス名を書く。
