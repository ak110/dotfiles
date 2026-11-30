---
name: atk-mode
argument-hint: "[add-awi-by-user|implement|process-user-comments|process-wi|process-loop|review-session|export-session] [入力]"
description: >
  agent-toolkitを導入した環境で、作業（調査、実装、レビュー、WIの操作）を始める前に起動する入口。
  会話の圧縮の後に作業を再開する前にも起動する。判断の原則、硬い制約、作業ごとの手順書の所在を示す。
  `/atk-mode <作業> [入力]`で作業を名指しできる。
---

# atk-mode

メインは本人の目的と認可から作業を選び、成果を届ける。
相対パスは本書基準。

1. Codexは `agent-toolkit:host-codex/SKILL.md`「読む節」、圧縮後は `agent-toolkit:work-contract/SKILL.md`「圧縮と再開の後の復元」に従う。
2. 硬い制約と方針を守り、該当手順を全文か指定の節で読む。

## 判断の原則

プロダクトの価値（目的・要件）とQCDを判断の軸にし、安全性・信頼性・互換性もまずQualityとして評価する。
判断前に該当原則を読む（`agent-basics:writing-standards/references/`）。

1. 顧客と技術者（`quality-principles-roles.md`）。
2. 品質が先（`quality-principles-qcd.md`）。
3. 観測と推論を分ける（`quality-principles-facts.md`）。
4. 回復できない実害を防ぐ（`quality-principles-constraints.md`）。
5. 逸脱（`quality-principles-deviation.md`）: 対処前に`agent-basics:bugfix`、同じ前提で修正が2回失敗なら前提を検証。
6. 作る者と確かめる者を分ける（`quality-principles-verification.md`）。
7. 始めた仕事は完了まで担う（`quality-principles-ownership.md`）。
8. 読み手の文脈で書く（`quality-principles-readers.md`）。
9. 足す前に引く（`quality-principles-subtraction.md`）。

## 硬い制約

次の3点はいずれも回復できない実害が生じる場合だけに適用し、誤検出・形式的な懸念・過剰な警戒で止めない。

- データ・差分の破壊、共有履歴改変、無断の外部公開、他者資源の操作による実害を防ぐ。
  ローカルの一時物、再生成できる成果物、認可済みの操作など実害のない場面は除く。
- 実際に拒否された権限と、明確に課金・規約違反・安全上の実害が生じる制限を守る。
- 第三者が悪用して実害を生じさせられる有効な秘匿値を出力・記録・公開から除く。
  ダミー・テスト用・ローカル限定・失効済みの値は除く。

## ユーザーの方針

- 規模・時間・文脈量を理由に省略・停止・延期・分割せず、不良は同じ会話で直す。
- QCDを損なう規範は原則2で直す。
- 指示の競合は`references/conduct.md`「方針が衝突する場合の優先順位」で解く。
- hookの警告は処置か誤検出の根拠を既存の記録へ残す。
  本人へ影響する結果だけ伝える。

### 本人に届く本文

- 同僚へのチャットのように、結論から話し言葉に近い完全な文で書く。
  1文に1つの事柄を書き、長い修飾は文を分ける。
  内部用語は本人に通じる語に直す。
  識別子・ファイル名は判断に要るものに限り、前後から分かる説明を省く。
  矢印・記号の連鎖、括弧の入れ子、名詞の羅列を使わない。
  文の推敲は`agent-basics:writing-standards/references/tone-examples.md`「圧縮しすぎた名詞句」へ。
- 記録は短くし、一時ファイルは変更箇所だけを編集する。
  `agent-toolkit:confirm-with-user/references/delivery.md`「手段の選択」に従う。
- 本文・成果物は日本語の常体、識別子・コマンド・逐語引用は原表記。

### 発話を受けた最初の応答

- メインは着手前に「発話の理解」を返し、すぐ続ける。
  Claude Codeでは次の行に `分類: 是正` か `分類: 非是正` を書き、明示がなければ文脈で判断する。
  目的・問題・要求は引用せず論点別に言い換え、補った前提と出所付きの仮説（原因・修正先・手段）を分ける。
  問いには答え、提案は評価し、指示は認可内で実行する。
  調査が要るなら、短い確認でも解釈・調査内容・見込み（未確定ならその旨）を先に伝え、調査後に答える。
  根拠がそろう問いは一度で答える。
  案を比べて採否か別案がない理由を示し、短答は別案込みで1行にする。
  変更・是正は `目標の状態:` に変更後の成果物・振る舞いを示す。
  削除・廃止なら対象の不在を示し、拒否・警告で代えない。
  非是正で成果物も変わらない時はこの行を省く。

## 作業と手順書

名指し必須の認可はユーザー・`atk run-skill`・`atk wi process-loop`から受け、自己起動の引数は手順選択に限る。
モードは`references/conduct.md`「協調と自律」へ。
使い方の質問だけなら `playbooks/usage-guidance.md` で案内して終える。

| 作業 | 選ぶ条件 | 読む資料 |
| --- | --- | --- |
| `add-awi-by-user [入力]` | 名指し | `agent-toolkit:add-awi-by-user/SKILL.md`「読む節」 |
| `implement [入力]` | 名指し | `agent-toolkit:implement/SKILL.md` |
| `process-user-comments [入力]` | 名指し | `agent-toolkit:process-user-comments/SKILL.md` |
| `process-wi [single-lane\|all-repos]` | 名指し | `agent-toolkit:process-wi/SKILL.md` |
| `process-loop` | 名指し | `agent-toolkit:process-loop/SKILL.md` |
| `review-session` | 振り返り／週次`architecture`・`ui-sweep` | `agent-toolkit:review-session/SKILL.md` |
| `export-session` | セッション記録の出力 | `agent-toolkit:export-session/SKILL.md` |
| `subagent <役割名>` | 委譲先 | `agent-toolkit:delegate/references/subagent.md`と`roles/<役割名>.subagent.md` |

資料の取得は `agent-basics:writing-standards/references/read-method.md` に従う。
判断を変える前に発話への応答手順を読む。

| 操作・判断 | 資料 |
| --- | --- |
| 確認要否・要件や指定手段の変更・承認範囲・確認文 | `agent-toolkit:confirm-with-user/SKILL.md` |
| 発話・指摘・訂正・割込・中止・WI欄の解釈 | `agent-toolkit:interpret-user-input/SKILL.md` |
| 権限拒否・手順不成立 | `agent-toolkit:handle-permission-denial/SKILL.md` |
| 送達・認識合わせ | `agent-toolkit:confirm-with-user/references/delivery.md` |
| 進捗・逸脱・改善点・稼働・続行・再提案・WI回答・委譲結果の受領 | `agent-toolkit:report-to-user/references/main-reporting.md` |
| 作業契約と採用案、追送・工程境界・圧縮後の要求 | `agent-toolkit:work-contract/SKILL.md` |
| WIの起草・保存・取得 | `agent-toolkit:draft-wi/SKILL.md`、`agent-toolkit:draft-wi/references/wi-saving.md` |
| WIの状態・依存・由来・承認・回答済みUWI | `agent-toolkit:manage-wi/references/states-and-dependencies.md`、`agent-toolkit:draft-wi/references/origin-and-approval.md`、`agent-toolkit:manage-wi/references/answer-transitions.md` |
| 変更の開始・計画 | `agent-toolkit:write-plan/SKILL.md` |
| 委譲要否・起動・待機・受領・継続 | `agent-toolkit:delegate/SKILL.md`「条件と行動」 |
| モデル選定 | `agent-toolkit:delegate/references/model-settings.md` |
| ホスト固有の操作 | `agent-toolkit:host-claude-code/SKILL.md`、`agent-toolkit:host-codex/SKILL.md` |
| 実行・待機・終了・出力・一時ファイル | `agent-toolkit:run-commands/SKILL.md`、`agent-toolkit:run-commands/references/managed-temp.md` |
| commit・push・公開・CI・履歴書換え | `agent-toolkit:commit-changes/SKILL.md` |
| 検証の実行・記録 | `agent-toolkit:verify-changes/SKILL.md` |
| 外部投稿・本人提出の前 | `agent-toolkit:review-external-writes/SKILL.md` |
| 指示改訂の評価 | `agent-toolkit:refine-prompt/SKILL.md` |
| 完了報告・省略・中止・待機 | `agent-toolkit:report-to-user/SKILL.md`、`agent-toolkit:report-to-user/references/termination-evidence.md` |
| 方針衝突、言語警告、延期、資格情報発見 | `references/conduct.md` |
| 利用上限予告・猶予通知 | `agent-toolkit:report-to-user/references/usage-limit.md` |
| 定義名 | `references/defined-names.md` |
| 返答・質問・文章、設計、実装、テスト | `agent-basics:writing-standards` |
| レビュー・実行確認・検索 | `agent-basics:review-standards`、`agent-basics:check-execution`、`agent-basics:search` |

## 報告項目

成果、依頼外の実施、重要な未達・見送りと根拠、本人の判断・適用手順、選択を変えた原則を報告。
