# 画面の装飾例とアクセシビリティ・性能の基準値

## 判断に寄与しない場合の装飾例

- グラデーションを塗った文字、片側だけに付ける1pxを超える色帯
- 主題に根拠の無い、生成モデルが既定で選びがちな配色（紫系のグラデーション背景、暗いスレートに紫の発光、ベージュ・クリームの背景に赤茶の文字や明朝体）
- 同じ大きさのアイコン・見出し・本文のカードだけの画面、判断に寄与しない大きな数値カードの横並び（見出し領域の下の実績帯など）
- 見出しの上に毎回付ける小さな分類ラベル、順序の無い見出しの`01`・`02`の連番、操作も状態も表さないチップ・バッジ、実データに基づかないLIVE表示
- 色付き背景の無彩色の灰色文字（背景の色相に寄せた文字色を検討する）
- ずれの無い発光影、操作上の役割が無いガラス風の透過
- 絵文字やUnicode記号でのアイコンの代用（線の太さがそろう1つのアイコン体系を使う）
- 技術的な雰囲気だけを狙った等幅フォント
- 中断も専用のフォーカスも要らない作業へのモーダル

## 比較資料

参考: USWDSの[Button](https://designsystem.digital.gov/components/button/)と[Alert](https://designsystem.digital.gov/components/alert/)は操作の強弱と状態通知の比較例（[公開方針](https://designsystem.digital.gov/about/website-policies-notices/)）。
Carbonの[Empty states](https://www.carbondesignsystem.com/building-blocks/core/patterns/empty-states)と[Loading](https://www.carbondesignsystem.com/building-blocks/core/components/loading/guidelines)は空と未取得の区別の比較例（[公開ソースの許諾](https://github.com/carbon-design-system/carbon-website/blob/main/LICENSE)）。

## 基準値

| 対象 | 値・仕様 |
| --- | --- |
| Webのアクセシビリティ | [WCAG 2.2](https://www.w3.org/TR/WCAG22/) レベルAA |
| コントラスト比 | 通常文字4.5:1以上、大きな文字と情報のある境界は3:1以上 |
| ポインターの反応領域 | 既定24×24 CSS px。 [SC 2.5.8](https://www.w3.org/WAI/WCAG22/Understanding/target-size-minimum.html) の例外は間隔、同一ページの同等操作、インライン、ユーザーエージェント既定の寸法、本質的な寸法。間隔は小さい対象の外接矩形の中心に置いた径24 CSS pxの円が他の対象や小さい対象の円と交差しないこと |
| 主なタッチ対象 | 44px程度（[Apple HIG](https://developer.apple.com/design/human-interface-guidelines/buttons) は44×44 pt） |
| [Core Web Vitals](https://web.dev/articles/vitals) の良好域 | LCP 2.5秒以下、INP 200ms以下、CLS 0.1以下 |
| [INP](https://web.dev/articles/inp) の集計 | 訪問中の対話の遅い側の代表値。実利用では訪問ごとの値の75パーセンタイル |
| Windowsネイティブの参考 | [WCAG2ICT](https://www.w3.org/TR/wcag2ict/)、UI Automation、Narrator |
