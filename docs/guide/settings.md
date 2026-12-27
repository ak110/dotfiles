# 設定と共有

設定は`atk serve`の「設定」画面か`atk config`で変える。

## 設定の優先順

`ops_sources`、`private_terms`、`process_loop_service`、`serve_auth`、`gemini_credits_api_key`、`gemini_payg_api_key`の6項目は、設定画面か`atk config set`で変更を保存する。
この6項目は環境変数や一時指定では変更できない。

ほかの項目を複数の場所で指定した時は、図の左にある値が使われる。

```mermaid
flowchart LR
    env["環境変数 AGENT_TOOLKIT_CONFIG_<キーの大文字>"] --> temp["一時指定 atk config temporary set"]
    temp --> saved["保存した値（アカウント別・共有・端末）"]
    saved --> default["既定値"]
```

- 今の値は`atk config get <キー>`、一覧は`atk config show`で見る
- 1台だけしばらく変える時は`atk config temporary set <キー> <値> --until <時差付きの日時>`を使う。
  使えるのは工程別モデル、従量課金の週予算、Code Mode、`claude_weekly_reserve`である。
  `claude_weekly_reserve`の期限は単独で、`--until`が必ず要る。
  ほかの項目の期限は共通で、最後の指定に置き換わり、`--until`を省くと全部の期限が消える
- 既定値と違う値を保存すると、その値に固定される。
  既定値に任せる状態へ戻すには`atk config set <キー> --clear`を実行する

## 共有される設定

同じprivate-notesを同期する端末は、設定を`atk-config.json`で共有する。
1台で変えると、次の同期でほかの端末に届く。

| 保存先 | 主なもの |
| --- | --- |
| 共有 | 工程別モデル、Code Mode、非公開の語、リポジトリの編集可否・検証OS・ブランチ、GLATasksのURLとリスト名、メールでの回答に使うIDの設定、週次の自動起動 |
| 端末ごと | APIキーと接続先、`remote_hosts`、`atk serve`の待受とパスキー、同時に動かす数、process-loopの常駐と対象、リポジトリのクローンの場所 |
| 従量課金の週予算 | 従量課金アカウント名を付けた端末は同じ名前で共有し、付けていない端末は端末ごと（[接続と費用の「設定例」](connections.md#設定例)） |

2台で同じキーを変えた時は、先に同期した方の値が残り、使われなかったキーが警告に出る。

## リポジトリ

リポジトリは`atk config repos add <パス> --edit allow`で登録する。
`--edit`は、`allow`が直接の編集を許し、`awi`がAWIの登録だけを許し、`deny`が編集を断る。
登録していないリポジトリは編集を断る。
ほかの端末で登録済みなら、クローンの場所だけを`atk config repos set github.com/example/project --path ~/project`で足す。

### 検証OS

`--platforms`は、テストを実行するOSを決める（省くと`linux,windows`）。
Windowsでしかテストできないリポジトリは、`atk config repos set github.com/ak110/gv --platforms windows`とする（`lc`も同じ）。
Linuxのエージェントも作業し、ビルドを確かめる。
テストの合否はWindowsのCIで決まる。

### 登録するブランチ

保守用と開発用など、作業が続くブランチが複数ある時に登録すると、WIとprocess-loopがブランチごとに分かれる。

```bash
atk config repos set ~/project-a --branches release-1.x,main --default-branch main --merge-from main=release-1.x
```

宛先は`atk wi add --target-branch <ブランチ>`で選び、省くと`--default-branch`になる。
両方に要る修正は、取り込み元（例では`release-1.x`）へ1件だけ登録する。

## 週次・自動実行

週次の作業は、Claudeの週の利用枠のリセットから12時間後に1回動く。
する・しないは全端末共通で、動かすのは[公開担当](process-loop.md#公開担当を移す)の端末だけである。
担当がリポジトリごとに違う時は、そのうち1台が自動で決まる。
どの端末かは、`atk weekly run`をほかの端末で実行すると出る。
その端末を変えるには、出た端末が担当するリポジトリを、全部移す先の担当にする（取り込みと公開も一緒に移る）。

公開担当の登録がなければ、それぞれの端末が動かす。
1台だけで動かすには、その端末で`atk config repos set <リポジトリ> --publisher here`を実行し、公開担当に登録する（取り込みと公開もその端末が行う）。
登録がなくても、保存し直した値は全端末共通になる。
前のバージョンで端末ごとに保存した値は、それまでその端末で使う。

| キー | すること | 初期値 |
| --- | --- | --- |
| `weekly_meta_auto_start` | 1週間のセッションの分析 | `true` |
| `weekly_research_auto_start` | モデルや開発ツールの外部情報の調査 | `false` |
| `weekly_architecture_auto_start` | 設計の点検 | `false` |
| `weekly_ablation_auto_start` | 指示を短くする試行 | `false` |

動かす端末で`atk serve`を常駐させない時は、その端末で`atk weekly install`を実行する。

### 外部情報の調査でXを読む

先に[X Developer Consoleの支出上限](https://docs.x.com/x-api/getting-started/pricing#spending-limits)を決める。
週次の作業を動かす端末で`x_api_env`に`X_BEARER_TOKEN=<値>`を保存し、`weekly_research_x_api`を`true`にする。
資格情報は共有しないため、動かす端末を変えたら、変えた先の端末にも保存する。
1回に読むのは100投稿・20ユーザーまでである。
購読するアカウントと検索語は、結果のUWIへの回答かコマンドで変える。

- 足す時は`atk run-script research-sources -- --add-account=<アカウント>`か`--add-query=<検索語>`を使う
- 外す時は`--remove-account`か`--remove-query`を使う

### GLATasksの連携

取り込みは、公開担当の端末から自動で決まる1台だけが行う。
連携情報は端末ごとなので、その端末で連携する。

1. `glatasks_url`にベースURL、`glatasks_list_name`にリスト名を保存する
2. 「process-loop」画面の「停止」タブで「GLATasks連携」を押す。
   未連携なら、連携する端末が`<ユーザー>@<ホスト>`で出る
3. その端末の`atk serve`で「設定」を開き、「GLATasks OAuth連携」カードの「GLATasksと連携」を押し、GLATasksの画面で許可する

公開担当を移した後は、手順2で連携する端末を確かめ直す。

やめる時は「連携を解除」を押し、URLかリスト名を空にする。
取り込みの流れは[process-loopの「GLATasksから取り込む」](process-loop.md#glatasksから取り込む)にある。

### メールでの回答

ログインすると、答えを待つUWIがMicrosoft 365の自分宛てのメールで届き、約5分ごとに返信を取り込む。
アプリは自分のメール全体を読めるようになり、送受信した本文はメールボックスに残る。

設定とログインは、`atk serve`を動かし続ける端末を1台選び、その端末の設定画面で行う。
2台でログインすると、同じUWIが2通届き、送った依頼も2件のAWIになる。

1. `https://`か`http://localhost`で始まるURLで設定画面を開く。
   手順4まで同じURLで進める。
   「メールのログイン」カードに出るURLを、Entra IDのアプリの「Web」のリダイレクトURIに登録する
2. アプリに、委任の許可（`Mail.Read`・`Mail.Send`・`offline_access`）と証明書を付ける
3. 証明書とパスフレーズのない秘密鍵を1つに入れたPEMファイルを、選んだ端末に置く。
   その場所を`mail_certificate_file`に、IDを`mail_tenant_id`と`mail_client_id`に保存する
4. 「メールのログイン」カードの「ログイン」を押す

宛先は自分だけにする。
CCやBCCにほかの人がいると、知らせなしに無視する。

- 答える: 届いたメールへ、選択肢の番号か文章で返信する。
  件名の`[atk …]`は残す
- 作業を頼む: 件名を`AWI: <題名>`にして、自分宛てに新しいメールを送る。
  本文の1行目にリポジトリの名前だけを書くと対象が決まり、書かなければエージェントが選ぶ

ログインの期限を過ぎると、カードでログインし直すまで届かない。

## 困った時

### 保存したのに値が変わらない

設定画面や`atk config set`の出力に優先元が出ていたら、該当する環境変数か一時指定を外す。

### 週次の作業が動かない

キーが`true`で、動かす端末に`atk serve`の常駐か`atk weekly install`の登録があることを確かめる。
`atk weekly run`は、動かせる作業があればその場で始め、なければ理由を出す。
それでも動かない時は、`atk config usage --refresh`を実行する。
`weekly_meta_auto_start`は、`session_review_auto_start`が`false`でも止まる。

### `blocked_reason=branch-unregistered`でWIが止まる

外したブランチが宛先になっているため、`atk wi edit`で`target_branch`を直す。
