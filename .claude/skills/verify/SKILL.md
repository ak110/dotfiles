---
name: verify
description: >
  dotfilesの`atk`のCLI（WIキュー、計画の保存と取得、設定）を、実ユーザーのデータから隔離した環境で実プロセスとして起動・操作し、
  証拠を取って後始末する手順と機能一覧。
  `atk`のCLIの挙動（`agent-toolkit/agent_toolkit/_atk/`など）を変えた後、commit前に変えた機能を実際に動かして確かめる時に使う。
  CLIを使わないhook・MCP・画面の確認は、既存の隔離手順へ案内する。
  スキルや役割文書を移動・改名した後に、委譲先の起動本文とhookの案内が指す参照の実在を確かめる時にも使う。
  発話分類など規範の効果を、実認証のClaude Codeを直接起動（`claude -p`）して観測する前にも使う。
---

# dotfilesの`atk` CLIの検証

変更した`atk`をユーザーと同じ操作で動かして結果を確かめ、ユーザーの実環境やキューを汚さずに検証できるようにする。
検証対象のworktreeの`atk`を、実ユーザーのホーム、設定、private-notes、依存環境から切り離した作業領域で、実プロセスとして動かす。
本書の操作と証拠の保存はLinuxのCLIを対象とする。
CLIを確かめる時は「起動」から「後始末」までと、対象の「機能一覧」を使う。
画面・hook・MCPは「機能一覧」から該当する隔離経路を選ぶ。
テストの選び方は`.claude/skills/develop-dotfiles/references/verification.md`「変更範囲の検証の値」、この手順の保守は`agent-basics:verify-skill`に従う。

以下の`<sandbox>`は`<検証対象のworktree>/.claude/skills/verify/scripts/atk-sandbox.sh`の絶対パス、`<S>`は作業領域、`<E>`は証拠の置き場所の絶対パスである。

## 起動

1. `<S>`と`<E>`を作る。
   `<S>`はGitのリポジトリを含むため、`agent-toolkit:run-commands/references/managed-temp.md`「一時root直下に作成する領域」のとおり、一時root直下に`mktemp -d '<一時root>/verify-atk-XXXXXXXX'`で作る。
   `<E>`は後始末の後も読むため、セッションのmanaged-tempの中に`mktemp -d`で作る。
2. `<sandbox> setup <S> <E>`を実行する。
   `<S>`に、隔離したホームとXDGの各ディレクトリ、private-notesとその送り先の裸のリポジトリ、git設定、検証対象の`agent-toolkit/scripts/atk`を指す`atk`を作る。
   隔離に使う環境変数は`<S>/sandbox.env`に書き、`<E>`へ写す。
   uvとmiseは、取得し直しとmiseの信頼登録の不足を避けるため、実環境の取得物と状態を使う。
   最後に`atk info`で依存環境を`<S>/runtime-data`へ準備し（uvのキャッシュからのリンクで数秒）、導入の出力は`<E>`へだけ残す。
3. 次の「状態確認」が成功したら使える状態とする。
   CLIはコマンドごとに終わり、常駐するプロセスを起動しない。

## 状態確認

実ユーザーの記録へのcommitやpushを防ぐため、最初の操作の前と想定外の結果の後に`<sandbox> doctor <S>`を実行する。
次の3つが全て一致する時だけ操作に進む。

- `atk info`のplugin root: 検証対象の`agent-toolkit`
- `atk config get private_notes`: `<S>/private-notes`
- そのorigin: `<S>/notes-remote.git`

## 操作

`<sandbox> run <S> <ラベル> <コマンド...>`で1コマンドずつ実行する。
コマンドはGitの作業ツリーの外の`<S>/work`をcwdとし、`<S>/sandbox.env`の環境変数だけを持つ環境で動く。
`atk`は検証対象のworktreeの起動部分を、`git`は`<S>/gitconfig`を使う。
Claude Codeを別途起動する時は、この隔離環境で`agent-basics:writing-standards/references/investigation.md`「エージェントCLIを検証で起動する時の隔離」に従う。
対象リポジトリは`--target-repo github.com/example/verify`のように実在しないURLで指定する。
原稿は`<S>/work`へ書いて`--body-file`で渡す。

## 証拠

`run`と`doctor`はコマンドごとに、引数、標準出力、標準エラー、終了コードを`<E>/<連番>-<ラベル>.{cmd,out,err,rc}`へ保存する。

- 公開のサブコマンドだけで操作し、内部の関数やテストの補助で得た結果は証拠から外す。
- 状態を変えた操作は、`成功:`で始まる行と終了コード0に加えて、送り先の裸のリポジトリの履歴で確かめる。
- `--dry-run`では送り先の履歴が変わらないことを確かめる。

## 後始末

`<sandbox> cleanup <S>`を、成功した後と、失敗した反復の後に実行する。
環境変数`HOME`が`<S>/home`のプロセスが残っていれば、一覧を出して何も消さずに失敗する。
その時は残ったプロセスを起動した時の識別子で止めてから再実行する（名前で止めない）。
残りが無ければ`<S>`だけを消して不在を確かめ、`<E>`に残った証拠の件数を示す。

## 機能一覧

CLIは「起動」と「状態確認」の後に対象の操作を実行する。
重要経路の台帳（`scripts/golden_paths.json`）に載る流れは、台帳の経路の試験も実行する。
対応する経路は`atk wi process-loop`が`process-loop-*`、WIの投入と同期が`wi-submit-sync`、hookが`hook-delivery`、`atk serve`のprocess-loop画面が`process-loop-screen`である。
CLI以外を確かめる場合は、次の表のうち該当する入口で、使った条件と回収の結果を別に記録する。
既存のテストが応答を判定する場合は、応答本文を取り直さず、テスト名・合否と確かめた範囲を保存する。
`<名前>`は前の段の出力から取る値である。

| 機能 | 隔離した代表操作と期待結果 |
| --- | --- |
| CLI | 以下のWI・計画・設定を操作し、結果と保存先を比べる |
| `atk status` | `agent-toolkit/agent_toolkit/_agents_server/progress_status_test.py` の公開コマンドの試験を使う。試験内で隔離キューと2つの登録先を作り、対象別件数、オーケストレーターが未確認の理由、既定のローカル読取と対象絞り込みを確かめる |
| `atk serve` | `.claude/skills/develop-dotfiles/references/browser.md`「画面とブラウザー」の一時データでWIを保存し、画面と保存本文が一致することを確かめる |
| hook | `<sandbox> run <S> hook env AGENT_TOOLKIT_CONFIG_SESSION_REVIEW_AUTO_START=false uv run --no-cache --no-config --no-project --python 3.15 python <plugin root>/scripts/launch.py agent_toolkit/hook.py rules_context_codex < <S>/work/hook-input.json`で隔離したSessionStart入力を渡し、終了0と通知JSONを確かめる |
| MCP | 下記の隔離したstdioのテストで、公開ランチャーの応答と転送・管理サービスの回収を確かめる |
| 委譲先の起動本文とhookの案内の参照 | 下記「委譲先の起動本文とhookの案内の参照の確認」で本文を採取し、不成立の参照が0件であることを確かめる |

MCPの代表操作は、リポジトリルートで次を実行する。

```bash
uv run --frozen pytest agent-toolkit/agent_toolkit/_agents_server/mcp_transport_test.py::test_launcher_records_stdin_close_exit
```

公開ランチャーの`initialize`と`tools/list`、標準入力を閉じた後の転送の終了、管理サービスを停止した後の終了記録を確かめるテストである。
モデルや業務ツールの実行はこのテストの対象外とする。

hook入力には`hook_event_name: SessionStart`、`source: startup`、合成の`session_id`、`cwd`として`<S>/work`を持つJSONオブジェクトを使う。

### 委譲先の起動本文とhookの案内の参照の確認

スキル・参照資料・役割文書の移動、改名、節名の変更の後と、役割の起動入力に求める内容を変えた時は、`.claude/skills/verify/references/startup-body-references.md`を全文読んで従う。

### WIの投入から採用まで

AWIをinboxへ投入し、一覧と本文で確かめ、処理中を経て採用で終える。
到達する操作は`atk wi add`、`list`、`show`、`start-processing`、`adopt`である。

1. `<S>/work/body.md`へH1と本文を持つ原稿を書く。
2. `<sandbox> run <S> add-dry-run atk wi add --dry-run --target-repo github.com/example/verify --body-file <S>/work/body.md`を実行する。
   `成功:`の行と原稿の冒頭が出る。
3. `<sandbox> run <S> add atk wi add --target-repo github.com/example/verify --body-file <S>/work/body.md`を実行する。
   `成功: 1件をinboxへ投入した`と保存先`<S>/private-notes/<年>/<月>/<WI名>`が出る。
4. `<sandbox> run <S> list atk wi list --target-repo github.com/example/verify`を実行する。
   `<WI名>`が`[inbox/`で始まる状態で並ぶ。
5. `<sandbox> run <S> show atk wi show <WI名> --target-repo github.com/example/verify`を実行する。
   `state: inbox`と原稿の本文が出る。
6. `<sandbox> run <S> start atk wi start-processing <WI名> --target-repo github.com/example/verify`を実行する。
   `成功: 1件をprocessingへ移した`が出る。
7. `<sandbox> run <S> adopt atk wi adopt <WI名> --note=検証で採用 --target-repo github.com/example/verify`を実行する。
   `成功: 1件をadoptedへ移した`が出る。
8. `<sandbox> run <S> adopted atk wi list --state adopted --target-repo github.com/example/verify`を実行する。
   `<WI名>`が`[adopted/`で始まる状態で並ぶ。
9. `<sandbox> run <S> remote-log git -C <S>/notes-remote.git log --stat`を実行する。
   初期化の後に投入、処理開始、採用の3件のcommitがあり、どれも`<WI名>`の1ファイルを変えている（dry-runのcommitは無い）。
10. `<sandbox> run <S> remote-body git -C <S>/notes-remote.git show HEAD:<年>/<月>/<WI名>`を実行する。
   `state: adopted`と、`## 処理結果`の下に`メモ: 検証で採用`がある。

### 処理対象WI一覧の作成・保存・取得

作業先は`<S>/home/.claude/plans`とする。

1. `<S>/work/list-source.md`にfrontmatterとH1だけの原稿を置く。
   frontmatterは`launch_route: implement`、`target_repo: <S>/private-notes`、`related_wis: []`とし、`<S>`を隔離領域の絶対パスに替える。
   `<sandbox> run <S> list-create atk run-script wi-processing-list-create -- --name 19-1030_verify-sample --main-source <S>/work/list-source.md --work-dir <S>/private-notes`で作成する。
   出力された絶対パスを`<一覧>`として、`<sandbox> run <S> list-check atk run-script wi-processing-list-check -- <一覧> --work-dir <S>/private-notes`を実行する。
   検査は終了コード0になる。
   内容を比べるため、一覧の写しを`<S>/work/list-original.md`に置く。
2. `<sandbox> run <S> list-commit atk wi-processing-lists commit <一覧>`を実行する。
   `成功:`の行に保存先`<年>/<月>/19-1030_verify-sample.md`が出る。
   作業先の一覧は回収される。
3. `<sandbox> run <S> list-checkout atk wi-processing-lists checkout <年>/<月>/19-1030_verify-sample.md`を実行する。
   `成功:`の行に取得先の絶対パスが出る。
   `<sandbox> run <S> list-diff diff -- <S>/work/list-original.md <取得先>`は出力なしで終了コード0になる。
4. `<sandbox> run <S> list-remote-log git -C <S>/notes-remote.git log --stat -1`の出力で、`plans/<年>/<月>/19-1030_verify-sample.md`を足している。

### 設定の取得と変更

1. `<sandbox> run <S> config-before atk config get codex_fast_mode`を実行する。
   `auto`が出る。
2. `<sandbox> run <S> config-set atk config set codex_fast_mode true`を実行する。
   `成功:`の行が出る。
3. `<sandbox> run <S> config-after atk config get codex_fast_mode`を実行する。
   `true`が出る。
4. `<sandbox> run <S> config-file cat <S>/home/.config/agent-toolkit/config.json`を実行する。
   `"codex_fast_mode": "true"`が保存されている（値は文字列で保存される）。

### 誤りやすい点と対象外

- ホストのディスクの空きが容量の10%を割ると、`atk`が標準エラーへ空きの警告を書く。
  隔離した一時rootの使用量とは無関係のため、機能の失敗と区別する。
- ホームを隔離する。
  取得・保存はホーム配下の新旧の作業先を読み書きする。
- この隔離環境には資格情報を入れず、実認証での委譲起動は合成CLIの試験と分ける。
  実認証で`atk run-skill`を観測する場合は、LinuxのClaude Codeで試行専用のHOME・ホスト設定・XDG状態・cwdを使う。
  同じ試行領域にある別のキューを`--isolated-private-notes <別のGitキュー>`で指定する。
  信頼設定やSessionStart・Stopの書き込みが起きない方法で子を起動・終了し、子の`atk config get private_notes`が指定先と一致することを確かめる。
  そのGitで`remote get-url --all <remote>`と`remote get-url --push --all <remote>`を読み、取得先と送信先が試行内のローカルGitだと確かめる。
  実際の子で書き込みなしに確かめられない場合は、保存を伴う試行を始めない。
- Windowsの`atk.cmd`は対象外とする。

### 実認証で発話分類を確かめる

発話分類など規範の効果を、実認証のClaude Codeを直接起動（`claude -p`）して観測する時は、起動の前に`.claude/skills/verify/references/claude-eval.md`を全文読んで従う。
