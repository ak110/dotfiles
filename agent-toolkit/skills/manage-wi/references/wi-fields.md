# WIの待ちと押さえ、frontmatterの値の効果

WIの待機・所有押さえ・frontmatter各キーを設定した時の実動作と選定復帰条件を1か所で示す。

## 待ちの手段

放置や無限待機を防ぐため、待ちは次の表の手段だけで表し、作業で解ける条件（競合解消・ブランチ追随・CI/検証修正・負荷調整等）には期限を付けずその場で処理または作業担当へ割り当てる。

| 待つもの | 設定 | 何が起きるか | いつ選定に戻るか |
| --- | --- | --- | --- |
| 先行WIの終了 | `atk wi set-dependencies <WI> --add <先行WI>...`（他WIの採否判定が仕事のWIはデッドロック防止のため先行成果必須分のみ依存に入れる） | 先行WI終了まで`blocked`になる | 先行WI終了後の次選定 |
| 既知の到来時刻（枠回復・公開予定日等） | `--cooldown-until <時差付き時刻> --cooldown-reason <根拠と出所>` | 期限まで`blocked`になり一覧へ根拠が並ぶ | 期限経過後の次選定 |
| 時刻不明の外部事象（上流公開等） | `--recheck`＋本文の`## 再確認の手順`（エージェントは日付を手動選択しない） | 24時間後期限と`cooldown_recheck`回数が設定される | 期限後の次選定（成立なら割当、未成立なら`--recheck`再設定） |
| ユーザーの回答（判断・資料・認可） | 事前承認型UWI保存＋元項目への`depends_on`追加 | UWI未回答の間`blocked`になる | UWI回答終了後の次選定 |

- 冷却期限設定は`add`・`edit`・`return-to-inbox`共通であり、無指定`return-to-inbox`は既存待ちを保ち、解除には`--cooldown-until ''`を使う（`adopt`/`reject`は自動解除）。
- `processing`のAWIへ既知期限を付ける見送り（`cooldown_count`）は滞留防止のため3回目が拒否される。
  できた分の採用と残作業別AWI化・不採用・事前承認型UWI依存のいずれかへ確定させる。
  再確認7回以上の`--recheck`項目は`agent-toolkit:process-loop/references/upkeep.md`「キューの再判定（`queue`）」で処置し、見送り理由は`## 処理結果`へ1行だけ残す。

## 押さえ

ユーザーの保留意図の上書きを防ぐためエージェントが項目を押さえる手段は着手の所有（`owner`）だけとし、ユーザーの保留（`hold`）は明示指示時の`--user-instruction`を除き設定・解除しない。

| 手段 | 設定 | 何が起きるか | いつ戻るか |
| --- | --- | --- | --- |
| 着手の所有 | `atk wi start-processing <WI>`または`atk wi add --start-processing` | `processing`になり選定候補から外れる（`edit`や`rm`可、既存待ち保持） | `return-to-inbox`実行時、または所有者ホストで終了確認後の自動解放時 |
| ユーザーの保留 | ユーザーの`atk serve`または`atk wi hold` | ユーザーが解くまで選定候補から外れる | ユーザーが`atk wi unhold`または画面で解除した時 |

担当交代の後任や圧縮・再開会話は、所有を持つ会話から`processing`項目へ`atk wi start-processing`を実行して所有を引き継ぐ。

### 所有の判定

一時停止中の作業に別担当が重複着手する害を防ぐため所有に時間期限は設けず、所有者ホスト上の`atk wi list`・`atk status`・スーパーバイザー・`agents_server`照会が次表で生存判定する。

| `owner.kind` | `inbox`へ戻す条件 | 生存（維持）条件 |
| --- | --- | --- |
| `delegate`（一覧表示`lane`含む） | `agents_server`登録消失・明示停止、または保持失効かつ委譲元終了確認 | 登録残存中、または保持失効後も委譲元終了未確認の間 |
| `process_loop` | スーパーバイザー記録の会話IDが別値へ変化 | 会話ID一致かつ稼働中（停止中は再起動保護のため判定保留） |
| `conversation` | 記録された会話プロセスの終了確認 | プロセス存在または照会会話自身の所有 |
| `user` | 自動では戻さない | エージェント側では終了判定しない |

`owner_status`のうち`alive`・`other_host`・`unknown`は選定から外し、別ホスト所有分はオーケストレーターが`atk wi reconcile-remote`で回収する。
`ended`は次の照会で`inbox`へ戻り、24時間超処理中と`unknown`は`atk status`要対応に出てオーケストレーターが処置し、旧版`lease`は自分の会話ID一致時に`owner`へ移行する。

## frontmatterの値

管理状態の破損を防ぐためツール自動管理値（`owner`・`lease`・`cooldown_recheck`・`detailed`・`target_commit`・`submitter_session`）は手入力しない。
承認記録・`adopted_at`・`adopted_components`も同様に手入力せず、すべてCLIサブコマンドで更新する。
`proposal_fingerprint`や`draft_retry_fingerprint`も同じ自動管理値であり、エージェント設定値は次表の効果で選ぶ。

| 値 | 設定すると何が起きるか |
| --- | --- |
| `target_repo`・`target_branch` | 処理対象リポジトリと系統を定め、該当選定にだけ入る |
| `type` / `kind` | `awi`（要望のみ`feature`、逸脱・未達含む`bug`、マージ用は継承）と`uwi`を区別する |
| `depends_on` / `cooldown_until`・`cooldown_reason` | 条件解消または期限到来まで`blocked`になる |
| `source` / `proposal_id` | 起票由来での一覧絞り込み / 同一識別子再投入の冪等確認と改変拒否を行う |
| `question_type`・`choices` / `scope`・`run_skill_report` | UWIの回答形式と選択肢 / 対象作業単位との対応付けを決める |
| `merge_branch`・`merge_ci_workflow`・`merge_local_verification` | マージ用AWIとして取り込み待ちと`atk wi verify-merge`対象にする |
| `repair_kind`・`repair_target` / `alert_keys`・`github_source` | 修復選定の対象特定 / 同一警告や外部報告の重複起票防止に使う |
