# Tailwind CSS

本書は、Tailwind CSSの設定とクラスを書く・直す時に、v4の設定、クラスの並び、動的に組み立てたクラス名の取りこぼしを誤らないための基準と、その仕様と例を持つ。

## セットアップと設定（v4のCSSファースト設定）

エントリポイントのCSSで`@import "tailwindcss";`を使う。
新規の設定では`tailwind.config.js`を作らず、CSSの`@theme`を選ぶ（努力目標）。
既存のJavaScript設定を読むときは互換用の`@config`を使う。
トークン追加・全置換、ダークモード条件、接頭辞の変更はCSSで指定する。

## ユーティリティファーストの運用原則

- スタイルはユーティリティクラスで指定し、繰り返すUIのパターンはコンポーネントにまとめ、`@apply`の多用でスタイルを二重に管理しない。
- CSS ModulesやVue・Svelteの`<style>`など別のバンドルで処理されるスタイルでは、`@apply`より`var(--color-blue-500)`のようなCSS変数の参照を選ぶ。
  `@apply`と`@variant`には`@reference`でのテーマの読込が要り、ビルドも遅くなる。
- 繰り返す任意の値（`w-[123px]`など）はトークンにし、詳細度の競合はセレクターか読込の順序で解決して`!important`を常用しない。

## クラス名の並び順

- クラス名の並びはプロジェクトのフォーマッターに任せ、Prettierを使う環境では`prettier-plugin-tailwindcss`を使う（努力目標。手で並べる手間を省くため）。

## 動的なクラス名生成の回避

- 条件分岐や対応表の中でも`bg-red-600`のように完全なクラス名を書く。
  Tailwindはビルド時にソースを文字列として走査するため、実行時に結合して作るクラス名のCSSは生成されない。

## 仕様と例

Tailwind CSS v4の[公式資料](https://tailwindcss.com/docs)。

| 変更 | CSSでの指定 |
| --- | --- |
| トークンを足す | `@theme { --color-brand-500: oklch(...); }`（`--color-*`や`--breakpoint-*`名前空間） |
| 組み込みのカラーパレットを全置換する | `--color-*: initial;`の後に定義 |
| ダークモードの条件を変える | `@custom-variant dark (&:where(.dark, .dark *));`。v4には`darkMode`の設定キーがない |
| クラス名に接頭辞を付ける | `@import "tailwindcss" prefix(tw);` |
