---
name: verify
user-invocable: false
description: >
  dotfilesの`atk`のCLI（WIキュー、レビューの記録の保存と取得、設定）を、実ユーザーのデータから隔離した環境で実プロセスとして起動・操作し、
  証拠を取って後始末する手順と機能一覧。
  `atk`のCLIの挙動（`agent-toolkit/agent_toolkit/_atk/`など）を変えた後、コミット前に変えた機能を実際に動かして確かめる時に使う。
  CLIを使わないフック・MCP・画面の確認は、既存の隔離手順へ案内する。
  スキルや役割文書を移動・改名した後に、委譲先の起動の本文とフックの案内が指す参照の実在を確かめる時にも使う。
  発話分類など規範の効果を、実認証のClaude Codeを直接起動（`claude -p`）して観測する前にも使う。
---

# dotfilesの`atk` CLIの検証

守る結果: 変更した`atk`を実環境から完全に隔離された作業領域で実プロセス実行し、ユーザーデータやキューを汚さずに動作証拠を得る。
検証対象のworktreeの`atk`を、実ユーザーのホーム、設定、private-notes、依存環境から切り離した作業領域で、実プロセスとして動かす。
本書の操作と証拠の保存はLinuxとWindowsのCLIを対象とする。
CLIを確かめるときは「起動」から「後始末」までと、対象の「機能一覧」を使う。
画面・フック・MCPは「機能一覧」から該当する隔離手順を選ぶ。
テストの選び方は`.claude/skills/develop-dotfiles/references/verification.md`「変更範囲の検証の値」、この手順の保守は`agent-basics:verify-skill`に従う。

以下の`<sandbox>`は検証対象のworktreeのルートで実行する`uv run --frozen python scripts/atk_sandbox.py`、`<S>`は作業領域、`<E>`は証拠の置き場所の絶対パスである。

## 起動

1. `<S>`と`<E>`を作る。
   `<S>`は、セッションのmanaged-tempの中に`mktemp -d '<managed-temp>/verify-atk-XXXXXXXX'`で作る。
   `<E>`は後始末の後も読むため、セッションのmanaged-tempの中に`mktemp -d`で作る。
2. `<sandbox> setup <S> <E>`を実行する。
   `<S>`に、隔離したホーム（`<S>/home`）、private-notesとその送り先のベアリポジトリ、git設定を作り、`<E>`とuv・miseの位置を`<S>/sandbox.json`へ記録する。
   uvとmiseは、取得し直しとmiseの信頼登録の不足を避けるため、実環境の取得物と状態を使う。
   最後に`atk info`で依存環境を`<S>/home/agent_toolkit_runtime_data`へ準備し（uvのキャッシュからのリンクで数秒）、導入の出力は`<E>`へだけ残す。
3. 次の「状態確認」が成功したら使える状態とする。

### 隔離保存先でagents_serverを起動する場合の前提

隔離した保存先（`AGENT_TOOLKIT_STORAGE_ROOT=<R>`）では、担当の状態も`<R>`の中だけに置かれ、実環境の担当とは分離される。

- 実認証のClaude Codeの委譲を起動し、週次ペース保護を実環境と同じ判定にする時は、起動前に観測DBを写す。
  `~/.local/state/agent-toolkit/usage-observations.sqlite3`を`mode=ro`で開く。
  SQLiteのbackup APIで`<R>/state/agent-toolkit/usage-observations.sqlite3`へ写す（元のDBへ書き込まず、WALの内容も含まれる）。
  観測がないDBでは、ペース保護は止めない。

## 状態確認

実ユーザーの記録へのコミットやプッシュを防ぐため、最初の操作の前と想定外の結果の後に`<sandbox> doctor <S>`を実行する。
次の3つがすべて一致するときだけ操作に進む。

- `atk info`のプラグインルート: 検証対象の`agent-toolkit`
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

1. `git init <S>/target`でリポジトリを作り、ファイルを1つ加えて初回のコミットを作る。
2. originは対象の識別だけに使う実在しないURLで加える（`git -C <S>/target remote add origin https://github.com/example/verify`）。
3. 外部のGit通信を`git -C <S>/target config protocol.allow never`と`git -C <S>/target config protocol.file.allow always`で止める。
4. HEADを読む試行では`--target-branch`を渡さず、ブランチも登録しない。
   ブランチがあると`atk wi add`はHEADではなく`refs/remotes/origin/<ブランチ>`を読む。
5. 外部通信とリポジトリ識別子のずれを防ぐため、対象のGit通信は`git init --bare <S>/target.git`で作った専用裸リポジトリとだけ行い、識別用のoriginのURLは変えない。
   送信は`git -C <S>/target config remote.origin.pushurl <S>/target.git`でそのベアリポジトリへ向ける。
   取得は`git -C <S>/target fetch <S>/target.git '+refs/heads/*:refs/remotes/origin/*'`のようにパスを直接指定する。
   `git fetch origin`や`ls-remote origin`のようにoriginを名指しする取得は、識別用のURLへ向かって失敗する。
   `url.<base>.insteadOf`は`git remote get-url`の結果も書き換えて識別子を変える害があるため使わない。
   ブランチの登録（`atk config repos add --branches`）は`ls-remote origin`失敗を招くため隔離試行では行わず、ブランチなしの投入で検証する。
6. `atk wi add`・`atk wi adopt`・`atk review-records commit`など、裏で同期する操作の成功は`<S>/private-notes`への保存だけを示し、裏の同期の完了を待たない。
   送り先への到達を確かめる時は、履歴を読む前に`<sandbox> run <S> notes-sync atk wi commit`で同期し、終了コード0を確かめる。
   WIは`git -C <S>/notes-remote.git`の`log`と`show <commit>:<年>/<月>/<WI名>`で送り先の本文を読む。
   ローカル保存、照会時点の未到達、到達または失敗（終了コードと診断、待機上限と最後の照会結果）を分けて記録する。
   保存で改行などが正規化されるため、送り先の本文は原稿でなく、`<S>/private-notes`の保存結果と比べる。
   `--target-repo`へ作業ツリーのパスを渡したAWIでは、採否を決めるまでfrontmatterの`target_commit`が試行のリビジョンと一致する。
   URLを渡したAWI、採否を決めたAWI、UWIには`target_commit`がない。

実キューへの誤送信を防ぐためprivate-notesの同期先は「起動」で作った`<S>/notes-remote.git`のままとし、外向きの取得や公開を前提にせず隔離内で完結させる。
原稿は`<S>/work`へ書いて`--body-file`で渡す。

## 証拠

`run`と`doctor`はコマンドごとに`<E>/<連番>-<ラベル>.{cmd,out,err,rc}`へ証拠を保存する。
`.cmd`に記録するのは実行ファイル名だけで、引数は保存しない。
`.out`は標準出力、`.err`は標準エラー、`.rc`は終了コードである。

- 公開CLI導線の欠陥見逃しを防ぐため、CLIの検証操作は公開サブコマンドだけで行い、内部関数やテスト補助で得た出力はCLIの動作の証拠として扱わない。
- 状態を変えた操作は、`成功:`で始まる行と終了コード0に加えて、送り先のベアリポジトリの履歴で確かめる。
  WIの投入では「操作」の手順6に従い、ローカル保存、照会時点の未到達、到達を完成条件とする試行の最終結果（送り先の本文、同期の失敗または待機上限）を分けて記録する。
- `--dry-run`では送り先の履歴が変わらないことを確かめる。

## 後始末

成功した後も失敗した反復の後も、裏の同期ワーカーの終了を確かめてから`<sandbox> cleanup <S>`を実行する。
「操作」の手順6で送り先へ届いた後もワーカーが残ることがある。
次のコマンドで`cleanup`と同じ条件で調べ、残存PIDの一覧が空になるまで最長60秒待つ。

```sh
uv run --frozen python -c 'import pathlib, sys, time
from scripts.atk_sandbox import remaining_processes
end = time.monotonic() + 60
while processes := remaining_processes(pathlib.Path(sys.argv[1])):
    if time.monotonic() >= end:
        sys.exit(f"残存PID: {[p.pid for p in processes]}")
    time.sleep(0.2)' <S>
```

待機上限に達したら残存PIDを記録する。
環境変数`HOME`か`USERPROFILE`が`<S>/home`のプロセスが残っていれば、一覧を出して何も消さずに失敗する。
実環境プロセスの誤停止を防ぐため、残ったプロセスは名前一致ではなく、起動時に控えたPIDと起動時刻の両方が一致するものだけを止めてから再実行する。
残りがなければ`<S>`だけを消して不在を確かめ、`<E>`に残った証拠の件数を示す。

隔離した保存先（`AGENT_TOOLKIT_STORAGE_ROOT=<R>`）で担当を起動した検証は、試行領域を消す前に次の順で終わりを確かめる（Linux）。

1. 起動した担当を、起動した会話から`atk agents wait`で受け取るか`atk agents kill`で止める。
   起動した会話が残っていなければ、別のシェルの`atk agents kill`でも止められる。
   どちらも`<R>`を指定した環境で実行する。
   指定しない実行は実環境の担当へ向かう。
   期間配分の見直しの担当（`allocation-review`）は、隔離した保存先では何も指定しなければ起動しない（`AGENT_TOOLKIT_ALLOW_ISOLATED_ALLOCATION_REVIEW=1`を明示したときだけ起動する）。
2. 検証で起動したMCPのクライアントを、起動時のPIDで終える。
3. `pgrep -af 'agent_toolkit[.]_agents_server[.](runner|steward)'`で担当と常駐のプロセスを探す。
   `/proc/<PID>/environ`に`AGENT_TOOLKIT_STORAGE_ROOT=<R>`があるものだけを対象とし、なくなるまで待つ。
   常駐は、仕事がなくなって60秒で自分で終わる。
4. 2分たっても残るものは不具合として記録し、手順3の対象のPIDだけを`kill -TERM <PID>`で止める。

## 機能一覧

CLIは「起動」と「状態確認」の後に対象の操作を実行する。
主要な流れの一覧（`scripts/golden_paths.json`）に載る流れは、一覧の対応する試験も実行する。
対応する項目は`atk wi process-loop`が`process-loop-*`、WIの投入と同期が`wi-add-sync`、フックが`hook-delivery`、`atk serve`のprocess-loop画面が`process-loop-screen`である。
CLI以外を確かめる場合は、次の表のうち該当する手段で、使った条件と回収の結果を別に記録する。
既存のテストが応答を判定する場合は、応答本文を取り直さず、テスト名・合否と確かめた範囲を保存する。
`<名前>`は前の段の出力から取る値である。

| 機能 | 隔離した代表操作と期待結果 |
| --- | --- |
| CLI | 以下のWI・レビューの記録・設定を操作し、結果と保存先を比べる |
| `atk status` | `agent-toolkit/agent_toolkit/_agents_server/progress_status_test.py` と、ランナーの担当の判定を確かめる `progress_agents_test.py` の公開コマンドの試験を使う。試験内で隔離キューと2つの登録先を作り、対象別件数、既定のローカル読取と対象絞り込みを確かめる |
| `atk serve` | `.claude/skills/develop-dotfiles/references/browser.md`「atk serveの画面と実ブラウザー」の一時データでWIを保存し、画面と保存本文が一致することを確かめる |
| hook | `<sandbox> run <S> hook env AGENT_TOOLKIT_CONFIG_SESSION_REVIEW_AUTO_START=false uv run --no-cache --no-config --no-project --python 3.15 python <plugin root>/scripts/launch.py agent_toolkit/hook.py rules_context_codex < <S>/work/hook-input.json`で隔離したSessionStart入力を渡し、終了0と通知JSONを確かめる |
| process-loopと担当を同時に動かした時の障害 | 下記「障害を重ねた確認」で、守る条件が全部守られることを確かめる |
| MCP | 下記の隔離したstdioのテストで、公開ランチャーの応答と、終わった後にプロセスが残らないことを確かめる |
| 委譲先の起動の本文とフックの案内の参照 | 下記「委譲先の起動の本文とフックの案内の参照の確認」で本文を採取し、不成立の参照が0件であることを確かめる |

MCPの代表操作は、リポジトリルートで次を実行する。

```bash
uv run --frozen pytest agent-toolkit/agent_toolkit/_agents_server/mcp_transport_test.py::test_mcp_serves_tools_without_a_management_service
```

公開ランチャーの`initialize`と`tools/list`、管理サービスを起動しないこと、標準入力を閉じた後の終了を確かめるテストである。

フック入力には`hook_event_name: SessionStart`、`source: startup`、合成の`session_id`、`cwd`として`<S>/work`を持つJSONオブジェクトを使う。

### 障害を重ねた確認

process-loop、担当の起動・追送・交代・終了、WIの同期の順序や失敗の扱いを変えた時に、モジュールごとの試験では出ない不具合を探す（Linuxだけ）。
モデルは呼ばず、隔離は実行スクリプトが行うため、`<sandbox>`の準備は要らない。

- 決まった場面: `uv run --frozen python scripts/run_chaos_scenes.py [場面…]`（省くと全部で約15分）。
- 障害と操作を乱数で重ねる場面: `uv run --frozen python scripts/run_chaos_scenes.py --storm <回数> --seed <種> --keep`。

終了0なら全部守られ、1は破れたもの、2は確かめられなかったものがある。
破れた時は、先に場面の判定と偽のエンジンが実物と同じ条件かを確かめてから、製品を直す。
操作の時刻がずれるため、同じ種で必ず再現するとは限らない。
`--keep`で残した保存先は、読み終えたら消す。

### 委譲先の起動の本文とフックの案内の参照の確認

スキル・参照資料・役割文書の移動、改名、節名の変更の後と、役割の起動入力に求める内容を変えたときに行う。
起動の本文と案内は実装が組み立てるため、組み立て後に残る古い参照は、スキルや役割文書のファイルの検索では見つからない。
隔離はpytestのフィクスチャが行うため、`<sandbox>`の準備は要らない。

1. 結果の置き場所`<B>`を、セッションのmanaged-tempの中に`mktemp -d`で作る。
2. 検証対象のworktreeのルートで`VERIFY_OUT=<B> uv run --frozen pytest -p no:cacheprovider .claude/skills/verify/scripts/capture_startup_bodies.py`を実行する。
3. 全件が成功し、不成立の参照（`NOFILE`・`NOSECTION`・`NOITEM`・`NOPATH`）が0件であることを確かめる。
   不成立があれば、参照を書いた文書か組み立ての実装を直し、同じコマンドで0件になるまで繰り返す。
4. 確認を終えたら`rm -r -- <B>`で`<B>`を消す。

採取する対象、結果の読み方、不成立として扱わない参照は`.claude/skills/verify/references/startup-body-references.md`にある。

### WIの投入から採用まで

`<S>/work/body.md`へH1と本文を持つ原稿を書き、次を順に実行する。
各コマンドは`<sandbox> run <S> <ラベル>`に続け、`--target-repo github.com/example/verify`を付ける。

| 操作 | 期待する結果 |
| --- | --- |
| `atk wi add --dry-run --from-wi none --body-file <原稿>` | `成功:`の行と原稿の冒頭が出る。送り先のコミットは増えない |
| `atk wi add --from-wi none --body-file <原稿>` | 保存先`<S>/private-notes/<年>/<月>/<WI名>`が出る |
| `atk wi list`、`atk wi show <WI名>` | 状態が`inbox`で、原稿の本文が出る |
| `atk wi start-processing <WI名>` | `processing`へ移る |
| `atk wi adopt <WI名> --note=検証で採用` | `adopted`へ移り、`atk wi list --state adopted`に並ぶ |

採用後に「操作」の手順6で同期し、`<sandbox> run <S> history git -C <S>/notes-remote.git log --stat`で送り先の履歴を読む。
初期化の後に投入、処理開始、採用の3件のコミットがあり、どれも`<WI名>`の1ファイルだけを変えている。
本文は`state: adopted`で、`## 処理結果`の下に`メモ: 検証で採用`がある。

処理候補の選定を確かめる時は、「操作」の手順1〜3の使い捨てのリポジトリ`<S>/target`を`--target-repo`へ渡して投入する（ブランチの指定は付けない）。
`atk wi list --state=processable --selection-candidates --target-repo <S>/target --skip-pull --jsonl`に、投入したWIが`"ready":true`の1行で出る。
この一覧はローカルの作業ツリーを使うため、URLを渡すと終了コード2になる。

### WIの添付

添付を試すときだけ、上の投入例とは別に保存した隔離先のWIと、合成した`<S>/work/check.txt`を使う。

1. `<sandbox> run <S> attach atk wi attach <WI名> <S>/work/check.txt`で添付する。
2. `<sandbox> run <S> attached atk wi attachments <WI名>`の一覧に`check.txt`がある。
3. `<sandbox> run <S> detach atk wi detach <WI名> check.txt`で取り除く。
4. `<sandbox> run <S> detached atk wi attachments <WI名>`の一覧から`check.txt`が消える。
   「操作」の手順6で同期し、`<sandbox> run <S> history git -C <S>/notes-remote.git log --stat`で追加と削除の両方が履歴に残ることを確かめる。

### レビュー指摘管理表の保存と取得

作業先は`<S>/home/.claude/plans`とする。

1. `<S>/work/location.txt`と`<S>/work/issue.txt`に合成した箇所と指摘を書き、次のコマンドで表を作る。
   `<表>`は`<S>/home/.claude/plans/ci-0123456.exec-review.tsv`とする。

   ```sh
   <sandbox> run <S> table-add atk review-table add <表> --round=1 --track=exec-review --location-file=<S>/work/location.txt --issue-file=<S>/work/issue.txt
   ```

   内容を比べるため、表のコピーを`<S>/work/table-original.tsv`に置く。
2. `<sandbox> run <S> table-list atk review-records list`の出力に、`<表>`と更新時刻の行がある。
3. `<sandbox> run <S> table-commit atk review-records commit <表>`を実行する。
   `成功:`の行に保存先`ci/ci-0123456.exec-review.tsv`が出る。
   作業先の表は回収される。
4. `<sandbox> run <S> table-checkout atk review-records checkout ci/ci-0123456.exec-review.tsv`を実行する。
   `成功:`の行に取得先の絶対パスが出る。
   `<sandbox> run <S> table-diff diff -- <S>/work/table-original.tsv <取得先>`は出力なしで終了コード0になる。
5. 「操作」の手順6で同期する。
   `<sandbox> run <S> table-remote-log git -C <S>/notes-remote.git log --stat -1`の出力で、`plans/ci/ci-0123456.exec-review.tsv`を足している。

以前のバージョンが作った処理対象WI一覧（`<日>-<名称>.md`）も、手順3と4の操作で保存・取得できる。

### 設定の取得と変更

1. `<sandbox> run <S> config-before atk config get session_review_auto_start`を実行する。
   `true`が出る。
2. `<sandbox> run <S> config-set atk config set session_review_auto_start false`を実行する。
   `成功:`の行が出る。
3. `<sandbox> run <S> config-after atk config get session_review_auto_start`を実行する。
   `false`が出る。
4. 既定の隔離環境では、共有設定ファイル`<S>/private-notes/atk-config.json`に`"session_review_auto_start": "false"`が保存されている（値は文字列で保存される）。
5. アカウントごとの設定（`codex_auto_reset`など）は端末の値として保存できない。
   `<sandbox> run <S> config-account atk config set codex_auto_reset true`は終了2で、`--account current`か利用枠画面を案内する。

### 誤りやすい点と対象外

- ホストのディスクの空きが容量の10%を割ると、`atk`が標準エラーへ空きの警告を書く。
  隔離した一時ルートの使用量とは無関係のため、機能の失敗と区別する。
- ホームを隔離する。
  取得・保存はホーム配下の新旧の作業先を読み書きする。
- この隔離環境には資格情報を入れず、実認証での委譲起動は合成CLIの試験と分ける。
  実認証で`atk run-skill`を観測する場合は、LinuxのClaude Codeで試行専用のHOME・ホスト設定・XDG状態・cwdを使う。
  同じ試行領域にある別のキューを`--isolated-private-notes <別のGitキュー>`で指定する。
  信頼設定やSessionStart・Stopの書き込みが起きない方法で子を起動・終了し、子の`atk config get private_notes`が指定先と一致することを確かめる。
  そのGitで`remote get-url --all <remote>`と`remote get-url --push --all <remote>`を読み、取得先と送信先が試行内のローカルGitだと確かめる。
  実際の子で書き込みなしに確かめられない場合は、保存を伴う試行を始めない。

### 実認証で発話分類を確かめる

評価と対照は、起動口`atk run-script claude-eval-launch`だけで起動する。
実環境の履歴と振り返り待ちを汚さないため、通常側の対照も別の評価領域から起動口で起動し、起動口が拒否した時や認証できない時も、`claude`の直接起動や通常の環境へ切り替えない。

1. 評価領域は、ログインホームを含まない絶対パスのディレクトリとし、作業ディレクトリと、検証するプラグインの複製をその中に置く。
   両側で、配布版のClaude Code・プラグイン・規範・フックと認証方法をそろえる。
2. `atk run-script claude-eval-launch -- --area <評価領域> --cwd <評価領域>/work -- claude -p ...`で起動する。
   起動口は、起動ごとに新しい専用ホームを作り、保存先が評価領域の外を指すか確かめられなければ、起動せず終了コード3で終わる。
   この確認の結果は`<評価領域>/launch-evidence.jsonl`に残る。
   Claude Codeの設定の`env`で保存先の変数を上書きする起動も拒否される。
3. 資格情報は複製しない。
   ログインが要る場合は、人がLinuxの端末で`--login`を付け、入力を`--next-trial`で区切って比較までを1回で実行する。
   専用ホームは終了時に消えるため、次の待ちの確認には使えない。
   担当だけで認証できなければ、実認証の観測を未確認として、合成で確かめた範囲と分けて返す。
4. 入力、応答、起動ログを保存する（認証の案内とコードは記録しない）。
   待ちの登録は下の「登録の判定」で確かめる。
   `launch-evidence.jsonl`の`decision: launched`の行の`checks`から、`resolved`を同じ名前の環境変数へ渡して、その起動の環境を作る。
   `XDG_STATE_HOME`だけは、`agent-toolkit state`の`resolved`の親ディレクトリを渡す。
   評価の会話IDが評価側の待ちにあり、通常側の待ちにないことを確かめる。

#### 直接起動の登録を確かめる場合

起動のしかた（Bashからの直接起動、端末、tmux）ごとに待ちへ登録されるかを確かめる時だけ、`claude -p`・`codex exec`を直接起動する。
端末からの`claude -p`は非対話でも通常の待ちに登録され、エージェントのツールから直接起動した会話は登録されない。

- 委譲の印（`AGENT_TOOLKIT_DELEGATED_SESSION`、`AGENT_TOOLKIT_OWNER_SESSION`、`AGENT_TOOLKIT_DELEGATED_LAUNCH_KIND`）を`env -u`で外す。
  残すと、確かめたい判定より前に委譲先として除外される。
- 実ユーザーの保存先を指しうる`AGENT_TOOLKIT_PRIVATE_NOTES`と`AGENT_TOOLKIT_ALLOW_USER_STORAGE`も外す。
- `agent-basics:evidence-standards/SKILL.md`「エージェントCLIを検証で起動するときの隔離」に従い、保存先を全て、新しく作った空の試行領域へ置く。
  対象は`HOME`、XDGの4つ（CONFIG・DATA・STATE・CACHE）、`CLAUDE_CONFIG_DIR`か`CODEX_HOME`、`AGENT_TOOLKIT_STORAGE_ROOT`、`MISE_STATE_DIR`である。
  `AGENT_TOOLKIT_STORAGE_ROOT`だけでは、CLIのセッション記録と設定は移らない。
  `HOME`を替えるとmiseの信頼の記録も外れるため、試行領域で`mise trust`する。
- 起動の前に、各変数の値を`realpath`で解決した結果と`atk config get private_notes`が全て試行領域の内側にあり、`find <試行領域> -type l`でリンクがないことを確かめる。
  `session-review-state -- show`は照会先のパスを返さないため、その成功を隔離の証拠にしない。
- 確かめられない、試行領域で認証できない、起動のしかたを保ったまま隔離できない場合は起動せず、直接起動の登録を未確認として返す。

#### 登録の判定

待ちは並行するバッチが消化するため、件数の増減でなく会話IDで判定する。

1. 子が終了0で終わり、出力から会話ID（Claude Codeは`--output-format json`の`session_id`、Codexは`--json`の`thread.started`の`thread_id`）を得たことを確かめる。
   得られなければ起動の失敗とする。
2. 子の環境で`atk run-script session-review-state -- show`を実行し、`targets`に`host`と`session_id`が一致する項目があれば登録されたと判定する。
3. 項目がない時は未確認とする。
   登録の後に処理済みになった項目と区別できず、不在は、除外された証拠にも書き込みがなかった証拠にもならない。
   子の一時領域の`hook-timings.jsonl`に`rules_context`の`review-session-request`の行があれば、登録の判定まで届いたことだけを添える。
