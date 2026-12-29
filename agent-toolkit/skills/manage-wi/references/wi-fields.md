# WIを待たせる手段、自分の担当にする手段（着手）、frontmatterの値の効果

WIの待機手段・着手・主要frontmatterキーの動作を示す。

## 待ちの手段

作業で解ける課題（競合・CI失敗等）には期限を付けず、外部条件待ちだけを下表で表す。

| 待つ対象 | 設定方法 | 選定への復帰条件 |
| --- | --- | --- |
| 先行WIの成果 | `atk wi set-dependencies <WI> --add <先行WI>` | 先行WI終了後 |
| 先行WIの観測の結果 | 上の依存＋`atk wi edit <WI> --recheck`（本文`## 再確認の手順`に、見る結果を書く） | 先行WI終了後（再確認の期限が過ぎても待つ）。先行の`公開後の確認`が別のAWI（先行の`observed_by`）に分かれていれば、依存に書かれていなくても、その終了まで待つ |
| 既知の到来時刻 | `--cooldown-until <時差付きISO時刻> --cooldown-reason <根拠>`（3回目見送りは拒否） | 期限到来後 |
| PyPIかnpmの新しいバージョンの公開 | `--wait-release <pypi\|npm>:<名前>@<確かめ終えたバージョン>`（反復可）＋本文`## 再確認の手順` | 1日1回の点検で、公開から1日以上たった安定版のどれかが指定より新しくなった後（変わったバージョンは本文の`## 追記: 上流の新しいバージョン`に残る） |
| ほかの時刻不明の外部事象（続いているか日ごとに確かめるものを含む） | `--recheck`＋本文`## 再確認の手順` | 24時間後の再判定時 |
| ユーザーの回答・認可 | 事前承認型UWI保存＋元項目への`depends_on`追加 | UWI終了後 |

`--wait-release`は、最も新しい安定版が上がった時だけ気付く。
旧い系列への修正済みバージョン、勧告の取り下げ、GitHubだけでの公開のように、PyPIかnpmの最も新しいバージョンが上がらない変化は`--recheck`で待つ。
`--wait-release`には、WIの条件に関わるパッケージだけを書く（無関係なバージョンが出るたびに着手することになる）。
バージョンが変わらない間は着手されないため、バージョンを待たずに進められる作業は先に済ませるか、別のWIに分ける。
バージョンは変わったが条件に届かない時は、本文の追記にあるコマンドで、確かめたバージョンから待ち直す。

冷却期限の解除には`--cooldown-until ''`を使う。

マージキューから戻されたブランチのWIは、ブランチを渡した場所が直すため、戻ってから1時間はほかの場所の候補に出ない（`blocked_reason=rework-elsewhere`）。
1時間たっても渡した場所が着手しなければ、どの場所でも着手できる。

## 自分の担当にする操作と所有判定

場所はホスト名、OSユーザー、OSの種類で分ける。
所有者の場所で終了を確かめ、プロセス記録がない会話のみ、本文と添付の最後のコミットから24時間以上たてば所有の確認時に解放する。
委譲先のプロセスが終わっていても、再開できる委譲元が生きている間は所有を保つ。

エージェントの着手は`atk wi start-processing`（または`add --start-processing`）による`owner`所有だけとし、ユーザーの`hold`と分離する。
上の例外を除き所有に固定時間制限はなく、ホスト上の会話プロセス・`agents_server`登録・`process_loop`生存照会で終了が確認された項目は自動で`inbox`へ戻る（別ホスト所有は`atk wi reconcile-remote`で回収する）。

## frontmatterの値

次のキーはCLIに任せる: `owner`・`lease`・`rework`・`next_step_missing`・`detailed`・`target_commit`・`cooldown_recheck`・`upstream_releases`など。
`submitter_session`・`adopted_at`・`observes`・`observed_by`と各種の`fingerprint`も同じである。
`公開後の確認`で不合格のAWIを通常のAWIに変える時の`observes: ""`と、確認のAWIが待つブランチを後から変える時の`observes_branch: <ブランチ>`だけは、原稿に書く。
原稿のfrontmatterには、`target_repo`・`target_branch`・`kind`・`priority`・`source`・`proposal_id`と、マージAWI用の`merge_branch`・`merge_ci_workflow`・`merge_local_verification`を書ける。
`type`・`depends_on`・`cooldown_until`・`cooldown_reason`と、UWI用の`question_type`・`scope`は、`atk wi add`の同じ名前のオプション（`--depends-on`など）で指定する。
UWIの`choices`は、`--question-file`のJSONに書く。

### 優先度

AWIの`priority`は、割り当ての順を`high`・`normal`・`low`で決める（省略は`normal`）。
同じ優先度では登録の古い順に割り当てる（`agent-toolkit:process-wi/references/selection.md`「選定」）。
登録する人が付け、理由が本文から分かるように書く。
変える時は`atk wi edit`の原稿に`priority: <値>`を書く。

- `high`: 着手が数時間遅れると、決まった期限を過ぎるか、ユーザーの作業が止まり続けるか、データが失われるもの。
  検証・公開・担当の起動のどれかが今止まっていて、回避できない不具合も含める。
  止まっている記録（失敗した操作と時刻）を本文に書き、解消したら`normal`に戻す。
  遅いだけのもの、改善、再発防止、費用や速度の対策は`normal`にする。
- `low`: ユーザーの操作を増やさずに回避でき、成果やデータを失わず、チェックや集計の結果も欠けない不具合、ユーザーが後でよいと指定したもの、余った利用枠で行う改善の仕事から作るもの（`source: surplus-improvement`）。
  ユーザーの依頼（`agent-toolkit:draft-wi/SKILL.md`「作業中の不具合の登録区分」）と`kind: feature`は、ユーザーが後でよいと求めた時だけ`low`にする。
  依存のバージョンを止めているAWIのように、修正済みバージョンの公開へ早く気付くほどよいものは`normal`にする。
  公開の確認は、間隔を延ばした`--cooldown-until`にせず、PyPIかnpmの新しいバージョンなら`--wait-release`、ほかは`--recheck`で待つ。
