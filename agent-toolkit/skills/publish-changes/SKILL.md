---
name: publish-changes
user-invocable: false
description: >
  変更をpush・公開・リリースする時、公開範囲を確かめる時、CIの結果を判定し失敗に対処する時に使う。
---

# 公開工程

## 目的

認可された公開範囲と宛先・取り消せない影響を事前に確かめてからpush・CI検収・リリースを実行し、無断公開やCI未通過の放置を防ぐ（原則3・4・7）。

## 主な手順

### 公開範囲

協調モードでは依頼文と既存承認から「commitしない・commitまで・pushとCIまで・リリースまで」を判定し、範囲内の段階は尋ね直さない。

### バージョンと生成物

リリース採番が必要な公開先でのみ配布差分に応じて1回採番（MAJOR更新はユーザー明示指示時のみ）し、派生マニフェストと生成物を同期してcommitする。
採番の区分と互換性の決め方は`agent-basics:design-standards/SKILL.md`「設計の判定順」に従う。

### 検証とCI

1. `agent-basics:check-execution`で公開候補と取り込み前の基点から検証対象を選ぶ。
2. CIが覆わない範囲はプロジェクト規範、明文がなければCIの実行設定・有効なチェック・参照設定・実行環境の比較で特定し、push前に手元で検証する（範囲は`agent-basics:check-execution`「ローカルとCIの分担」）。
3. CIと重なる検証は欠陥の流出・待ち時間・再pushとCPUの費用・同じtreeと条件での成功記録の再利用を比べ、省略や待ちの根拠を残す。

#### 公開先に対応するCI定義の判定

GitHubは`.github/workflows`直下の`.yml`・`.yaml`、GitLabは有効なCI設定とAuto DevOpsの有無で判定する。
`CI定義なし`と`CI実行対象外`は手元の検証の成功と組でだけ受理し、`run未登録`や照会失敗を通過と扱わない。

### push前

`git remote get-url --push`と宛先完全refが認可範囲と一致し、保存データ非互換などの取り消せない影響に保護があることを確かめる。
`--no-verify`なしの`git push --dry-run --porcelain`を通した引数でpushする（`process-wi`公開担当は`atk run-script publish-candidate`を使用）。

### CIの待機

push前にbaselineを作り、`atk run-script wait-ci`をバックグラウンドで実行して同一ref・完全SHAのCI完了と全ジョブ成功を確かめる（`publish-candidate`は待機まで行う）。
baselineのない送信済み候補と、他の主体がpushした候補は`--wait-sha`で待つ。

```sh
atk run-script wait-ci -- --repo <owner/repo> --forge github --ref <destination-ref> --source-ref <source-ref> --write-baseline <managed-tempの新ディレクトリ>/<ref名>.json
atk run-script wait-ci -- --baseline <パス> --sha <40桁のSHA>
atk run-script wait-ci -- --wait-sha <40桁のSHA> --failure-record <待機専用JSONの絶対パス> --repo <owner/repo> --forge github --ref <destination-ref> --source-ref <source-ref>
```

止まるたびに出力の`次の操作`に従い、失敗は原因を分け、全ジョブが終わるまで監視を続ける。
途中の失敗を受けた委譲先は、委譲元へ即時に通知してから同じ引数で監視を続ける。
監視中に重複pushや不要な手動再実行をしない。
私設のGitLabでforgeのCLIが失敗したら、APIトークンとCA証明書付きの`curl`でジョブの一覧を照会し、それもできなければ続行不能とする。
明示的に起動したGitLabのパイプラインは`--pipeline-id`を足して待つ。
GitLabで別プロジェクトの下流パイプラインが必須なら監視対象外なので別に成功を確かめる。
先行runを取り消す同時実行グループでは、必要な先行CIを次のpush前に検収する。

#### 公開状態の4項目

`git ls-remote`の公開先refと送信した完全OIDの一致を確かめる。
常駐はこれに宛先の認可・検証済みtree・取り込みの証拠を加える。
単回実行はベース一致・公開すべき未push分なし・rebaseやmergeなどの進行なしを加える。

### プロジェクト固有の公開後の操作とリリース

CI通過後に認可済みのPR/MRマージ確認・タグ・リリースを実行する。
`merge_from`にブランチを登録したリポジトリではリリース前に次のコマンドで未取り込みcommitがないか確認する。

```sh
git -C <対象リポジトリの絶対パス> fetch origin
git -C <対象リポジトリの絶対パス> log --oneline origin/<取り込む側>..origin/<取り込み元>
```

#### 使い方が変わる変更

操作を減らす方法を先に検討し、利用ガイドとREADMEのうち今の動作と食い違う記述は、消す案から考え、残すものだけを同じ公開で直して、配備前の準備を済ませる。
残すのも足すのも、`agent-basics:writing-standards/references/document-types.md`の表の、その文書の行（「README」「利用ガイド・運用手順」）の条件に当たることだけにする。
公開後は認可済みの環境で反映と稼働版を確かめ、変更後の使い方・元AWI・環境別の結果と残る操作・ガイドの所在（あれば）を通知UWI（`--question-type=report`）で届ける。
通知UWIは公開1回につき1件にまとめる。

#### 画面の見た目の変更

見た目の変更（使い方も変わるものを含む）は、AWIに添付された変更前後の画像を、起動の形で決まる1か所だけでユーザーへ届ける。

- 対話と単回実行の自律モード（公開を別の担当に任せた時も含む）: 起動元の会話の完了報告か報告用UWIに載せる。
  見た目のためだけの通知UWIは作らない。
- 常駐（process-loop）の公開: 公開の通知UWIに載せ、使い方も変わる時は同じ1件にまとめる。
  リリースの便があるプロジェクトでは便ごとの1件に載せ、統合先へのpushでは作らない。

## 注意点

### CI失敗の証拠と対処

全失敗ジョブのログを調べ、原因と今回の変更による失敗かどうかを`agent-basics:bugfix`で判別する。
ログは`wait-ci`の保存分か、`gh api repos/<OWNER>/<REPO>/actions/jobs/<job ID>/logs --allow-escape-sequences`で読む（`gh run view --log-failed`は64KiB欠落があり得るため避ける）。
今回の変更が原因の失敗と、公開を妨げる欠陥は、公開先のCIなら本書「CI修正」のとおりまず取り消し、候補のCIなら修正する。
どちらも、push前に新しいbaselineを作って再監視し、前回失敗したジョブが新しい実行に含まれて成功したことを確かめる。
無関係な試験が同じcommitの再実行で通った時は、`agent-basics:bugfix/references/prevention-and-ci.md`「試験の成否が揺れた時の扱い」に従い、AWIへ記録してから先へ進む。
登録の費用の基準で見送らない。
検索は`atk wi grep -F --state=all '<試験の名前>'`で行う（`--state`を省くと、終わったAWIを探さない）。
終わったAWIだけなら、戻すと前の処理結果が本文から消えるので、先に`atk wi show`で結論を控える。
次に`atk wi return-to-inbox --state=<adoptedかrejected> <WI>`で戻し、控えた結論と今回の記録を`atk wi edit <WI> --append --body-file <追記>`で書く。
AWIの検索と記録は安いモデル（工程`chores_fast`）に任せてよく、原因の判断は実装を任せられるモデル（工程`execute`）が行う。
ほかの無関係な失敗は`agent-toolkit:draft-wi/SKILL.md`「作業中の不具合の登録区分」で扱う。
push済みブランチでamend/fixup＋`--force-with-lease`を使えるのは、リモートHEAD指し先でなくforce push禁止でもなく他ブランチ未包含の作業ブランチに限る。
3条件を1つでも満たさない場合は通常commitを積む。

### CI修正

公開先のCIが失敗したら、対象リポジトリに復旧の定めがあればそれに従う。
なければ、直し方を考える前に、原因の変更を取り消してほかの作業を再開させ、直した変更は後で入れ直す。
取り消しは早いほどきれいに戻り、待たせると後の変更と重なって戻せなくなる。

- 原因の変更は、直前に成功したcommitとの差か、外すと直ることで確かめる。
  外部の障害と、原因の変更が分からない時は取り消さない。
- 追加修正で直すのは、手編集なしでは戻らない時と、コードだけを戻すと別の害が出る変更（適用済みのデータベースの移行など）の時に限る。
- 取り消しのcommitも、直した分と同じく検証と`独立コンテキストレビュー`に通す。
  リリース済みの変更は、統合先で取り消した後、そのプロジェクトのリリース手順で届ける。
- 稼働環境を戻すかは、別に確かめる。

直した分の検証と`独立コンテキストレビュー`を経て、再度CIを通す。
CI修正担当が`pyfltr run`を直接起動する時は`--slot-priority`を付ける（pyfltrは優先の環境変数を読まないため）。

### 公開工程の続行不能からの再開

権限不足や外部障害で続行不能になったら、push済みSHA・公開先・完了済み工程・baselineパス・解除条件を返却と記録に書いて委譲元へ引き渡す。
再開にユーザー自身の操作が要る時は、`external_wait`の「続行できない理由」に`ユーザー操作依頼: <対象ホスト・操作・解除の確認方法・再開位置>`を書く。
障害や承認待ちが解消した後は、引き継いだ到達点と現物を見比べ、完了済みの採番やpushを繰り返さず未完了工程だけを再開する。
