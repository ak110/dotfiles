# 運用機能: dotfilesの更新と導入モード

## `update-dotfiles`のuv自己更新と実行環境

手動起動した`update-dotfiles`は公式インストーラーで導入したuvの自己更新を起動時に試行する。
uvの自己更新・管理Python・pytools再導入の明細は、工程別のログに残す。
Linuxでは`$XDG_STATE_HOME/agent-toolkit`（既定は`~/.local/state/agent-toolkit`）、Windowsでは`%LOCALAPPDATA%\agent-toolkit`に置く。
`uv-<工程>.log`に直近の成功時の明細を残し、非ゼロ終了の明細は`uv-<工程>-failed.log`に分ける。
端末には変更と警告、失敗時の原因と保存先を表示し、保存できない場合は明細を標準エラーへ戻す。
更新本体の依存準備でuvが表示する導入件数は、同じディレクトリの`uv-更新本体の依存準備.log`に残す。
WindowsでMCPなどが`uvx`を使用中の場合、実行ファイルを置換できずに自己更新が失敗することがある。
この場合も`update-dotfiles`はインストール済みのuvで更新を続行し、処理の最後に失敗と次回の再試行を案内する。
`atk wi process-loop`からの起動では、常駐中の`uvx`による実行ファイル競合を避けるため自己更新を省略し、
次回の手動起動まで延期する。
補助的なuv自己更新でdotfiles更新を止めないためである。

`update-dotfiles`の各工程は`MISE_AUTO_INSTALL=0`を与えたサブプロセスとして実行する。
実行ファイル名で起動したコマンドがmiseのshimへ解決されると、
呼び出したコマンドと無関係なツールの自動導入が実行され、その失敗が更新処理全体を止めるためである。
ツール自体はpost-apply工程で`mise install`を明示的に実行して導入するため、`MISE_AUTO_INSTALL=0`の影響を受けない。

## `update-dotfiles`のgit pull工程と退避の回収

`update-dotfiles`のgit pull工程には待ち時間の上限を設ける。
環境変数を設定しない場合は600秒とし、環境変数`UPDATE_DOTFILES_GIT_TIMEOUT_SEC`へ秒数を与えて調整する。
`0`を与えると上限を無効化する。
GitHub向けSSHのupload-pack通信が応答しない環境で、更新処理が無期限に滞留するためである。
上限を超えた場合は、git pull工程から起動した子孫プロセスを終了させる。
そのうえで、工程名と処理が未完了であることを標準エラーへ出力し、終了コード1で終わる。
子孫を終了させるのは、`git`と`ssh`が出力のハンドルを保持したまま停止すると、直接の子を終了させるだけでは待機が終わらないためである。
本体とプラグインのpullは、取得中に接続が切断されるなど一時的な通信失敗が起きた場合だけ、5秒、10秒、20秒と間隔を空けて最大3回再試行する。
HEADが変わらずrebaseが進行していないことを確かめ、初回の実行と再試行で待ち時間の上限を共有する。
認証エラー、rebaseの競合、待機上限による時間切れでは、再試行しない。
再試行の回数と失敗の要点は画面と永続ログに表示する。

`chezmoi apply`には後処理を含め、1回につき740秒の上限を設ける。
時間切れではない失敗では、5秒待って適用を1回再試行する。
agents_serverのウォームアップとdotfilesプラグインの後処理でuvの依存取得が一時的な通信失敗になった場合は、適用全体をやり直す前に、失敗したコマンドを最大2回再試行する。
プラグインの反映は全体で300秒、コマンドごとに180秒を上限とし、再試行で上限を延長しない。
Linuxのtmuxプラグインのclone・fetch・pullは1回60秒で打ち切り、失敗時は警告を出して後処理を続ける。

既に警告で続行するmiseの導入・更新、Claude・Antigravity・OpenCode・HerdrのCLI更新、claude-statuslineとlibarchiveの取得、外部プラグインの更新、pytoolsの再導入には、通信失敗による再試行を追加しない。

Windowsのlibarchiveの導入で依存パッケージの取得が途中で止まった場合は、再び`update-dotfiles`を実行する。
自動配置先は`%USERPROFILE%\.local\lib\libarchive`（`libarchive_resolver.INSTALL_DIR`）で、別途指定した`LIBARCHIVE`の場所ではない。
先に照合・展開したパッケージはここに`.download-<64桁の16進数>`として残る。
最新の公式DBのSHA256と内容が一致するものだけを使う。
対象外になったファイルは次の取得前に、残りは全パッケージの展開後に削除する。
更新が動いていない時にこの一時ファイルを手動で削除しても、必要なら再取得する。

`update-dotfiles`が「復元は成功しましたが退避の回収は未完了です」と表示した場合は、作業内容とindexが復元済みであることを保存refの内容と比べて確かめる。
確かめられたら、その実行が表示した完全なrefだけを`atk worktree-stash drop <ref>`で回収し、`update-dotfiles`を再実行する。
復元を確認できない場合はrefを保持して原因を調べる。

## dotfilesプラグインの適用と更新

dotfiles本体の`plugins/<プラグイン名>/`へ拡張を置く。
`plugins/`は本体のGit追跡対象から外れ、各プラグインは独立したGitリポジトリとしても管理できる。

`chezmoi apply`の本体後処理が完了した後、プラグインをディレクトリ名順に適用する。
各プラグインでは`.chezmoi-source/`があればchezmoiで強制適用し、続いて`post_apply.py`があればuvで実行する。
後処理の作業ディレクトリは各プラグインのルートとし、chezmoiの永続状態もプラグインごとに分離する。
本体と配布先が重なる場合は警告を表示し、プラグインの内容で上書きする。
`plugins/`がない場合と空の場合は変更なしで終了する。

プラグインのapplyに失敗した場合は、そのプラグインの`post_apply.py`を省略する。
他のプラグインの適用は続け、applyと後処理の失敗を集約して更新結果へ返す。
失敗したプラグインの配布物・スクリプトとコマンド出力を確認し、原因を解消して`update-dotfiles`を再実行する。
`update-dotfiles`は本体のpull後、chezmoiの初期化・適用前に、Git管理されたプラグインを名前順で取得（fetch）し、上流のcommitを自動退避なしのrebaseで取り込む。
取り込むcommitがなければ作業ツリーに触れない。
未commitの変更があれば取り込まずにその段を失敗とし、他の編集者の変更を退避・復元しない（全体設定の`rebase.autoStash=true`の退避は、復元の競合で他の編集者の変更を退避に残しうるため）。
Git管理されていないプラグインはそのまま適用する。
pullの失敗と時間切れでは、プラグイン名と出力を更新ログへ残す。
取得済みの内容のまま他の更新と適用を続け、最後に終了コード1を返す。
ただし、Gitの子孫プロセスを回収できず操作が残った場合は、適用へ進まず更新を中止する。
待ち時間の上限は本体と同じ`UPDATE_DOTFILES_GIT_TIMEOUT_SEC`を使う。

## 導入モードと不要ツール・キャッシュの整理

`agent_toolkit._common.dotfiles_mode`が、初回導入前の素のPythonからも使える設定取得機能を提供する。
保存先は`storage_locations`で解決し、platformdirsを読めないときは同モジュールが同じ規則を標準ライブラリだけで適用する。
`install.sh --mode`・`install.ps1 -Mode`・`update-dotfiles --mode`・`dotfiles-post-apply --mode`は指定値を保存し、`AGENT_TOOLKIT_CONFIG_DOTFILES_MODE`で後続のテンプレートと後処理へ渡す。
引数を省略した実行は環境変数、保存値、既定値の順に解決する。
`atk config get dotfiles_mode`と`atk config set dotfiles_mode <mode>`は共有依存環境の準備前にも使える。

配布用mise設定は`config.toml.tmpl`がモードに応じて生成する。
`make update-mise-locks`は`update_global_mise.py`でfullの設定を一時展開し、配布用lockとテンプレート内のdotnetのバージョンを更新する。
実行ホストの保存済みモードは変更しない。

`post_apply._StepSpec.full_only`の工程はminimalで実行しない。
対象には各AI CLI・プラグイン・MCP準備・statuslineと、AI設定・リンクの同期が含まれる。
mise・シェル基本ツール・tmux・pytools・dotfilesプラグインの反映は維持する。
minimalのmise操作はホームを実行位置とし、作業ツリーの開発ツールとglobal nodeの追加を省く。

`update-dotfiles`の本体が中断せずに終えた後は、full・minimalとも不要ツールと取得キャッシュを整理する。
`--prune`は互換入力として受理し、指定の有無で整理結果を変えない。
更新ランチャーが渡す`dotfiles-post-apply --prune-only-if-minimal`も互換名として残し、モードによらず更新と共通のロックを取得して整理する。
単独の`dotfiles-post-apply`も通常工程の後に同じ整理をする。
続行した失敗だけで終えた場合（終了コード1）も整理へ進み、本体の終了コードは変えない。
Windowsで管理Pythonの共通参照先（`cpython-3.15-`ジャンクション）または導入予定パッチが使用中の場合は更新を延期し、延期だけで終了コードを1にしない。
別の旧パッチ版ディレクトリを直接使う常駐（`atk serve`の遠隔補助など）は新パッチの並置導入に影響しないため延期対象に含めない。
延期時の出力と、3回以上続いたときの更新本体終了時の標準エラーおよび`sync-report.json`の`warnings`には、回数と再試行の手順に加えて使用中プロセスの種類とPIDを示す（コマンドライン全体は出さない）。
使用が終わってから`update-dotfiles`を再実行し、最新版の導入か導入済みの確認が済むと警告は消える。
本体は中断しなかった場合だけランチャーが渡したパスへ印を作成し、整理したpost-applyが印を回収する。
Claude CodeとCodexの設定・会話履歴は削除対象に含めない。
対象は現行のmise定義とモードから求める。
fullでは他プロジェクトの設定と稼働プロセスが使うバージョンを`mise prune`の判定で保持し、固定一覧による全バージョンの削除は行わない。
minimalでは従来の対象外ランタイム・SDK・AI関連と作業ツリーのツールを、使用中保護を確認して除去する。
取得キャッシュは毎回`uv cache prune`で参照されない項目だけを消し、使っている項目を残す。
全消去（`uv cache clean`）は、整理の間ずっと他のuvの操作をロックで待たせるため行わない。
miseはcache prune、導入済みのnpmはcache verify、pnpmはstore pruneを使う。
Cargoは標準のグローバルキャッシュ自動回収に委ね、通常更新での回収を保証しない。
uvの整理では再取得が増え、オフラインで再利用できる範囲が減る場合がある。
rustup・cargo・`.dotnet`は設定とユーザー導入物を残し、ランタイムとキャッシュの子ディレクトリを整理する。

uv・mise・npm・pnpmの整理は独立プロセスで行う。
更新とprocess-loopはその終了を待たない。

1. 更新側が更新ロックを解放してから整理を起動する。
   二重起動は整理専用のロックで防ぐ。
2. 独立プロセスは更新ロックの取得を待たない。
   取れなければ整理を保留する。
3. 更新ロックを取れたらuvを先に整理する。
   時間予算が残っていればmise・npm・pnpmも整理し、残っていなければ次回へ持ち越す。
   整理中だけ更新ロックを保持し、更新側の導入・取得とは重ねない。

対象なし・保留・失敗・完了の結果は時刻と診断とともに永続ログへ残し、状態領域の`uv-cache-maintenance.json`と`tools-cache-maintenance.json`に分けて記録する。

Codexの管理daemonは公開CLIで停止し、通常セッションや対象実体を使うプロセスがあれば削除を開始せず、理由と再実行方法を返す。

キャッシュ整理の独立プロセスは、`pytools/_internal/prune_installation.py`の`maintain_caches()`を実行し、MCPの依存環境を準備しない。
MCPの依存環境の事前構築は別工程である。
fullモードの`pytools/post_apply.py`は、Claude CodeとCodexのプラグイン導入後に「agents_serverのuv環境ウォームアップ」を実行する。
この工程を実装する`pytools/_internal/warmup_agents_server.py`が実際の参照先から起動対象を選ぶ。
更新ログでは、共有受付の起動・公開、共有依存環境の登録と回収、振り返りの回収、一時領域の回収予約の所要を分けて記録する。
定期の掃引か空き不足時の掃引が必要なら、更新処理が既存の自動掃引を別プロセスで起動する。
別プロセスでの走査が終わるのを待たずに、更新処理は後続へ進む。

ロックの待ち時間と中断は操作ごとに異なる。

- 整理中に開始した更新は、更新ロックの待ち上限まで整理の終了を待つ。
- `uv cache prune`は通常キャッシュの使用中ならロックを30秒まで待つ。
  整理で他のuvの操作も待たせるため、使用中のキャッシュへ整理を割り込ませない。
  独立プロセスはpruneを最長600秒で打ち切る。
- prune中に通常キャッシュを使うuv（MCPの依存環境のsyncなど）は、pruneのロックの解放を待つ。
  uvの既定の上限は300秒である。
- pruneが300秒を超えると、整理中に更新の外から始めたuvの操作がロック待ちで失敗する場合がある。
- 更新ランチャーは、`UV_LOCK_TIMEOUT`が未指定なら、更新本体を起動するuvへ900秒の待機上限を渡す。
  pruneは最長600秒かかり、uvの既定の300秒では上限に達する場合があるためである。
  管理Pythonの解決はキャッシュを使わないため、このロックを待たない。
- 管理Pythonの準備と更新本体の起動は、待機前に段名と中断方法を表示する。
  Ctrl+Cは今回の更新だけを中断し、前回の整理が持つロックは解放しない。

管理導入したMCP・hook・`atk`は、利用可能な場合は`~/.local/bin/atk-launcher`（Windowsは`atk-launcher.exe`）を使う。
ランチャーはuvを起動し、配布rootの`scripts/launch.py`へ引数を渡す。
Pythonの共有依存環境とホストごとのhook判定は、従来どおりPython側が扱う。
`update-dotfiles`はプラグインのローカル配布物を生成する前に、更新先の`rust/atk-launcher`のGitツリーに対応するCI成果物を導入する。
developに追従する場合は、同じツリーのリリース済み配布物がなければdevelop用のプレリリースを取得する。
このプレリリースはmasterの正式配布やリポジトリ全体の最新リリースを置き換えない。
未公開、通信失敗、クレートの未確定な変更などで導入できない場合、通常更新はCargoを起動せず、導入済みの実行ファイルか従来のuv経路で後続工程を続ける。
開発中のビルドはクレートのディレクトリから明示的に`cargo build --locked`を使う。
バイナリを利用できない直接導入やClaude Codeクラウドでは、uvから起動できる設定を残す。

外側のuvは、通常キャッシュとロックを分ける。
`uv run`は終了までキャッシュのロックを保持するため、常駐MCPが通常キャッシュを使うとpruneがロックを取れない。
表で「ユーザーキャッシュ」と呼ぶ基点は、Linuxでは`$XDG_CACHE_HOME`（既定は`~/.cache`）、Windowsでは`%LOCALAPPDATA%`である。
Agent Plugins v1は、Claude Code・Codex固有の定義とは別に`mcp.json`を使うプラグインの共通形式である。

| 起動経路 | Linux | Windows |
| --- | --- | --- |
| ネイティブランチャー、未導入時の`atk` | ユーザーキャッシュの`agent-toolkit/launch-uv-cache` | ユーザーキャッシュの`agent-toolkit/Cache/launch-uv-cache` |
| 旧式のCodex hookの互換入口（`atk-hook`） | ユーザーキャッシュの`agent-toolkit/atk-hook-uv-cache` | ユーザーキャッシュの`agent-toolkit/atk-hook-uv-cache` |
| Claude Code・Codexの直接導入用MCPと、Agent PluginsのMCP | `--no-cache` | `--no-cache` |

`.mcp.json`はClaude Codeの設定であり、ホストで共有するMCP定義の原本でもある。
Codexは共有対象の起動設定をCodex用に組み直した`.mcp.codex.json`、Agent Pluginsは同じ原本から生成した`mcp.json`を読む。
`update-dotfiles`でランチャーを利用できる場合は、Claude CodeとCodexのMCP定義にその絶対パスを書き込む。
開発時の生成物にはユーザーごとの絶対パスを書き込まない。
`--no-cache`は起動ごとに一時キャッシュを作って捨てるため、通常キャッシュのロックを保持しない。
通常の起動には専用キャッシュを使い、起動のたびに一時キャッシュを作り直す費用を避ける。
Codexは配布内容を照合するため、起動で増えるキャッシュを配布rootに置くとフックが変更済みになる。
`agent-toolkit/hooks/hooks.codex.json`のコマンドをPOSIXで直接起動する場合も、ユーザーキャッシュの`agent-toolkit/launch-uv-cache`を使う。
専用キャッシュにはPythonの探索結果程度しか入らず、整理の対象にしない。
agents_serverが配布rootを複製するときは、従来の起動部分が配布root内に作った`.launch-uv-cache`を引き続き除外する。
共有依存環境の内側syncは通常キャッシュを使う。
起動中のプロセスは起動時の設定を使うため、活動中セッションを停止せず、再接続後の通常更新で古いバージョンの配布物を回収する。

Linuxの更新時に管理一時資源を回収する際、パス長の上限で安全に扱えない対象は保持し、確認できる別の対象の回収は続ける。
対話更新で行った回収の対象と保持理由は、直近1回の更新ログを表示する`update-dotfiles logs`で確認できる。
定期または空き不足を契機とする別プロセスの掃引結果は、Linuxでは既定で`~/.local/state/agent-toolkit/managed-temp/.sweep/last-auto-sweep.log`に保存する。
`XDG_STATE_HOME`が絶対パスなら`~/.local/state`の代わりにその値を使う。
`AGENT_TOOLKIT_STORAGE_ROOT`で保存先を分けている場合は、その配下の`state/agent-toolkit/managed-temp/.sweep/last-auto-sweep.log`を確認する。
診断がない掃引では、前回保存したログを残す。
パス長の上限だけを理由に管理者権限や手動での再実行は求めない。
どちらのログでも、ファイル名に含まれるUTF-8で表せないバイトをエスケープして保存する。

更新中のpost-applyは、失敗と手動操作が必要な案内を端末に表示し、工程名・所要時間・成功時の集計は永続ログに残す。
次の更新では、完了と自動再試行の明細は永続ログに残し、uvキャッシュのロック待ちは1行で案内する。
Linuxでは競合時に確認できた保持者のPIDとプロセス名も永続ログに残す。
失敗は次の操作と永続ログのパスとともに更新の失敗（終了コード1）として表示し、process-loopの失敗通知へ届ける。
表示は失敗した回の次の更新になり、独立プロセスが整理を完了するか対象なしを記録するまで続く。
保留は整理を試していないため失敗の記録を残し、失敗の表示には最後の保留時刻を添え、その診断は永続ログに残す。
`atk config set dotfiles_mode minimal`による設定保存だけでは削除せず、次の`update-dotfiles`の本体が中断せずに終えた後（続行した失敗だけの終了を含む）に整理する。
