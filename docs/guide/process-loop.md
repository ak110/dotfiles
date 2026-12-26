# process-loop

登録したAWIを、調査・実装・レビュー・公開まで続けて処理する。
答えを待つUWIがあっても、それに関わらない作業は進む。

## 始める

リポジトリを登録して一覧を確かめ、process-loopを起動する。

```bash
atk config repos add ~/project-a --edit allow --process-loop
atk wi list --configured-repos
atk wi process-loop run
```

登録の属性は[設定と共有の「リポジトリ」](settings.md#リポジトリ)にある。
同じOSアカウントで動くのは1つである。

## 常駐させる

Linuxではサービスとして常駐させ、PCの再起動の後も自動で始められる。
端末で動いているものを`atk wi process-loop stop`で止めてから、`atk config set process_loop_service true`か設定画面で有効にする。
ログインしていない間も動かすには、lingerを有効にする。
自動で有効にできない端末では、エラーに出る`sudo loginctl enable-linger <ユーザー名>`を実行してから保存し直す。

## 様子を見る

全体の状況は`atk serve`の「process-loop」画面で見る。
端末では、稼働と採用の件数を`atk wi process-loop status`で、要対応の一覧を`atk status`で確かめる。

## 指示を伝える

- 短い指示は「process-loop」画面の「介入・停止」タブに書いて「伝言を送る」を押す。
  端末では`atk wi process-loop tell '<依頼文>'`を実行する（例: 「PR #365を確認してマージして」）
- 続けて守ってほしい指示は「解除まで続けて守る指示にする」を選ぶ（端末では`--keep`）。
  解除する時は、指示が届いた場所の「指示」タブで「解除」を押す。
  端末から送った指示は、送った端末で`atk wi process-loop tell --release <ID>`を実行しても解除できる
- 届いたかは「配達を確認」で見る。
  プッシュできなかった伝言も保存済みであり、「配達を確認」が送り直す。
  同じ伝言を2回送ると指示が2件になる
- 原因を調べてから伝えたい時は、セッションで`/agent-toolkit:atk-mode intervene <気になった事>`を起動し、得たい結果を書く

## 止める

| したいこと | 操作 |
| --- | --- |
| すぐ止める | `atk wi process-loop stop`を実行する。作業は残り、次の`run`で続く。常駐のサービスは有効のままで、PCの再起動で始まる |
| 着手中の仕事を終えてから止める | 「介入・停止」タブの「受け付けを止めて、終わったら停止」を押すか、`atk wi process-loop stop --drain`を実行する。常駐も無効になる |
| 再開する | `atk wi process-loop run`を実行するか、`process_loop_service`を`true`で保存し直す |

## 複数の場所で動かす

別のPC、別のOSユーザー、同じPCのWindowsとWSLで同時に動かせる。
Claudeのアカウントが違えば、両方の利用枠を使える。
同じリポジトリも分担する。

1. agent-toolkitを導入し、同じprivate-notesを`~/private-notes`にクローンしてプッシュできることを確かめる
2. `atk config repos set <リポジトリ> --process-loop --path <作業ツリー>`を実行する
3. 互いの状態の表示に使うため、各場所で`atk config add remote_hosts <ユーザー>@<ホスト>`を実行する
4. `atk wi process-loop run`で起動するか、常駐させる
5. `atk wi process-loop status`で全部の場所が稼働中と出ることを確かめる

### 公開担当を移す

取り込みと公開は、リポジトリごとに1か所の公開担当が行う。
担当は`atk config repos list`で確かめ、移す先で`atk config repos set <リポジトリ> --publisher here`を実行して移す。
公開担当の場所を止める時は先に移す。
止めたままだと、ほかの場所の成果が取り込まれずにたまる。

### WSLのホスト名を変える

WSLはWindowsと同じホスト名なので、先に別の名前へ変える。
process-loopを止め、`atk wi list`でWSLが処理中のWIがないことを確かめる。
WSLの`/etc/wsl.conf`の`[network]`に`hostname = <別の名前>`を書き、Windowsで`wsl --shutdown`を実行する（動いているWSLが全部止まる）。
設定の詳細は[WSLの設定](https://learn.microsoft.com/windows/wsl/wsl-config)にある。

### 伝言の届き先

- 1回限りの伝言は、最初に受け取った1か所に届く
- `--keep`を付けた伝言は、全部の場所に届く
- `--to <ユーザー>@<ホスト>`を付けた伝言は、指定した場所に届く

## GLATasksから取り込む

連携の設定は[設定と共有の「週次・自動実行」](settings.md#週次自動実行)にある。
6時間ごとに未完了のタスクを読み、方針を確かめるUWIにまとめて、タスクを完了にする。
タスクの完了は取り込みの完了であり、実装はUWIに「この方針で進めて」と答えた後に始まる。

- 待たずに始める時は「介入・停止」タブの「GLATasks連携」を押す
- 取り込ませたくないタスクは、GLATasksで`completed`か`archived`にする
- リンク先を読めないなど、資料が足りないタスクは、足りない資料と理由をUWIで知らせて完了にする。
  そのUWIで答えるか資料を渡すと、取り込みが続き、方針を確かめるUWIが届く

## ログの点検を足す

3時間ごとに、process-loop・`atk serve`・`agents_server`・`update-dotfiles`のログの異常を調べてAWIにする。
自分のサービスも調べさせるには、読み取り専用のコマンドを登録する。

```sh
atk config set ops_sources '[{"name":"app","repo":"example.org/team/app","argv":["read-app-log","{since}","{until}"]}]'
```

コマンドは開始と終了の時刻を時差付きISO 8601で受け取り、1行1件のJSONを出力する。
例は`{"time":"2026-12-12T18:00:00+09:00","priority":3,"message":"同期失敗"}`で、`priority`は3以下がエラー、4が警告である。
鍵と個人情報は出力から除く。
すぐ調べる時は`atk ops check`を実行し、出力の`candidates`をその場で確かめる。
ここに出た異常はAWIにならず、次の定期の点検にも出ない。

## 困った時

### 常駐が始まらない

`atk wi process-loop logs`でログを確かめる。

### `status`で「応答なし」と出る場所がある

その場所へSSHでつながるか確かめる（止まっている場所は「停止」と出る）。

### 「担当停止」が長く続く

30分ごとの点検で再開が決まる。
急ぐ時は「介入・停止」タブで理由を尋ねる。

### 週予算が足りず止まっている

`status`に理由と解除の方法が出て、上限を上げる承認のUWIが届く。
回答した後に、UWIにあるコマンドを対象の端末で実行する。

### GitHubのIssueとPRも取り込みたい

公開リポジトリで`gh`にログインした状態で、`atk config repos set github.com/OWNER/REPO --github-issues`を実行する。
信頼する作成者（個人のリポジトリでは所有者、`--github-issue-trusted-authors`で変更可）のIssueはAWI、ほかの人のIssueとPRは質問のUWIになる。
信頼する作成者のPRは取り込まれないので、自分で扱う。
