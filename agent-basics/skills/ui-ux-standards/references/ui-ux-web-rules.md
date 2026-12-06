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
| フォーカス | DOMからの除去と `inert` は非表示パネルへの到達を防ぐ手段 |
| 状態通知 | 件数や完了には `role="status"`、すぐ気付く必要があるエラーには `role="alert"` が対応する |
| 表示と地域 | `text-underline-offset`、 `font-variant-numeric: tabular-nums`、 `Intl` |
| 補足の展開 | `details` と `summary` |

## 性能改善の候補

- 配信量と初期表示: 画像の寸法・形式・優先度、フォントの種類とウェイト、第三者スクリプトの要否と起動の時機、bundleの内訳と遅延
- データ取得と応答: 取得場所、独立したリクエストの並行化、静的配信、LLMの応答のストリーミング
- バックエンド: 索引・N+1・ページング、重い処理のバックグラウンド化、アプリとデータベースの配置
