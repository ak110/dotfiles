# 運用機能: 常駐サービス

## 特定ホストでの常駐サービス自動起動

対象は役割`linux_server`のホストであり、`.chezmoi-source/.chezmoidata.toml`が定める（現在は`euryale`）。
このホストでのみ、`chezmoi apply`後処理がsystemd user service`atk-serve.service`を配置して有効化する。

- 待受はローカルのみで、ポート28766を使う
  - 公開はApacheリバースプロキシ（`/etc/apache2/sites-enabled/mysettings-443.conf`、本リポジトリの管理対象外）がBasic Auth付きで行う。
    サブパス公開時は`X-Forwarded-Prefix`ヘッダー付与かつプレフィクスを保持したまま転送する構成を前提とする
  - ホスト固有の待受設定と、計画ファイル・セッションの参照元はunitへ書かず
    `atk config`の`serve_*`キーで与える
    - 同じ後処理が`pytools/_internal/setup_atk_serve.py`の`_SERVE_SETTINGS`（`serve_host`と両画面の`remote_hosts`）を統一設定へ保存し、
      値を変えた場合はサービスを再起動する。
      この3キーは`update-dotfiles`ごとに宣言値へ戻り、他のキーと他用途の設定は保持する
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

1. CIと必要なリリースの検収結果から、ホストが追跡する公開系統の完全OIDを渡す。
   developを追跡するホストには検収済みのdevelop、masterを追跡するホストには検収済みのmasterのOIDを使う。
   主checkoutの現在のHEADでは代用しない。
   公開する配布物のバージョンは `git show <公開OID>:agent-toolkit/.claude-plugin/plugin.json` の `version` で確かめる。
   developでは公開コミットのプラグインのバージョンに、対象コミットまでのコミット数を第4成分として加えた開発バージョンを使う。
2. 対象ホストで `update-dotfiles` を実行し、成功を確認する。
   `agents_server` の公開が延期されたか、指定した版が共有受付にないため更新が失敗した場合は、旧受付で受理された処理の終了を確認してから通常の更新を再試行する。
   同じ公開OIDでも別系統が受付に残っていれば成功ではない。
   通常の配布先が複数ある場合、共有受付の対象は準備した中で最も新しい版とし、それ以外の配布先は隔離領域で起動を確認する。
   隔離側の起動を確認した配布先も、版とコードの指紋が共有受付の世代と同じなら共有受付を利用できる。
   `atk serve`のunitを使うホストでは、`update-dotfiles`が稼働中のチェックアウトのOIDと更新先のHEADを比べ、一致しなければ再起動して一致を確かめる（一致しなければ`update-dotfiles`の失敗になる）。
   異常時は `systemctl --user status atk-serve.service` と `journalctl --user -u atk-serve.service` を確認する。
3. `atk serve versions --published <そのホスト向け公開OID> --published-branch <developまたはmaster>` が、対象サービスの全てで一致を返すことを確かめる。
   `--published-branch`には公開先のブランチではなく、検収するホストの追跡系統を渡す。
   巡回の統括自身は、反映のためだけに同じ会話でプラグインとMCPを読み直さない（反映のたびに読み直すと無人の巡回が止まるため）。
   更新後のプラグインとMCPは、`agent-toolkit:process-wi/references/orchestration.md`で移った新しい会話で使う。
   `update-dotfiles`の通常の導入で`atk serve`を導入しないホストには`serve_installed=false`を設定する。
   `atk serve versions`はこの設定のホストを対象外と表示する。
   設定がないホストを含め、手動で除外するには`--skip-serve`または`--skip-agents-server`を使う。
   照会に失敗しただけのサービスは外さない。
   `agents_server`の受付中の世代が無いか、受付プロセスが終了していれば、未起動として照合の対象外と表示し、終了コードの判定に含めない。
   MCP接続を持つ会話が無い間はアイドル終了して常駐せず、次の接続で更新後の配布物から起動するためである。
   受付プロセスが稼働していて版を確かめられない場合は、取得不能として終了1を返す。
4. Codexプラグインを更新した公開担当は、自分がCodex以外で作業していても、更新先の共有daemonを確認する。
   [daemonの再起動の確認](operations-codex.md#daemonの再起動の確認)に従って反映し、接続中の作業を失う場合はその手順で延期する。
   developのみの公開とmasterへのリリースの両方に適用する。

`atk serve` は実プロセスが起動時に確定したcheckoutのOIDを返す。
起動対象に未コミットの変更がある時はOIDを確定しない。
OIDが一致していても、稼働プロセスの配布系統はこの応答からは確認できない。
`agents_server` はホストの共有領域にある現在の受付世代へ問い合わせ、実プロセスが返した世代と登録済みの配布物のバージョンを、公開OIDの配布物のバージョンとコードから求めた世代と比べる。
明示した系統では不一致でも、同じOIDの別系統のバージョンとコード指紋の双方が一致した場合は、別系統との一致を表示して終了1を返す。
その場合はコードを更新する前に、指定した系統と対象ホストの追跡系統を見直す。
CLIが配布物別の隔離領域を選ぶ場合は、その領域と稼働プロセスのバージョンも表示する。
隔離領域のプロセスだけが古いバージョンでも共有側の判定は変わらない。
その領域の実行資源は共有側の更新では置き換わらない。
統括のMCPが接続できているかは、バージョンの照会とは別に確かめる。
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
`agents_server` は公開コミットから配布物の情報を得られないと比較できず、「バージョンを取得できません」と表示する。
日常の端末確認も `atk serve versions` を使う。
公開コミットを特定できた場合は、公開済みの更新を取り込んでから再確認する。
公開先や稼働サービスに接続できない場合は、ネットワーク・`update-dotfiles logs`・サービスの稼働状態を確認する。
サービスの運用担当は公開後の案内で、この表示と再確認の操作を必要なユーザーへ伝える。

## process-loopのサービス化

Linuxの端末では、設定`process_loop_service`（端末ごと、初期値`false`）でprocess-loopの監督をsystemd user service`atk-process-loop.service`として常駐させる。
`atk-serve.service`と違い、`update-dotfiles`の後処理ではなく設定の保存を契機に配置する（`agent-toolkit/agent_toolkit/_atk/loop/service.py`）。
設定画面で有効にした時点で起動するためである。

- 保存の前にサービスを操作し、失敗したら設定を保存しない。
  設定の書き込みに失敗した時はサービスを保存前の状態へ戻す。
  サービスの操作から設定の書き込みまでを状態ディレクトリの`process-loop/service.lock`で排他し、画面・CLI・SSH先の保存が重なった時は後の保存を待たずに拒否する。
  1回の保存は復元を含めて`SAVE_SECONDS`（300秒）で打ち切り、SSH先の保存はその上限に余裕を足して待つ。
  SSH先のホストでは、SSH先の`atk config update`が同じ処理を通り、失敗の理由と次の操作が設定画面へ届く。
- 設定は環境変数`AGENT_TOOLKIT_CONFIG_PROCESS_LOOP_SERVICE`で上書きしない（`claude_auto_reset`と同じ扱い）。
  保存と連動しない値のために、サービスの状態と画面の表示がずれるのを防ぐ。
- 有効にする時は、ユーザーのsystemdに接続できることを最初に確かめ、接続できなければlingerやunitを変えずに拒否する。
- 有効にする時は、端末から起動した監督が稼働していれば拒否する。
  監督のPIDがこのサービスのcgroup（`/proc/<pid>/cgroup`）に属するかで、端末からの起動とサービスを見分ける。
  unitを起動した後も、監督がサービスの中で稼働するまで待ってから保存する（端末からの起動と競合して監督がロックを取れずに終わった場合も失敗として戻す）。
- PCの再起動後にログインを待たず起動するよう、lingerを有効にする。
  `loginctl enable-linger`をsudo無しで試し、できなければサービスを起動せず`sudo loginctl enable-linger <user>`を案内する。
- `ExecStart`はログインシェルの`atk`（`/bin/bash -lc 'exec atk wi process-loop run'`）を使う。
  プラグインの配布物のパスは更新で退役するため書かない。
  dotfilesの端末ではcheckoutの`atk`が動くので、`update-dotfiles`の後は監督が配布物の世代の変化を検知して自分で起動し直す。
- `Restart=on-failure`で、強制終了を含む異常終了の後に起動し直す。
  `atk wi process-loop stop`と、統括が1時間に3回止まった時の終了は終了コード0なので起動し直さない（サービスは有効のまま残り、次の再起動で起動する）。
- `KillMode=process`にする。
  監督が起動したagents_server（ホストの全会話が共有する）と担当のCLIはサービスのcgroupに入るため、停止で巻き込まないためである。
- 再起動の後は、前の統括の会話がagents_serverで中断（`interrupted`）か不明になり、監督が止まったと見なして後任を起動する。
  レーン・WIのリース・Gitは監督の会話IDが所有するので、後任がそのまま引き継ぐ。
- 既にサービスで稼働中に`true`を保存し直すと、lingerとunitの有効化が外れていれば戻し、稼働中の監督は止めない。
