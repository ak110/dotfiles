---
name: manage-wi
user-invocable: false
description: >
  WIを取得・押さえ・待たせる・移管・終了する時、状態と依存を確かめる時、回答済みUWIを扱う時に使う。
---

# WIの状態遷移と本文取得

WIの状態遷移（取得・押さえ・待ち・移管・終了）、承認型UWIと元項目の依存、複数件取得、およびprivate-notes操作の安全境界を示す。
待ち・押さえ・frontmatterの効果は`agent-toolkit:manage-wi/references/wi-fields.md`、状態集合と依存解決は`agent-toolkit:manage-wi/references/states-and-dependencies.md`を参照する。
回答済みUWIの取り込みと遷移は`agent-toolkit:manage-wi/references/records.md`、UWIスレッド仕様は`agent-toolkit:manage-wi/references/answer-transitions.md`を読む。

## 状態遷移

| 遷移 | 操作 | 実行する主体と契機 |
| --- | --- | --- |
| `inbox`→`processing` | `atk wi start-processing` | 作業着手時、または調査・本文修正・マージ用更新・代表統合中に項目を押さえる時（新規は`atk wi add --start-processing`、所有判定は`agent-toolkit:manage-wi/references/wi-fields.md`「押さえ」） |
| `processing`→`processing` | `atk wi start-processing` | 担当交代の後任または再開会話が所有を引き継ぐ時（所有会話のみ受理） |
| `inbox`→`adopted` | `atk wi adopt` | `process-wi`メインが作業を残さない回答済みUWIを保存判定後に終える時 |
| `processing`→`adopted` | `atk wi adopt` | メインの回答済みUWI終了時、またはレーンのマージ完了・差分なし要求充足確定後のAWI終了時（実装commitは`--commit`、差分なしは根拠をメモ記載） |
| `processing`→`rejected` | `atk wi reject` | 計画工程で確定した全要求不採用をメイン確認後にレーンが終える時 |
| `hold`→`adopted`/`rejected` | `atk wi adopt`/`reject` | ユーザー保留項目についてユーザーが採否を指示し残作業がない時 |
| `processing`→`inbox` | `atk wi return-to-inbox` | 作業非継続時、上流待ち・UWI依存保存後、または冷却期限設定後に戻す時 |
| `adopted`/`rejected`→`inbox` | `atk wi return-to-inbox --state=<状態>` | 誤確定項目から処理結果を除いてキューへ戻す時（修正時は戻した後に`start-processing`する） |

ユーザーの保留意図を守るため、`hold`の設定と解除はユーザー明示指示時の`--user-instruction`付き操作を除きエージェントからは行わない。
同一遷移・メモ・commit・対象リポジトリで終えられる複数項目は1回の`atk wi adopt`/`reject`にまとめられる（`--commit`省略時は`WI: <ファイル名>`のcommitが自動記録される）。

## 押さえと本文修正

既存WIの本文修正や明確な懸念を受けた時は、他担当が古い要求で並行着手する害を防ぐため、調査より先に`atk wi start-processing <ファイル名>`で押さえる（失敗時は未所有として扱う）。

1. 調査・起草から保存本文一致確認と`atk wi return-to-inbox`まで所有を保ち、独立した他作業より優先して押さえ時間を最小化する。
2. ユーザー判断待ちは事前承認型UWI依存、時間・外部待ちは`agent-toolkit:manage-wi/references/wi-fields.md`「待ちの手段」を設定してから戻す（本文のみ修正時は既存待ちを変えず、ユーザー保留`hold`は解かず保留のまま更新する）。
3. 戻す前にセッションが終了した場合はホスト照会が自動で`inbox`へ戻し、エージェントが誤投入したと確認できた`inbox`/`hold`項目はGit履歴から復元可能なためユーザー確認なしに`atk wi rm`で削除する。
4. 他セッションが所有する`processing`項目は競合破壊を防ぐため本文を置換せず、新規投入または`--append`追記（要件追加は`agent-toolkit:draft-wi/SKILL.md`「追記」の所定H3、経緯参照は`--history`）を使う。

## 承認型UWIと元項目

1. **事後承認型UWI**: 元作業を止めないため`depends_on`へ加えず元項目を先に終了する（標準2択で`その対応で問題無い`単独回答時は自動で`adopted`になり、是正要求回答時は新規AWIを起こさずそのUWI自身を作業要求として処理する）。
2. **事前承認型UWI**: 保存後に`atk wi set-dependencies <元項目> --add <UWI>`で既存依存を保って追加し、`agent-toolkit:manage-wi/references/records.md`「回答済みUWIの取り込み」手順4の再開条件を元項目へ追記する。
   未依存のまま他担当に取得される害を防ぐため、元項目が`processing`の間は依存と再開条件の両方の保存を確認した後に`atk wi return-to-inbox`で戻す。

## 回答済みUWIの取り込み

回答済みUWIの取り込み手順は`agent-toolkit:manage-wi/references/records.md`「回答済みUWIの取り込み」を読んで適用する。

## 終了

複数要求を持つAWIは採用要求をすべて満たした場合だけ`adopt`する（`## 処理結果`後の要件追加H3も含め、別処理へ分ける未達要求は採用前に新規AWI化してメモへ記す）。
全要求単位の不採用が確定した場合だけ`rejected`にする（人間由来・出所不明の不採用は明示承認必須、技術失敗や外部待ちは`active`のまま「着手不能要因の分類」で待たせる）。
`adopt`メモ冒頭はH1直下の要求に対する変更結果1文（スレッドUWIは`--reply`にユーザー向け一言・メモに担当向け記録、旧UWIはメモ記載、不具合単位は類似見直し・再発防止結果も記載）、`reject`メモ冒頭は不採用理由1文とする。
既存commit充足終了時は後続履歴での非撤回または現HEAD試験成功を実物で確かめ、`--commit`指定時はorigin一致worktreeを`--target-repo`へ渡す。

### 別のAWIへ統合した場合

同リポジトリの別AWIへ要求・出所・逐語引用を引き継いだ元項目は、統合先未終了の間は削除せず統合先を`depends_on`へ加えて待たせる（`hold`は保留維持、`processing`は担当が`inbox`返却）。
統合先終了後に未充足範囲を確認し、統合先不採用でも自動で不採用にせず、全充足時は未参照の`inbox`/`hold`のみ`rm`、被参照項目は統合先を記して`adopt`する。

## 複数件の`atk wi show`の取得

被覆比較では`grep`/`list --summary-only`で候補を限定した後、`atk wi show --all --state <状態> --target-repo <リポジトリ> --section <H2>`で節を取得する。
見出し・節欠落項目や全文必要項目は`atk wi show <ファイル名>...`（複数一括時は`--skip-pull`で終了0・全見出し存在・非切り詰めを確認し、異常時は個別再取得、private-notes直接開読で代用しない）で取得する。

## 一覧と選定の対象

通常AWIはWI名昇順（妨げ解消優先は`agent-toolkit:process-loop/SKILL.md`「選定」）、現役重複は`active`本文比較、過去重複は`--state=all`比較とし、`process-wi`は`processable`項目だけを選定対象にする。

## 依存と冷却時間

- `depends_on`は先行成果がないと安全実施または完成判定できない場合だけ`atk wi set-dependencies <WI> --add <先行WI>`で設定し、待つ成果物と理由を本文へ書く（ファイル重複や順序好みはレーン割当で調整する）。
- `cooldown_until`はAWI専用とし、既知時刻は`--cooldown-until <時差付き時刻> --cooldown-reason <根拠>`、時刻不明の外部事象は`--recheck`を使う。
  日付の手動推測は行わず、解除とUWI誤設定期限の除去には`--cooldown-until ''`を使う。
- 具体的な解決見込みがない事象には冷却期限を付けず、既存認可内の別案採用またはユーザー判断が必要な場合の事前承認型UWI確認へ振り分ける。

## 着手不能要因の分類

既知時刻待ちは根拠付き冷却期限、外部事象待ちは`--recheck`（`## 再確認の手順`必須）、同一キュー先行待ちは`depends_on`（別環境移送等で追跡不能な先行は本文で成果物反映確認条件を記載）、ユーザー固有回答・資料・未認可操作待ちは事前承認型UWI＋`depends_on`を使う。
競合解消・ブランチ追随・CI/検証修正・負荷調整など作業で解ける条件に冷却期限を付けると放置されるため、期限を付けず作業担当を割り当てる。

## 対象リポジトリとprivate-notesの区別

対象リポジトリとWI/計画保管用のprivate-notes（`atk config get private_notes`）を明確に区別して報告する。
常駐プロセスとの競合破損を防ぐため、private-notes更新は`atk wi`・`atk wi-processing-lists`・`atk serve`経由で行う（履歴分岐回復時も`stash`や未commit破棄は行わず、未commit変更は`atk wi commit`で確定する）。
停止確認済みのリース不一致回復時のみ個別`--force-lease <理由>`を使え、委譲先の「push不可」は対象リポジトリへの`git push`禁止であって`atk`内部のprivate-notes同期は妨げない。

## 委譲先によるprivate-notesへの反映

同期欠落による履歴分岐を防ぐため、委譲先は状態変更`atk wi`を`--skip-push`なしで実行し、共有先到達確認が要る場面や`--skip-push`使用後には`atk wi commit`で即時送信する。

## 回答後の状態遷移・外部報告・過去UWI

「回答後の状態遷移」「明示的に終了する前の保存判定」「GitHubの外部報告への回答」「`atk run-skill`の過去の実行のUWI」は、`agent-toolkit:manage-wi/references/records.md`を読んで適用する。
