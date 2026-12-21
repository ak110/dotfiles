# plugin導入と実体の回収の設計記録

[設計記録の索引](design.md)

## ローカル導入用marketplaceの公開

`post_apply`は`.local-plugin-marketplace/`の配布物を`releases/<内容のハッシュ>/`へ公開する。
公開先は`agent-toolkit/`・`agent-basics/`・`agent-toolkit-codex/`を持ち、直下の2つのmarketplace記述のsourceだけを原子的に置き換えて切り替える。
Claude Code 2.1.337はdirectory型marketplaceのpluginをcacheへ複製せず、sourceのディレクトリからhookとMCPを起動する。
`claude plugin update`は「read from its folder」と報告し、新しい会話は開始時にsourceを読み直す。
公開済みのディレクトリをその場で書き換えていた時期は、更新の途中で起動したhookが新旧のモジュールを同時に読み、`ImportError`で結果を返せなかった（AWI 20261128-171645-001）。
marketplaceを作業ツリー直下に登録していた11/28以前は、fast-forwardが同じ競合を起こした。
公開後の配布物は書き換えず、内容が同じファイルは前回の配布物とhard linkで共有する。
起動中の会話は開始時のsourceを使い続けるため、置き換えた配布物と旧形式の直下の配布物は、使うプロセスがある間だけ残し、なければ切り替えのたびにすべて消す。
判定にはplugin cacheの回収と同じ`claude_plugin_references`を使う。
当初は7日残したが、使われない版が1週間で100を超え、12月18日に古い版の`atk`を誤って呼ぶ原因になったため、日数の条件をなくした。
起動引数・実行ファイル・作業ディレクトリ・`CLAUDE_PLUGIN_ROOT`で旧版を指すプロセスと、初回の判定で記録したClaude Codeのプロセスが残る間は残す。
Claude Codeの会話プロセスは起動引数にも開いたファイルにも配布先のパスを持たず（2.1.337で確認）、MCPサーバーが止まった会話は参照先から見分けられないためである。
参照先を取得できないClaude Codeのプロセスがあるときも残す。
公開の中断で切り替わらなかった版も同じに扱い、旧版を再び公開するときは切り替えの前に保持者の記録を消す。
作成途中で失敗した配布物は公開せず、直前の配布物を公開したまま残す。
作業ツリー版を`--plugin-dir`で明示して起動する検証は、この公開を経由しない。
同じ考えで、作業ツリーのHEADに追跡先（`@{upstream}`）へないcommitがあるときは、新しい配布物を公開せず公開中の配布物を残す（`codex_plugin_manifests.py`の`sync_install`）。
process-loopのホストは統合先の作業ツリーで`update-dotfiles`も動くため、統合からpushまでの間に実行すると、push前でCIを経ていない統合が配布物とCodexのplugin cacheへ入った（2026-12-06、AWI 20261207-110253-001）。
判定は作業ツリーを読み終えた後、公開の直前に行い、読み取りの間に統合でHEADが進んだ場合も見送る。
未commitの変更は条件にしない（手元に変更を持つすべてのホストで配布物が更新されなくなるため）。
追跡先がない作業ツリー（初回導入の直後など）はpush前かを判定できず、配布物がないと導入できないため公開する。
見送った回は件数と解除の方法（pushする、上流へ合わせる）をpost-applyの案内に出し、update-dotfilesは失敗にしない。
push済みでCIが未完了か失敗した先端は防がない（CIの照会をupdate-dotfilesへ持ち込むと全ホストの更新がネットワークと認証に依存するため）。
process-loopの定期の更新は、上流に含まれCIが成功した最新のcommit（先端のCIが未完了か失敗なら、CIが成功した最新の祖先）を候補にする。
選んだ候補は`update-dotfiles --published-head`で取り込む（`agent-toolkit:process-loop/references/upkeep.md`）。
process-loopのホストはCIの所要（約10分）の間に次の統合がHEADへ入るため、HEADが公開OIDに一致する時がほとんど無く、見送りが続いて配布物が古いまま残った（2026-12-07、AWI 20261207-224636-001）。
そのため`--published-head`の指定があり、追跡先がそのOIDを含みHEADがその子孫のときは、作業ツリーとHEADを戻さない。
配布物の原本には、公開OIDの`git archive`のtarを`releases/.staging-snapshot-*`へ展開したものを使う（`local_plugin_release.py`）。
改行変換はcheckoutと同じく`.gitattributes`に従い、modeはtarの値を使わずに実行ビットの有無から0755か0644に決め直す。
`update-dotfiles`は公開OIDを環境変数`UPDATE_DOTFILES_PUBLISHED_HEAD`でpost-applyへ渡す。
版の第4成分は公開OIDまでのcommit数で、modeはGitの記録から決めるため、HEADが公開OIDに一致するときに作業ツリーから作る配布物と同じ内容・同じ`release_id`になる。
process-loopは統合のたびにpushするため、公開OIDのCIが成功するころには追跡先が次のOIDへ進んでいることが多い。
追跡先との一致を求めると、先端のCIが1回失敗するだけで、その前に成功したOIDも反映できなかった（2026-12-08、AWI 20261208-192840-001）。
そのため追跡先は公開OIDを含めばよく、Gitの更新は`merge --ff-only <公開OID>`で公開OIDまでに留め、それより後のcommitは作業ツリーにも配布物にも入れない。
追跡先との一致が防いでいたのは、後続の操作へ残った環境変数や古い候補での再実行で、今より古い版の配布物を作ることだった。
この害は公開ごとに配布物の元commitを`.local-plugin-marketplace/published-source.json`へ記録し、公開OIDがその真の祖先なら作り直さないことで防ぐ（`local_plugin_release.py`の`newer_release_reason`）。
作り直さなかった回はpost-applyの案内に理由を出し、終了コードは0とする。
記録のない配布物（この変更より前に作った配布物）は新旧を比べられないため、追跡先が公開OIDと一致するときだけ作り直し、追跡先が先へ進んでいれば次の検収済み公開まで残す。
古い版へ戻す害を、反映が1回遅れる害より重く見るためである。
元commitの取り方には、版の第4成分（commit数）を比べる案もあったが、commit数の大小は祖先関係を表さないため、記録する方式を選んだ。
chezmoiの設定とrulesは今どおり作業ツリーからコピーするため、このときはrulesと設定がHEAD、pluginが公開OIDの版になる（素の実行の見送りと同じずれ）。
`atk serve`は作業ツリーのコードで動くため、起動時のコミットが公開OIDの子孫で作業ツリーのHEADと一致するときは、版の確認で「公開OIDを含む」として一致と同じに扱う。
公開OIDそのもので起動した場合は、その後にHEADが変わっても一致と扱う。
公開OIDと異なる子孫で起動し、作業ツリーのHEADがさらに進んだ場合は、公開OIDの包含とHEADとの差を別に示す。
照会全体の成功条件は維持し、HEADとの差だけで指定した公開が未反映とは判断しない。
退けた案は次の3つである。
先行時に作業ツリーを公開OIDへ戻す案は、push前の統合を失うか退避が要る。
配布物を一時的なworktreeから作る案は、全ファイルのcheckoutとworktreeの登録が要る。
`git archive`のtarが持つmodeをそのまま使う案では、modeが`tar.umask`に依存し、同じ内容でも`release_id`がずれうる。
再現と検証の手順は`pytools/_internal/codex_plugin_manifests_test.py`の`test_published_release_is_never_rewritten`にある。

## Codexのlocal plugin導入

dotfilesの`post_apply`によるローカルagent-toolkit導入は、Codex CLIを準備した後に`.local-plugin-marketplace/`内へ`agent-toolkit-codex/`を生成し、マーケットプレイス登録とplugin導入をCodex公式CLIへ委譲する。
`agent-toolkit-codex/`の生成に失敗した場合は、post-applyのstep失敗として永続logへ記録し、全体を非0で終了する。
明示的に無効なpluginは導入状態とcacheを保持し、バージョンの更新も保留する。
明示的な再有効化後に通常の更新を再開する（[Codexガイド](../guide/codex-guide.md#プラグイン更新の反映)）。
実際の追加・更新後に共有daemonが稼働中なら、手動の再起動を案内する。
通常の公式CLIにはdotfilesの復旧処理が介在しないため、Linuxの適用前を含め、自動停止・再起動はしない。

Codex 0.173.0の`plugin/list`は、作業場所から同名の配布元も発見し、別のバージョンのキャッシュに入れ替えることがある。
作業ツリーの開発用IDを分離し、旧投影に正規IDのcacheを更新させない。
単体インストーラー（agent-basicsだけを導入する）はGitHubの正規配布で開発用marketplaceを取得しない。
移行するのは、既定のユーザー設定に `https://github.com/ak110/dotfiles.git` を取得範囲・参照の指定なしで登録した正規のGitマーケットプレイスだけである。
Codex APIでユーザー設定層のリビジョンを照合し、`marketplaces.ak110-dotfiles.sparse_paths` だけを書き換える。
通常更新のローカル登録、別のGit配布元、独自の参照や取得範囲は変更しない。
単体インストーラーは明示的に無効にしたプラグインを再有効化しない。
Codex 0.173.0のマーケットプレイス更新は無効なプラグインのcacheも入れ替えるため、既存のキャッシュを複製し、同じパスへ不足分を戻す。

### Codexプラグインの更新順序

1. 通常整理で、削除できる過去のバージョンのキャッシュを回収する。
2. 既に有効なローカルプラグインに未配置の新版を加えるときは、別の空の`CODEX_HOME`へ公式CLIでローカルのmarketplaceを登録し、`plugin add`を実行する。
   設定や認証情報は複製しない。
   旧版を移動すると、更新中にそのパスを使う会話から起動ファイルが見えなくなる。
   旧版を複製して残しても、同じ場所でCLIを実行すると旧版が削除される。
3. 隔離先の新版の実体を検査し、版のディレクトリを稼働中のキャッシュへ名前の変更で配置する。
   初回の有効化、キャッシュの欠落、目標版が既にある場合は、下記の退避・復元を伴う従来の直接導入を使う。
4. 名前順で目標バージョンより優先される更新前のキャッシュを回収する。
   通常整理で残ったキャッシュも対象になり、使用中などで回収できないキャッシュが残れば次の確認へ進まず延期する。
5. `codex plugin list --json`で目標バージョンが導入されて有効になったことを確かめる。

### Codexプラグインの退避と復元

直接導入での退避と復元は、`plugin add`が古いバージョンを削除しても元のパスへ戻すための処理であり、更新終了時まで古いバージョンをすべて残す保証ではない。
退避先とcacheが同じボリュームにある通常の構成では、退避と復元はversionごとの名前の変更で済み、旧versionの数とファイル数に比例する複製・削除を伴わない。
`plugins`や`plugins/cache`が別ボリュームへのリンク・マウント・junctionの配下にある構成も許容し、名前の変更が失敗したversionは複製で退避・復元する。
複製で戻す場合は元のパスの隣（`<version>~restoring`）で複製を仕上げてから名前の変更で元のパスへ置き、その後に退避を削除するため、途中で失敗しても不完全なキャッシュを元のパスに残さない。
目標versionと、Windowsで使用中のファイルを含むなどの理由で移動できないversionは元の場所に残して複製し、元の実体はCLIの処理に任せる。
使用中で移動できないversionには退避先へ`<version>~copied`の印を置く。
Windowsでは使用中のファイルとそれを含むディレクトリを削除できないため、CLIの削除は元のパスにそれらを残して途中で止まる。
印のあるversionの復元は元のパスを置き換えず、元のパスにないファイルとディレクトリだけを退避した内容から補う。
各ファイルは隣（`<name>~restoring`）で複製を仕上げてから名前の変更で置くため、途中で止まっても欠けたファイルを元の名前で残さない。
2026年11月19日のsthenoでは、agent-toolkit 2.272.0がファイル0件のディレクトリとして元のパスに残っていた。
ディレクトリの更新時刻が2.272.2の導入と同じ07:13であり、補完のない復元が残したキャッシュと推定する。
移動先と同じversionが元のパスに再作成されていた場合（`atk-hook`の復旧など）は、再作成された実体を残して退避した側を削除する。
`plugin add`の失敗後の巻き戻しは元のパスの内容を退避した内容で置き換える（`~copied`の印のあるversionは置き換えずに補う）。
元のパスの削除が途中で失敗した場合に備えて、削除の前に退避先へ`<version>~replace`の印を置き、置き換えを終えてから消す。
印の残るversionは、次回の実行も途中まで消えた元のパスより退避した内容を優先して置き換える。
キャッシュを元のパスへ戻した直後の中断で退避のない印だけが残った場合や、`~restoring`の複製が残った場合は、次回の実行がそれらを消す。
`~`を含む名前はキャッシュとして退避しない。
強制終了などで復元前に中断した場合は退避先が残り、次回の更新処理が`plugin add`の判定より前に同じ規則で戻す。
Codex 0.163.0では、App Serverの`plugin/list` RPCもlocal marketplaceの新versionを自動導入し、更新関数の外で全旧cacheを削除する。
隔離対照では、新versionに対するCLIの`plugin add`も旧cacheを削除し、同versionのRPC、CLIの`plugin list --json`、daemon照会と`codex exec`は旧cacheを保持した。
この上流のcache寿命不整合は[openai/codex#31383](https://github.com/openai/codex/issues/31383)で0.142.5から0.162.0までの複数のバージョンとOSから報告され、live hookの再読み込みも[openai/codex#36605](https://github.com/openai/codex/issues/36605)などで未解決である。
dotfiles向けの生成済みhook定義は、バージョン別のキャッシュの外へ先に配置する`atk-hook`を使う。
`PLUGIN_ROOT`が指すバージョン別のCodexキャッシュが欠落した場合、同じバージョンのClaude Codeプラグインキャッシュを検証して元のCodex pathへ原子的に復旧する。
同じバージョンがない場合はClaude Codeに導入済みのプラグインからhookだけを起動し、編集途中の作業ツリーは使わない。
共有配布物のhook定義は、dotfilesとClaude Code cacheを前提にできないため`${PLUGIN_ROOT}`から起動する可搬契約を維持する。
`plugin add`が失敗した場合は退避した全versionを更新前の状態へ戻す。
目標versionはCLIが作成した内容を維持し、復元対象から外す。
agent-toolkitでは名前順の回収を延期する場合でも、旧配置のskillリンクを除去する。
`plugin add`後に失敗してもCodexの管理状態を自前で書き戻さない。
Codex側では外部pluginを導入せず、不要な`compact-plus@compact-plus`が導入済みの場合だけ`codex plugin remove`で除去する。
除去成功時にdaemonが稼働していれば再起動案内を追加し、一覧取得または除去に失敗した場合はローカルplugin処理を継続する。
Codex側の外部marketplace登録、外部plugin導入、取得元検証は対応先がないため撤去する。
Claude Code側も不要な外部`compact-plus@compact-plus`を除去する。
圧縮後のユーザー発話の復元はagent-toolkit自身のhookが担う。
post-apply案内とWindowsのjunction除去処理は維持する。
cache version管理表、POSIXの原本接続、Windowsの原本接続とファイル同期は設けない。

### Codexの通常整理

導入時刻が新しい3件、現在導入されているバージョン、目標バージョンは削除候補から外す。
導入時刻は各バージョンの`.codex-plugin/plugin.json`のmtimeで比べ、取得できないときはバージョンのディレクトリのmtimeを使う。
候補選定はClaude Codeの古いバージョン整理（`prune_claude_plugin_cache.py`）と同じ`plugin_cache_versions.py`を使うが、経過日数では判定しない。

- 稼働中のCodexが起動時のバージョンを使い続けるため、候補の後継バージョンが、更新ループを除く最も早いCodexの起動と同時かそれ以降に導入された場合は残す。
  稼働中のCodexの起動時刻を取得できない場合や、そのキャッシュを直接参照するプロセスがある場合も削除しない。
- 削除はversionを`<version>~removing`へ名前の変更で切り離してから行う。
  Windowsで使用中のファイルを含むため移動できないversionは残し、不完全なキャッシュを元のパスに作らない。
  切り離した後の削除が途中で止まった場合は、次回の実行が`~removing`を削除する。
- 明示的に無効なpluginは削除しない。

保存済みセッションが指す古いバージョンのパスは、通常整理で削除される場合がある。
古いバージョンの会話を再開したときのhookは`atk-hook`の復旧が扱うが、会話の履歴が指す古いバージョンのskillなどの絶対パスまで保持する保証はない。

シンボリックリンク方式は代替案として却下する。
Codexはroot直下のAgent Plugins用`plugin.json`を優先し、同形式のplugin hookは読み込まない。
また、相対シンボリックリンクを含むCodex専用wrapperを公式CLIで導入すると、snapshotには`.codex-plugin`だけが残り、リンク先のhook・skill・実行資源が含まれない。
そのため、`agent-toolkit-codex/`は全資源を通常ファイルとして生成し、公式CLIへスナップショットとバージョン別のキャッシュの管理を委ねる。
再検証は`pytools/_internal/codex_plugin_manifests_proxy_test.py`の`test_codex_registers_all_agent_toolkit_hooks_independent_of_project_trust`を実行する。
この試験はWindowsのCIが固定版のCodex CLIを導入した後の工程（`scripts/ci_codex_integration.ps1`）で毎回実行される。
このテストは、隔離した2つの`CODEX_HOME`での登録集合を確かめる。

## plugin実体の回収と稼働中の参照

更新・回収・修復でplugin実体を削除または置換する処理は、利用側が保持する絶対パスを有効なまま保つ。
稼働中のhook・skill・MCPは起動時に解決したplugin rootの絶対パスを使い続けるため、参照中に古いバージョンを削除すると実行中の処理が`[Errno 2]`などで失敗する。
保存済みセッションはプロセスとして存在しない期間も後から再開できるため、プロセス一覧は参照の終了を表さない。
agent-toolkitの通常更新では旧versionのパスを維持し、Codexの稼働状態を更新可否の判定に使わない。
実体そのものを除去する処理は、参照の終了を判定できない間、既存の実体を保持して延期する。

| 処理 | 参照の判定 | 延期後の再開 |
| --- | --- | --- |
| Codexのpost-apply更新（`install_codex_plugins.py`） | [更新順序](#codexプラグインの更新順序)に従い、通常は旧版を動かさず、直接導入のときだけ[退避したキャッシュ](#codexプラグインの退避と復元)を元のパスへ戻す | 復元に失敗した場合は導入成功と区別して報告し、退避先を残して次回の実行で戻す |
| Codexの古いバージョンの通常整理（`codex_plugin_cache.py`の`prune_retired_versions`） | [通常整理の候補選定と参照判定](#codexの通常整理)。Windowsで移動できないキャッシュも残す | 使用の終了後の`update-dotfiles`で再判定する |
| Codexの名前の順で優先される旧versionの回収（`codex_plugin_cache.py`の`retire_shadowing_versions`） | Codex 0.172.0はバージョンのディレクトリの名前を文字列の順で比べて最後に並ぶバージョンを使うため、目標より後ろに並ぶバージョンは経過日数によらず回収する（`2.326.0.9995`は`2.326.0.10035`より後ろに並ぶ）。`codex_processes.py`の`session`と`claude_plugin_references.py`の直接参照があれば使用中とみなし、導入したバージョンの信頼を登録しない | post-applyの`deferred`と延期の案内。Codexの終了後に`update-dotfiles`を再実行する |
| 単体インストーラー（`install-claude.sh --basics-only`・`install-claude.ps1 -BasicsOnly`。agent-basicsだけが対象） | post-apply更新と同じ退避先へ、更新前の全通常versionディレクトリを移動する。旧versionの回収は持たない | 同じ実行で更新と旧versionの復旧を完了する。復旧失敗時は退避先と報告先を表示して非0で終わり、次回の実行で戻す |
| Claude Codeの古いバージョンcache整理（`prune_claude_plugin_cache.py`） | 通常整理の候補選定と保持者記録（`prune_claude_plugin_cache.py`・`claude_plugin_references.py`のdocstring）。直接参照と初回に記録した保持者の稼働を判定し、参照先や保持者記録を確認できないキャッシュも残す | 参照の終了後の`update-dotfiles`で再判定する |
| Claude Codeの有効なバージョンのキャッシュ欠落の修復（`install_claude_plugins.py`） | `claude_plugin_references.py`。導入先を指すプロセスと、起動時刻を問わない稼働中のClaude Codeセッション | Claude Codeのセッションがすべて終了した後に`update-dotfiles`を再実行する |
| Codexの不要pluginの除去（`install_codex_plugins.py`の`_remove_unused_plugins`） | `codex_processes.py`の役割分類。`session`だけを数え、管理daemonとその補助実行体・更新ループは数えない | 対象を利用するCodexが終了した後に`update-dotfiles`を再実行する |

延期した処理専用の自動再試行は行わない。
Herdr（端末の多重化ツール。post-applyの`pytools/_internal/setup_herdr_cli.py`が導入・更新する）の自己更新がHerdrのセッション内で拒否された場合は、そのセッションから離脱し、Herdr外の端末で`herdr update`を実行する。
稼働中のHerdrサーバー（全セッションを保持する常駐プロセス）の再起動を要するため更新されなかった場合は、全セッションを安全に終了してから同じ`herdr update`を実行する。

Claude Code 2.1.303の`claude plugin uninstall`とmarketplaceの削除は、plugin cacheの実体を孤立の標識（`.orphaned_at`）付きで残す。
他のscopeが残らないpluginでは永続データ領域（`plugins/data/<id>/`）を削除する（いずれも隔離した設定ディレクトリでの観測）。
`install_claude_plugins.py`のdeprecated pluginの除去は、実体を削除せず、データ領域も`--keep-data`で残すため、稼働中のセッションが使う実体を削除する処理に当たらず、延期を設けない。
通常の環境では稼働中のセッションのhook・MCPはデータ領域を参照しないため、この修復は参照の終了を待つ延期の対象にしない。
旧versionの保持は、ユーザーがdaemonを再起動する時期と独立している。
通常の新版追加では公式CLIを隔離し、旧版の退避も復元も要らない。
直接導入では旧versionを移動して退避する。
使用中で移動できないキャッシュには複製を使う。
複製する方式でも、CLIが`plugin add`で旧versionを削除してから復元の複製を終えるまで元のパスから実体へ到達できない。
その区間は旧versionの総量に比例して伸びる。
移動で復元できるキャッシュでは、ファイルの複製に要する時間がこの区間に加わらない。
新しいバージョンへhookを付け替える案は、既存バージョンのskill・MCP・遅延importを守れないため採らない。
プロセス終了まで更新を延期する案は、後から再開できる保存済みセッションを判定できず、Codexを常用する環境で更新が完了しないため採らない。
`codex resume`で再開したプロセスの起動時刻は、元の会話が使っていたバージョンを示さない。
通常整理では起動時刻だけで判断せず、直近に導入したバージョンと直接参照も保護する。
