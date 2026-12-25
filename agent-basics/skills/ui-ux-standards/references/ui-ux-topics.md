# 画面の装飾例とアクセシビリティ・性能の基準値

画面設計で省く装飾の典型、発想を広げるUI用語、アクセシビリティと性能の検収基準値を示す。

## 判断に寄与しない場合の装飾例

- グラデーションを塗った文字、片側だけに付ける1pxを超える色帯
- 主題に根拠のない、生成モデルが指定しないと選びがちな配色（紫系のグラデーション背景、暗いスレートに紫の発光、ベージュ・クリームの背景に赤茶の文字や明朝体）
- 同じ大きさのアイコン・見出し・本文のカードだけの画面、判断に寄与しない大きな数値カードの横並び（見出し領域の下の実績帯など）
- 見出しの上に毎回付ける小さな分類ラベル、順序のない見出しの`01`・`02`の連番、操作も状態も表さないチップ・バッジ、実データに基づかないLIVE表示
- 色付き背景の無彩色の灰色文字（背景の色相に寄せた文字色を検討する）
- ずれのない発光影、操作上の役割がないガラス風の透過
- 絵文字やUnicode記号でのアイコンの代用（線の太さがそろう1つのアイコン体系を使い、直す画面に残っている代用も一緒に替える）
- 技術的な雰囲気だけを狙った等幅フォント
- 中断も専用のフォーカスも要らない作業へのモーダル

## 比較資料

参考: USWDSの[Button](https://designsystem.digital.gov/components/button/)と[Alert](https://designsystem.digital.gov/components/alert/)は操作の強弱と状態通知の比較例（[公開方針](https://designsystem.digital.gov/about/website-policies-notices/)）。
Carbonの[Empty states](https://www.carbondesignsystem.com/building-blocks/core/patterns/empty-states)と[Loading](https://www.carbondesignsystem.com/building-blocks/core/components/loading/guidelines)は空と未取得の区別の比較例（[公開ソースの許諾](https://github.com/carbon-design-system/carbon-website/blob/main/LICENSE)）。

## 案を広げるUIの用語

費用と効果で選ぶ任意の材料である。

- optimistic UI: 成功を待たず反映するときの失敗通知と巻き戻し。
- debounce / throttle: 入力に伴う検索・保存の間引き方。
  progressive enhancement: 追加機能が失敗しても使える基本操作。
- information scent: 行き先を予測できるラベル。
  Hickの法則: 選択肢を増やすと選ぶ時間が伸びうる。
  メンタルモデル・自然な対応付け: ユーザーの予想と操作・結果の対応。
- ジェスチャーの識別、ポインター捕捉・取消、ホバー意図: 誤起動と操作の中断。
  スクロールアンカー: 内容が増減しても読んでいる位置を保つ手段。
- 中断できる動き、速度の連続性、物の同一性: 操作を重ねても対象を見失わない動き。
- ファセットナビゲーション: 複数の独立した条件で候補を限定する探索。
  モード錯誤: 現在のモードと意図が違うときの誤操作。
- 等幅数字・視覚的な整列: 桁の増減や字形に伴う位置のずれ。
- 混合主導・調整可能な自律性: 人とAIのどちらが作業を始め、どこまでAIが進めるか。
- コマンドパレット・キーボードショートカット: 操作の多い画面で、名前の検索やキーから操作を呼び出す手段。
- ステッパー・ウィザード: 段階の多い入力で、現在の段と残りを示す構成。
  目標勾配効果: 完了が近いと分かるほど先へ進めやすくなる。
- 入力マスク: 電話番号や日付など、書式の決まった値を入力中に整える補助。
- パンくず・タブバー・サイドバー: 階層の深さと移動先の数に応じたナビゲーションの選び方。
- コンテナークエリ・流体の文字と余白: 画面でなくコンポーネントの幅に応じて配置と寸法を変える手段。
  サムゾーン: 片手で持つ携帯端末で、主操作を親指の届く範囲に置く配置。
- ダークテーマの高さ表現: 影の見えにくい暗い背景で、浮いた面を明るさで区別する手段。
  スクリム: 画像や地図の上の文字を読めるようにする半透明の面。

## 基準値

| 対象 | 値・仕様 |
| --- | --- |
| Webのアクセシビリティ | [WCAG 2.2](https://www.w3.org/TR/WCAG22/) レベルAA |
| コントラスト比 | 通常文字4.5:1以上、大きな文字と情報のある境界は3:1以上 |
| ポインターの反応領域 | 既定24×24 CSS px。例外は [SC 2.5.8](https://www.w3.org/WAI/WCAG22/Understanding/target-size-minimum.html) の定義で判定する |
| 主なタッチ対象 | 44px程度（[Apple HIG](https://developer.apple.com/design/human-interface-guidelines/buttons) は44×44 pt） |
| [Core Web Vitals](https://web.dev/articles/vitals) の良好域 | LCP 2.5秒以下、INP 200ms以下、CLS 0.1以下 |
| Windowsネイティブの参考 | [WCAG2ICT](https://www.w3.org/TR/wcag2ict/)、UI Automation、Narrator |
