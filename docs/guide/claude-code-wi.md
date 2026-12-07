# WIの登録と回答

`atk wi add`などのローカル保存に対応した操作は、commitが済んだ時点で結果を返す。
別ホストに届くまでは時間差がある。
一覧・表示・検索は既定でローカルの状態を読み、古い可能性がある場合は最終取得時刻を標準エラーに出す。
最新の受信を待つには`atk wi pull`または読み取りの`--pull`を使い、送信を待つには`atk wi commit`を使う。
以前の同期エラーが表示された場合は、今回のローカル保存の結果とは分けて、案内された回復操作を行う。

登録の確認・変更は、`atk serve`の「設定」の「リポジトリ」で行える。

## WI投入の独立実行

製品の変更・公開とは独立した改善要求は、エージェントが`atk wi submit`で別の投入実行へ引き継げる（入力の形式は[WIの投入](../../agent-toolkit/skills/draft-wi/SKILL.md#入力と受付票)を参照）。
元の作業報告にある受付票は、要求を保存して担当へ渡したことを示す。
投入実行の結果は、投入したエージェントが`--show`で受け取る。
登録したWIはキューに出て、ユーザーの判断が要る時だけ確認のUWIが届く。

受付後の状態は、報告にある要求識別子を使って確認できる。

```bash
atk wi submit --show REQUEST_ID
```

未完了の要求は保持され、再開を担当するAWIがキューに出る。
状態照会で原因と再開先を確認し、成否が不明な要求は重ねて登録しない。
入力の詳細は`atk wi submit --help`を参照する。

## 登録方法

| 登録方法 | 選ぶ場面 |
| --- | --- |
| `atk wi add` | ユーザーが書いた、ユーザー発話の引用節を持たない本文をそのまま登録したい |
| `atk wi add --batch` | 別環境の`atk wi show --all`の出力を複数件まとめて移行・復元したい |
| `/agent-toolkit:atk-mode add-awi-by-user <要求>` | 依頼内容を具体化し、必要な要件確認を対話で行って登録したい |
| `/agent-toolkit:atk-mode process-user-comments` | 登録済みAWIへ込み入ったユーザーコメントを書いた後、質問を対話で済ませて本文を整理し直してから自動処理へ渡したい |
| `atk serve`の新規追加 | 画面から登録したい。種別「一括登録（show形式）」で移行・復元もできる |

対象の作業をモデル別ランチャーで行う場合の終了と再開については、[Claude Codeのモデル別ランチャー](claude-code-guide.md#claude-codeのモデル別ランチャー)を参照。

ユーザーが書いた本文を直接登録する場合は、`atk wi add --body-file <本文ファイル>`を実行する。
`atk wi add --cooldown-until '2026-10-11T12:00:00+09:00' --cooldown-reason '<解除の契機>' --body-file <本文ファイル>`のように、指定時刻まで処理を始めないAWIも登録できる。
解除の契機（上流の公開、利用枠の回復など、期限で解ける理由と日付の根拠）は必須で、`atk wi list`に期限と並んで表示される。
競合の解消やCIの修正のように作業で解ける条件には期限を使わない。

ユーザー発話から通常AWIを起票したい場合はエージェントに `/agent-toolkit:atk-mode add-awi-by-user <要求>` で依頼する。
登録済みのAWIをコメントに沿って整理し直す場合は `/agent-toolkit:atk-mode process-user-comments` を使う。
起票・更新するエージェントとは別の担当が、元の発言と原稿を読み比べ、対象や求めた結果に漏れがないかを確かめる。
確認済みの原稿はそのまま登録し、保存結果を読み戻して確かめる。
以前の `--origin-review` と `--compare-opening-file` は廃止した（指定するとエラーになる）。
確認結果を別ファイルに書き出す必要はない。

巡回で担当が決まっただけのAWIは、エージェントが着手するまでは `inbox` に残り、ユーザーが編集できる。
着手したAWIは `processing` に移る。
着手後に更新があった場合、エージェントは統合・採否の前に更新後の内容を確かめる。

登録済みAWIの原文・対象・目的・完成条件を変える場合は、ユーザーが本文を直接編集せず、コメント欄に変更を書いてエージェントへ上記の更新を依頼する。
原要求に関係しない変更は、ユーザーが検収なしで実行できる。
再処理抑制期限だけを変える例は `atk wi edit <ファイル名> --cooldown-until <日時> --cooldown-reason <解除の契機>`。
`--cooldown-until ''`で期限と契機を外す。
処理を一時的に止めるには`atk wi hold <ファイル名>`、再開するには`atk wi unhold <ファイル名>`を使う。
処理中の項目は保留せず、変更内容を新しいAWIとして登録する。

AWIの`## ユーザーコメント`に込み入った指摘を書き、自動処理の中で質問の往復が増えそうな時は、`/agent-toolkit:atk-mode process-user-comments`を起動する。
ユーザーコメント付きの未処理AWIについて、対話で質問を済ませて本文を書き直す（手順は[process-user-comments](../../agent-toolkit/skills/process-user-comments/SKILL.md)を参照）。
コメントを書いた直後に`atk serve`の画面か`atk wi hold`で保留しておけば、起動までの間に自動処理が古い本文のまま着手しない（保留中の項目も対象に含み、元から保留だった項目は保留のまま残す）。

目的・範囲・選好・認可など、ユーザーの判断が必要な点は対話で尋ねられる（確認する段階と条件は[add-awi-by-user](../../agent-toolkit/skills/add-awi-by-user/SKILL.md)を参照）。
機能の追加・変更で役立つ関連機能がある場合は、推奨の理由を受け取り、その場で今回の範囲に含めるかを選べる。
モードを選ぶ引数や、本文を書く前の一律の最終承認は不要である。

## UWIへの回答と状態確認

未回答のUWIは`atk wi answer`で順に確認して回答できる。
ファイル名と回答を指定する場合は次の形式を使う。

```bash
atk wi answer <UWIファイル名> '<回答本文>'
```

エージェントが実施済みの対応への承認を求めるUWI（本文の先頭に`question_type: post-approval`）では、「その対応で問題無い」と回答すると保存時に完了する。
それ以外の回答は、次の処理でエージェントが元の作業へ反映する。
処理中の会話へ「UWI回答した」と伝えると、同じ実行で反映される。

無人実行の作業結果の報告（表題が`報告:`で始まる事後承認型のUWI）は、`この対応で問題ありませんか？`に答える。
「その対応で問題無い」で完了し、「問題がある」なら回答欄に是正内容を書くと、次の処理でエージェントが反映する。
報告元の実行は回答を待たずに終わっている。
使い方の案内や資格情報の所在の通知（`question_type: report`）は回答を求めない。
保存した時点で完了し、未回答のUWIの一覧には出ず、`atk wi show <UWIファイル名>`や`atk serve`の詳細で読める。
回答が必要なのは、未回答の一覧に出るUWIだけである。

項目の確認には次の指定を使う。
対象はカレントディレクトリのリポジトリで、全リポジトリを確認する場合は`--target-repo=all`を加える。

- `atk wi list --status=active`: 現在の項目
- `atk wi list --status=processable`: 自動処理へ渡せる項目
- `atk wi list --type=uwi --answered=no`: 未回答のUWI
- `atk wi list --source=human`: sourceが無い項目（`atk serve`の画面から作った項目など、人が書いた項目）。
  `--source=agent`はsourceがある項目（エージェントが起票した項目）、`--source=all`は指定なしと同じ。
  それ以外の値は完全一致（例: `--source=session-review`）、`!`付きは否定（例: `--source=!session-review`）で、`show`・`grep`と一括操作の`--all`でも同じ
- `atk wi list --merge-branch yes`: implementで実装を終えた取り込み待ちのマージ用AWI。
  implementは`source`を書き換えないので、`--source=implement`ではなくこの指定で探す
- `atk wi grep --summary-only --state=all <語>`: 一致した項目の表題・一致行数・状態を1件1行で表示。
  本文を比べるには`atk wi show`を使う

## 処理対象と検証OS

`atk config repos`で登録済みリポジトリと属性を一覧表示する。
`edit`は編集の許可、`process_loop`はprocess-loop（`atk wi process-loop`）の対象、`platforms`はテストを実行するOSを表す。
`platforms`を省略した登録は`linux,windows`となり、リポジトリの内容から自動判定される値ではない。
テストをWindowsで実行する対象は、次のように変更できる。

```bash
atk config repos set github.com/ak110/gv --platforms windows
atk config repos set github.com/ak110/lc --platforms windows
```

この指定は他の属性を変更しない。
Linux上のエージェントは、その環境で可能なクロスビルドなどを確認し、テストの合否はWindowsのCIで判断する。
gv・lcはLinuxでも開発用のコンパイル確認ができるため、`platforms windows`はLinuxでの作業自体を禁止する設定ではない。
Linuxで行うテストも検証へ含めたい場合は`--platforms linux,windows`を使う。

## ブランチの系統

リリース済みのバージョンを直す保守ブランチと次のリリースに向けた開発ブランチのように、継続して作業が入るブランチが2つ以上あるリポジトリでは、それらのブランチを「系統」として登録する。
登録すると、WIが宛先の系統を持ち、process-loopが系統ごとに処理する。
系統を登録しないリポジトリの動作は変わらない。

```bash
atk config repos set ~/project-a --branches release-1.x,main --default-branch main --merge-from main=release-1.x
atk config repos list
```

- `--branches`: 系統にするoriginのブランチ名。
  originに無い名前は登録できず、登録にはローカルのパス（`--path`）が必要
- `--default-branch`: 系統を指定しないWIの宛先（既定の系統）。
  新しい要求の多くが入るブランチ（通常は次のリリースに向けた開発ブランチ）を選ぶ
- `--merge-from`: `<取り込む側>=<取り込み元>`の組。
  取り込む側はリリースの前に取り込み元をマージする。
  保守ブランチの修正を次のリリースへ持ち込むため、通常は`<開発ブランチ>=<保守ブランチ>`とする

`--branches ""`で系統の登録を外せる（既定の系統と取り込み元も外れる）。
登録から外した系統を宛先に持つWIは、`atk wi list`で`blocked_reason=branch-unregistered`の着手不能になる。

WIの宛先は`atk wi add --target-branch <系統>`か本文frontmatterの`target_branch`で指定し、省略すると既定の系統になる。
登録済みのWIの系統は、`atk wi edit`で本文frontmatterの`target_branch`を書き換えて変更できる。
両方の系統に必要な修正は取り込み元の系統（保守ブランチ）へ1件だけ登録し、取り込む側のリリース前のマージで反映する。
`atk wi list`・`atk wi show --all`・`atk wi grep`は`--target-branch <系統>`で対象を限定できる。
`--target-branch=auto`は、現在の作業ツリーが追跡するブランチの系統に限定する。

process-loopは系統ごとに処理し、登録パスの作業ツリーのブランチは切り替えない（処理の単位とCI監視の分担は[巡回の所有の設計](../development/design-process-loop-ownership.md)を参照）。
`/agent-toolkit:atk-mode process-wi`を手動で起動する場合は、処理したい系統を追跡する作業ツリーで起動する。

## process-loop

`atk wi process-loop run` で、登録リポジトリのWIを処理するスーパーバイザーを前景で起動する。
スーパーバイザーはLLMのオーケストレーターのセッションを起動し、担当のturn終了などの契機でオーケストレーターを起こし、オーケストレーターを交代させ、止める。
新着WIの選定、レーンの担当の起動と検収、統合と公開の時機、ユーザーへの知らせはオーケストレーターが判断する。
同じOSアカウントで動くのは1つだけで、2つ目の起動は終了コード0で戻る。
記録の場所、停止と再起動の扱いは`atk wi process-loop run --help`を参照。

今の処理状況を横断で見るには `atk status` を使う。
対象は、ローカルのcloneやworktreeを関連付けて巡回を有効にした登録先に限り、系統の登録があれば系統別に表示する。
要対応、対象別のWI件数、レーンとセッション、取得できなかった情報を分けて表示する。
`atk status --target-repo ~/project` でその対象に限定できる。
既定ではローカルの情報だけを読み、private-notesの最新の内容が必要な時だけ `--pull` を指定する。
`atk wi process-loop status` はスーパーバイザー自身の稼働と、process-loop画面と同じ直近3時間・30分の採用件数（マージ用AWIを除く値と含めた値）を表示する別のコマンドである。

公開GitHubリポジトリの開いているIssueとPRの取り込みは、登録ごとに有効にできる（初期値は無効）。

```bash
atk config repos set github.com/OWNER/REPO --github-issues
```

process-loopのオーケストレーターは、スーパーバイザーが30分ごとに渡す期日で、`process_loop`が有効でローカルの作業ツリーがある各リポジトリのCI失敗を`atk wi check-alerts`で確かめる。
取り込みを有効にしたGitHubのリポジトリでは、同じ実行でIssue・PRも取り込む。
手動で`atk wi check-alerts`を実行した場合も同じで、CI失敗を確かめ、取り込みを有効にした登録ではIssue・PRも取り込む。
CIかIssue・PRの取得に失敗すると、理由を示して終了コード1で終わる。
`gh`はGitHubでの認証が必要で、`gh auth status --hostname github.com`で確認できる。
非公開のリポジトリや公開を確認できないリポジトリからは取り込まない。

信頼する作成者のIssueはAWIにし、それ以外のIssueとPRは取り込みの可否を尋ねるUWIにする。
信頼する作成者のPRは取り込まない。
初期値として個人リポジトリは所有者だけを、組織リポジトリは誰も信頼しない。
変更するには同じ登録に`--github-issue-trusted-authors OWNER,ACCOUNT`を指定する。
空文字列は誰も信頼せず、`@default`は既定に戻す。
`--no-github-issues`で取り込みを無効にする。

### process-loopへの介入と停止

様子がおかしい時は、会話で`/agent-toolkit:atk-mode intervene <気になった事象>`を起動する。
その会話が記録と担当の会話を読んで事実を示し、合意した内容を`atk wi process-loop tell`でオーケストレーターへ伝える。
優先区分の変更は`atk wi set-priority`を直接使える。
新しい依頼はAWIとして登録すればオーケストレーターの選定に入る。

`atk wi process-loop stop`はオーケストレーターを区切りで止め、スーパーバイザーも終える。
担当とリースは残り、次の`run`のオーケストレーターが読み直して続ける。

### Linuxでサービスとして常駐させる

Linuxでは、process-loopのスーパーバイザーをsystemdのユーザーサービス`atk-process-loop.service`として常駐させられる。
`atk serve`の設定画面で`process_loop_service`を`true`にして保存するか、`atk config set process_loop_service true`を実行すると、その場でサービスが起動する。
SSH先のホストも、設定画面でホストを選べば同じ操作で切り替えられる。
サービスは異常終了した時とPCを再起動した時に自動で起動し直す。
再起動の前に動いていたオーケストレーターは止まったものとして扱われ、スーパーバイザーが後任を起動して処理を続ける。

有効にする前に、次の2点を確かめる。

- 端末から`atk wi process-loop run`を起動していれば、`atk wi process-loop stop`で止めておく。
  動いたまま有効にするとエラーになり、設定は変わらない。
- ログインしていない間もサービスを起動できるよう、lingerを有効にする。
  atkが自動で有効にできない端末では、エラーが示す`sudo loginctl enable-linger <ユーザー名>`を実行してから、もう一度保存する。

サービスの状態も`atk wi process-loop status`で確認できる。
常駐をやめるには`process_loop_service`を`false`にする。
`atk wi process-loop stop`で止めた場合はサービスが有効のまま残るため、PCを再起動すると再び起動する。
