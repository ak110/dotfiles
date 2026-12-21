# 運用機能: 常駐サービス

## 特定ホストでの常駐サービス自動起動

対象は役割`linux_server`のホストであり、`.chezmoi-source/.chezmoidata.toml`が定める（現在は`euryale`）。
このホストでのみ、`chezmoi apply`後処理がsystemd user service`atk-serve.service`を配置して有効化する。

- 待受はローカルのみで、ポート28766を使う
  - 公開はApacheリバースプロキシ（`/etc/apache2/sites-enabled/mysettings-443.conf`、本リポジトリの管理対象外）がBasic Auth付きで行う。
    サブパス公開時は`X-Forwarded-Prefix`ヘッダー付与かつプレフィクスを保持したまま転送する構成を前提とする
  - ホスト固有の待受設定と、計画ファイル・セッションの参照元はunitへ書かず
    `atk config`の`serve_*`キーで与える
    - 同じ後処理は導入状態の`serve_installed`だけを統一設定へ保存し、値を変えた場合はサービスを再起動する。
      `serve_host`と`remote_hosts`はユーザーが`atk config`か設定画面で保存した値を正とし、`update-dotfiles`は書き換えない。
      未保存のホストでは`atk config`の既定値（待受`127.0.0.1`、接続先なし）を使う
    - 以前chezmoiが配布した`~/.config/agent-toolkit/serve.toml`は配布を止めた後も残るが、`atk`はもう読まない。
      ユーザーが独自に書き足した値を失わないよう、`pytools/_internal/removed_paths.py`の`_REMOVED_PATHS`による一括削除の対象にしない
- unitは`Environment=PATH`で`~/.local/bin`を先頭に置き、miseのshimより実体を持つコマンドを優先する。
  `ExecStart`を絶対パスで書いても、起動されたプログラムが実行ファイル名で解決する外部コマンドには及ばないためである
- Web UIはサービス専用ランチャー`~/.local/bin/atk-serve`を経由して起動する
  - agent-toolkitプラグインはバージョン付きディレクトリへ展開されるためunitへ絶対パスを固定で書き込めない。
    ランチャーは`~/dotfiles/agent-toolkit`の`agent_toolkit/atk.py`を絶対パスで直接参照し、プラグインキャッシュの配置を前提としない
  - `uv`はサービス実行環境のPATHにないため、導入時に解決した絶対パスをランチャーへ埋め込む。
    miseのshimはサービス実行環境でバージョン未解決となり起動しないため優先しない
  - このランチャー生成処理は2026年7月27日（1116f984）まで`~/.local/bin/atk`へランチャーを生成しており、改名時に旧名が残存した。
    `post_apply`の旧配布物削除がこの旧ランチャーと`atk.cmd`を除去し、dotfilesホストの`atk`を作業ツリー内の実行部分へ解決させる
- lingerが無効な場合はログアウトで停止する。
  常駐させるには`sudo loginctl enable-linger <user>`を手動実行する
- 計画ビューアー統合に伴う`/cpv/`の一度限りの手動移行（Apacheの設定は管理対象外のため`chezmoi apply`では変更されない）は、次のどちらかとする。
  `/cpv/`の`ProxyPass`・`ProxyPassReverse`をポート28765から28766へ向け直し、`RequestHeader set X-Forwarded-Prefix /cpv`を維持して`/cpv/`を残す。
  または`/cpv/`の設定ブロックを削除する。
  変更後は`sudo apachectl configtest`で構文を確認してから`sudo systemctl reload apache2`を実行する。
  既存の`/atk/`を開くエンドユーザーのアクセス先と表示は変わらない

### 公開単位ごとの反映と稼働中のバージョンの確認

利用環境が古いバージョンのままにならないよう、各ホストが追跡するブランチに公開した変更を反映する。
`develop`を追跡するホスト（私用のeuryale・stheno・circe）には、`develop`へのpushとそのCIの成功を確認した後に反映する。
このうち接続元以外のホストへの反映は、多くても3時間に1回とする（手順3。2026年12月16日、ユーザーの発話）。
更新の間は常駐が止まり、そのホストを使う作業が途切れるためである。
`master`を追跡するホストには、`master`へのリリースごとに反映する。

1. 公開開始時に、公開担当の接続元ホストと、そのホスト自身およびそのホストの `atk` 設定 `config.json` の `remote_hosts` に並ぶ全ホストを候補一覧として公開の記録へコピーする。
   設定ファイルの所在は `agent-toolkit/agent_toolkit/_atk/config_settings.py` に従う。
   この候補選定と遠隔反映はdotfilesの公開に限る。
2. 候補ごとにdotfilesの作業ツリーが追跡する系統を確認する。
   別の系統なら「対象外（追跡系統 <系統>）」と記録し、上流の取り込みと `chezmoi apply` を行う `update-dotfiles` は実行しない。
   `remote_hosts` への登録は閲覧先の指定であり、書き込みの認可ではない。
   今回の系統に当てはまる候補で認可を確認できなければ、一覧に残して「未達（認可を確認できない）」と記録し、書き込まない。
   CIと必要なリリースの検収結果から、ホストが追跡する公開系統の完全OIDを渡す。
   developを追跡するホストには検収済みのdevelop、masterを追跡するホストには検収済みのmasterのOIDを使う。
   主checkoutの現在のHEADでは代用しない。
   公開する配布物のバージョンは `git show <公開OID>:agent-toolkit/.claude-plugin/plugin.json` の `version` で確かめる。
   developでは公開コミットのプラグインのバージョンに、対象コミットまでのコミット数を第4成分として加えた開発バージョンを使う。
3. 今回の公開系統を追跡する認可済みのホストに限り、そのホストの接続規範に従って `update-dotfiles` を実行する（Windowsへの書き込みは非昇格）。
   `develop`を追跡する接続元以外のホストでは、先に`update-dotfiles logs`で、先頭の行の開始時刻と最後の行の`exit=`を読む。
   `exit=0`で、開始からそのホストの現在時刻まで3時間たっていなければ実行せず、「見送り（前回の開始 <時刻>）」と記録して手順4も行わない。
   ユーザーがそのホストへのすぐの反映を求めたとき、`exit=0`でないとき、ログで確かめられないときは、3時間を待たずに実行する。
   見送ったホストでの反映後の観測は、次の反映まで待つ。
   初回・再開とも、対象checkoutで追跡先remoteへの `git fetch` が成功し、追跡refを更新したことを確かめてから `update-dotfiles --published-head <検収済み公開OID>` を実行する。
   sthenoでのfetchもGitHubへ認証して接続するため、接続規範（`ssh-peer-hosts.local.md`）のとおり `ssh-unelevated` で行い、失敗しても昇格したSSHへ振り替えない。
   この指定は取得済みの追跡先がそのOIDを含む（同じか子孫の）場合に、cleanな作業ツリーを固定OIDまでfast-forwardして反映し、それより後のcommitは取り込まない。
   process-loopは統合のたびにpushするため、追跡先が先へ進んでいても、CIと必要なリリースを検収した途中のOIDを公開OIDにできる。
   公開中の配布物が公開OIDより新しい版（公開OIDの子孫から作った版）なら、配布物を古い版へ戻さず、理由を案内して終了0とする。
   作業ツリーのHEADが公開OIDより先行している時（process-loopのホストのpush前の統合）はHEADを戻さず、pluginの配布物だけを公開OIDのGitオブジェクトから作って反映する。
   設定とrulesは作業ツリーからコピーする。
   `atk serve versions`は起動時のコミットが公開OIDと同一か、その子孫で作業ツリーのHEADと一致する場合に`atk serve`を一致と扱う。
   公開OIDを含む子孫で稼働していても、起動時のコミットが作業ツリーのHEADと異なる場合は、包含とHEADとの差を示し、終了1となる。
   この差だけで公開OIDが未反映だと判断せず、更新・再起動を繰り返さない。
   照会対象の全サービスの検収は別に行い、他サービスの不一致、稼働版を確認できない場合、更新自体の失敗には個別に対処する。
   pullはしない。
   コマンドがこの指定をまだ持たないホストでは、追跡先が公開OIDを含むこと、clean、fast-forward可能、他の更新が稼働していないことを確認してから、`git merge --ff-only <検収済み公開OID>` で更新コマンド自体を先に導入する。
   その後に同じOIDを指定して実行する。
   条件を満たせない場合は通常のpullへ切り替えない。
   接続不能、追跡系統不明、更新失敗、稼働版の照合不能・不一致は「未達」とし、他の候補では続行する。
   取得した追跡先が公開OIDを含まない（分岐した）時と反映自体が失敗したときは、旧公開OIDでの未達理由と追跡先OIDを記録する。
   実施済みの工程と他ホストの結果を保持し、同系統の次の検収済み公開へ未達ホストを引き継ぐ。
   引き継いだ候補も元の接続元と同じ実体・認可を確かめてその公開で反映する。
   新しいOIDはその公開のCI・必要なリリースを検収してから使う。
   `agents_server` の公開が延期されたか、指定した版が共有受付にないため更新が失敗した場合は、旧受付で受理された処理の終了を確認してから、この手順の先頭に戻って再試行する。
   同じ公開OIDでも別系統が受付に残っていれば成功ではない。
   通常の配布先が複数ある場合、共有受付の対象は準備した中で最も新しい版とし、それ以外の配布先は隔離領域で起動を確認する。
   隔離側の起動を確認した配布先も、版とコードの指紋が共有受付の世代と同じなら共有受付を利用できる。
   `atk serve`のunitを使うホストでは、`update-dotfiles`が稼働中のチェックアウトのOIDと更新先のHEADを比べ、一致しなければ再起動して一致を確かめる（一致しなければ`update-dotfiles`の失敗になる）。
   異常時は `systemctl --user status atk-serve.service` と `journalctl --user -u atk-serve.service` を確認する。
4. `atk serve versions --published <そのホスト向け公開OID> --published-branch <developまたはmaster>` が、対象サービスのすべてで一致を返すことを確かめる。
   `--published-branch`には公開先のブランチではなく、検収するホストの追跡系統を渡す。
   process-loopのオーケストレーター（スーパーバイザーが起こす常駐のオーケストレーター）自身は、反映のためだけに同じ会話でプラグインとMCPを読み直さない（反映のたびに読み直すと無人の処理が止まるため）。
   更新後のプラグインとMCPは、スーパーバイザーが配布物の更新で交代させた後任の会話で使う（[LLMオーケストレーターの設計記録](design-process-loop-llm-orchestrator.md)「交代」）。
   公開担当が反映後に`atk`で観測する時（延期adoptの残る完成条件など）は、会話の`atk`ではなく、反映した作業ツリーの版を起動する`~/dotfiles/bin/atk`を使う。
   `~/dotfiles/bin/atk`（Windowsでは`~/dotfiles/bin/atk.cmd`）はcwdが同じリポジトリの別の作業ツリーならその作業ツリーへ転送するため、dotfilesの作業ツリーの外（ホームディレクトリなど）をcwdにして起動する。
   版の文字列は別の内容のcheckoutでも同じになりうるため、次をすべて観測の結果に残す。
   `~/dotfiles/bin/atk info`の`plugin root`がそのホストの`~/dotfiles/agent-toolkit`を指す。
   `git -C ~/dotfiles rev-parse HEAD`が公開OIDと一致する。
   `git -C ~/dotfiles status --porcelain -- agent-toolkit`が空である。
   HEADが公開OIDより進んでいるホストでは、公開OIDの版が反映されるまで観測を延ばし、上の条件を満たす別のホストで観測する。
   `update-dotfiles`の通常の導入で`atk serve`を導入しないホストには`serve_installed=false`を設定する。
   `atk serve versions`はこの設定のホストを対象外と表示する。
   設定がないホストを含め、手動で除外するには`--skip-serve`または`--skip-agents-server`を使う。
   照会に失敗しただけのサービスは外さない。
   `agents_server`の受付中の世代がないか、受付プロセスが終了していれば、未起動として照合の対象外と表示し、終了コードの判定に含めない。
   MCP接続を持つ会話がない間はアイドル終了して常駐せず、次の接続で更新後の配布物から起動するためである。
   受付プロセスが稼働していて版を確かめられない場合は、取得不能として終了1を返す。
5. Codexプラグインを更新した公開担当は、自分がCodex以外で作業していても、更新先の共有daemonを確認する。
   [daemonの再起動の確認](operations-codex.md#daemonの再起動の確認)に従って反映し、接続中の作業を失う場合はその手順で延期する。
   developのみの公開とmasterへのリリースの両方に適用する。

公開担当は、既存の返却の `実行した公開工程` に、公開OIDと系統、候補一覧を取得した接続元、候補一覧、
ホストごとの区分（成功・対象外・見送り・未達）、追跡系統・対象OID・稼働版の照合結果と未達理由（取れない値は不明）を記録する。
未達は `agent-toolkit:publish-changes`「公開工程の続行不能からの再開」に従い、完了済みの工程を保って再開条件を残す。

`atk serve` は実プロセスが起動時に確定したcheckoutのOIDを返す。
起動対象に未コミットの変更があるときはOIDを確定しない。
OIDが一致していても、稼働プロセスの配布系統はこの応答からは確認できない。
`agents_server` はホストの共有領域にある現在の受付世代へ問い合わせ、実プロセスが返した世代と登録済みの配布物のバージョンを、公開OIDの配布物のバージョンとコードから求めた世代と比べる。
明示した系統では不一致でも、同じOIDの別系統のバージョンとコード指紋の双方が一致した場合は、別系統との一致を表示して終了1を返す。
その場合はコードを更新する前に、指定した系統と対象ホストの追跡系統を見直す。
CLIが配布物別の隔離領域を選ぶ場合は、その領域と稼働プロセスのバージョンも表示する。
隔離領域のプロセスだけが古いバージョンでも共有側の判定は変わらない。
その領域の実行資源は共有側の更新では置き換わらない。
オーケストレーターのMCPが接続できているかは、バージョンの照会とは別に確かめる。
正規の引き取り後も旧世代に担当が残る場合、MCPの `show` が `status_source: registry` を返すことがある。
この場合は保存済みの状態で、記録に時刻があれば `updated_at` で読める。
実行の所有はまだ移っていない。
送達や後任起動が完了したとは判断せず、応答した受付と所有を確認するまで同じ操作を繰り返さない。
再起動の終了コードやHTTP 200だけでは反映を確認できない。
各段階の結果と未完了の操作を記録し、失敗したときは成功済みのpush・リリースをやり直さず未完了段階から再開する。

### 更新しても会話の移譲を繰り返す旧世代の退役

`atk serve versions`の版の一致は、旧世代の退役を意味しない。
公開版を反映した時刻から10分間、対象ホストの`agents-server.log`をローテーション分も含めて調べる。
「会話の移譲に失敗」の会話ごとに警告の時刻、次の試行までの実際の間隔、記録された`delay`を比べる。
切断の転送を省略した記録は別に数える。

1. [登録簿](internals-agents-server-state-sessions.md)の`server_instance`を同じ管理領域の世代索引と照合する。
   該当世代のプロセスをPIDと起動時刻で特定し、現行受付、所有する会話とturn、再開予約、子CLI、結果の回収状況を記録する。
   索引にないことや警告が途切れたことだけでは、終了とみなさない。
2. 世代索引の`version`と`root`から、その起動時の配布物を特定する。
   `root`配下の`agent_toolkit/_agents_server/service_session_move.py`で`_resolve_move`を確認する。
   `move_status`の通信失敗時に予約先の終了と登録簿の所有を再照合し、移譲元で復元できる版は、この保守の対象にしない。
   配布物を特定できない場合や対応の有無が分からない場合も対象とせず、調査を続ける。
3. 対象の利用と新規受付を止め、委譲元の受領記録と突き合わせて未回収の結果がないことを確かめる。
   実行、再開、移送、更新準備がなく、生I/Oを他世代が使っていないことも確認する。
   子CLIの不在だけで判断しない。
   保持の内訳が分からない場合や所有が変わった場合は操作せず、再調査する。
4. 対象が同じ起動単位で、現行受付ではないことを再確認し、退役させる。
   利用再開後に現行受付の応答、各会話の所有と結果、旧プロセスの終了を照合し、再び10分間のログを確認する。
   対象の旧版が残る間や結果を照合できない間は、未解消として記録する。

### 端末で稼働中のバージョンを確認する

日常の確認と再照会には `atk serve versions` を使う。
`atk serve` と共有の `agents_server` の稼働版を、dotfilesのcheckoutが追跡するorigin上のブランチと比べる。
未公開のローカルコミットやCLIの隔離領域は比較の対象にしない。

公開コミットを特定できてもローカルに取得していない場合がある。
共有の `agents_server` の照合では「公開commitが未取得」と表示されることがある。
`atk serve` が「公開OIDを含むか確認できません」と表示しても、完全OIDが出力されるとは限らない。
公開時の検収なら `--published` に渡した完全OIDを使う。
日常照会では `~/dotfiles` で `git symbolic-ref HEAD` が返すrefを次のコマンドに渡し、上流のremoteと完全refを確かめる。

```sh
git for-each-ref --format='%(upstream:remotename) %(upstream:remoteref)' <現在の完全ref>
git ls-remote --exit-code --refs origin <確認した上流の完全ref>
```

上流が `origin` のブランチなら、2番目の出力で完全refが一致する行のOIDを使う。
接続失敗や、上流・公開OIDを特定できないときは照会不能として区別する。
公開OIDを得たら対象のcheckoutで次を確かめる。

- `git cat-file -e '<公開OID>^{commit}'` でそのコミットがあるかを見る。
  暗黙の取得を避けるには `GIT_NO_LAZY_FETCH=1` を設定する。
- commitが未取得なら `git fetch origin` で取得し、同じバージョン照会を再実行する。
- commitを読めても履歴の包含を判定できなければ、照会不能として扱い、対象のcheckoutと追跡系統を確かめる。

照会時にコミットは暗黙に取得しない（`GIT_NO_LAZY_FETCH=1`）。
エージェントがsthenoで`git ls-remote`・`git fetch`と、公開OIDを渡さない`atk serve versions`（originを照会する）を実行する時は、上の反映と同じく `ssh-unelevated` を使い、失敗しても昇格したSSHへ振り替えない。
公開先や稼働サービスに接続できない場合は、ネットワーク、`update-dotfiles logs`、サービスの稼働状態を確認する。
照会できなければ、不一致とも反映済みとも判定しない。

公開時の検収では、[公開単位ごとの反映と稼働中のバージョンの確認](#公開単位ごとの反映と稼働中のバージョンの確認)に従い、公開コミットの完全OIDとホストの追跡系統を明示する。

## process-loopのサービス化

Linuxの端末では、設定`process_loop_service`（端末ごと、初期値`false`）でprocess-loopのスーパーバイザーをsystemd user service`atk-process-loop.service`として常駐させる。
`atk-serve.service`と違い、`update-dotfiles`の後処理ではなく設定の保存を契機に配置する（`agent-toolkit/agent_toolkit/_atk/loop/service.py`）。
設定画面で有効にした時点で起動するためである。

- 保存の前にサービスを操作し、失敗したら設定を保存しない。
  設定の書き込みに失敗したときはサービスを保存前の状態へ戻す。
  サービスの操作から設定の書き込みまでを状態ディレクトリの`process-loop/service.lock`で排他し、画面・CLI・SSH先の保存が重なったときは後の保存を待たずに拒否する。
  1回の保存は復元を含めて`SAVE_SECONDS`（300秒）で打ち切り、SSH先の保存はその上限に余裕を足して待つ。
  SSH先のホストでは、SSH先の`atk config update`が同じ処理を通り、失敗の理由と次の操作が設定画面へ届く。
- 設定は環境変数`AGENT_TOOLKIT_CONFIG_PROCESS_LOOP_SERVICE`で上書きしない。
  保存と連動しない値のために、サービスの状態と画面の表示がずれるのを防ぐ。
- 有効にするときは、ユーザーのsystemdに接続できることを最初に確かめ、接続できなければlingerやunitを変えずに拒否する。
- 有効にするときは、端末から起動したスーパーバイザーが稼働していれば拒否する。
  スーパーバイザーのPIDがこのサービスのcgroup（`/proc/<pid>/cgroup`）に属するかで、端末からの起動とサービスを見分ける。
  unitを起動した後も、スーパーバイザーがサービスの中で稼働するまで待ってから保存する（端末からの起動と競合してスーパーバイザーがロックを取れずに終わった場合も失敗として戻す）。
- PCの再起動後にログインを待たず起動するよう、lingerを有効にする。
  `loginctl enable-linger`をsudoなしで試し、できなければサービスを起動せず`sudo loginctl enable-linger <user>`を案内する。
- `ExecStart`はログインシェルの`atk`（`/bin/bash -lc 'exec atk wi process-loop run'`）を使う。
  プラグインの配布物のパスは更新で退役するため書かない。
  dotfilesの端末ではcheckoutの`atk`が起動し、スーパーバイザーはローカル導入用marketplaceの公開中の配布物へ移って動く。
  `update-dotfiles`で公開中の配布物が変わると、スーパーバイザーがそれを検知して自分で起動し直す（作業ツリーの変化では起動し直さない）。
- `Restart=on-failure`で、強制終了を含む異常終了の後に起動し直す。
  `atk wi process-loop stop`による終了は終了コード0なので起動し直さない（サービスは有効のまま残り、次の再起動で起動する）。
  オーケストレーターが1時間に3回止まるか起動できなかったときは、スーパーバイザーが終わらずに30分起動を休み、その後に再び試す（`atk wi process-loop status`が理由と再開予定を示す）。
  停止が利用上限に起因すると分かるときは、その原因と復旧の見込みも示す。
  停止の原因を同じengineの従量課金の接続に絞れるときは、休まずにその従量課金を外して後任を起動する（`atk wi process-loop logs`が外した理由と期限を示す）。
  条件は`docs/development/design-process-loop-llm-orchestrator.md`「従量課金だけで試した起動が止まり続ける場合」にある。
- `KillMode=process`にする。
  スーパーバイザーが起動したagents_server（ホストの全会話が共有する）と担当のCLIはサービスのcgroupに入るため、停止で巻き込まないためである。
- 再起動の後は、前のオーケストレーターの会話がagents_serverで中断（`interrupted`）か不明になり、スーパーバイザーが止まったと見なして後任を起動する。
  レーン・WIの所有・Gitはスーパーバイザーの会話IDが所有するので、後任がそのまま引き継ぐ。
- 既にサービスで稼働中に`true`を保存し直すと、lingerとunitの有効化が外れていれば戻し、稼働中のスーパーバイザーは止めない。

## Codexを多く動かすLinuxホストの`/etc/codex/skills`

process-loopなどでCodexを多く動かすLinuxホストには、空のディレクトリ`/etc/codex/skills`を1回だけ作る。

```bash
sudo mkdir -p /etc/codex/skills
```

Codexは管理者用のスキルの置き場所`/etc/codex/skills`を見張る。
存在しないと、存在する最も近い親の`/etc`全体を、ファイルを開いた通知も含めて見張る。
プログラムが1つ起動するたびに`/etc/ld.so.cache`などが開かれるため、動いている全部のCodexが毎回起こされる。
Codexの設定と環境変数で見張りを止める手段はない（2026年12月19日にrust-v0.179.0のソースで確認した）。
euryaleでは、作成の前後で`/etc`を見張るCodexが9本から0本へ、ホスト全体のスレッドの切り替えが毎秒約50,000回から約27,000回へ減った。
稼働中のCodexの再起動は要らない。
euryaleでは作成の2分後に、動いていた21本のCodexのどれも`/etc`を見張っていなかった。
次のコマンドで、`/etc`を見張っているCodexの数を確かめられる（見張りがなければ`0`）。

```bash
grep -ls "^inotify .*ino:$(printf '%x' "$(stat -c %i /etc)") " $(pgrep -f 'codex.*app-server' | sed 's|.*|/proc/&/fdinfo/*|') /dev/null | cut -d/ -f3 | sort -u | wc -l
```

root権限が要るため、`update-dotfiles`では作らない。
process-loopのサービスがあるホストでこのディレクトリがなければ、`update-dotfiles`が上のコマンドを表示する。
