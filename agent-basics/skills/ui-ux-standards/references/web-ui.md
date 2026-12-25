# Web画面の実装と検収の基準

HTML・CSS・クライアント側JavaScriptによるWeb画面と単体HTMLで、Web標準適合・アクセシビリティ・描画性能（CWV）を守る基準を示す。

## Web画面の実装と検収

- 標準技術とメディアクエリー: 対象ブラウザーとBaselineを一次資料（導入済みならModern Web Guidance併用、`legacy-scan`は広域監査時のみ現物確認付きで使用）で確かめ、不要なpolyfillを省く。
  メディアクエリーは小数幅の隙間を防ぐレンジ構文でCSSと`matchMedia`を一致させる。
- セマンティクスとARIA: 実行は`button`・遷移は`a`・可視ラベル結合・見出し階層・スキップリンクを使い、ネイティブ役割への重複ARIAを避ける。
  行対象名を含む操作名や新タブ予告は`aria-label`等で補い、可視文字列と読み上げ名が異なる場合はWCAG 2.5.3に従い可視文字列を含める。
- フォーカスと対比: `:focus-visible`を固定ヘッダー等で遮らず可視に保ち、モーダルの背景操作不能化（`dialog`や`inert`）・表内に閉じた横スクロール・色以外の識別手段・タッチとキーボードで使える補足表示を確かめ、操作名や必須条件をホバー専用に置かない。
- フォーム・URL・オーバーレイ: `name`・`autocomplete`・`type`・`inputmode`と貼り付け可否・書きかけの保持（離脱の前に確かめるのは、残せない秘密の値などだけ）を整える。
  現在地、検索語、絞り込み、タブ、表示の切り替え、ページをURLへ反映し、再読み込みと「戻る」の後も同じ表示にする（秘匿値はURLへ入れない）。
  メニュー切り取り防止（`dialog`・Popover API・portal）と全状態（hover〜error）および緊急度別ライブ領域（無変化時の再読上げとフォーカス奪取の防止）を整える。
- 角丸・文字組み・動き・CLS・`:has()`: 近接する角丸の外側半径は内側半径＋間隔（`calc()`）で揃え、短見出しの`text-wrap: balance`や和文`lang="ja"`＋`word-break: auto-phrase`は実描画で確かめる。
  動きは`prefers-reduced-motion`対応のうえ`transform`と`opacity`を明示指定し（描画負荷を増やす`transition: all`は使わず、`will-change`はカクつき計測時のみ限定付与）、画像寸法と遅延領域の事前確保でCLSを防ぐ。
  全体状態は`<html>`属性・クラスで表して`:has()`追加時は大DOM挿入後のレイアウト時間を前後比較し、認可依存応答は公開キャッシュと分離する。
- テーマ・色・書式・メタ情報: ネイティブ要素や図表を含む全テーマ対応、`oklch()`段階色と固定背景上の事前合成色、等幅数字（`tabular-nums`）と`Intl`地域書式・SSRハイドレーション一致、ピンチ拡大維持を守る。
  画面別`<title>`とファビコン（共有用途はOGP）、`viewport-fit=cover`時の`env(safe-area-inset-*)`退避も備える。

## 単体HTML

- Webシステム内のテンプレートはフレームワーク規約に従う一方、単体で配布してブラウザーで開くHTMLは1ファイルにまとめて用途に要る操作だけを入れ、オフライン要件時はCSS・JSを埋め込む。
  CDN利用は指定・デザインシステム統一・明確な保守改善がある場面で通信や供給元障害を比べて選び、バックエンド連携構成はWebシステムとして設計する。
- 解説ページでは図にも同じ要点を読める本文か表を添えて補足だけを`details`/`summary`等の展開へ移し、幅320pxでの到達・読み上げ順・キーボードとタッチ展開を実描画で確かめる。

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
| 操作群の間隔 | 群の容器のflexかgridの `gap` が間隔を持ち、子に `margin` を書かない。役割のない入れ子の容器に `display: contents` を指定すると外側の群へ合流して等間隔を保てる。`@layer` で共通コンポーネントと画面の層を分けると、画面の層に書いた間隔をチェックで見つけられる |
| 状態通知 | 件数や完了には `role="status"`、すぐ気付く必要があるエラーには `role="alert"` が対応する |
| 明るさの段階 | `oklch()` は主要ブラウザーで2023年5月から使え、Baselineは広く利用可能（[web-features](https://github.com/web-platform-dx/web-features)の`oklch`、2026年12月確認） |
| 表示と地域 | `text-underline-offset`、 `font-variant-numeric: tabular-nums`、 `Intl` |
| 補足の展開 | `details` と `summary` |
| 解説の要点と補足 | 設定の引き継ぎを解説する原稿では、「旧設定を読み込んでから保存する。保存後の設定は古いバージョンでは開けない」を本文に置き、「保存形式の違い」の補足だけを展開要素へ移す。図を使う版は読み込みから保存への流れを本文の後に図で示す |

## 出典

参考資料（[Vercel Web Interface Guidelinesの取得時点の原文](https://github.com/vercel-labs/web-interface-guidelines/blob/e3d624baaf29dc1fc645aff3e38f03e564d2d6b1/command.md)、Impeccableの操作とコンポーネントの基準、[Make Interfaces Feel Better](https://github.com/jakubkrehel/make-interfaces-feel-better)）から、言語や実装を問わず適用できる規則を選び、日本語へ再構成した。
原典と著作権・許諾表示（MIT License、Apache License 2.0）は[第三者表示](../../../THIRD-PARTY-NOTICES.md)にある。
