# 画面を外から使う

## 画面を開く

`atk serve`を実行し、表示されたURLをブラウザーで開く。
初期値は`http://127.0.0.1:28766/`（Windowsは28876番）で、止める時は`Ctrl+C`を押す。
待受アドレスとポートは`serve_host`と`serve_port`で変えられる。

ターミナルを開かずに使い続けるには、常駐させる。
次の後は、Windowsではログオン時、LinuxではPCの起動時に自動で起動する。

```bash
atk config set serve_service true
update-dotfiles
```

起動と停止は`atk serve start`と`atk serve stop`で行い、やめる時は`serve_service`を`false`にして`update-dotfiles`を実行する。
止めたものは、次の`start`か、ログオン（LinuxではPCの起動）まで止まったままになる。

ほかの端末のセッションと設定もまとめて見るには、SSHの接続先を足す。

```bash
atk config add remote_hosts <ユーザー>@<ホスト>
```

Windowsへつなぐ時は、つなぐ先でユーザーがログオンしている必要がある。

## 外へ公開する

外から開く場合は、HTTPSのリバースプロキシを前に置く。
画面を開ける人は全部の操作ができるため、公開する前にプロキシの認証かパスキーで使う人を限る。
リバースプロキシからは、元のホスト名を`Host`か`X-Forwarded-Host`で渡す。

## パスキーでログインした人だけに使わせる

設定`serve_auth`を有効にすると、登録済みのパスキーでログインした人だけが画面を使える。
同じサーバーにログインできる人が何人かいる時にも使う。

1. 公開中か公開予定でプロキシに認証がなければ、先にプロキシへ一時的な認証を付けるか、接続元を自分だけに絞る。
   有効にするまでは、画面を開ける人がパスキーを登録できるためである
2. 使うURLごとに画面を開き、「設定」→「atk serve」→「パスキー」で登録する。
   パスキーは登録した時のホスト名で使える。
   IPアドレスのURLでは登録できないため、手元では`http://localhost:28766/`（Windowsは28876番）を使う
3. 一覧に覚えのないパスキーがないことを確かめ、`serve_auth`を`true`で保存する。
   設定はすぐ有効になるので、一時的な認証か接続元の制限を外す

30日使わないと、もう一度ログインが要る。
`localhost`など同じホスト名でほかの人が動かすサービスを開く時は、別のブラウザーかプロファイルを使う。
ログインのCookieが、同じホスト名の別のポートにも送られるためである。

後から別のホスト名を足す時は、手順1と同じ一時的な認証か接続元の制限を付けてから、次の順で進める。

1. `atk config set serve_auth false`を実行する
2. 新しいURLを開いてパスキーを登録する
3. `serve_auth`を`true`に戻し、一時的な認証か接続元の制限を外す

## 閉じていても通知を受け取る

HTTPSで開いたワークアイテムの画面で「通知を有効化」を押して許可し、続けて出る「閉じていても通知する」を押すと、画面を閉じていても通知が届く（Chrome・Edge・Firefox）。
iPhoneとiPad（16.4以降）は、Safariの共有メニューからホーム画面に追加し、そのアイコンから開いて押す。

- 届く通知は答えを待つUWIで、返事と報告は「判断待ち」で見る
- 端末ごとに登録し、止める時は「Web Pushを解除」を押す
- 通知にWIの題名と本文は入らない

## 通信を二重に暗号化する

設定`serve_encrypted_transport`を有効にすると、HTTPSに重ねて要求と応答の中身を暗号化する。
HTTPSと認証は続けて使う。

HTTPSか`localhost`・`127.0.0.1`で開いたブラウザーだけが使えるため、HTTPの別のホスト名で開く端末があれば先にHTTPSにする。
準備ができたら、`atk serve`が動く端末で設定を変えて`atk serve`を起動し直す。

```bash
atk config set serve_encrypted_transport true
```

常駐させている場合は、`atk serve stop`の後に`atk serve start`を実行する。
切り替えた後は「閉じていても通知する」を押し直す。
プロキシの認証がCookieを使う時は、CookieのPathを`atk serve`の前置き（または`/`）にする。

## 困った時

### パスキーをなくした

ほかのパスキーでログインして、なくしたものを削除する。
1つも使えない時は、公開中ならプロキシの一時認証や接続元の制限を付け、`atk serve`が動く端末で`atk config set serve_auth false`を実行する。
なくしたパスキーを削除して新しいものを登録し、`serve_auth`を`true`に戻す。

### 暗号化を有効にしたら画面が開けない

`atk serve`が動く端末で`atk config set serve_encrypted_transport false`を実行して`atk serve`を起動し直し、ブラウザーで再読み込みする。
直らなければ、環境変数`AGENT_TOOLKIT_CONFIG_SERVE_ENCRYPTED_TRANSPORT`が設定されていないか確かめる。

### 通知が届かない

ワークアイテムの画面を開き、「閉じていても通知する」が出ていれば押す。
`serve_auth`を有効にした後は、ログインして画面を開くとまた届く。

### エラーの原因を見たい

次のコマンドで警告以上のログを見る。

```bash
atk serve logs --priority warning
```

Linuxで`atk serve`を手動で起動した時は、`atk config get state_dir`が示すフォルダーの`serve/atk-serve.log`を開く。

### 操作が遅い

`atk config get state_dir`が示すフォルダーの`serve/timings.jsonl`に、操作ごとの時間が残る。
`"kind": "operation"`で`total_ms`が大きい行を探し、エージェントに調査を頼む。
