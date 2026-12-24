# WIの登録と回答

作業を頼むときはAWIを[登録](#登録方法)する。
質問や報告を受け取ったときは[UWIを確認して答える](#uwiへ回答する)。
画面での操作は[atk serve](claude-code-serve.md#ワークアイテムの閲覧検索回答)、別ホストに結果を確認できない場合は[同期](#同期のタイミングとローカル操作)を確認する。

## 登録方法

まず次の一覧から、対話・画面・CLIのいずれかを選ぶ。

| 登録方法 | 選ぶ場面 |
| --- | --- |
| `atk wi add` | 自分で書いた本文（ユーザー発話の引用節なし）をそのまま登録したい |
| `atk wi add --batch` | 別環境の`atk wi show --all`出力を複数件まとめて移行・復元したい |
| `/agent-toolkit:atk-mode add-awi-by-user <要求>` | 依頼内容を具体化し、必要な要件確認を対話で済ませて登録したい |
| `/agent-toolkit:atk-mode process-user-comments` | `inbox`か`hold`のAWIへ込み入ったコメントを書いた後、対話で本文を整理し直したい |
| `atk serve`の新規追加 | ブラウザー画面から登録したい。種別「一括登録（show形式）」で移行・復元もできる |

モデル別ランチャーで作業した場合の自動終了と再開は[Claude Codeのモデル別ランチャー](claude-code-guide.md#claude-codeのモデル別ランチャー)を参照。

### 別環境へ経緯を残して移す

`atk wi add --batch`と画面の一括登録では、添付ファイルは移らない。
経緯のあるWIは、移送先で経緯の保存と照合が終わるまで、移送元の`atk wi rm`を実行しない。
削除まで自動で行うバッチは使わない。
添付の相対パスは、移送元と移送先のそれぞれで`private-notes`のルートからたどる。

1. 添付一覧は移送元の `atk wi show --all`（`--history` なし）で確認する。
2. 許可された環境間で、一覧の相対パスにある添付を `history-source.md` など別の名前で渡す。
   `history.md` は移送先で今後の経緯に使う予約名である。
3. 移送先で登録結果のWI名を確かめ、`atk wi attach <移送先のWI名> <history-source.mdのパス>`で保存する。
   `atk wi attachments <移送先のWI名>`で保存先を確認し、保存したファイルと移送元のファイルのSHA-256を比べる。
   移送元で経緯が増えたときや照合できないときは、元の項目を残す。
   別送分は通常の添付として読み、移送先で追加された経緯は`--history`で読む。

### コマンドで直接登録・編集する

自分で書いた本文を登録するには`--body-file`を使う。
指定時刻まで処理を始めない場合は`--cooldown-until`とその時刻の根拠（`--cooldown-reason`、必須）を付ける。

```bash
atk wi add --body-file <本文ファイル>
atk wi add --confirm-plan --body-file <本文ファイル>
atk wi add --cooldown-until '2026-10-11T12:00:00+09:00' --cooldown-reason '<その時刻の根拠>' --body-file <本文ファイル>
```

- 方針を確認してから進めるAWI（`--confirm-plan`）: frontmatterに`confirm_plan: true`を付けて登録する。
  `process-loop`や`process-wi`が詳細化と実装の前に方針案をUWIスレッドで提示し、合意を得てから進める（UWI・`--batch`・`--detailed`とは併用できない）。
  提供中の機能を止めるなど、製品の使い方が変わる変更の範囲をエージェントが決めたAWIには、エージェントもこの印を付ける

- 抑制期限（cooldown）の使い方: 利用枠の回復時刻や公開の予定日のように時刻が分かる待ちに使う（競合の解消やCI修正のように作業で解ける条件には使わない）。
  上流の版の公開のように時刻が分からない出来事を待つときは、本文に`## 再確認の手順`（条件を確かめるコマンドか手順）を書いて`--recheck`を付けると、24時間後の期限の後の選定でオーケストレーターが手順を実行して確かめ、成り立たなければ再び24時間待つ。
  期限だけの変更は`atk wi edit <ファイル名> --cooldown-until <日時> --cooldown-reason <その時刻の根拠>`か`--recheck`、解除は`--cooldown-until ''`で行う
- 一時停止と再開: `atk wi hold <ファイル名>`で保留し、`atk wi unhold <ファイル名>`で再開する。
  保留はユーザーの操作で、エージェントは保留を置かず解かない（会話で明示に指示したときだけ実行する）。
  処理中（`processing`）の項目は保留しない。
  直し方は[対話で起票・コメント反映する](#対話で起票コメント反映する)の「着手前後の編集境界」で選ぶ
- 処理中の項目: 画面か `atk wi list` で所有者の種類・場所（`<ユーザー>@<ホスト>`）・判定・着手からの経過を確認する。
  同じPCでもOSユーザーが異なる場合やWindowsとWSLでは別の場所になる。
  時間だけでは戻らず、所有者の場所でセッションや担当の終了を確認すると `inbox` に戻る。
  長期化・判定不能は `atk status` の要対応を見る。
  `atk wi process-loop status` と `atk config repos` で、所有者の場所に限らず、稼働中の場所に対象のcloneがあり `process_loop` の対象なら、手で戻さず巡回に任せる。
  どこも稼働していないか、稼働中の全場所で対象外と確かめた場合だけ、WI詳細の「inboxへ戻す」を使うか判断する。
  稼働や対象が不明な場所が残れば戻さない

実装は終わっても、公開後にしか確かめられない条件が残る項目は採用になり、「公開後の確認: 」で始まる別のAWIが期日にそれを確かめる。
元の項目の`## 処理結果`には、未確認の条件が残ることと、そのAWIの名前が載る。
確認の結果はそのAWIの`## 処理結果`に載り、不合格なら、そのAWIが直す作業に変わって続く。

マージ用AWIを通常の作業に戻すには、差し替え原稿を次のように書く。
原稿の先頭とメタデータの末尾に `---` だけの行を置き、その間に `merge_branch: ""` を書く。
2つ目の区切りより後に、保存したい本文を書く。

```markdown
---
merge_branch: ""
---

# 差し替え後の作業
```

`atk wi edit <ファイル名> --body-file <原稿> --dry-run` で解除予定を確認し、`--dry-run`を外して保存する。
AWIの本文は原稿の本文に変わり、マージ指定と関連する検証指定が外れる。
対象リポジトリのGitブランチとコミットは変わらない。
エージェントが編集する場合は、原稿に `## ユーザーコメント` 節を含めない。
保存済みのユーザーコメント節が自動で残るのは、エージェント環境に限る。
エージェント環境でない場合は、残したいユーザーコメント節を原稿に含める。

### 対話で起票・コメント反映する

要件の整理や確認をエージェントと対話しながら進める場合は、スキルを使う。

- 新規起票（`/agent-toolkit:atk-mode add-awi-by-user <要求>`）: 目的・範囲・選好・認可など判断が要る点だけを対話で確認し、別の担当が元の発言と原稿を読み比べて漏れを確かめてから登録する（詳細は[add-awi-by-user](../../agent-toolkit/skills/add-awi-by-user/SKILL.md)）。
  関連機能の提案がある場合はその場で範囲に含めるか選べ、本文保存前の一律承認は求めない
- コメントの反映（`/agent-toolkit:atk-mode process-user-comments`）: `inbox`か`hold`のAWIの原文・対象・目的・完成条件を変えるときは、本文を直接編集せず`## ユーザーコメント`に書いて反映を頼む（詳細は[process-user-comments](../../agent-toolkit/skills/process-user-comments/SKILL.md)）。
  コメント直後に`atk serve`か`atk wi hold`で保留しておくと、起動前に古い本文のまま自動着手されない（元から保留の項目は反映後も保留のまま残す）
- 着手前後の編集境界: AWIは、process-loopか手動の`process-wi`が担当のレーンへ割り当てた時に`processing`へ移る。
  冷却期限・回答・別リポジトリの依存先を待つ項目は、割り当てても`inbox`に残る。
  `## ユーザーコメント`の追記とコメントの反映は、`inbox`か`hold`の間だけできる。
  `processing`の項目を直すときは、`atk serve`の詳細に出る`owner`で選ぶ。
  `process_loop`で始まる間は担当がまだ計画を作っていないため、詳細から本文を編集すれば反映される。
  それ以外は計画に間に合わないことがあるため、新しいAWIとして登録する

### 要望を正式配布より先に反映する

対話で登録した要望のうち、現行の機能で守れると判断した方針はAWIの「先行適用」に残る。
登録先のプロジェクトだけに適用するものと、agent-toolkitの利用先に共通するものがある。
原文だけの登録は担当が内容を整理して採否を決めるまで対象にならない。

この機能を導入した環境では、手元の保存分と同期済みの変更を、別のセッションでも開始・再開時、発話時、ツールの操作前に確認する。
未同期の環境や、この機能のない旧版で動くセッションには届かない。
正式な手順が使える環境ではそちらを使う。

訂正や撤回は、該当するAWIにコメントを書いて対話で反映する。
コメントの反映待ち、保留中、採用後、却下後は先行適用から外れる。

## UWIへの回答と状態確認

### UWIへ回答する

未回答のUWIは`atk wi answer`で順に確認して回答できる（ファイル名と回答を直接指定もできる）。

```bash
atk wi answer <UWIファイル名> '<回答本文>'
```

回答が必要なのは未回答一覧に出るUWIだけである。
種別ごとの扱いは次のとおり。

- 事後承認型（無人実行の`報告:`UWIを含む）: 「その対応で問題無い」と回答すると保存時に完了する。
  それ以外の是正回答は、次の処理でエージェントが反映する（処理中のセッションへ「UWI回答した」と伝えると、同じ実行で反映される）
- 会話形式: `atk wi show` では `<!-- atk-uwi-post` の行で形式を確認できる。
  以前の形式は質問・事後承認なら `## 質問`・`## 回答`、回答を求めない報告は `# 報告:` の見出しと本文で表示する
- 質問や異論は同じUWIに書く。
  聞き直されたUWIだけ再び未回答一覧に出る。
  選択肢のない返事には必要な場合だけ返信する。
  話がつけばエージェントが最後の一言を添えて閉じる。
  返事と最後の一言は、確認するか返信するまで`atk serve`の判断待ちに残る（以前の返事の扱いは[判断待ちの連続確認](claude-code-serve.md#判断待ちの連続確認)を参照）。
  未処理・処理中・保留のUWIで最新の投稿が自分の回答か返信の間は、`atk serve`の詳細でその投稿の「編集」を押すと、書き換えるか取り消せる。
  自分で作った質問は、エージェントの投稿がまだない間だけ詳細の「編集」で表題と本文を直せる。
  `atk wi show <UWIファイル名> --section 回答`は自分の回答と返信だけを出す（会話形式のUWIでは時刻付きで並べ、以前の形式では回答欄の本文を出す。自分で作った質問の本文は出ない）。
  エージェントの返事を含むやりとり全体は、`--section`を付けない`atk wi show <UWIファイル名>`か`atk serve`の詳細で読む
- 通知型（使い方案内や資格情報所在の通知）: 回答を求めず、確認するまで`inbox`に残る。
  `atk serve`の通常表示と判断待ちに出るため、詳細を読んで「確認した」を押すか、`atk wi adopt <UWIファイル名>`で採用済みにする。
  未回答一覧には出ず、`atk wi show <UWIファイル名>`や`atk serve`の詳細で読める。
  会話形式の通知には返信もでき、返信するとエージェントの処理の対象になり、エージェントが答えた後は確認待ちとして`inbox`に戻る。
  返信した通知は、エージェントの返事が付くまで「確認した」も`atk wi adopt`も受け付けない（返信を取り消して確認するときは、`atk serve`の詳細で返信の「編集」を押し、欄を空にして送信する）。
  以前の形式の通知は、開いていても返信できず（`atk wi answer`は回答欄がないとして拒否する）、確認だけができる
- 閉じたUWI: `atk wi answer`か`atk serve`の詳細から返信でき、返信は新しい投稿として積まれ、未処理（`inbox`）へ戻ってエージェントが扱う。
  以前の形式のUWIは、閉じた後は返信できない

### 着手の優先度を変える

AWIには`priority`を`high`・`normal`・`low`の3つから付けられ、省略すると`normal`になる。
`high`は、着手が数時間遅れると、決まった期限を過ぎるか、作業が止まり続けるか、データが失われるものに使う。
検証・公開・担当の起動のどれかが今止まっていて、回避できない不具合にも使い、解消したら`normal`に戻す。
急ぐ理由は本文に書く。
本文から理由が読み取れない`high`は、process-loopが`normal`に戻すことがある。

process-loopは、全リポジトリの着手できるAWIを`high`・`normal`・`low`の順、同じ優先度では登録の古い順に1列に並べ、上から割り当てる。
依存でつながる項目は同じレーンにまとめる。
順番は選び直さず、待つ条件を付けるか、見送りで閉じるか、同じ箇所を変えている別の場所に1回だけ任せる時にだけ外す。

### 一覧・検索コマンド

対象はカレントディレクトリのリポジトリである（全リポジトリを対象にするには`--target-repo=all`を付ける）。

| コマンド | 用途 |
| --- | --- |
| `atk wi list --status=active` | 現在の未終了項目を表示 |
| `atk wi list --status=processable` | 自動処理へ渡せる項目を表示 |
| `atk wi list --type=uwi --answered=no` | 未回答のUWIを表示 |
| `atk wi list --source=human` | 人が書いた項目を表示（`agent`はエージェント起票、`all`はすべて、特定値や`!値`で完全一致・否定も可能） |
| `atk wi list --merge-branch yes` | `implement`で実装を終えた取り込み待ちのマージ用AWIを表示（`source`は変わらないためこの指定で探す） |
| `atk wi show <WIのファイル名> --history` | 本文の後に経緯を表示（`--history`を省くと件数のみ）。`atk serve`ではWIの詳細で「経緯」を開く |
| `atk wi grep --summary-only --state=all <語>` | 一致項目の表題・一致行数・状態を1件1行で表示（本文比較は`atk wi show`を使う） |

候補を割り当ての順（優先度、古い順）に確認するには `atk wi list --state=processable --selection-candidates --target-repo=<対象worktreeの絶対パス> --target-branch=auto` を使う。
`ready: true` は依存などの待ちが解消していることを示す。
新たな着手の候補は `ready: true` かつ `state: inbox` のうち未割当のWIで、`processing` は今の担当や再開を確認する。
同じ対象内で先行WIを待つ候補は `ready: false` で、先行WIは `prerequisites` に出る。

別ホストで登録した項目が一覧に出ないときは、[同期のタイミングとローカル操作](#同期のタイミングとローカル操作)の手順で受信してから確かめる。

### 完了したWIをGit履歴に退避する

2027年1月3日（UTC）以降、`atk serve` は裏の同期が成功した後、原則1日1回、採用・不採用から30日を過ぎたAWIとUWIを自動で退避する。
処理日時が分からない旧形式は、30日前までの履歴に同じパスと内容がある場合に限る。
未完了のWIや未保存の変更は退避しない。

退避後は対象リポジトリの作業ツリーで `atk wi grep --summary-only --state=all <検索語>` でファイル名と状態を調べ、`atk wi show <WIのファイル名>` で本文を読む。添付の場所は変わらない。
浅い複製のprivate-notesでは退避時と本文の読み取り時に `git fetch --unshallow` で履歴を自動取得し、取得に失敗したときだけ `git fetch`（浅い複製なら `git fetch --unshallow`）を案内する。
手動で調べる場合は `wi-archive/YYYYMM.json`（採番月）のファイル名に対応する `commit` と `path` を使い、`git show <commit>:<path>` で読む。
再開には手動でファイルを複製せず、採用済みなら `atk wi return-to-inbox --state=adopted <WIのファイル名>`、不採用なら `atk wi return-to-inbox --state=rejected <WIのファイル名>` を使う。
本文の`## 処理結果`から最後の採否の記録（採否・処理日時・対応commit・メモ）が除かれ、同じ名前でinboxへ戻り、台帳からその項目が消える。
採否より前に担当が書いた記録は残る。

## 処理対象と検証OS

`atk config repos`で登録済みリポジトリと属性を一覧できる。
主な属性は`edit`（編集許可）、`process_loop`（`process-loop`の対象）、`platforms`（テストを実行するOS。省略時は`linux,windows`で、リポジトリ内容からの自動判定ではない）である。

Windowsでテストを実行する対象は、次のように設定する（他の属性は変わらない）。

```bash
atk config repos set github.com/ak110/gv --platforms windows
atk config repos set github.com/ak110/lc --platforms windows
```

Linux上のエージェントは可能なクロスビルド等を確認し、テスト合否はWindowsのCIで判断する（Linuxでの作業自体を禁止する設定ではない）。
Linuxテストも検証に含める場合は`--platforms linux,windows`を指定する。

## ブランチの系統

保守ブランチと次期開発ブランチのように継続して作業が入るブランチが複数あるリポジトリでは、それらを「系統」として登録するとWIと`process-loop`を系統ごとに管理できる（未登録リポジトリの動作は変わらない）。

```bash
atk config repos set ~/project-a --branches release-1.x,main --default-branch main --merge-from main=release-1.x
atk config repos list
```

- `--branches`: 系統にする`origin`のブランチ名（`origin`にない名前は不可、ローカルの`--path`が必要）。
  `--branches ""`で登録を外せ、外れた系統宛てのWIは`blocked_reason=branch-unregistered`になる
- `--default-branch`: 系統未指定WIの宛先（通常は次のリリースに向けた開発ブランチ）
- `--merge-from`: `<取り込む側>=<取り込み元>`（通常は`<開発ブランチ>=<保守ブランチ>`）。
  両系統に必要な修正は取り込み元へ1件だけ登録し、取り込む側のリリース前マージで反映する

WIの宛先は`atk wi add --target-branch <系統>`またはfrontmatterの`target_branch`で指定する（登録後は`atk wi edit`で変更可）。
`list`・`show --all`・`grep`は`--target-branch <系統>`や作業ツリー追従の`--target-branch=auto`で限定できる。
`process-loop`は登録パスの作業ツリーを切り替えずに系統ごとに処理し（詳細は[系統の設計](../development/design-process-loop.md#系統)）、手動の`/agent-toolkit:atk-mode process-wi`は処理したい系統を追跡する作業ツリーで起動する。

## process-loop

`atk wi process-loop run`で、登録リポジトリのWIを自律処理するスーパーバイザーを前景起動する。
スーパーバイザーがLLMオーケストレーターの起動・起こし・交代・停止を担い、WI選定・レーン担当の検収・統合・公開はオーケストレーターが判断する。
同じOSアカウントで稼働できるのは1つだけで、2つ目の起動は終了コード0で戻る（詳細は`atk wi process-loop run --help`を参照）。
常駐させずにセッションの中で一時的に処理させる方法は、[一時巡回型](claude-code-workflows.md#一時巡回型)にある。

### 複数の場所で同時に動かす

process-loopは、別のPC、同じPCの別のOSユーザー、同じPCのWindowsとWSLで、同時に動かせる。
同じリポジトリも複数の場所で処理でき、Claudeのアカウントが違う場所どうしなら両方の利用枠を使える。
処理中のWIは場所ごとに所有を分けて記録し、互いの作業を戻さない。

統合と公開はリポジトリごとに1か所の常駐が担当する。
初めて巡回する常駐が担当を登録し、ほかの場所は検証とレビューを終えた変更をレーンごとに1本の一時ブランチで渡す。
担当はCIに成功した組を取り込み、公開後にそのブランチを片付ける。

担当は`atk config repos list`で、停止・応答なしと取り込み待ち件数は`atk wi process-loop status`で確認できる。
停止しても担当は自動では移らない。
移す時は移転先で`atk config repos set <リポジトリ> --publisher here`を実行する。
`here`の代わりに`remote_hosts`の`<ユーザー>@<ホスト>`も使えるが、接続先を一意に確認できない場合は移転先で実行する。
担当はOSも区別する。移転前に統合した変更は元の担当が公開を終える。

2か所以上で動かしても、件数は全体で1つとして扱い、1回でよい仕事は1か所だけが行う。

- 採用の件数と週900件の目標は、全部の場所の合計である。
- レーンの上限と`atk status`の要対応は、その場所の分だけを数え、別の場所が処理中のWIはその場所が示す。
- 公開担当でない場所では、公開担当が別の場所のマージ用AWIを「公開担当の取り込み待ち」として示し、割り当てない。
- CI失敗の登録、GitHubのIssueとPRの取り込み、未公開の変更の確認、追従一覧の起票は、そのリポジトリの公開担当だけが行う。
- GLATasksの取り込み、公開投稿と単価表の照合、全体の効率の点検は、公開担当の記録の最初の場所（全部が同じ場所ならその場所）だけが行う。
  ほかの場所の効率の点検は、その場所のClaudeの週の利用枠が尽きる見込みの時だけ行う。
- 1件あたりのコストは、`atk run-script wi-stage-costs -- period --summary`で別の場所の集計を取り、`--table --remote <JSON>`で全部の場所の合計を出す。
  process-loopの外の会話（対話から始めた`process-wi`・`exec`・`lane-run`など）のコストは、合計に入れず別の行に示す。

別の場所で動かし始めるには、その場所で次を行う。

1. [agent-toolkitのREADME](../../agent-toolkit/README.md)の手順で導入し、既存の場所と同じprivate-notesを`~/private-notes`へcloneする。
   process-loopはprivate-notesのremoteを通じてWIと伝言を共有するため、pushできることも確かめる。
2. 処理するリポジトリをcloneし、`atk config repos set <リポジトリ> --process-loop --path <作業ツリー>`で対象にする。
3. 各場所で、互いのSSHの接続先を`atk config add remote_hosts <ユーザー>@<ホスト>`で登録する。
   稼働の表示と画面に使うため、登録しなくても処理は進む。
   同じPCのWindowsとWSLでユーザー名も同じなら、先にWSLのホスト名を変える。
   WSLは既定でWindowsと同じホスト名を使うので、そのままでは`status`で見分けられず、`--to`を付けた伝言が両方に当たる。
   変える前の名前で処理中のWIは、変えた後は自動で戻らない。
   WSLでprocess-loopを動かしていたなら、止めてから`atk wi list`で、WSLが処理中のWIが無いことを確かめる。
   WSLの`/etc/wsl.conf`の`[network]`に`hostname = <別の名前>`を書き、Windows側で`wsl --shutdown`（動いているWSLがすべて止まる）を実行してから起動し直す（[WSLの設定](https://learn.microsoft.com/windows/wsl/wsl-config)）。
4. `atk wi process-loop run`を実行するか、Linuxでは[サービスとして常駐](#linuxでサービスとして常駐させる)させる。
5. `atk wi process-loop status`で、どの場所も稼働中と出ることを確かめる。
   接続できない場所は「応答なし」と出て、停止と区別できる。
   この端末だけを見るなら`--local`を付ける。

伝言（`atk wi process-loop tell`）は次のように届く。

| 伝言 | 届く場所 |
| --- | --- |
| 1回限りの伝言 | 最初に受け付けた1か所 |
| 続けて守る指示（`--keep`） | 動いている全部の場所と、後から動かし始めた場所 |
| `--to <ホスト>`か`--to <ユーザー>@<ホスト>`を付けた伝言 | 指定した場所だけ |
| 取り消し（`--release`）と置き換え（`--replace`） | 対象の伝言を受け取った場所 |

`--to`には、`atk wi process-loop status`が示す場所の名前を渡す（SSHの別名は相手に当たらないことがある）。
応答しない場所は`remote_hosts`の値で示されるので、それがSSHの別名なら、その場所の実際の`<ユーザー>@<ホスト名>`を渡す。
送った後に、宛先の場所が動いているかを示す。
当たる場所を確かめられなければ、伝言は受け付けたまま、確かめた場所の名前を並べて警告する。
`tell --status <ID>`は、届いた場所をすべて示す。
全部の場所へ届く伝言では、動いている場所を`atk wi process-loop status`で確かめ、示された場所と比べる。

### サービスのログを点検する

巡回は3時間ごとにログを点検し、続く異常や操作を止める障害を既存のWIに結び付けるか起票する。
手元で同じ点検をするには`atk ops check`を実行する。
初回は直近24時間、以降は巡回と共通の前回位置から読むため、手動で読んだ候補はその場で確認する。
このコマンド自体は起票しない。

- 登録しなくてもprocess-loopとatk serveのjournal、agents_serverとupdate-dotfilesのログ、更新の成否と失敗の記録を調べる。
  本番に接続できない環境では登録不要である。
- 読み取りが許可されたサービスだけ、このホストの`ops_sources`に登録できる。
  例の`read-app-log`を手元の読み取り専用コマンドに、`repo`を登録済みの起票先に置き換える。
  引数と出力に鍵や個人情報を含めない。

```sh
atk config set ops_sources '[{"name":"app","repo":"example.org/team/app","argv":["read-app-log","{since}","{until}"]}]'
```

コマンドは開始時刻（含まない）と終了時刻（含む）を時差付きISO 8601で受け取り、1行1件のJSONを返す。
例は`{"time":"2026-12-12T18:00:00+09:00","priority":3,"message":"同期失敗"}`で、重大度はjournalと同じく3以下がエラー、4が警告である。
`candidates`で原因と件数、最初と最後の時刻を確認する。
エラーと異常終了のほか、5分以内に繰り返す警告や再起動が対象になる。
`対象外`は観測先がなく、`失敗`は読めなかったことを示す。
失敗した観測元は設定と接続を確認して再実行する。
`atk serve logs`と`atk wi process-loop logs`は`--since today --priority err`で今日のエラー以上に絞れる。

### 状況の確認とアラート取り込み

- 横断状況（`atk status`）: ローカルのcloneやworktreeを関連付けて巡回を有効にした登録先の要対応・WI件数・レーン・取得不能情報を系統別に表示する。
  `--target-repo ~/project`で限定でき、最新のprivate-notesが必要なときだけ`--pull`を付ける
- スーパーバイザー稼働（`atk wi process-loop status`）: スーパーバイザー自身の稼働と、直近3時間・30分の採用件数（参考値。3時間は要望・不具合・種別なしの内訳付き）、6時間以上放置されたWIを表示する。
  放置は、進められるのに担当がいない時間の合計で数える。
  利用枠のために始められない間は数えず、「枠待ち」の件数と最長の時間を分けて示す
- CI失敗とGitHub Issue・PRの取り込み: オーケストレーターは30分ごとに`atk wi check-alerts --configured-repos`で巡回が有効な手元の全リポジトリを確認する。
  手動でも同じコマンドを使える。
  現在の作業ツリーだけなら引数なし、別の1件なら`--target-repo <作業ツリー>`を指定する。
  全件成功は終了コード0、一部でも取得に失敗すると1になる。
  対象ごとのCIと有効な取り込みの結果を見て、未確認の対象だけを再確認する。
  公開GitHubリポジトリでは`atk config repos set github.com/OWNER/REPO --github-issues`でIssue・PR取り込みを有効にできる。
  dotfilesを`edit=allow`で登録した環境では、同じ実行が`atk serve`の推定費用から単価表にないモデルを探し、単価の追加を求める1件のAWIにまとめる。
  `gh`はGitHubでの認証が必要であり、`gh auth status --hostname github.com`で認証状態を確認できる。
  非公開リポジトリは対象外で、無効化は`--no-github-issues`で行う。
  信頼する作成者のIssueはAWI、それ以外のIssueとPRは確認UWIにし、信頼する作成者のPRは取り込まない。
  既定では個人リポジトリは所有者のみ・組織リポジトリは誰も信頼せず、`--github-issue-trusted-authors OWNER,ACCOUNT`（空文字列で誰も信頼しない、`@default`で既定へ戻す）で変更できる

### GLATasksからタスクを取り込む

先に[GLATasksのOAuth連携](claude-code-serve.md#glatasksのoauth連携)を設定する。
`process-loop`は、設定したGLATasksリストに未完了のタスクがあるかを6時間ごとに確認する。
待たずに始めるには、`atk serve`のprocess-loop画面の「介入・停止」タブで「GLATasks連携」を押すか、公開担当の場所の端末で`atk wi process-loop glatasks`を実行する。
次の定期の確認は、そこから6時間後になる。
未完了のタスクとは、未着手の`active`と処理中の`running`の両方を指す。
連携が未設定の場合や、未完了のタスクが0件の場合は、担当を起動しない。
未完了のタスクは1人の担当がまとめて取り込む。
他の担当が取り込み中のタスクはその担当に任せる。
既にUWIがある場合は再調査せず、記録がなければタスクの原文だけを添付してから、タスクを完了にする。
回答先はそのUWIのままである。

新しく取り込むタスクは次の順で処理する。

1. タスクの状態を`running`（処理中）にする。
2. タスクに書かれた内容（自分で書き足したコメントを含む）と、URLがあればそのリンク先を読んで調べる。
3. まだ満足していないこと（画面のデザインやコストなど）ごとにタスクを束ね、それを良くする案を作る。
   方針を確かめるUWI（`source: glatasks`）を、対象リポジトリと不満ごとに登録し、何がどう良くなるかと、確かめ方を書く。
   どの不満にも当たらないタスクは、採るかどうかと理由を決め、リポジトリごとに1件のUWIにまとめる。
   登録直前にも同期し、調査中に別の場所で登録されたタスクは上記の既存のUWIで扱う。
4. UWIに調査の記録を添付してから、タスクの状態を`completed`（完了）にし、備考の末尾に`UWI: <ファイル名>`を追記する。
   この時点で完了しているのは取り込みであり、実装ではない。

届いたUWIに「この方針で進めて」と答えると、合意した変更だけがAWIになり、実装に進む。
直してほしい点を書くと、担当が方針を直し、同じUWIで改めて尋ねる。

未完了のタスクを手動で確認するには、`atk wi glatasks check`を使う。
`--json`を付けると、リストID・タスクIDなどをJSONで受け取れる。
終了コードは、`0`が取得成功または未設定、`1`がURL・リスト名・接続などの取得エラー、`2`が認証エラーである。
`2`の場合は設定画面で[再連携](claude-code-serve.md#glatasksのoauth連携)する。

状態を手動で更新するときは、取得結果のリストIDとタスクIDを渡す。
`--status`に指定できる状態は`active`、`archived`、`completed`、`running`。
`--append-note`で渡した文字列がタスク本文にまだ含まれていなければ、末尾に1行追記する。
処理中（`running`）にしたタスクも取り込みの対象になる。
取り込ませたくないタスクは、`completed`か`archived`にする。
たとえばリストIDが`10`、タスクIDが`101`のタスクを、備考を加えて完了にし、取り込みの対象から外す。

```sh
atk wi glatasks check --json
atk wi glatasks update --list-id 10 --task-id 101 --status completed --append-note "手動で対応"
```

### process-loopへの介入と停止

様子がおかしいときは、セッションで`/agent-toolkit:atk-mode intervene <気になった事象>`を起動する。
依頼には得たい結果を書けばよい。
起票か実装かを指定する必要はない。
介入したセッションが記録を調べ、認可の範囲で未使用の資源を片付けたときは、結果をオーケストレーターに伝える。
稼働中の担当への依頼などは`atk wi process-loop tell`で伝える。
修正が必要なら、作業の重複を避けてその場で進めるか、調査結果を担当やAWIに引き継ぐ。

セッションを起動せずに短い指示を伝えるには、`atk serve`のprocess-loop画面の「介入・停止」タブで依頼文を入れ、「伝言を送る」を押す。
「PR #365を確認してマージして」のように、オーケストレーターが自分で状態を確かめられる指示に使う。
原因を記録で確かめてから伝えたいときは、上のとおり`intervene`を起動する。
送った依頼文は、`atk wi process-loop tell <依頼文> --said-at <送信の時刻>`と同じ伝言としてそのまま届く（リポジトリを指定したいときは依頼文に書く）。
「解除まで続けて守る指示にする」を選ぶと`--keep`を付け、解除まで後任のオーケストレーターにも渡る。
同じ内容の規範が配布されるとオーケストレーターが解除し、点検報告で知らせる。
伝言は`atk serve`のホストのprivate-notesへ書いてpushし、各ホストのスーパーバイザーはprivate-notesを取得して受け取る。
他のホストで動くスーパーバイザーへ届くのは、`atk serve`のホストのprivate-notesにremoteがありpushできた時である（できなければ画面に注意を表示する）。
pushできなかった伝言もcommitとして保存済みのため、送り直さない（送り直すと同じ指示が2件になる）。
remoteとの通信が戻った後の同期（「配達を確認」や`atk wi commit`など）でpushされるので、「配達を確認」で状態を確かめる。
スーパーバイザーが止まっていれば、次に起動したスーパーバイザーが届ける。

「配達を確認」は未送信のcommitをpushし、private-notesを取得して状態を示す。
画面の発話は、表示している場所のオーケストレーターのものである。
配達の印の場所が画面の一覧にないときは、そのホストで`atk wi process-loop status`を実行して今のオーケストレーターのセッションIDを確かめ、セッション画面でそのセッションを開く。
伝言は配達の印の後のturnの区切りで、そのときのオーケストレーターへ届く。
印の後にオーケストレーターが交代した時や、届いたセッションがセッション画面の取得範囲の外にあるときは、今のセッションに発話がなくても未処置とは判断しない。

継続指示の解除と配達の照会は、伝言を送った場所で行う。
画面から送った伝言は、照会を同じ画面の「配達を確認」で行い、解除を`atk serve`のホストの端末で`atk wi process-loop tell --release <ID>`として行う。
端末から送った伝言は、送った端末で`atk wi process-loop tell --status <ID>`と`--release <ID>`を実行する。
伝言は送った場所のprivate-notesに必ず保存されており、他の場所はremoteとupstreamの設定や同期の状態によって伝言を持たないことがあるためである。

同じタブの「GLATasks連携」は、[GLATasksのタスクの取り込み](#glatasksからタスクを取り込む)を、定期の確認を待たずに始める。
どの場所を表示していても、公開担当の場所で動く。
端末では、公開担当の場所で`atk wi process-loop glatasks`を実行する。

`glatasks_url`か`glatasks_list_name`が空なら、ボタンは出ない。

`atk wi process-loop stop`で停止する。
新しいレーンを始めず、オーケストレーターを区切りで止めてスーパーバイザーを終える（担当とWIの所有は残り、次の`run`で読み直して再開する）。

着手中の仕事を仕上げてから止めるには、process-loop画面の「介入・停止」タブで「受け付けを止めて、終わったら停止」を押すか、その場所の端末で`atk wi process-loop stop --drain`を実行する。
その場所だけが終了待ちになり、着手中のWIを仕上げて止まる。
未着手のWIと待ちのWIはinboxへ戻り、動いている別の場所が処理できる。
サービスとして常駐している場所は`process_loop_service`も`false`になり、PCを再起動しても起動しない。
止まった後は、`atk wi process-loop run`か、`process_loop_service`を`true`で保存し直すと再開する。

公開担当の場所を止めると、ほかの場所の成果が取り込まれなくなる。先に担当を移すには`atk config repos set <リポジトリ> --publisher <ユーザー>@<ホスト>`を使う。
終了待ちの間に`atk wi process-loop stop`を実行すると、仕上げを待たずに止まる。

### Linuxでサービスとして常駐させる

Linuxではsystemdのユーザーサービス`atk-process-loop.service`として常駐させられる。
`atk serve`の設定画面で`process_loop_service`を`true`にするか、`atk config set process_loop_service true`を実行すると即座に起動し、異常終了やPC再起動時も自動で再開する（SSH先ホストも設定画面から切り替え可能）。

有効にする前に次の2点を確かめる。

1. 端末で起動中の`atk wi process-loop run`があれば`atk wi process-loop stop`で止めておく（起動中だとエラーになる）
2. ログインしていない間も動かすためlingerを有効にする（自動有効化できない端末では、エラーが示す`sudo loginctl enable-linger <ユーザー名>`を実行してから再保存する）

状態確認は`atk wi process-loop status`、常駐解除は`process_loop_service`を`false`にする（`atk wi process-loop stop`だけではサービスが有効のまま残り、PC再起動時に再び起動する）。

サービスの停止や起動失敗を調べるときは、サービスを設定したホストで `atk wi process-loop logs` を実行する。
現在のサービス状態と直近80行のログを読むだけで、サービスや設定は変えない。
片方を取得できない場合は理由を表示し、読めた方は表示する。
Windowsなどで前景起動したときのログは、起動元の端末で読む。

## 同期のタイミングとローカル操作

`atk wi add`などのローカル保存操作は、ローカルcommitが完了した時点で結果を返すため、別ホストへ届くまで時間差がある。
一覧・表示・検索は既定でローカル状態を読み、前の受信から時間がたっていれば裏で受信する。

- 最新の受信を待つ: `atk wi pull`または読み取りコマンドの`--pull`を使う
- 送信を待つ: `atk wi commit`を使う（送る範囲は次の段落）
- 過去の同期エラーが出た場合: 今回のローカル保存とは別に、案内された回復操作を行う

`atk wi commit`は、private-notesの作業ツリーにある未commitの差分（未追跡のファイルを含み、`.gitignore`で除外したファイルを除く）をすべてcommitし、未送信のcommitとまとめてpushする。
別のホストが先に送った変更があれば、取り込んでから送る。
WIのファイルに限らず、計画（`plans/`配下）、`atk-config.json`、`attachments/`など他のファイルの差分も送る。
実行前の確認や対象の選択はない。
private-notesにremoteのupstreamがなければcommitだけを行い、別ホストへは送らない。
新たにcommitされる差分は、実行前に`git -C "$(atk config get private_notes)" status --short`で確かめられる。
未送信のcommitはこの表示に含まれない。
upstreamがあるときは、未送信のcommitの一覧を`git -C "$(atk config get private_notes)" log --oneline '@{u}..'`で確かめられる。
