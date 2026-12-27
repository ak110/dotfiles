# 画面設計の参照資料と値

参考資料（frontend-ui-ux-skill、ux-designer-skill、Web Interface Guidelines、Impeccableの画面設計基準、gemini-frontend-design）を日本語へ翻訳・再構成した。
原典と著作権・許諾表示（MIT License、Apache License 2.0）は[第三者表示](../../../THIRD-PARTY-NOTICES.md)にある。

参考: [Art Direction](https://github.com/RNA4219/anything-frontend-art-direction/blob/046e42c7de149373993109cf4a211a577b1c3bcc/references/visual-direction.md)と[Product Design](https://github.com/RNA4219/anything-frontend-product-design/blob/af656d5fafc982daabcbccffe5a331802977f492/modules/product-information-architecture/SKILL.md)（RNA4219、MIT）。

## 画面を作る前に開く資料

共通の値がまだない製品の画面を作る時と、製品の見た目を作り直す時は、描く前に手本にするデザイン体系を1つ選ぶ（OSや既存のデザインシステムのコンポーネントで足りる製品は、手本を選ばずそのコンポーネントを使う）。
体系は、使う人・作業・表示環境が製品に近いものから選ぶ（候補は「設計観点の出典」の各体系と、業務ツール向けの[Atlassian Design System](https://atlassian.design/foundations/)など）。
手本の値を起点に、文字の大きさと太さ、文字の色の濃さ、地と面の色、角丸、アイコンの体系、余白を1枚の表に決め、その値だけで描く。
余白は、一覧の行、区画の内側、操作のまとまりなどの用途ごとに、どの画面でも使う共通の値を対応づける。
複数の資料から部分ごとに値を選ぶと、強弱と色合いがそろわない。
手本の値でも、「業務画面の起点」の文字の下限、対比の基準、ユーザーが選んだ形に合わないものは変え、理由を表に残す。
明暗の両方に対応する製品では、両方の値を決める。
共通の値がある製品へ画面を足す時は、手本を選び直さず、その値とコンポーネントの使い分けの資料を使う。

次の表は、余白・文字・情報の並べ方の具体例が載っている資料である。
課題に近いものを選んで元の本文を開き、開けない資料は除く。
守る条件ではなく、今の画面のどこを直すかを見つける材料に使う。

| 見たいこと | 資料 |
| --- | --- |
| 余白・整列・情報のまとまり | Impeccableの[layout.md](https://github.com/pbakaus/impeccable/blob/5e745ace7e151feb2a93d360d0281fe39448b857/.agents/skills/impeccable/reference/layout.md)、[複雑な内容を並べる4つの工夫](https://x.com/Kubai087/status/2133726438163374159)（余白から外枠まで弱い区切りから試す例。動画あり） |
| 文字の大きさと太さ | Impeccableの[typeset.md](https://github.com/pbakaus/impeccable/blob/5e745ace7e151feb2a93d360d0281fe39448b857/.agents/skills/impeccable/reference/typeset.md)、make-interfaces-feel-betterの[typography.md](https://github.com/jakubkrehel/make-interfaces-feel-better/blob/2a1d3affe5ba207b68e084feef52b3254e9f7485/skills/make-interfaces-feel-better/typography.md) |
| 枠・角丸・カード | make-interfaces-feel-betterの[surfaces.md](https://github.com/jakubkrehel/make-interfaces-feel-better/blob/2a1d3affe5ba207b68e084feef52b3254e9f7485/skills/make-interfaces-feel-better/surfaces.md)、taste-skillの[cards.md](https://github.com/Leonxlnx/taste-skill/blob/bada7b70eb0c0f0d59ebfeac5c3022d54646b0eb/skills/taste-skill/references/cards.md) |
| 減らすもの | Impeccableの[distill.md](https://github.com/pbakaus/impeccable/blob/5e745ace7e151feb2a93d360d0281fe39448b857/.agents/skills/impeccable/reference/distill.md)、[装飾と説明文を減らす規則の例](https://x.com/xiaoduoya_/status/2133176257802273144)、[製品を仕上げる規則の例](https://x.com/hewarsaber/status/2133868564612329614) |
| 仕上げの見直し | Impeccableの[polish.md](https://github.com/pbakaus/impeccable/blob/5e745ace7e151feb2a93d360d0281fe39448b857/.agents/skills/impeccable/reference/polish.md)、taste-skillの[system.md](https://github.com/Leonxlnx/taste-skill/blob/bada7b70eb0c0f0d59ebfeac5c3022d54646b0eb/skills/taste-skill/references/system.md)と[craft.md](https://github.com/Leonxlnx/taste-skill/blob/bada7b70eb0c0f0d59ebfeac5c3022d54646b0eb/skills/taste-skill/references/craft.md)、[AI for UIの依頼文の例](https://aiforui.dev/prompts) |

## 設計観点の出典

| 観点と出典 |
| --- |
| 情報構成：[NN/gのヒューリスティクス](https://www.nngroup.com/articles/ten-usability-heuristics/)、[USWDSの設計原則](https://designsystem.digital.gov/design-principles/)、[Material DesignのList-detail](https://developer.android.com/develop/adaptive-apps/guides/canonical-layouts#list-detail) |
| 主内容・視線：[NN/gの視覚的階層](https://www.nngroup.com/articles/visual-hierarchy-ux-definition/)、[Apple HIGのLayout](https://developer.apple.com/design/human-interface-guidelines/layout) |
| 段階的開示：[NN/gの段階的開示](https://www.nngroup.com/articles/progressive-disclosure/)、[GOV.UK Details](https://design-system.service.gov.uk/components/details/)、[Carbon Disclosures](https://www.carbondesignsystem.com/building-blocks/core/patterns/disclosures) |
| 内容に合う幅：[GOV.UK Layout](https://design-system.service.gov.uk/styles/layout/#screen-size)・[Table](https://design-system.service.gov.uk/components/table/)、[Carbon Data table](https://www.carbondesignsystem.com/building-blocks/core/components/data-table/guidelines) |
| 状態と回復：[NN/gのヒューリスティクス 1・3・5・9](https://www.nngroup.com/articles/ten-usability-heuristics/)、[Carbon Inline loading](https://www.carbondesignsystem.com/building-blocks/core/components/inline-loading/guidelines)、[USWDS Alert](https://designsystem.digital.gov/components/alert/#guidance) |
| 入力とアイコン：[Apple HIGのIcons](https://developer.apple.com/design/human-interface-guidelines/icons)・[macOSの入力](https://developer.apple.com/design/human-interface-guidelines/designing-for-macos)、[WCAG 2.2](https://www.w3.org/TR/WCAG22/)、[ARIA APG Dialog](https://www.w3.org/WAI/ARIA/apg/patterns/dialog-modal/) |

## 業務画面の起点

項目名と値がひとまとまりに見え、隣の項目と区別できるように余白を取る。
既存プロジェクトでは今の余白トークンを優先する。
余白の基準がない新規プロジェクトでは、4pxの倍数から試す。
実際の表示で読みやすさや操作しやすさが上がるなら、倍数にこだわらず調整する。

| 項目 | 適用する値の例 |
| --- | --- |
| 共通の段を持たないWebの既定文字下限 | 本文・一覧・フォーム・ナビゲーション・ボタンはブラウザー既定の16px（1rem）。日時・件数・補足・バッジは14px（既定の0.875rem） |
| 状態遷移の時間 | 150〜250msを目安とする業務画面の例 |
| コンポーネントの役割 | 月や日付の表示変更・ページ送り・条件抽出は表示の対象を切り替える操作で、送信用フォームとは異なる |
| そのまま読むと誤る値の名称 | 単価が一部取得できず、取れた分だけを足した結果は「推定費用（一部）」などと区別できる |
| 内部値の置き換え | 「state=stale（pid 4812）」なら「停止中」へ置き換え、次にできることは再開ボタンの名前で示す |

参考: USWDSの[Typography](https://designsystem.digital.gov/components/typography/)と[Spacing units](https://designsystem.digital.gov/design-tokens/spacing-units/)から、読みやすい行長と余白の段の決め方を取り入れた（[公開方針](https://designsystem.digital.gov/about/website-policies-notices/)・[許諾](https://github.com/uswds/uswds/blob/develop/LICENSE.md)）。
GOV.UKの[Check answers](https://design-system.service.gov.uk/patterns/check-answers/)は、見出し・ラベル・値・操作の区別の比較例である（特記がない箇所は[Open Government Licence v3.0](https://www.nationalarchives.gov.uk/doc/open-government-licence/version/3/)）。
どちらも判断の参考とし、許諾条件の混入や権利侵害を防ぐため配色・数値・図版・コード・原文は転載せず、考え方と構成原則だけを独自の記述と実装へ活かす。

[unslop-ui 1.0.2](https://github.com/felipebasurto/unslop-ui/blob/78cf65d311da128c7f0a9ea25f62731056834251/skills/unslop-ui/SKILL.md)からは、見出し・自明な操作や状態の再掲を省く観点を取り入れた。
