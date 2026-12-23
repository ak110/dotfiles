---
name: verify
user-invocable: false
description: >
  dotfilesの`atk`のCLI（WIキュー、計画の保存と取得、設定）を、実ユーザーのデータから隔離した環境で実プロセスとして起動・操作し、
  証拠を取って後始末する手順と機能一覧。
  `atk`のCLIの挙動（`agent-toolkit/agent_toolkit/_atk/`など）を変えた後、commit前に変えた機能を実際に動かして確かめる時に使う。
  CLIを使わないhook・MCP・画面の確認は、既存の隔離手順へ案内する。
  スキルや役割文書を移動・改名した後に、委譲先の起動本文とhookの案内が指す参照の実在を確かめる時にも使う。
  発話分類など規範の効果を、実認証のClaude Codeを直接起動（`claude -p`）して観測する前にも使う。
---

# dotfilesの`atk` CLIの検証

守る結果: 変更した`atk`を実環境から完全に隔離された作業領域で実プロセス実行し、ユーザーデータやキューを汚さずに動作証拠を得る。
検証対象のworktreeの`atk`を、実ユーザーのホーム、設定、private-notes、依存環境から切り離した作業領域で、実プロセスとして動かす。
本書の操作と証拠の保存はLinuxとWindowsのCLIを対象とする。
CLIを確かめるときは「起動」から「後始末」までと、対象の「機能一覧」を使う。
画面・hook・MCPは「機能一覧」から該当する隔離経路を選ぶ。
テストの選び方は`.claude/skills/develop-dotfiles/references/verification.md`「変更範囲の検証の値」、この手順の保守は`agent-basics:verify-skill`に従う。

以下の`<sandbox>`は検証対象のworktreeのルートで実行する`uv run --frozen python scripts/atk_sandbox.py`、`<S>`は作業領域、`<E>`は証拠の置き場所の絶対パスである。

## 起動

1. `<S>`と`<E>`を作る。
   `<S>`はGitのリポジトリを含むため、run-commandsの一時領域の選択に従い、一時root直下に`mktemp -d '<一時root>/verify-atk-XXXXXXXX'`で作る。
   `<E>`は後始末の後も読むため、セッションのmanaged-tempの中に`mktemp -d`で作る。
2. `<sandbox> setup <S> <E>`を実行する。
   `<S>`に、隔離したホーム（`<S>/home`）、private-notesとその送り先の裸のリポジトリ、git設定を作り、`<E>`とuv・miseの位置を`<S>/sandbox.json`へ記録する。
   uvとmiseは、取得し直しとmiseの信頼登録の不足を避けるため、実環境の取得物と状態を使う。
   最後に`atk info`で依存環境を`<S>/home/agent_toolkit_runtime_data`へ準備し（uvのキャッシュからのリンクで数秒）、導入の出力は`<E>`へだけ残す。
3. 次の「状態確認」が成功したら使える状態とする。
   CLIはコマンドごとに終わり、常駐するプロセスを起動しない。

### 隔離保存先でagents_serverを起動する場合の前提

隔離した保存先（`AGENT_TOOLKIT_STORAGE_ROOT=<R>`）でagents_serverを起動する検証では、起動前に次の2点を守る。

- 別配布物との管理サービス混在を防ぐため、検証対象の配布物だけを動かすときは`AGENT_TOOLKIT_AGENTS_SERVICE_SCOPE`を指定せず既定の配布物別領域を使う。
  未指定時は配布物別の領域（`distribution:<配布元>`）となり、同じ保存先へ別の配布物（主作業ツリーのagy用など）がつないでも、別の配布物は自分の世代を予約せず検証対象の配布物の管理サービスだけが会話を扱う。
  任意の名前を指定すると、同じ名前を渡した他の配布物とも管理サービスを共有し、新しい版へ切り替わる。
- 実認証のClaude Code委譲を起動して実環境と同じ週次ペース保護の判定にする場合は、隔離先の管理サービスを起動する前に観測DBを写す。
  実環境の`usage-observations.sqlite3`（`~/.local/state/agent-toolkit/usage-observations.sqlite3`など）を`<R>/state/agent-toolkit/usage-observations.sqlite3`へ複製する。
  複製は元DBへ書き込まずWALも取り込めるSQLiteのbackup APIで行う。
  複製しないと隔離先のDBに使用率の観測が無いため、実環境と異なるペース保護の判定になり得る（観測が無ければ止めない）。

```bash
mkdir -p <R>/state/agent-toolkit
uv run --no-project python -c '
import pathlib, sqlite3, sys
src = sqlite3.connect(f"file:{pathlib.Path(sys.argv[1]).resolve()}?mode=ro", uri=True)
dst = sqlite3.connect(sys.argv[2])
try:
    src.backup(dst)
finally:
    dst.close()
    src.close()
' ~/.local/state/agent-toolkit/usage-observations.sqlite3 <R>/state/agent-toolkit/usage-observations.sqlite3
```

## 状態確認

実ユーザーの記録へのcommitやpushを防ぐため、最初の操作の前と想定外の結果の後に`<sandbox> doctor <S>`を実行する。
次の3つがすべて一致するときだけ操作に進む。

- `atk info`のplugin root: 検証対象の`agent-toolkit`
- `atk config get private_notes`: `<S>/private-notes`
- そのorigin: `<S>/notes-remote.git`

## 操作

`<sandbox> run <S> <ラベル> <コマンド...>`で1コマンドずつ実行する。
コマンドはGitの作業ツリーの外の`<S>/work`をcwdとし、試験の隔離と同じ定義の保存先の変数と記録した値だけを持つ環境で動く。
`atk`は検証対象のworktreeの起動部分を、`git`は`<S>/gitconfig`を使う。
Claude Codeを別途起動するときは、この隔離環境で`agent-basics:evidence-standards/SKILL.md`「エージェントCLIを検証で起動するときの隔離」に従う。
対象リポジトリは`--target-repo github.com/example/verify`のように実在しないURLで指定する（作業ツリーのHEADを使わない試行）。
作業ツリーのHEADを`target_commit`へ入れる試行では、Gitの設定と履歴が`<S>`の中に閉じる使い捨てのリポジトリを作り、そのパスを`--target-repo`へ渡す。
試行元リポジトリのGit設定汚染を防ぐため、設定を共有する`git worktree add`や`atk trial-worktree create`は使わず`git init <S>/target`で独立リポジトリを作る。

1. `git init <S>/target`でリポジトリを作り、ファイルを1つ加えて初回のcommitを作る。
2. originは対象の識別だけに使う実在しないURLで加える（`git -C <S>/target remote add origin https://github.com/example/verify`）。
3. 外部のGit通信を`git -C <S>/target config protocol.allow never`と`git -C <S>/target config protocol.file.allow always`で止める。
4. HEADを読む試行では`--target-branch`を渡さず、系統も登録しない。
   系統があると`atk wi add`はHEADではなく`refs/remotes/origin/<系統>`を読む。
5. 外部通信とリポジトリ識別子のずれを防ぐため、対象のGit通信は`git init --bare <S>/target.git`で作った専用裸リポジトリとだけ行い、識別用のoriginのURLは変えない。
   送信は`git -C <S>/target config remote.origin.pushurl <S>/target.git`でその裸のリポジトリへ向ける。
   取得は`git -C <S>/target fetch <S>/target.git '+refs/heads/*:refs/remotes/origin/*'`のようにパスを直接指定する。
   `git fetch origin`や`ls-remote origin`のようにoriginを名指しする取得は、識別用のURLへ向かって失敗する。
   `url.<base>.insteadOf`は`git remote get-url`の結果も書き換えて識別子を変える害があるため使わない。
   系統の登録（`atk config repos add --branches`）は`ls-remote origin`失敗を招くため隔離試行では行わず、系統なしの投入で検証する。
6. `atk wi add`の成功は`<S>/private-notes`への保存を示す。
   裏の同期の完了を待たないため、直後の送り先に投入のcommitがなければ、照会時点の未到達として扱う。
   到達が完成条件なら、まだ届いていない場合は`<sandbox> run <S> notes-sync atk wi commit`で隔離先への同期を指示する。
   `<sandbox> run <S> notes-log git -C <S>/notes-remote.git log`で投入のcommitを確認する。
   続けて`<sandbox> run <S> notes-body git -C <S>/notes-remote.git show <投入のcommit>:<年>/<月>/<WI名>`で送り先の保存本文を読む。
   保存では改行などが正規化されるため、原稿のバイト列を送り先で探さない。
   原稿の本文は`<S>/private-notes/<年>/<月>/<WI名>`の保存結果で改行を揃えて確かめ、送り先の保存本文がその保存結果と一致すれば到達とする。
   frontmatterの`target_repo`は識別用の値（`github.com/example/verify`）と一致すること、`target_commit`は`--target-repo`に渡す値が作業ツリーのパスかURLかで期待が異なることを確かめる。
   作業ツリーのパスを渡した試行では試行に使ったrevision（HEADなら`git -C <S>/target rev-parse HEAD`）と一致し、URLを直接渡した試行ではfrontmatterに`target_commit`がない。
   明示した同期が失敗したか、試行で設けた待機上限までに到達を確認できなければ、同期の終了コード・診断または待機上限と最後の照会結果を記録する。
   この場合も、`<S>/private-notes`で確かめた本文は投入の結果として別に残す。

実キューへの誤送信を防ぐためprivate-notesの同期先は「起動」で作った`<S>/notes-remote.git`のままとし、外向きの取得や公開を前提にせず隔離内で完結させる。
原稿は`<S>/work`へ書いて`--body-file`で渡す。

## 証拠

`run`と`doctor`はコマンドごとに`<E>/<連番>-<ラベル>.{cmd,out,err,rc}`へ証拠を保存する。
`.cmd`に記録するのは実行ファイル名だけで、引数は保存しない。
`.out`は標準出力、`.err`は標準エラー、`.rc`は終了コードである。

- 公開CLI導線の欠陥見逃しを防ぐため、CLIの検証操作は公開サブコマンドだけで行い、内部関数やテスト補助で得た出力はCLIの動作の証拠に数えない。
- 状態を変えた操作は、`成功:`で始まる行と終了コード0に加えて、送り先の裸のリポジトリの履歴で確かめる。
  WIの投入では「操作」の手順6に従い、ローカル保存、照会時点の未到達、到達を完成条件とする試行の最終結果（送り先の本文、同期の失敗または待機上限）を分けて記録する。
- `--dry-run`では送り先の履歴が変わらないことを確かめる。

## 後始末

`<sandbox> cleanup <S>`を、成功した後と、失敗した反復の後に実行する。
環境変数`HOME`か`USERPROFILE`が`<S>/home`のプロセスが残っていれば、一覧を出して何も消さずに失敗する。
実環境プロセスの誤停止を防ぐため、残ったプロセスは名前一致ではなく、起動時に控えたPIDと起動時刻の両方が一致するものだけを止めてから再実行する。
残りがなければ`<S>`だけを消して不在を確かめ、`<E>`に残った証拠の件数を示す。

隔離した保存先（`AGENT_TOOLKIT_STORAGE_ROOT=<R>`）でagents_serverを起動した検証は、試行領域を消す前に次の順で管理サービスを止める（Linux）。

1. 隔離した側の担当の作業がすべて終わったことを確かめる。
   `grep -rl '"terminal": *false' <R>/state/agent-toolkit/agents-server/sessions`が、作業中（実行中のturnか自動再開待ち）の担当の記録を示す。
   出力がなくなるまで待つ。
   隔離した保存先では、期間配分の見直しの担当（`allocation-review`）は既定で起動しない（`AGENT_TOOLKIT_ALLOW_ISOLATED_ALLOCATION_REVIEW=1`を明示したときだけ起動する）。
   自分が起動した担当を待たずに止めるときは、その担当を起動したMCPのクライアントから`kill`を呼ぶ。
   別の会話やシェルの`atk agents kill`では止められず、`<R>`を指定しない実行は実環境の担当へ向かう。
   作業中の担当があると、管理サービスはSIGTERMの後もその終了を待つ（正常な動作）。
2. 検証で起動したMCPのクライアント（`agents_server_mcp.py`の転送側を起動したもの）を、起動時のPIDで終える。
   動き続ける転送側は、止めた管理サービスを起動し直す。
3. `pgrep -af '<R>/state/agent-toolkit/services/agents-serve[r]'`の出力を控える。
   `--agents-service`を含む行が起動元、含まない行が管理サービスである。
   任意の名前を領域に指定して別の配布物と共有した場合を含め、表示されたすべての組を対象にする。
   検索を実行するシェル自身が一致しないよう、`[r]`の形のまま使う。
   `ps -o pid=,lstart=,comm= --ppid <管理サービスのPID>`で、組ごとに担当のCLIのPIDと開始時刻も控える。
   管理サービスの行がなければ既に終了しており、手順4と5は要らない。
4. 起動元と管理サービスのPIDへ`kill -TERM`を送り、10秒以内に、控えた全PIDが`ps -o pid=,lstart=,comm= -p <PIDのコンマ区切り>`から消えたことを確かめる。
5. 残ったら不具合として観測を記録する。
   どの配布物の世代が残ったかは、起動元の`--project`で分かる。
   続けて、検証対象のworktreeの`agent-toolkit`で`uv run --frozen python -m agent_toolkit._testing.service_lifetime <R>/state < /dev/null`を実行する。
   この回収は、同じ保存先の起動元、管理サービス、転送側とその子孫を止める（SIGTERMで終わらなければSIGKILL）。
   管理サービスが先に終わって残った担当のCLIは対象にならないため、手順4の`ps`をもう一度実行する。
   残ったPIDは、開始時刻と名前が控えと同じ場合だけ`kill -TERM <PID>`で止め、消えたことを確かめる。

## 機能一覧

CLIは「起動」と「状態確認」の後に対象の操作を実行する。
重要経路の一覧（`scripts/golden_paths.json`）に載る流れは、一覧の経路の試験も実行する。
対応する経路は`atk wi process-loop`が`process-loop-*`、WIの投入と同期が`wi-add-sync`、hookが`hook-delivery`、`atk serve`のprocess-loop画面が`process-loop-screen`である。
CLI以外を確かめる場合は、次の表のうち該当する入口で、使った条件と回収の結果を別に記録する。
既存のテストが応答を判定する場合は、応答本文を取り直さず、テスト名・合否と確かめた範囲を保存する。
`<名前>`は前の段の出力から取る値である。

| 機能 | 隔離した代表操作と期待結果 |
| --- | --- |
| CLI | 以下のWI・計画・設定を操作し、結果と保存先を比べる |
| `atk status` | `agent-toolkit/agent_toolkit/_agents_server/progress_status_test.py` の公開コマンドの試験を使う。試験内で隔離キューと2つの登録先を作り、対象別件数、オーケストレーターが未確認の理由、既定のローカル読取と対象絞り込みを確かめる |
| `atk serve` | `.claude/skills/develop-dotfiles/references/browser.md`「atk serveの画面と実ブラウザー」の一時データでWIを保存し、画面と保存本文が一致することを確かめる |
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

スキル・参照資料・役割文書の移動、改名、節名の変更の後と、役割の起動入力に求める内容を変えたときに行う。
起動本文と案内は実装が組み立てるため、組み立て後に残る古い参照は原本の検索では見つからない。
隔離はpytestのfixtureが行うため、`<sandbox>`の準備は要らない。

1. 結果の置き場所`<B>`を、セッションのmanaged-tempの中に`mktemp -d`で作る。
2. 検証対象のworktreeのルートで`VERIFY_OUT=<B> uv run --frozen pytest -p no:cacheprovider .claude/skills/verify/scripts/capture_startup_bodies.py`を実行する。
3. 全件が成功し、不成立の参照（`NOFILE`・`NOSECTION`・`NOITEM`・`NOPATH`）が0件であることを確かめる。
   不成立があれば、原本か組み立ての実装を直し、同じコマンドで0件になるまで繰り返す。
4. 確認を終えたら`rm -r -- <B>`で`<B>`を消す。

採取する対象、結果の読み方、不成立に数えない参照は`.claude/skills/verify/references/startup-body-references.md`にある。

### WIの処理候補

1. 新しい隔離環境で「操作」の手順1〜3に従い、識別用のoriginが`https://github.com/example/verify`の使い捨てのリポジトリ`<S>/target`を作る。
   系統は登録せず、投入と一覧のどちらにも`--target-branch`を渡さない。
2. `<S>/work/body.md`へH1と本文を持つ原稿を書き、`<sandbox> run <S> select-add atk wi add --target-repo <S>/target --body-file <S>/work/body.md`でAWIを1件投入する。
3. `<sandbox> run <S> select-local atk wi list --state=processable --selection-candidates --target-repo <S>/target --skip-pull --jsonl`を実行する。
   終了コード0で、投入したWIが`"ready":true`の1行として出る。
   この一覧はローカルの作業ツリーを使う。
   `--target-repo github.com/example/verify`のようにURLを渡すと「ローカルパスとして存在しない」で終了コード2になる。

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
   初期化の後に投入、処理開始、採用の3件のcommitがあり、どれも`<WI名>`の1ファイルを変えている（dry-runのcommitはない）。
10. `<sandbox> run <S> remote-body git -C <S>/notes-remote.git show HEAD:<年>/<月>/<WI名>`を実行する。
   `state: adopted`と、`## 処理結果`の下に`メモ: 検証で採用`がある。

### WIの添付

添付を試すときだけ、上の投入例とは別に保存した隔離先のWIと、合成した`<S>/work/check.txt`を使う。
`<E>`の実行記録はWIには添付されない。

1. `<sandbox> run <S> attach atk wi attach <WI名> <S>/work/check.txt`で添付する。
2. `<sandbox> run <S> attached atk wi attachments <WI名>`の一覧に`check.txt`がある。
3. `<sandbox> run <S> detach atk wi detach <WI名> check.txt`で取り除く。
4. `<sandbox> run <S> detached atk wi attachments <WI名>`の一覧から`check.txt`が消える。
   「操作」の手順6で同期し、`<sandbox> run <S> history git -C <S>/notes-remote.git log --stat`で追加と削除の両方が履歴に残ることを確かめる。

### 処理対象WI一覧の作成・保存・取得

作業先は`<S>/home/.claude/plans`とする。

1. `<S>/work/list-source.md`にfrontmatterとH1だけの原稿を置く。
   frontmatterは`launch_route: implement`、`target_repo: <S>/private-notes`、`related_wis: []`とし、`<S>`を隔離領域の絶対パスに替える。
   次のコマンドで作成する。

   ```sh
   <sandbox> run <S> list-create atk run-script wi-processing-list-create -- --name 19-1030_verify-sample --main-source <S>/work/list-source.md --work-dir <S>/private-notes
   ```

   出力された絶対パスを`<一覧>`とする。
   内容を比べるため、一覧のコピーを`<S>/work/list-original.md`に置く。
2. `<sandbox> run <S> list-commit atk wi-processing-lists commit <一覧>`を実行する。
   `成功:`の行に保存先`<年>/<月>/19-1030_verify-sample.md`が出る。
   作業先の一覧は回収される。
3. `<sandbox> run <S> list-checkout atk wi-processing-lists checkout <年>/<月>/19-1030_verify-sample.md`を実行する。
   `成功:`の行に取得先の絶対パスが出る。
   `<sandbox> run <S> list-diff diff -- <S>/work/list-original.md <取得先>`は出力なしで終了コード0になる。
4. `<sandbox> run <S> list-remote-log git -C <S>/notes-remote.git log --stat -1`の出力で、`plans/<年>/<月>/19-1030_verify-sample.md`を足している。

### 設定の取得と変更

1. `<sandbox> run <S> config-before atk config get session_review_auto_start`を実行する。
   `true`が出る。
2. `<sandbox> run <S> config-set atk config set session_review_auto_start false`を実行する。
   `成功:`の行が出る。
3. `<sandbox> run <S> config-after atk config get session_review_auto_start`を実行する。
   `false`が出る。
4. `<sandbox> run <S> config-info atk info`の`設定ファイル:`の行のファイルに`"session_review_auto_start": "false"`が保存されている（値は文字列で保存される）。
5. アカウントごとの設定（`codex_auto_reset`など）は端末の値として保存できない。
   `<sandbox> run <S> config-account atk config set codex_auto_reset true`は終了2で、`--account current`か利用枠画面を案内する。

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

### 実認証で発話分類を確かめる

Linuxの端末から `claude -p` を直接起動すると、非対話でも通常の振り返り待ちに登録される。
エージェントのツールから直接起動した会話は登録されないが、起動口から起動した評価と対照は評価領域の待ちに登録される。
発話分類の評価と対照は、下の手順のとおり起動口`atk run-script claude-eval-launch`だけで起動する。
起動口は会話の文脈の変数（`agent-toolkit/agent_toolkit/_common/mcp_environment.py`の`_NON_INHERITABLE_NAMES`）を外すため、委譲先から起動しても委譲の印は子へ渡らない。

これとは別に、起動のしかた（Bashからの直接起動、端末、tmux）ごとに待ちへ登録されるかを確かめる時だけ、`claude -p`・`codex exec`を直接起動する。
委譲先（agents_serverの担当など）のBashから直接起動すると、子が委譲の印を引き継ぎ、確かめたい判定より前に委譲先として除外される。
印は`agent-toolkit/agent_toolkit/_common/delegated_session.py`の`is_delegated`が読む`AGENT_TOOLKIT_DELEGATED_SESSION`と`AGENT_TOOLKIT_OWNER_SESSION`である。
印を外したうえで、`agent-basics:evidence-standards/SKILL.md`「エージェントCLIを検証で起動するときの隔離」の隔離を、直接起動にもそのまま当てる。
`HOME`、XDGの各保存先、CLIの保存先（Claude Codeは`CLAUDE_CONFIG_DIR`、Codexは`CODEX_HOME`）、agent-toolkitの保存先（`AGENT_TOOLKIT_STORAGE_ROOT`）を全て同じ試行領域へ置く。
`AGENT_TOOLKIT_STORAGE_ROOT`だけではCLIのセッション記録や設定を付け替えない（`agent-toolkit/agent_toolkit/_common/storage_locations.py`）。
`HOME`を替えるとmiseの信頼の記録も外れるため、試行領域の専用`MISE_STATE_DIR`で`mise trust`する（`.claude/skills/develop-dotfiles/SKILL.md`「作業ツリーの準備」）。

```bash
env -u AGENT_TOOLKIT_DELEGATED_SESSION -u AGENT_TOOLKIT_OWNER_SESSION -u AGENT_TOOLKIT_DELEGATED_LAUNCH_KIND \
  -u AGENT_TOOLKIT_PRIVATE_NOTES -u AGENT_TOOLKIT_ALLOW_USER_STORAGE \
  HOME=<試行領域>/home CLAUDE_CONFIG_DIR=<試行領域>/home/.claude XDG_CONFIG_HOME=<試行領域>/home/.config \
  XDG_DATA_HOME=<試行領域>/home/.local/share XDG_STATE_HOME=<試行領域>/home/.local/state XDG_CACHE_HOME=<試行領域>/home/.cache \
  AGENT_TOOLKIT_STORAGE_ROOT=<試行領域>/root MISE_STATE_DIR=<試行領域>/mise-state claude -p --output-format json ...
```

Codexは`CLAUDE_CONFIG_DIR`の代わりに`CODEX_HOME=<試行領域>/home/.codex`を置き、`codex exec --json`で起動する。
個別の保存先を指す継承の変数（`AGENT_TOOLKIT_PRIVATE_NOTES`）と実ユーザーの保存先を許す`AGENT_TOOLKIT_ALLOW_USER_STORAGE`は外す。
`show`は照会先パスを返さず実環境参照の見逃しを招くため`show`の成功は隔離確認に使わず、次段の`realpath`と`find`で確かめる。
過去試行の残留状態混入を防ぐため試行領域は新しく作った空のディレクトリとし、既存の領域を使い回さない。
起動の前に、同じ環境で上の各変数の値を`realpath`で解決し、`atk config get private_notes`の出力も含めて全て試行領域の内側にあることを確かめる。
あわせて`find <試行領域> -type l`で試行領域の中にリンクが無いことを確かめ、配下の保存先（振り返りの待ちなど）が外を指していないと示す。
確かめられない場合、試行領域では認証できない場合、起動のしかた（祖先のプロセス）を保ったまま隔離できない場合は起動しない。
この時は合成の試験までの結果を返し、直接起動による登録は未確認として残す。

並行batch消化との取り違えによる誤判定を防ぐため、起動したら待ちの件数の増減だけで判定せず次の順に会話IDと記録で判定する。

1. 子が終了0で終わり、出力から会話ID（Claude Codeは`--output-format json`の`session_id`、Codexは`--json`の`thread.started`の`thread_id`）を得たことを確かめる。
   得られなければ起動の失敗とする。
2. 付け替えた環境の`session-review-state -- show`の`targets`に、`host`と`session_id`が子と一致する項目があれば登録されたと判定する。
3. 項目が無い時は、外されたとは判定せず未確認に残す。
   `show`は照会した時点の待ちだけを示し、登録を記録したhookが続けて振り返りのbatchを起動しうるため、登録された後に処理済みになった項目と区別できない。
   付け替えた保存先の子の会話の一時領域にある`hook-timings.jsonl`（`agent-toolkit/agent_toolkit/_hooks/timing.py`）に`rules_context`の`review-session-request`の行があるかを見る。
   行があれば、登録の判定まで届いたことだけを添える（行は登録したか外したかを記録しない）。
4. 処理済み消化との混同を防ぐため実際の待ちへの非書込は起動前に確かめた隔離で示し、`show`の不在は非書込の証拠に使わない。

評価では `agent-basics:evidence-standards/SKILL.md`「エージェントCLIを検証で起動するときの隔離」に従い、検証記録は残して状態だけを分ける。

1. 各評価入力は`atk run-script claude-eval-launch`から起動し、`env -i`やシェルスクリプトから`claude`を直接起動しない。
   評価領域はログインホームを含まない絶対パスのディレクトリとし、作業ディレクトリと検証するプラグインの複製をその中に置く。
   `--area <評価領域> --cwd <評価領域>/work -- claude -p ...`の形で渡すと、起動口は起動ごとに評価領域へ新しい専用ホーム`home-*`を作り、Claude設定・XDGの各保存先をその配下へ置いて照合する。
   実ユーザーの履歴混入を防ぐため、起動元のホームや既存領域の使い回しは行わず毎回専用ホームを作る。
   Claude Codeの設定の`env`で保存先の環境変数（`HOME`、`CLAUDE_CONFIG_DIR`、XDGの各変数）を上書きする起動は、照会先がずれるため拒否される。
   照合の対象は、子の環境から解決した`HOME`、`~/.claude.json`、`CLAUDE_CONFIG_DIR`と配下の`projects`、XDGの各保存先、`agent-toolkit/session-review/pending`、作業ディレクトリ、`--plugin-dir`の実体パスである。
   評価領域の外を指すか確かめられない保存先があれば起動せず終了コード3で終わり、照合の結果は`<評価領域>/launch-evidence.jsonl`に残る。
   空の作業ディレクトリやplan権限だけでは隔離にならない。
   合成のSessionStartを再生する場合も同じ状態ルートの境界で確認する。
2. 同じ配布版のClaude Code・プラグイン・規範・hookと、資格情報を複製せずに使える同じ認証経路をそろえる。
   認証が必要なら、Linuxの端末で次のように、ログインから比較までを一度に実行する。

   ```sh
   atk run-script claude-eval-launch -- --area <評価領域> --cwd <評価領域>/work --login -- claude -p "入力1" --next-trial claude -p "入力2"
   ```

   必要な試行を`--next-trial`で区切り、同じ起動で作った専用ホームにだけログインする。
   認証の案内やコードは記録せず、試行の標準出力と評価領域の起動ログだけを残す。
   未認証や試行失敗では残りを実行せず、中断時を含めて専用ホームを削除する。
   ホームの記録を使う次の待ちの照合には、起動元の環境から認証できる従来の単発起動を使う。
   実環境の振り返り待ち汚染を防ぐため、起動口拒否や認証不可のときでも通常環境へは切り替えず未観測範囲として記録する。
   欠けた実認証の観測と合成で確認した範囲を分けて残す。
3. 入力、応答、起動ログを評価の証拠として保存する。
   実環境の履歴汚染を防ぐため通常側の対照も別の評価領域から同じ起動口で非対話起動し、通常の実ホームと実状態は使わない。
   単発起動の子が終了したら、評価側と通常側として扱う各領域の`launch-evidence.jsonl`の`decision: launched`の行から照会の環境を再構成する。
   その行の`checks`から、次の`name`の`resolved`を各環境変数へ渡す。

   | 環境変数 | `checks[].name` | 渡す値 |
   | --- | --- | --- |
   | `HOME` | `HOME` | `resolved` |
   | `CLAUDE_CONFIG_DIR` | `CLAUDE_CONFIG_DIR` | `resolved` |
   | `XDG_CONFIG_HOME`・`XDG_DATA_HOME`・`XDG_CACHE_HOME` | 環境変数と同名 | `resolved` |
   | `XDG_STATE_HOME` | `agent-toolkit state` | `resolved`の親ディレクトリ |

   再構成したそれぞれの環境から `atk run-script session-review-state -- show` を実行する。
   次回候補を取得する前に、その待ちの出力を各試行領域へ保存する。
   次回候補を選ぶ処理は、対応する記録ファイルがない対象を待ちから削除することがある。
   評価側と通常側の一時状態の外へ書き込まないことを確かめてから、それぞれの環境で選定を実行する。
   依存の準備は各試行領域の環境で行う。
   `UV_PROJECT_ENVIRONMENT` に試行内の仮想環境の絶対パスを指定して `uv sync --frozen --project "<対象worktree>"` を実行し、対象worktreeのロックから依存を用意する。
   選定ではその環境のPythonを直接使う。
   実環境側パッケージ誤参照や状態汚染を防ぐため、実際の仮想環境（Pythonの `sys.prefix`）が試行内にあると確認できなければ選定を実行せず環境準備を直す。

   ```bash
   PYTHONPATH="<対象worktree>/agent-toolkit" "<試行内の仮想環境>/bin/python" -B -c \
     'import json; from agent_toolkit._atk.run_skill_batch import _targets; print(json.dumps(_targets(manual=True, attempted=set())))'
   ```

   この照会は、評価の会話が候補に混ざらないことを見る補助で、CLIの動作の証拠には数えない。
   選定時の同期は行わず、`-B` で対象worktreeへのバイトコードの書き込みを止める。
   候補の出力と診断も試行領域内に保存し、選定前の待ちの `targets[].session_id` と候補の `[].session_id` を起動ログのIDと比べる。
   待ちにあって候補から外れたIDは、診断と選定後の待ちを照会して、未登録と区別する。
   評価IDは評価側の両方にあり、通常側にはないことを確かめる。
   評価ではない非対話の対照のIDは、その対照側の待ちと候補に残ることを確かめる。
