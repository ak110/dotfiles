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
  - `uv`はサービス実行環境のPATHに無いため、導入時に解決した絶対パスをランチャーへ埋め込む。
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
`develop`を追跡するホスト（私用のstheno・euryale）は、`develop`へのpushとそのCIの成功を確認するたびに反映する。
`master`を追跡するホストには、`master`へのリリースごとに反映する。

1. 公開開始時に、公開担当の接続元ホストと、そのホスト自身およびそのホストの `atk` 設定 `config.json` の `remote_hosts` に並ぶ全ホストを候補一覧として公開の記録へ写す。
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
   初回・再開とも、対象checkoutで追跡先remoteへの `git fetch` が成功し、追跡refを更新したことを確かめてから `update-dotfiles --published-head <検収済み公開OID>` を実行する。
   この指定は取得済みの追跡先がそのOIDを含む（同じか子孫の）場合に、cleanな作業ツリーを固定OIDまでfast-forwardして反映し、それより後のcommitは取り込まない。
   process-loopは統合のたびにpushするため、追跡先が先へ進んでいても、CIと必要なリリースを検収した途中のOIDを公開OIDにできる。
   公開中の配布物が公開OIDより新しい版（公開OIDの子孫から作った版）なら、配布物を古い版へ戻さず、理由を案内して終了0とする。
   作業ツリーのHEADが公開OIDより先行している時（process-loopのホストのpush前の統合）はHEADを戻さず、pluginの配布物だけを公開OIDのGitオブジェクトから作って反映する。
   設定とrulesは作業ツリーから写す。
   この時の`atk serve versions`は`atk serve`を「公開OIDを含む」として一致と同じに扱う。
   pullはしない。
   コマンドがこの指定をまだ持たないホストでは、追跡先が公開OIDを含むこと、clean、fast-forward可能、他の更新が稼働していないことを確認してから、`git merge --ff-only <検収済み公開OID>` で更新コマンド自体を先に導入する。
   その後に同じOIDを指定して実行する。
   条件を満たせない場合は通常のpullへ切り替えない。
   接続不能、追跡系統不明、更新失敗、稼働版の照合不能・不一致は「未達」とし、他の候補では続行する。
   取得した追跡先が公開OIDを含まない（分岐した）時と反映自体が失敗した時は、旧公開OIDでの未達理由と追跡先OIDを記録する。
   実施済みの工程と他ホストの結果を保持し、同系統の次の検収済み公開へ未達ホストを引き継ぐ。
   引き継いだ候補も元の接続元と同じ実体・認可を確かめてその公開で反映する。
   新しいOIDはその公開のCI・必要なリリースを検収してから使う。
   `agents_server` の公開が延期されたか、指定した版が共有受付にないため更新が失敗した場合は、旧受付で受理された処理の終了を確認してから、この手順の先頭に戻って再試行する。
   同じ公開OIDでも別系統が受付に残っていれば成功ではない。
   通常の配布先が複数ある場合、共有受付の対象は準備した中で最も新しい版とし、それ以外の配布先は隔離領域で起動を確認する。
   隔離側の起動を確認した配布先も、版とコードの指紋が共有受付の世代と同じなら共有受付を利用できる。
   `atk serve`のunitを使うホストでは、`update-dotfiles`が稼働中のチェックアウトのOIDと更新先のHEADを比べ、一致しなければ再起動して一致を確かめる（一致しなければ`update-dotfiles`の失敗になる）。
   異常時は `systemctl --user status atk-serve.service` と `journalctl --user -u atk-serve.service` を確認する。
4. `atk serve versions --published <そのホスト向け公開OID> --published-branch <developまたはmaster>` が、対象サービスの全てで一致を返すことを確かめる。
   `--published-branch`には公開先のブランチではなく、検収するホストの追跡系統を渡す。
   process-loopのオーケストレーター（スーパーバイザーが起こす常駐のオーケストレーター）自身は、反映のためだけに同じ会話でプラグインとMCPを読み直さない（反映のたびに読み直すと無人の処理が止まるため）。
   更新後のプラグインとMCPは、スーパーバイザーが配布物の更新で交代させた後任の会話で使う（[LLMオーケストレーターの設計記録](design-process-loop-llm-orchestrator.md)「交代」）。
   公開担当が反映後に`atk`で観測する時（延期adoptの残る完成条件など）は、会話の`atk`ではなく、反映した作業ツリーの版を起動する`~/dotfiles/bin/atk`を使う。
   `~/dotfiles/bin/atk`（Windowsでは`~/dotfiles/bin/atk.cmd`）はcwdが同じリポジトリの別の作業ツリーならその作業ツリーへ転送するため、dotfilesの作業ツリーの外（ホームディレクトリなど）をcwdにして起動する。
   版の文字列は別の内容のcheckoutでも同じになりうるため、次を全て観測の結果に残す。
   `~/dotfiles/bin/atk info`の`plugin root`がそのホストの`~/dotfiles/agent-toolkit`を指す。
   `git -C ~/dotfiles rev-parse HEAD`が公開OIDと一致する。
   `git -C ~/dotfiles status --porcelain -- agent-toolkit`が空である。
   HEADが公開OIDより進んでいる時（後の公開を取り込んだ、または後続のcommitのCIを待っている）は、そのHEADのOIDを手順2の公開OIDと同じく、追跡系統のCIと必要なリリースで検収する（runが見つからない・照会できない時は検収できないとする）。
   検収でき、さらに`atk serve versions --published <HEADのOID> --published-branch <追跡系統>`が一致を返し、その版も観測する条件を含むと確かめた時だけ、HEADのOIDを残して観測に使う。
   確かめられなければ、公開OIDの版が反映されるまで観測を延ばす。
   `update-dotfiles`の通常の導入で`atk serve`を導入しないホストには`serve_installed=false`を設定する。
   `atk serve versions`はこの設定のホストを対象外と表示する。
   設定がないホストを含め、手動で除外するには`--skip-serve`または`--skip-agents-server`を使う。
   照会に失敗しただけのサービスは外さない。
   `agents_server`の受付中の世代が無いか、受付プロセスが終了していれば、未起動として照合の対象外と表示し、終了コードの判定に含めない。
   MCP接続を持つ会話が無い間はアイドル終了して常駐せず、次の接続で更新後の配布物から起動するためである。
   受付プロセスが稼働していて版を確かめられない場合は、取得不能として終了1を返す。
5. Codexプラグインを更新した公開担当は、自分がCodex以外で作業していても、更新先の共有daemonを確認する。
   [daemonの再起動の確認](operations-codex.md#daemonの再起動の確認)に従って反映し、接続中の作業を失う場合はその手順で延期する。
   developのみの公開とmasterへのリリースの両方に適用する。

公開担当は、既存の返却の `実行した公開工程` に、公開OIDと系統、候補一覧を取得した接続元、候補一覧、
ホストごとの区分（成功・対象外・未達）、追跡系統・対象OID・稼働版の照合結果と未達理由（取れない値は不明）を記録する。
未達は `agent-toolkit:publish-changes`「公開工程の続行不能からの再開」に従い、完了済みの工程を保って再開条件を残す。

`atk serve` は実プロセスが起動時に確定したcheckoutのOIDを返す。
起動対象に未コミットの変更がある時はOIDを確定しない。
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
各段階の結果と未完了の操作を記録し、失敗した時は成功済みのpush・リリースをやり直さず未完了段階から再開する。

### 画面で稼働中のバージョンを確認する

dotfilesのcheckoutから起動した `atk serve` では、公開されたバージョンで稼働していないサービスを画面上部に表示する。
`agents_server` の表示は共有領域についてのもので、CLIの隔離領域は対象にしない。
公開されたバージョンはcheckoutが追跡するoriginのブランチから取得する。
未公開のローカルコミットは比較に使わない。
画面の再確認ボタンを押すか画面を開き直すと再照会し、一致すれば表示が消える。
GitコミットのOIDを比較し、表示には配布バージョン（developの例: `2.317.0.1234`）を使ってOIDは出さない。
公開先に接続できないなどで比較に必要な公開OIDまたは配布情報を取得できなければ「バージョンを取得できません」と表示する。
`atk serve` は公開コミットを特定できても、そのオブジェクトがローカルになければ公開側を「配布バージョン不明」と表示する。
稼働中と公開側の対象が一致しなければ、状態は「不一致（未反映）」のままになる。
`agents_server` は公開コミットを特定できても、そのオブジェクトがローカルになければ「公開commitが未取得」と公開コミットの短縮OIDを表示し、接続できない場合の「バージョンを取得できません」と分ける。
日常の端末確認も `atk serve versions` を使う。
「公開commitが未取得」の時は、`atk serve versions` が示すとおりcheckoutで `git fetch origin` を実行して公開済みの更新を取り込み、同じコマンドで再確認する。
読み取りでは暗黙に取得しない（`GIT_NO_LAZY_FETCH=1`）。
公開先や稼働サービスに接続できない場合は、ネットワーク・`update-dotfiles logs`・サービスの稼働状態を確認する。
サービスの運用担当は公開後の案内で、この表示と再確認の操作を必要なユーザーへ伝える。

## process-loopのサービス化

Linuxの端末では、設定`process_loop_service`（端末ごと、初期値`false`）でprocess-loopのスーパーバイザーをsystemd user service`atk-process-loop.service`として常駐させる。
`atk-serve.service`と違い、`update-dotfiles`の後処理ではなく設定の保存を契機に配置する（`agent-toolkit/agent_toolkit/_atk/loop/service.py`）。
設定画面で有効にした時点で起動するためである。

- 保存の前にサービスを操作し、失敗したら設定を保存しない。
  設定の書き込みに失敗した時はサービスを保存前の状態へ戻す。
  サービスの操作から設定の書き込みまでを状態ディレクトリの`process-loop/service.lock`で排他し、画面・CLI・SSH先の保存が重なった時は後の保存を待たずに拒否する。
  1回の保存は復元を含めて`SAVE_SECONDS`（300秒）で打ち切り、SSH先の保存はその上限に余裕を足して待つ。
  SSH先のホストでは、SSH先の`atk config update`が同じ処理を通り、失敗の理由と次の操作が設定画面へ届く。
- 設定は環境変数`AGENT_TOOLKIT_CONFIG_PROCESS_LOOP_SERVICE`で上書きしない。
  保存と連動しない値のために、サービスの状態と画面の表示がずれるのを防ぐ。
- 有効にする時は、ユーザーのsystemdに接続できることを最初に確かめ、接続できなければlingerやunitを変えずに拒否する。
- 有効にする時は、端末から起動したスーパーバイザーが稼働していれば拒否する。
  スーパーバイザーのPIDがこのサービスのcgroup（`/proc/<pid>/cgroup`）に属するかで、端末からの起動とサービスを見分ける。
  unitを起動した後も、スーパーバイザーがサービスの中で稼働するまで待ってから保存する（端末からの起動と競合してスーパーバイザーがロックを取れずに終わった場合も失敗として戻す）。
- PCの再起動後にログインを待たず起動するよう、lingerを有効にする。
  `loginctl enable-linger`をsudo無しで試し、できなければサービスを起動せず`sudo loginctl enable-linger <user>`を案内する。
- `ExecStart`はログインシェルの`atk`（`/bin/bash -lc 'exec atk wi process-loop run'`）を使う。
  プラグインの配布物のパスは更新で退役するため書かない。
  dotfilesの端末ではcheckoutの`atk`が起動し、スーパーバイザーはローカル導入用marketplaceの公開中の配布物へ移って動く。
  `update-dotfiles`で公開中の配布物が変わると、スーパーバイザーがそれを検知して自分で起動し直す（作業ツリーの変化では起動し直さない）。
- `Restart=on-failure`で、強制終了を含む異常終了の後に起動し直す。
  `atk wi process-loop stop`による終了は終了コード0なので起動し直さない（サービスは有効のまま残り、次の再起動で起動する）。
  オーケストレーターが1時間に3回止まるか起動できなかった時は、スーパーバイザーが終わらずに30分起動を休み、その後に再び試す（`atk wi process-loop status`が理由と再開予定を示す）。
- `KillMode=process`にする。
  スーパーバイザーが起動したagents_server（ホストの全会話が共有する）と担当のCLIはサービスのcgroupに入るため、停止で巻き込まないためである。
- 再起動の後は、前のオーケストレーターの会話がagents_serverで中断（`interrupted`）か不明になり、スーパーバイザーが止まったと見なして後任を起動する。
  レーン・WIの所有・Gitはスーパーバイザーの会話IDが所有するので、後任がそのまま引き継ぐ。
- 既にサービスで稼働中に`true`を保存し直すと、lingerとunitの有効化が外れていれば戻し、稼働中のスーパーバイザーは止めない。
