# WIの待ちと押さえ、frontmatterの値の効果

WIの待機手段・所有押さえ・主要frontmatterキーの動作を示す。

## 待ちの手段

作業で解ける課題（競合・CI失敗等）には期限を付けず、外部条件待ちだけを下表で表す。

| 待つ対象 | 設定方法 | 選定への復帰条件 |
| --- | --- | --- |
| 先行WIの成果 | `atk wi set-dependencies <WI> --add <先行WI>` | 先行WI終了後。同じリポジトリの先行は、実装が公開され、反映後の観測だけが残った時も復帰 |
| 先行WIの観測の結果 | 上の依存＋`atk wi edit <WI> --recheck`（本文`## 再確認の手順`に、見る結果を書く） | 先行WI終了後（再確認の期限が過ぎても待つ）。先行の公開後の確認が別のAWI（先行の`observed_by`）に分かれていれば、依存に書かれていなくても、その終了まで待つ |
| 既知の到来時刻 | `--cooldown-until <時差付きISO時刻> --cooldown-reason <根拠>`（3回目見送りは拒否） | 期限到来後 |
| 時刻不明の外部事象 | `--recheck`＋本文`## 再確認の手順` | 24時間後の再判定時 |
| ユーザーの回答・認可 | 事前承認型UWI保存＋元項目への`depends_on`追加 | UWI終了後 |

冷却期限の解除には`--cooldown-until ''`を使う。

## 押さえと所有判定

場所はホスト名、OSユーザー、OSの種類で分ける。
所有者の場所で終了を確かめ、プロセス記録がない会話のみ、本文と添付の最後のcommitから24時間以上たてば照合時に解放する。
委譲先の保持期限が切れても再開できる委譲元が生きている間は所有を保つ。

エージェントの押さえは`atk wi start-processing`（または`add --start-processing`）による`owner`所有だけとし、ユーザーの`hold`と分離する。
上の例外を除き所有に固定時間制限はなく、ホスト上の会話プロセス・`agents_server`登録・`process_loop`生存照会で終了が確認された項目は自動で`inbox`へ戻る（別ホスト所有は`atk wi reconcile-remote`で回収する）。

## frontmatterの値

自動管理キー（`owner`・`lease`・`detailed`・`target_commit`・`cooldown_recheck`・`submitter_session`・`adopted_at`・`observes`・`observed_by`・各種`fingerprint`等）は手入力せずCLIに任せる。
公開後の確認で不合格のAWIを通常のAWIに変える時の`observes: ""`だけは、原稿に書く。
基本属性（`target_repo`・`target_branch`・`type`・`kind`・`depends_on`・`cooldown_until`・`cooldown_reason`・`source`・`proposal_id`）はCLIまたは原稿frontmatterで指定する。
UWI用の`question_type`・`choices`・`scope`およびマージAWI用の`merge_branch`・`merge_ci_workflow`・`merge_local_verification`も目的に応じて指定する。

### 優先度

AWIの`priority`は、割り当ての順を`high`・`normal`・`low`で決める（省略は`normal`）。
割り当ての順は`agent-toolkit:process-loop/references/judgments.md`「選定」にある。
登録する人が付け、理由が本文から分かるように書く。
変える時は`atk wi edit`の原稿に`priority: <値>`を書く。

- `high`: 着手が数時間遅れると、決まった期限を過ぎるか、ユーザーの作業が止まり続けるか、データが失われるもの。
  公開・CI・process-loopの進みを妨げる不具合、改善、再発防止、費用や速度の対策は`normal`にする。
- `low`: `agent-toolkit:draft-wi/SKILL.md`「作業中の不具合の登録区分」の区分3に当たる不具合と、ユーザーが後でよいと指定したもの。
  依存の版を止めているAWIのように、修正版の公開へ早く気付くほどよいものは`normal`にする。
  公開の確認は短時間で済むため、間隔を延ばした`--cooldown-until`にせず、`--recheck`で毎日確かめる。
