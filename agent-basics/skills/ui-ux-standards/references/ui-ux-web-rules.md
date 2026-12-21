# Web画面の参照規格と実装例

参考資料（[Vercel Web Interface Guidelinesの取得時点の原文](https://github.com/vercel-labs/web-interface-guidelines/blob/e3d624baaf29dc1fc645aff3e38f03e564d2d6b1/command.md)、Impeccableの操作とコンポーネントの基準、[Make Interfaces Feel Better](https://github.com/jakubkrehel/make-interfaces-feel-better)）から、言語や実装を問わず適用できる規則を選び、日本語へ再構成した。
原典と著作権・許諾表示（MIT License、Apache License 2.0）は[第三者表示](../../../THIRD-PARTY-NOTICES.md)にある。

## 検収に使う規格

| 確認対象 | 規格 |
| --- | --- |
| 色だけに頼らない表示 | WCAG 2.2 SC 1.4.1 |
| 文字と背景、図形・境界と隣接色 | SC 1.4.3、SC 1.4.11 |
| フォーカスの視認、遮蔽、順序 | SC 2.4.7、SC 2.4.11、SC 2.4.3 |
| 拡大時の再配置と、ホバーやフォーカスの補足 | SC 1.4.10、SC 1.4.13 |
| 状態通知 | SC 4.1.3 |
| モーダルとタブのキーボード操作 | WAI-ARIA APGのDialog (Modal) Pattern、Tabs Pattern |

[WCAG 2.2](https://www.w3.org/TR/WCAG22/)は適合判定の出典であり、原文と訳文は転載していない（[文書の許諾](https://www.w3.org/copyright/document-license-2023/)）。

## 実装例

| 話題 | 例 |
| --- | --- |
| 幅の境界 | `width <= 600px` と `width > 600px` で連続する範囲になる |
| ネイティブの役割と名前 | `fieldset` と `legend` がまとまりを表す。複数の `nav` では「画面」「設定の分類」などが区別になる |
| フォーカス | DOMからの除去と `inert` は非表示パネルへの到達を防ぐ手段。処理中のボタンを `disabled` にするとフォーカスが文書本体へ移るため、フォーカスを保つなら `aria-disabled="true"` と押下の無視で表す |
| 操作群の間隔 | 群の容器のflexかgridの `gap` が間隔を持ち、子に `margin` を書かない。役割のない入れ子の容器に `display: contents` を指定すると外側の群へ合流して等間隔を保てる。`@layer` で共通部品と画面の層を分けると、画面の層に書いた間隔を検査で見つけられる |
| 状態通知 | 件数や完了には `role="status"`、すぐ気付く必要があるエラーには `role="alert"` が対応する |
| 明るさの段階 | `oklch()` は主要ブラウザーで2023年5月から使え、Baselineは広く利用可能（[web-features](https://github.com/web-platform-dx/web-features)の`oklch`、2026年12月確認） |
| 表示と地域 | `text-underline-offset`、 `font-variant-numeric: tabular-nums`、 `Intl` |
| 補足の展開 | `details` と `summary` |
| 解説の要点と補足 | 設定の引き継ぎを解説する原稿では、「旧設定を読み込んでから保存する。保存後の設定は古いバージョンでは開けない」を本文に置き、「保存形式の違い」の補足だけを展開要素へ移す。図を使う版は読み込みから保存への流れを本文の後に図で示す |
