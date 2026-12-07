# Tailwind CSSの仕様と例

Tailwind CSS v4の[公式資料](https://tailwindcss.com/docs)。

| 変更 | CSSでの指定 |
| --- | --- |
| トークンを足す | `@theme { --color-brand-500: oklch(...); }`（`--color-*`や`--breakpoint-*`名前空間） |
| 組み込みのカラーパレットを全置換する | `--color-*: initial;`の後に定義 |
| ダークモードの条件を変える | `@custom-variant dark (&:where(.dark, .dark *));`。v4には`darkMode`の設定キーがない |
| クラス名に接頭辞を付ける | `@import "tailwindcss" prefix(tw);` |
