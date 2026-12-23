# 運用機能: 常駐サービス

unitやランチャーの内容はソース（`pytools/_internal/setup_atk_serve.py`、`agent-toolkit/agent_toolkit/_atk/loop/service.py`）から読み、本書にはリポジトリの外の構成、手で行う手順、判断の基準だけを置く。

## 特定ホストでの常駐サービス自動起動

- `atk serve`の待受はローカルのみで、公開はApacheリバースプロキシ（`/etc/apache2/sites-enabled/mysettings-443.conf`、本リポジトリの管理対象外）がBasic Auth付きで行う。
  サブパス公開時は`X-Forwarded-Prefix`ヘッダー付与かつプレフィクスを保持したまま転送する構成を前提とする。
- ホスト固有の待受設定と参照元は`atk config`の`serve_*`キーで与え、`serve_host`と`remote_hosts`はユーザーが`atk config`か設定画面で保存した値を正として、`update-dotfiles`は書き換えない。
- lingerが無効な場合はログアウトで停止する。
  常駐させるには`sudo loginctl enable-linger <user>`を手動実行する。
- 計画ビューアー統合に伴う`/cpv/`の一度限りの手動移行（Apacheの設定は管理対象外のため`chezmoi apply`では変更されない）は、次のどちらかとする。
  `/cpv/`の`ProxyPass`・`ProxyPassReverse`をポート28765から28766へ向け直し、`RequestHeader set X-Forwarded-Prefix /cpv`を維持して`/cpv/`を残す。
  または`/cpv/`の設定ブロックを削除する。
  変更後は`sudo apachectl configtest`で構文を確認してから`sudo systemctl reload apache2`を実行する。
  既存の`/atk/`を開くエンドユーザーのアクセス先と表示は変わらない。

### 公開単位ごとの反映と稼働中のバージョンの確認

利用環境が古いバージョンのままにならないよう、各ホストが追跡するブランチに公開した変更を反映する。
`develop`を追跡するホスト（私用のeuryale・stheno・circe）には、`develop`へのpushとそのCIの成功を確認した後に反映する。
このうち接続元以外のホストへの反映は、多くても3時間に1回とする（手順3）。
更新の間は常駐が止まり、そのホストを使う作業が途切れるためである。
この頻度は、頻繁に途切れさせないという2026年12月16日のユーザーの要求から、エージェントが決めた。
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
   見送ったホストでの公開後の確認は、次の反映まで待つ。
   初回・再開とも、対象checkoutで追跡先remoteへの `git fetch` が成功し、追跡refを更新したことを確かめてから `update-dotfiles --published-head <検収済み公開OID>` を実行する。
   sthenoでのfetchもGitHubへ認証して接続するため、接続規範（`ssh-peer-hosts.local.md`）のとおり `ssh-unelevated` で行い、失敗しても昇格したSSHへ振り替えない。
   process-loopは統合のたびにpushするため、追跡先が先へ進んでいても、CIと必要なリリースを検収した途中のOIDを公開OIDにできる。
   `atk serve versions`が、公開OIDを含む子孫で稼働していて起動時のコミットが作業ツリーのHEADと異なることだけを示した場合は、この差だけで公開OIDが未反映だと判断せず、更新・再起動を繰り返さない。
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
   `atk serve`の異常時は `systemctl --user status atk-serve.service` と `journalctl --user -u atk-serve.service` を確認する。
4. `atk serve versions --published <そのホスト向け公開OID> --published-branch <developまたはmaster>` が、対象サービスのすべてで一致を返すことを確かめる。
   `--published-branch`には公開先のブランチではなく、検収するホストの追跡系統を渡す。
   process-loopのオーケストレーター（スーパーバイザーが起こす常駐のオーケストレーター）自身は、反映のためだけに同じ会話でプラグインとMCPを読み直さない（反映のたびに読み直すと無人の処理が止まるため）。
   更新後のプラグインとMCPは、スーパーバイザーが配布物の更新で交代させた後任の会話で使う（[process-loopの設計記録](design-process-loop.md#配布物の更新による交代)）。
   反映後に`atk`で観測する担当（公開担当と、公開後の確認のAWIの担当）は、会話の`atk`ではなく、反映した作業ツリーの版を起動する`~/dotfiles/bin/atk`を使う。
   `~/dotfiles/bin/atk`（Windowsでは`~/dotfiles/bin/atk.cmd`）はcwdが同じリポジトリの別の作業ツリーならその作業ツリーへ転送するため、dotfilesの作業ツリーの外（ホームディレクトリなど）をcwdにして起動する。
   版の文字列は別の内容のcheckoutでも同じになりうるため、次をすべて観測の結果に残す。
   `~/dotfiles/bin/atk info`の`plugin root`がそのホストの`~/dotfiles/agent-toolkit`を指す。
   `git -C ~/dotfiles rev-parse HEAD`が、公開担当の検収では公開OIDと一致し、公開後の確認では元のAWIの実装commitを含む（`git -C ~/dotfiles merge-base --is-ancestor <実装commit> HEAD`が終了0）。
   `git -C ~/dotfiles status --porcelain -- agent-toolkit`が空である。
   公開担当の検収でHEADが公開OIDより進んでいるホストでは、公開OIDの版が反映されるまで観測を延ばし、上の条件を満たす別のホストで観測する。
   `update-dotfiles`の通常の導入で`atk serve`を導入しないホストには`serve_installed=false`を設定する。
   設定がないホストを含め、手動で除外するには`--skip-serve`または`--skip-agents-server`を使う。
   照会に失敗しただけのサービスは外さない。
   `agents_server`が未起動と表示されるのは、MCP接続を持つ会話がない間のアイドル終了のためであり、反映の未達とみなさない（次の接続で更新後の配布物から起動する）。
5. Codexプラグインを更新した公開担当は、自分がCodex以外で作業していても、更新先の共有daemonを確認する。
   [daemonの再起動](../guide/codex-guide.md#daemonの再起動)に従って反映し、接続中の作業を失う場合はその手順で延期する。
   developのみの公開とmasterへのリリースの両方に適用する。

公開担当は、既存の返却の `実行した公開工程` に、公開OIDと系統、候補一覧を取得した接続元、候補一覧、
ホストごとの区分（成功・対象外・見送り・未達）、追跡系統・対象OID・稼働版の照合結果と未達理由（取れない値は不明）を記録する。
未達は `agent-toolkit:publish-changes`「公開工程の続行不能からの再開」に従い、完了済みの工程を保って再開条件を残す。

照合の結果は次の基準で読む。

- `atk serve`のOIDが一致していても、稼働プロセスの配布系統はこの応答からは確認できない。
- `agents_server`が別系統との一致を表示して終了1を返した場合は、コードを更新する前に、指定した系統と対象ホストの追跡系統を見直す。
- CLIが選んだ配布物別の隔離領域のプロセスだけが古いバージョンでも、共有側の判定は変わらず、その領域の実行資源は共有側の更新では置き換わらない。
- オーケストレーターのMCPが接続できているかは、バージョンの照会とは別に確かめる。
- 正規の引き取り後も旧世代に担当が残る場合、MCPの `show` が `status_source: registry` を返すことがある。
  これは保存済みの状態（記録に時刻があれば `updated_at` で読める）で、実行の所有はまだ移っていない。
  送達や後任起動が完了したとは判断せず、応答した受付と所有を確認するまで同じ操作を繰り返さない。
- 再起動の終了コードやHTTP 200だけでは反映を確認できない。
  各段階の結果と未完了の操作を記録し、失敗したときは成功済みのpush・リリースをやり直さず未完了段階から再開する。

### 更新しても会話の移譲を繰り返す旧世代の退役

`atk serve versions`の版の一致は、旧世代の退役を意味しない。
公開版を反映した時刻から10分間、対象ホストの`agents-server.log`をローテーション分も含めて調べる。
「会話の移譲に失敗」の会話ごとに警告の時刻、次の試行までの実際の間隔、記録された`delay`を比べる。
切断の転送を省略した記録は別に数える。

1. [登録簿](operations-agents-server.md#記録の所在)の`server_instance`を同じ管理領域の世代索引と照合する。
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
「公開commitが未取得」や「公開OIDを含むか確認できません」と表示されても、完全OIDが出力されるとは限らない。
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

エージェントがsthenoで`git ls-remote`・`git fetch`と、公開OIDを渡さない`atk serve versions`（originを照会する）を実行する時は、上の反映と同じく `ssh-unelevated` を使い、失敗しても昇格したSSHへ振り替えない。
公開先や稼働サービスに接続できない場合は、ネットワーク、`update-dotfiles logs`、サービスの稼働状態を確認する。
照会できなければ、不一致とも反映済みとも判定しない。

公開時の検収では、[公開単位ごとの反映と稼働中のバージョンの確認](#公開単位ごとの反映と稼働中のバージョンの確認)に従い、公開コミットの完全OIDとホストの追跡系統を明示する。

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
