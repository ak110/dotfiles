# 運用機能: 常駐サービス

ユニットやランチャーの内容はソース（`pytools/_internal/setup_atk_serve.py`、`agent-toolkit/agent_toolkit/_atk/loop_state/service.py`）から読み、本書にはリポジトリの外の構成、手で行う手順、判断の基準だけを置く。

## 特定ホストでの常駐サービス自動起動

- `atk serve`の待受はローカルのみで、公開はApacheリバースプロキシ（`/etc/apache2/sites-enabled/mysettings-443.conf`、本リポジトリの管理対象外）が行う。
  使う人の認証は、前段の設定か`atk serve`の設定`serve_auth`が行う（[認証と利用環境](design-serve.md#認証と利用環境)）。
  サブパス公開時は`X-Forwarded-Prefix`ヘッダー付与かつプレフィクスを保持したまま転送する構成を前提とする。
- ホスト固有の待受設定と参照元は`atk config`の`serve_*`キーで与え、`serve_host`と`remote_hosts`はユーザーが`atk config`か設定画面で保存した値を正として、`update-dotfiles`は書き換えない。
- 常駐させるかは設定`serve_service`で決める。
  `auto`（既定）では、役割`linux_server`のホストだけに常駐させる。
  `update-dotfiles`はこの設定を書き換えず、値に合わせてサービスを導入・撤去する。
  前の名前`serve_installed`の保存値は、読む時に引き継ぐ。
- lingerが無効な場合はログアウトで停止する。
  常駐させるには`sudo loginctl enable-linger <user>`を手動実行する。

### atk serveが動くコード

`atk serve`は、始まってから止まるまで、起動した時に公開中だった配布物（`.local-plugin-marketplace/releases/<ID>/agent-toolkit`）のコードと画面のファイルだけで動く。
作業ツリーは`update-dotfiles`とレーンの取り込みで稼働中に変わり、直接使うと新旧のコードが一緒に読み込まれる（[設計の記録](design-serve.md#動くコードと更新)）。

- 起動は作業ツリーのランチャーから始まり、公開中の配布物へ移る。
  移る処理は、process-loopのスーパーバイザーと同じ`agent-toolkit/agent_toolkit/_common/published_distribution.py`を使う。
- 配布物がない時と、公開中の配布物がバージョンの一致確認に対応する前のバージョンの時は、起動した作業ツリーのコードで動く。
- 作業ツリーのコードで試す時は、その作業ツリーのルートで`agent-toolkit/scripts/atk serve --launched-code`（Windowsでは`agent-toolkit\scripts\atk.cmd serve --launched-code`）を実行する。
  `--launched-code`は、起動した`atk`のコードのまま動かす指定である。
  エージェントの会話のPATHの`atk`は配布物のものになりうるため、付けても作業ツリーの変更は動かない。
- 画面に出す別ホストの情報は、接続先の公開中の配布物のコードで動く補助が返す。
  接続先に使える配布物がない時は、接続先の作業ツリーのコードで動く。
  補助は配布物のディレクトリを作業ディレクトリにして動き、使用中の配布物はその間片付けられない。
  接続先を更新しても、動いている補助は前のバージョンのまま続き、次の接続から新しいバージョンになる。
- `update-dotfiles`は、公開中の配布物の中身（バージョン番号と試験を除く）、ランチャー、ユニットのどれかが変わった時と、止まっている時、作業ツリーや古いバージョンで動いている時だけ再起動する（ランチャーとユニットはLinuxだけ）。
  `serve_port`など待受の設定を変えた時は、`atk serve stop`の後に`atk serve start`を実行する。
- Windowsでは、ログオン時に動くタスク`atk-serve`が、`pythonw.exe`から画面を出さずに起動する（`agent-toolkit/agent_toolkit/_atk/serve_windows_service.py`）。
  `atk.exe`と`uv.exe`を使用中にしないため、更新で止まるのは、新しいバージョンへの入れ替えの間と、使用中の管理Pythonを入れ替える間（`libexec/atk_serve_service.ps1`）だけである。
- `atk serve stop`で止めたものは、更新では起動しない。
  更新が止めたものは、更新が途中で終わっても、その終了時の再開か次の更新で起動する。
- 更新が再起動の前に失敗した時は、動いているサーバーが前の配布物のまま続く。
  使用中の配布物は、プロセスの引数にそのパスがある間は片付けられない。
  その間にサーバーが落ちるかホストを再起動すると、その時に公開中の配布物で始まる。

### 公開単位ごとの反映と稼働中のバージョンの確認

利用環境が古いバージョンのままにならないよう、各ホストが追跡するブランチに公開した変更を反映する。
`develop`を追跡するホスト（私用のeuryale・stheno・circe）には、`develop`へのプッシュとそのCIの成功を確認した後に反映する。
このうち接続元以外のホストへの反映は、多くても3時間に1回とする。
更新の間は常駐が止まり、そのホストを使う作業が途切れるためである。
この頻度はユーザーが示した（2026年12月16日の`20261216-103332-001.md`）ので、間隔を短くする時はユーザーに確かめる。
公開担当は手順3で、前回の成功した更新の開始から3時間たったかを確かめる。
各ホストのprocess-loopの定期の仕事`dotfiles-update`では、`agent-toolkit/agent_toolkit/_atk/loop/periodic_commands.py`の`_dotfiles_update`が同じことを確かめる。
自動で更新する処理を増やす時は、そこにも同じ判定を置く。
`master`を追跡するホストには、`master`へのリリースごとに反映する。

1. 公開開始時に、公開担当の接続元ホストと、そのホスト自身およびそのホストの `atk` 設定 `config.json` の `remote_hosts` に並ぶ全ホストを候補一覧として公開の記録へコピーする。
   設定ファイルの所在は `agent-toolkit/agent_toolkit/_atk/config_settings.py` に従う。
   この候補選定と遠隔反映はdotfilesの公開に限る。
2. 候補ごとにdotfilesの作業ツリーが追跡するブランチを確認する。
   別のブランチなら「対象外（追跡ブランチ <ブランチ>）」と記録し、上流の取り込みと `chezmoi apply` を行う `update-dotfiles` は実行しない。
   `remote_hosts` への登録は閲覧先の指定であり、書き込みの認可ではない。
   今回のブランチに当てはまる候補で認可を確認できなければ、一覧に残して「未達（認可を確認できない）」と記録し、書き込まない。
   CIと必要なリリースの検収結果から、ホストが追跡する公開ブランチの完全OIDを渡す。
   developを追跡するホストには検収済みのdevelop、masterを追跡するホストには検収済みのmasterのOIDを使う。
   主チェックアウトの現在のHEADでは代用しない。
   公開する配布物のバージョンは `git show <公開OID>:agent-toolkit/.claude-plugin/plugin.json` の `version` で確かめる。
   developでは公開コミットのプラグインのバージョンに、対象コミットまでのコミット数を第4成分として加えた開発バージョンを使う。
3. 今回の公開ブランチを追跡する認可済みのホストに限り、そのホストの接続規範に従って `update-dotfiles` を実行する（Windowsへの書き込みは非昇格）。
   `develop`を追跡する接続元以外のホストでは、先に`update-dotfiles logs`で、先頭の行の開始時刻と最後の行の`exit=`を読む。
   `exit=0`で、開始からそのホストの現在時刻まで3時間たっていなければ実行せず、「見送り（前回の開始 <時刻>）」と記録して手順4も行わない。
   ユーザーがそのホストへのすぐの反映を求めたとき、`exit=0`でないとき、ログで確かめられないときは、3時間を待たずに実行する。
   見送ったホストでの公開後の確認は、次の反映まで待つ。
   初回・再開とも、対象チェックアウトで追跡先リモートへの `git fetch` が成功し、追跡refを更新したことを確かめてから `update-dotfiles --published-head <検収済み公開OID>` を実行する。
   sthenoでのフェッチもGitHubへ認証して接続するため、接続規範（`ssh-peer-hosts.local.md`）のとおり `ssh-unelevated` で行い、失敗しても昇格したSSHへ振り替えない。
   process-loopは取り込みのたびにプッシュするため、追跡先が先へ進んでいても、CIと必要なリリースを検収した途中のOIDを公開OIDにできる。
   `atk serve`は公開中の配布物で動くため、稼働中のバージョンは作業ツリーのHEADではなく、配布物の元コミットと比べて確かめる。
   元コミットが公開OIDかその子孫なら反映済みであり、HEADとの差を理由に更新・再起動を繰り返さない。
   照会対象の全サービスの検収は別に行い、他サービスの不一致、稼働中のバージョンを確認できない場合、更新自体の失敗には個別に対処する。
   プルはしない。
   コマンドがこの指定をまだ持たないホストでは、追跡先が公開OIDを含むこと、clean、fast-forward可能、他の更新が稼働していないことを確認してから、`git merge --ff-only <検収済み公開OID>` で更新コマンド自体を先に導入する。
   その後に同じOIDを指定して実行する。
   条件を満たせない場合は通常のプルへ切り替えない。
   接続不能、追跡ブランチ不明、更新失敗、稼働中のバージョンの確認不能・不一致は「未達」とし、他の候補では続行する。
   取得した追跡先が公開OIDを含まない（分岐した）時と反映自体が失敗したときは、旧公開OIDでの未達理由と追跡先OIDを記録する。
   実施済みの工程と他ホストの結果を保持し、同じブランチの次の検収済み公開へ未達ホストを引き継ぐ。
   引き継いだ候補も元の接続元と同じ実体・認可を確かめてその公開で反映する。
   新しいOIDはその公開のCI・必要なリリースを検収してから使う。
   `atk serve`の異常時は `systemctl --user status atk-serve.service` と `journalctl --user -u atk-serve.service` を確認する。
4. `atk serve versions --published <そのホスト向け公開OID> --published-branch <developまたはmaster>` が、対象サービスのすべてで一致を返すことを確かめる。
   `--published-branch`には公開先ではなく、検収するホストが追跡するブランチを渡す。
   process-loopのオーケストレーター（スーパーバイザーが起こす常駐のオーケストレーター）自身は、反映のためだけに同じ会話でプラグインとMCPを読み直さない（反映のたびに読み直すと無人の処理が止まるため）。
   更新後のプラグインとMCPは、スーパーバイザーが配布物の更新で交代させた後任の会話で使う（[process-loopの設計記録](design-process-loop.md#配布物の更新による交代)）。
   反映後に`atk`で観測する担当（公開担当と、公開後の確認のAWIの担当）は、会話の`atk`ではなく、反映した作業ツリーのバージョンを起動する`~/dotfiles/bin/atk`を使う。
   `~/dotfiles/bin/atk`（Windowsでは`~/dotfiles/bin/atk.exe`、なければ`atk.cmd`）はcwdが同じリポジトリの別の作業ツリーならその作業ツリーへ転送するため、dotfilesの作業ツリーの外（ホームディレクトリなど）をcwdにして起動する。
   バージョンの文字列は別の内容のチェックアウトでも同じになりうるため、次をすべて観測の結果に残す。
   `~/dotfiles/bin/atk info`の`plugin root`がそのホストの`~/dotfiles/agent-toolkit`を指す。
   `git -C ~/dotfiles rev-parse HEAD`が、公開担当の検収では公開OIDと一致し、公開後の確認では元のAWIの実装コミットを含む（`git -C ~/dotfiles merge-base --is-ancestor <実装コミット> HEAD`が終了0）。
   `git -C ~/dotfiles status --porcelain -- agent-toolkit`が空である。
   `atk serve`の画面とAPIは配布物のコードで動く。
   画面とAPIを観測する時は、先に次のコマンドが終了0になることも確かめ、終了0でなければ反映されるまで延ばす。
   使うコマンドは`~/dotfiles/bin/atk serve versions --published <実装コミットの完全OID> --published-branch <追跡ブランチ> --skip-agents-server`である。
   公開担当の検収でHEADが公開OIDより進んでいるホストでは、公開OIDのバージョンが反映されるまで観測を延ばし、上の条件を満たす別のホストで観測する。
   `atk serve`を常駐させないホスト（`serve_service`が`false`か、`auto`でユニットがない）では、`atk serve`のバージョンは確かめない。
   ほかの理由で手動で除外するには`--skip-serve`を使う。
   照会に失敗しただけのサービスは外さない。
   `agents_server`は常駐せず、担当ごとに起動した時のバージョンで動くため、`照合の対象外`と表示される（更新後に起動した担当から新しいバージョンになる）。
   比べるサービスがないホストでは、作業ツリーのHEADが公開OIDを含むかで一致を判定する。
5. Codexの共有デーモンの再起動は`update-dotfiles`に任せる。
   見送りの案内は記録するだけでよく、次の`update-dotfiles`がもう一度試す（[共有デーモンの再起動](operations-codex.md#共有デーモンの再起動)）。
   再起動の失敗の警告が出た時だけ、案内された操作で復旧する。
   developのみの公開とmasterへのリリースの両方に適用する。

公開担当は、既存の返却の `実行した公開工程` に、公開OIDとブランチ、候補一覧を取得した接続元、候補一覧、
ホストごとの区分（成功・対象外・見送り・未達）、追跡ブランチ・対象OID・稼働中のバージョンの確認結果と未達理由（取れない値は不明）を記録する。
未達は `agent-toolkit:publish-changes`「公開工程の続行不能からの再開」に従い、完了済みの工程を保って再開条件を残す。

稼働中のバージョンの確認結果は次の基準で読む。

- `atk serve`の稼働バージョンは、公開中の配布物の中身が稼働中と同じ間、その配布物の元コミットとバージョン番号を示す。
  文書や試験だけの更新では、再起動せずに新しい公開OIDの反映済みになる。
  作業ツリーのコードで動いている時は「配布バージョン不明」と出る。
- 更新の前から残る古い管理サービスは、持っている担当が終わると自分で終了する。
  残っていても反映の未達とみなさない。
- オーケストレーターのMCPが接続できているかは、バージョンの照会とは別に確かめる。
- 更新の前に始めたセッションのMCPでは、正規の引き取り後も旧世代に担当が残る場合に、`show` が `status_source: registry` を返すことがある。
  これは保存済みの状態（記録に時刻があれば `updated_at` で読める）で、実行の所有はまだ移っていない。
  送達や後任起動が完了したとは判断せず、応答した受付と所有を確認するまで同じ操作を繰り返さない。
- 再起動の終了コードやHTTP 200だけでは反映を確認できない。
  各段階の結果と未完了の操作を記録し、失敗したときは成功済みのプッシュ・リリースをやり直さず未完了段階から再開する。

### 端末で稼働中のバージョンを確認する

日常の確認と再照会には `atk serve versions` を使う。
「公開コミットが未取得」や「公開OIDを含むか確認できません」と表示されても、完全OIDが出力されるとは限らない。
公開時の検収なら `--published` に渡した完全OIDを使う。
日常照会では `~/dotfiles` で `git symbolic-ref HEAD` が返すrefを次のコマンドに渡し、上流のリモートと完全refを確かめる。

```sh
git for-each-ref --format='%(upstream:remotename) %(upstream:remoteref)' <現在の完全ref>
git ls-remote --exit-code --refs origin <確認した上流の完全ref>
```

上流が `origin` のブランチなら、2番目の出力で完全refが一致する行のOIDを使う。
接続失敗や、上流・公開OIDを特定できないときは照会不能として区別する。
公開OIDを得たら対象のチェックアウトで次を確かめる。

- `git cat-file -e '<公開OID>^{commit}'` でそのコミットがあるかを見る。
  暗黙の取得を避けるには `GIT_NO_LAZY_FETCH=1` を設定する。
- コミットが未取得なら `git fetch origin` で取得し、同じバージョン照会を再実行する。
- コミットを読めても履歴の包含を判定できなければ、照会不能として扱い、対象のチェックアウトと追跡ブランチを確かめる。

エージェントがsthenoで`git ls-remote`・`git fetch`と、公開OIDを渡さない`atk serve versions`（originを照会する）を実行する時は、上の反映と同じく `ssh-unelevated` を使い、失敗しても昇格したSSHへ振り替えない。
公開先や稼働サービスに接続できない場合は、ネットワーク、`update-dotfiles logs`、サービスの稼働状態を確認する。
照会できなければ、不一致とも反映済みとも判定しない。

公開時の検収では、[公開単位ごとの反映と稼働中のバージョンの確認](#公開単位ごとの反映と稼働中のバージョンの確認)に従い、公開コミットの完全OIDとホストの追跡ブランチを明示する。

## Codexを多く動かすLinuxホストの`/etc/codex/skills`

process-loopなどでCodexを多く動かすLinuxホストには、空のディレクトリ`/etc/codex/skills`を1回だけ作る。

```bash
sudo mkdir -p /etc/codex/skills
```

Codexは管理者用のスキルの置き場所`/etc/codex/skills`を監視する。
存在しないと、存在する最も近い親の`/etc`全体を、ファイルを開いた通知も含めて監視する。
プログラムが1つ起動するたびに`/etc/ld.so.cache`などが開かれるため、動いている全部のCodexが毎回起こされる。
Codexの設定と環境変数で監視を止める手段はない（2026年12月19日にrust-v0.179.0のソースで確認した）。
euryaleでは、作成の前後で`/etc`を監視するCodexが9本から0本へ、ホスト全体のスレッドの切り替えが毎秒約50,000回から約27,000回へ減った。
稼働中のCodexの再起動は要らない。
euryaleでは作成の2分後に、動いていた21本のCodexのどれも`/etc`を監視していなかった。
次のコマンドで、`/etc`を監視しているCodexの数を確かめられる（監視がなければ`0`）。

```bash
grep -ls "^inotify .*ino:$(printf '%x' "$(stat -c %i /etc)") " $(pgrep -f 'codex.*app-server' | sed 's|.*|/proc/&/fdinfo/*|') /dev/null | cut -d/ -f3 | sort -u | wc -l
```

`root`の権限が要るため、`update-dotfiles`では作らない。
