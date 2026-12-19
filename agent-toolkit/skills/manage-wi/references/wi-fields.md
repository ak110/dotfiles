# WIの待ちと押さえ、frontmatterの値の効果

WIの待機手段・所有押さえ・主要frontmatterキーの動作を示す。

## 待ちの手段

作業で解ける課題（競合・CI失敗等）には期限を付けず、外部条件待ちだけを下表で表す。

| 待つ対象 | 設定方法 | 選定への復帰条件 |
| --- | --- | --- |
| 先行WIの成果 | `atk wi set-dependencies <WI> --add <先行WI>` | 先行WI終了後 |
| 既知の到来時刻 | `--cooldown-until <時差付きISO時刻> --cooldown-reason <根拠>`（3回目見送りは拒否） | 期限到来後 |
| 時刻不明の外部事象 | `--recheck`＋本文`## 再確認の手順` | 24時間後の再判定時 |
| ユーザーの回答・認可 | 事前承認型UWI保存＋元項目への`depends_on`追加 | UWI終了後 |

冷却期限の解除には`--cooldown-until ''`を使う。

## 押さえと所有判定

エージェントの押さえは`atk wi start-processing`（または`add --start-processing`）による`owner`所有だけとし、ユーザーの`hold`と分離する。
所有に固定時間制限はなく、ホスト上の会話プロセス・`agents_server`登録・`process_loop`生存照会で終了が確認された項目は自動で`inbox`へ戻る（別ホスト所有は`atk wi reconcile-remote`で回収する）。

## frontmatterの値

自動管理キー（`owner`・`lease`・`detailed`・`target_commit`・`cooldown_recheck`・`submitter_session`・`adopted_at`・各種`fingerprint`等）は手入力せずCLIに任せる。
基本属性（`target_repo`・`target_branch`・`type`・`kind`・`depends_on`・`cooldown_until`・`cooldown_reason`・`source`・`proposal_id`）はCLIまたは原稿frontmatterで指定する。
UWI用の`question_type`・`choices`・`scope`およびマージAWI用の`merge_branch`・`merge_ci_workflow`・`merge_local_verification`も目的に応じて指定する。
