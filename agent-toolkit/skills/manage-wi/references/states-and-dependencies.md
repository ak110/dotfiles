# キューの状態と依存の形式

process-loop・`atk serve`・別セッションが同じキューを扱うため、処理担当は最新の状態・依存・所有を確かめる。

| 操作 | 読む節 |
| --- | --- |
| 候補を数える、複数の本文を比べる | 「状態と一覧集合」[複数件の`atk wi show`の取得](agent-toolkit:atk-mode/SKILL.md#複数件のatk-wi-showの取得) |
| 取得、移管、保留・編集 | [状態遷移](agent-toolkit:atk-mode/SKILL.md#状態遷移)[保留と本文修正](agent-toolkit:atk-mode/SKILL.md#保留と本文修正) |
| 先行成果、時間、本人の入力を待つ | 「着手不能要因の分類」から「依存と冷却時間」か[承認型UWIと元項目](agent-toolkit:atk-mode/SKILL.md#承認型uwiと元項目)へ |
| 回答済みUWIを扱う、項目を終了する | [回答済みUWIの取り込み](agent-toolkit:atk-mode/SKILL.md#回答済みuwiの取り込み)[終了](agent-toolkit:atk-mode/SKILL.md#終了) |
| 対象リポジトリとキューを操作する | 「対象リポジトリとprivate-notesの区別」。委譲先は「委譲先によるprivate-notesへの反映」も使う |

最後まで確認する責任は原則7、不可逆操作の確認は原則4、採用後の効果は[採用済みAWIの効果記録](../../process-wi/references/effect-records.md#採用済みawiの効果記録)に従う。

## 状態と依存

WIの保存先は`private-notes/yyyy/MM/<filename>`に固定し、種別と保存状態はfrontmatterの`type`と`state`で表す。
本文は`atk wi show <WIファイル名>`で取得し、保存先の解決はCLIに任せる。
状態を遷移しても、ファイルパス、内部キー、画面のURLは同じ値を保つ。
処理中の項目の変更は[保留と本文修正](agent-toolkit:atk-mode/SKILL.md#保留と本文修正)を使う。

重要フラグはfrontmatterの`important: true`で表し、キーの省略はfalse、解除はキーの削除とする。
一覧、検索、全件表示、Web画面の一覧では、重要度のフィルター`all`、`yes`、`no`を使える。
重要フラグは通常の`agent-toolkit:atk-mode`の作業`process-wi`の選定、優先度、状態遷移に影響せず、ユーザーが対象集合として明示した時だけ参照する。

選定の優先度は、重要フラグとは別の優先区分（frontmatterの`priority: urgent`と本文の「優先の根拠」節）で表す。
urgentは、処理を後に回すと具体的な損失が続く項目（処理の停止や遮断、誤った判断や成果物、エンドユーザーの環境での継続的な失敗、データ損失の危険など）に限り、観測した影響、観測条件と根拠の所在、解除条件を示せる時だけ付ける。
バグという分類や改善の期待は、損失の根拠から外す。
起票時はWI投入担当が、処理中に新たな影響や解消を観測した時は処理担当が、`atk wi set-priority`で付与、更新、解除する。
区分の無い項目は通常の扱いとする。
処理可能な候補は全件を選び、処理可否と順序は`agent-toolkit:process-wi/references/process-wi-selection-allocation.md`に従う。

## 状態と一覧集合

| 分類 | 値 | 意味 |
| --- | --- | --- |
| 保存状態 | `inbox` | 次の処理主体による取得を待っている。依存が未解決なら`blocked`と判定する |
| 保存状態 | `processing` | `agent-toolkit:atk-mode`の作業`process-wi`などが取得し、処理を進めている |
| 保存状態 | `hold` | ユーザーかエージェントが編集中のため、自動処理の対象から外れている |
| 保存状態 | `adopted` | 採用した要求の実施が完了した |
| 保存状態 | `rejected` | 全ての要求を採用しないことが確定した |
| 導出判定 | `ready` | 全ての依存先が終了し、UWIの回答、metadata、計画が有効で着手できる |
| 導出判定 | `blocked` | 依存の未完了、cooldownの未到来、metadataの不備で着手できない。回答が未保存のUWI自身も`blocked`とする |
| 一覧集合 | `active` | `inbox`、`processing`、`hold`の総称。未終了の項目を一覧する範囲 |
| 一覧集合 | `processable` | `inbox`と`processing`の総称。着手できるか（`ready`）は個別に判定する |

今処理すべき項目の重複は、`active`の項目の本文同士を比べて確かめる。
過去の同様の要求は、`--state=all`で終了済みの項目も含めて取得して確かめる。
`agent-toolkit:atk-mode`の作業`process-wi`は`processable`の項目だけを候補の選定、優先度の評価、依存の判定、個別指示の読み取りの対象にする。

## 依存と冷却時間

`depends_on`は、先に終了させておくべきキュー項目のファイル名を持つ。
先行する項目の成果物が無いと後続のWIを安全に実施できない時か、完成の判定が成り立たない時に限って設定する。
依存先ごとに、待つ成果物、それが無いと成り立たない工程や完了条件、今の成果物で代替できない理由を後続の項目の本文に書く。
同じファイルの変更、変更範囲の重複、作業順序の好み、共通方針の反映は依存の理由にせず、書き込みの競合と実装の順序はレーンの割り当てで調整する。

依存先には、`target_repo`が異なるリポジトリの項目も指定できる。
同じファイル名の項目が複数の`target_repo`にある時は、依存元と同じ`target_repo`の項目を依存先とし、それが無ければそのファイル名を持つ全ての項目を依存先とする。
依存は`atk wi set-dependencies <filename> --depends-on <filename>`で、`inbox`、`processing`、`hold`の項目へ登録する。
このコマンドは保存状態を変えないため、保留の間に本文の修正と依存の確定をまとめて行える。
依存による`blocked`はメタデータの依存から導く。
冷却時間など別の着手条件は「状態と一覧集合」のとおり別に判定する。

`cooldown_until`はAWIだけに設定する。
初回の投入では`atk wi add --cooldown-until <タイムゾーン付きISO 8601日時>`で指定する。
既存の`inbox`か`hold`のAWIへは`atk wi edit <filename> --cooldown-until <日時>`で設定し、同じ操作に空文字列を渡すと解除する。
UWIに期限が保存されていると着手可否の判定で不正な期限になるため、同じ操作で解除する。
期限の時刻を過ぎた後は、他に続けられない理由が無ければ`ready`になる。

先送りを選ぶ前に、`agent-toolkit:confirm-with-user/SKILL.md`「確認要否の判定」と`agent-toolkit:draft-wi/references/origin-and-approval.md`「由来と承認」を適用する。
待てば解決する見込みは、既知の解除時刻、提供予定、同じ条件の一次情報や実際の観測といった具体的な根拠で判断する。
解決の保証までは求めず、任意に決めた再確認日や将来のAPIの追加の可能性は根拠から外す。

## 着手不能要因の分類

| 解除される契機 | 該当する要因 | 設定方法 |
| --- | --- | --- |
| 時間の経過のみ | レート制限のバックオフ、再試行間隔の待機、指定期日の到来待ち、解決する見込みの根拠がある外部成果の再確認までの待機 | `cooldown_until`を設定する |
| 実在する先行キュー項目の終了 | 先行するキュー項目の成果待ち。別リポジトリの成果物でも、先行項目の終了を同じキューで追跡できればここに当たる | その項目のファイル名を`depends_on`へ直接加える |
| ユーザーからの回答 | ユーザーだけが決める判断、提供できる資料や観測結果、実施できる操作の完了待ち。別環境の実機でしか取れない観測も含む | `agent-toolkit:draft-wi/references/uwi-format.md`の事前承認型の書式でUWIを保存し、元の項目の`depends_on`へ加える（本書[承認型UWIと元項目](agent-toolkit:atk-mode/SKILL.md#承認型uwiと元項目)） |

UWIは、ユーザーの判断、資料の提供、操作が必要なことを根拠に起票し、1件で1つの問いを扱う。
起票の要否は環境の違いではなく、ユーザーだけが出せる入力や認可の不足で決める。
既に認可を得た操作はUWIにせず、`agent-toolkit:atk-mode`の作業`process-wi`の外部操作の手順で実施する。
一連の作業が終わった後に必要なユーザー側の対応は、`agent-toolkit:confirm-with-user/references/delivery.md`「手段の選択」でUWIの登録の要否を決める。
登録する場合は、関連するAWIの完了工程に登録の予定を書き、そのAWIの担当がUWIの保存を確かめる。

先行項目を別環境へ移して元の項目を削除するなど、元のキューでは先行項目の終了を追跡できないと事前に分かっている場合は、`depends_on`を設定しない。
後続の本文に、対象リポジトリ、待つ成果物、反映を確かめる条件と確認先、成立後の作業を書く。
暫定規範の終了を同じ理由で追跡できない場合も、番号の所在ではなく成果物に保護が反映されたことを確かめてから削除する。

外部成果を待つ`cooldown_until`は、再確認までの待機だけを解く。
外部の解除条件と解除後の作業をAWIの本文へ残し、期限の時刻を過ぎた時に条件を確かめる。
未反映なら着手せず、解決の見込みを見直す。
公開日が決まっていなくても、解決する見込みの根拠があり必要な判断が済んでいれば、次の再確認の時点を設定できる。
見込みを確かめられない時はcooldownを設定せず、見送り、別案、外部の変更待ちの扱いを事前承認型UWIで確認する。

## 対象リポジトリとprivate-notesの区別

作業の対象リポジトリと、AWI、UWI、処理対象WI一覧を保管するprivate-notes（`atk config get private_notes`が返すリポジトリ）は区別し、報告でリポジトリのパスや状態を書く時はどちらかを明記する。

- 変更対象の特定、差分の確認、commit、変更の退避や巻き戻しは、依頼が指定した対象リポジトリの作業ツリーで行う。
- private-notesへの変更は、`atk wi`、`atk wi-processing-lists`、`atk serve`を通じて行う。
  `atk`がGit履歴の分岐やrebaseの失敗を報告し、再実行でも解消しない時に限り、その出力が示す回復手順の範囲で`git`を直接実行し、前後の状態と実施した操作を報告する。
  回答やユーザーコメントが競合したら、その本文と、それを前提とした状態・処理結果を一緒に確認する。
  現行の回答に適用できない旧結果は採らず、必要なら再処理へ戻す。
  回答が同じなら有効な結果を保つ。
  旧結果はGit履歴に残す。
  private-notesは常駐の`atk wi process-loop`、`atk serve`、別のセッションが並行して更新するため、回復手順の範囲でも`atk worktree-stash`、`git stash`、未コミット差分の破棄は行わない。
- AWIとUWIは、`atk config get private_notes`が返す作業ツリーへ直接投入する。
  別に作った作業ツリーのローカルcommitは、ユーザーと後続のセッションが確認できないままになる。
- private-notesの未コミット差分（年月ごとの固定ディレクトリのWIや処理対象WI一覧を含む）は`atk wi commit`で確定する。
  作業ツリーがクリーンでないことでコマンドが失敗しても差分を退避せず、同じコマンドで確定するか、差分を持つ別のプロセスの終了を待つ。
- 委譲先へ伝える「push不可」は対象リポジトリへの`git push`の禁止であり、`atk`がprivate-notesへ内部で行うcommitとpushは対象外である。
- ユーザーは外部のエディターでキューのファイルを直接編集してよく、生じた未コミットの変更は`atk wi commit`で確定する。

## 委譲先によるprivate-notesへの反映

委譲先は、状態を変える`atk wi`を反映を抑止するオプション無しで実行する。
`atk wi adopt`や`atk wi reject`を`--skip-push`付きで実行すると、その呼び出しから裏の同期を起動しない。
最後の変更操作を`--skip-push`なしで実行しても、裏の同期を起動するだけで共有先への到達は待たない。
最後の変更操作も`--skip-push`を使った場合は、`atk wi commit`で送信する。
共有先への到達を確認してから次へ進む必要がある場合は、`atk wi commit`でその場で送信する。
未pushのcommitが残ると、別のセッションとの同期で履歴が分岐する。
`atk wi-processing-lists commit`による処理対象WI一覧と付属記録の保存は対象外とし、抑止の指定は保存を指示する各手順に従う。

## 状態遷移

[状態遷移](agent-toolkit:atk-mode/SKILL.md#状態遷移)を使う。

## 保留と本文修正

[保留と本文修正](agent-toolkit:atk-mode/SKILL.md#保留と本文修正)を使う。

## 承認型UWIと元項目

[承認型UWIと元項目](agent-toolkit:atk-mode/SKILL.md#承認型uwiと元項目)を使う。

## 回答済みUWIの取り込み

[回答済みUWIの取り込み](agent-toolkit:atk-mode/SKILL.md#回答済みuwiの取り込み)を使う。

## 終了

[終了](agent-toolkit:atk-mode/SKILL.md#終了)を使う。

## 複数件の`atk wi show`の取得

[複数件の`atk wi show`の取得](agent-toolkit:atk-mode/SKILL.md#複数件のatk-wi-showの取得)を使う。
