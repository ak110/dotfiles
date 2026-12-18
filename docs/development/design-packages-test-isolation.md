# テストの実行環境の隔離の設計記録

[設計記録の索引](design.md)

## テストの実行環境の隔離

pytest-asyncioのfixtureとtestの既定loop scopeはfunctionとし、テストごとの非同期処理の寿命を一致させる。
ブラウザーテストは共有ブラウザーの寿命に合わせてsession scopeを明示する。
session scopeを全テストへ適用する案は、先行テストの遅延処理が後続テストの登録簿へ書く問題を残すため採用しない。

laneの統合検証とすべてのpytest起動は、pyfltrのホスト共有実行APIへ接続する。
pytestのbasetempは実行単位で分離し、controllerとworkerの終了後に正常・失敗・中断のどの場合も回収する。
xdist 3.8の失敗上限では、controllerの停止理由を`_testing/xdist_stop.py`がworkerの`session.shouldstop`へ渡す。
通常完了のキュー排出と早期停止を区別し、lookahead待機中の停止でも未開始のテストを実行しない。
上流[pytest-xdist #1395](https://github.com/pytest-dev/pytest-xdist/pull/1395)と同じ境界へ限定し、強制終了や実行中のテストの中断は行わない。
修正を含む安定リリースへ更新し、`xdist_stop_test.py`の早期停止・正常完了と実行枠の回収を確認した時点で局所適応を撤去する。
2026年11月に、テストの区切りで譲る処理と参加券・完了印・譲渡予算を撤去した。
先に終了したworkerやidle fork-serverの扱い、同じプロセスのMCP呼び出しで、譲渡の状態と実処理の到達が一致せず停止した記録がある。
全寿命の排他へ戻すことで、別の検証との重なりを防ぐ目的を保ち、区切りの停止と再開だけの状態を減らす。
pytestが最外側で実行枠を取得した場合は、controllerが開始からworker・子孫の回収まで`execution_slot.hold`を保持する。
入れ子の実行とworkerは祖先の所有を継承する。
ただし、少数の試験の実行は、共有枠ではなく少数の試験専用の枠（`agent_toolkit._common.short_pytest`、ホスト全体で1つ）を取り、xdistのworkerを使わない。
少数の試験の実行とは、試験ファイルかnode IDだけを5件以下指定し、所要の記録の合計が30秒以下で、既定のマーカー選択のまま分割しない最外側のpytestである。
網羅検査の重いシナリオを選ぶ環境変数（`AGENT_TOOLKIT_*_INTERLEAVINGS`）を付けた実行は少数としない。
網羅検査は変数がないとskipするため所要の記録が短く、変数付きの実行が専用の枠を数十分占有した（2026年12月8日、lane-03のGit同期の網羅検査）。
判定と枠の取得は`pytest_cmdline_main`（xdistがworker数を決める前）と`pytest_configure`で行い、`atk run-command`も引数から同じ判定をして外側で同じ枠を取る。
`atk run-command`の引数の判定は、設定やプラグインを差し替える指定（`-p <module>`、`-c`、`-o`など）を長い実行に回すが、プラグインを外すだけの`-p no:<plugin>`は対象に数える。
上限を担うプラグイン（共通pytestプラグインと`dotfiles-`の補助、xdist、専用の枠を止まった試験が持ち続けないよう打ち切るpytest-timeout）を外す指定は長い実行に回す。
`-p no:cacheprovider`付きの受付試験が専用の枠を使わずに待った（2026年12月7日、lane-04の返却）ためである。
`atk run-command`が専用の枠で起動した子のpytestは、その枠を継承するため、渡された印の環境変数（`AGENT_TOOLKIT_SHORT_PYTEST_LAUNCH`）を読んで判定によらずworkerを使わない。
子は印を読んだ時点で環境から消し、試験が起動する入れ子のpytestへは引き継がない（試験が明示した並列を保つ）。
1件の試験の実行が統合時検証などの長い検証の終わりを数分待っていた（2026年12月7日、lane-11のセッション記録）ため、短い実行を長い検証の待ちから分ける。
上限1とworker 0で最大CPUを1つに固定するため、共有枠がCPUの飽和を防ぐ目的は保つ。
枠は新しいロックを作らず、pyfltrの`execution_slot.hold`へ別の保存先（既定の保存先の下の`short-pytest`）を渡して使う。
祖先が共有枠か専用の枠を持つ実行は、同じ枠を継承して新たに取らない（祖先と別の枠を待つと、祖先の枠の解放を待つ実行と互いに待ち合うため）。
pyfltrの短い検証用の枠の予約（`--slot-short`と`PYFLTR_RESERVE_SHORT_SLOT`）を使う案は、通常の検証の同時実行を2から1へ減らし、公開済みのpyfltrにないため採らない。
各worktreeへ別キャッシュを割り当てて枠を分ける案と、dotfiles側で独自のロックや待機管理表を持つ案は、ホスト共有資源の保護を失うか所有管理を二重にするため採らない。
終了時に回収する子孫からは、同じプロセスのmultiprocessingのresource_trackerを除く。
trackerはpytestの終了で自ら終わり、先に停止すると終了時の資源解放がtrackerを再起動し、未解放の資源を報告する警告を出力するためである。
資源所有クラスはコンテキストマネージャーで獲得直後から解放を保証し、再入可能なcloseと起動途中の所有移譲を扱う。
呼び出し元へ手動closeを分散する案は、例外が発生した場合と複数の後始末が失敗した場合に資源が残るため採用しない。
明示basetempとJUnit・traceなどの保存証拠、serveとwatcherはそれぞれの所有主体が必要な寿命まで保持する。

テストを開発機だけにある状態から切り離す隔離は、`agent-toolkit/agent_toolkit/_testing/isolation.py`の1箇所に定義する。
対象の次元は、ホームと設定ディレクトリ、private-notes、一時ディレクトリ、Gitのglobal・system設定、開発セッションの環境変数、PATH上の開発機専用のエージェントCLI（`codex`・`claude`・`agy`）の6つである。
開発セッションの環境変数は、名前の列挙ではなく接頭辞（`AGENT_TOOLKIT_`、`CLAUDE`、`CODEX_`、`ANTIGRAVITY_`、`HERDR_`、`UPDATE_DOTFILES_`、`DOTFILES_`）で除く。
試験へ通す変数（`AGENT_TOOLKIT_TEST_GIT`など）と認証情報の名前だけを許可一覧に置く。
定義は`agent-toolkit/agent_toolkit/_common/isolated_environment.py`にある。
名前を列挙していたときは、新しい変数が出るたびに追記が漏れ、直近1か月（2026年11月〜12月）に5件の流入を起こした。
空の環境から必要な変数だけを与える方式（手動検証の隔離コマンドが採る方式）は、pytestの本体・xdistのworker・CIのrunnerが要するホストの変数を列挙しきれないため、試験の隔離では採らない。
`update-dotfiles`が子へ渡す実行状態（`UPDATE_DOTFILES_RUN_ID`など）と`AGENT_TOOLKIT_CONFIG_`で始まる設定の上書きも接頭辞で除かれる。
Codex daemonの再起動を経てエージェントのシェルとpytestへ継承され、単独の公開操作を試すテストを更新処理配下の分岐へ入れていた。
ホームと設定ディレクトリは、試験関数ごとの差し替えに加えて、`pytest_plugin`が収集区間だけbasetemp配下へ向ける。
収集時にimportされる製品モジュールは`Path.home()`などを定数へ確定し、試験関数ごとの差し替えでは実ホームを指したまま残るためである。
セッション全体で差し替える案は、xdistのworkerが祖先から継承するpyfltrの検証枠のロック位置まで変わり、worker同士が互いの解放を待つため採用しない。
pytestは祖先ディレクトリのconftestだけを読むため、起動範囲ごとにconftestを置くと隔離の集合が範囲ごとに異なり、範囲を横断する定義を持たないまま事象ごとに次元を追加する運用になっていた。
その結果、開発機で成功しCIだけで失敗する事象が、Git設定、private-notes、PATH上のCLIと次元を変えて繰り返された。
リポジトリ直下、`agent-toolkit/`全体、`agent_toolkit/`と`skills/`の4起動範囲で同じ隔離を確認する。
リポジトリ直下の`conftest.py`（`pytools/`・`scripts/`）と`agent-toolkit/conftest.py`（`agent_toolkit/`・`skills/`）が同じ定義をautouseで適用する。
リポジトリ直下から`agent-toolkit/`配下を指定して起動すると2つのconftestが読まれるが、fixture名が同じため近い側の定義だけが適用され、二重に適用されない。
環境変数・警告状態・Codexモデル一覧・終了待機・端末幅・agents_serverの診断ログhandlerの回収の6件は`agent_toolkit/`配下、外部真正性状態の隔離は`_atk/managed_temp/`配下に限る。
診断ログhandlerの回収は、`configure_logging`の標準エラー向けhandlerが構築時の`sys.stderr`（試験中の取り込み用stream）を保持し、試験ごとに回収を書く方式では回収を持たない呼び出し元のテストが残ったため、すべてのテストで行う。
conftest.pyを置けるのはリポジトリ直下と`agent-toolkit/`直下だけとし、後者の登録名は前者にもそろえる。
`pytest_fixture_registration_invariant_test.py`が配置と登録の不変条件を確かめる。

パッケージ内の共通fixtureは自動・明示要求型とも`agent_toolkit._testing.pytest_plugin`が登録し、両`pyproject.toml`のpytest `addopts`から`-p`で読み込む。
pytest 9.1.1では、パッケージ内・親ディレクトリ・パッケージ内の順にファイルを指定するとcollectorが再生成され、conftestに結び付いたfixtureが後半で失われる（[pytest #14997](https://github.com/pytest-dev/pytest/issues/14997)、[修正 #14645](https://github.com/pytest-dev/pytest/pull/14645)）。
fixtureの種別によらず配置で結果が変わるため、明示要求型も起動時に登録する。
起動時登録はcollectorの同一性から切り離し、自動fixture本体はテストのファイル位置で従来の適用範囲を守る。
修正を含むpytestの安定リリースを採用し、自動・明示要求型ともプラグインの回避を外して同じ収集順と適用範囲・個別差し替えの契約が成立すれば、この登録方式と配置制約の回避を撤去できる。

PATHの隔離は、エージェントCLIを含むディレクトリを、CLI以外の項目へのシンボリックリンクだけを持つ一時ディレクトリへ置き換える。
ディレクトリごと外すと同じ場所の`uv`などテストが使うツールまで失われる。
子プロセスは既定で隔離を継承する。
ホストへ戻す`host_environ`と`restore_host_environment`を使ってよい範囲は`isolation.py`の`apply_development_state_isolation`の説明に従う。

隔離は試験中の標識（`AGENT_TOOLKIT_TEST_ISOLATION`）を設定し、子プロセスへも継承する。
標識があるときにagent-toolkit自身の保存先が実ユーザーの位置へ解決されると、`agent-toolkit/agent_toolkit/_common/storage_locations.py`が解決の時点で拒否する。
隔離の設定漏れを、実データへ書き込む前に試験の失敗として表すためである。
pytestが試験中に設定する`PYTEST_CURRENT_TEST`も同じ標識として扱う。
conftestが読まれないリポジトリの外の試験には隔離が掛からず、2026年12月18日に、レビュー担当がそこで書いた試験が実ユーザーの`config.json`の資格情報を上書きしたためである。
`host_environ`と`restore_host_environment`だけが許可の変数（`AGENT_TOOLKIT_ALLOW_USER_STORAGE`）を設定して拒否を外す。
手動検証の隔離コマンド（`scripts/atk_sandbox.py`）は、保存先の変数を同じ`isolated_environment.py`の定義から作る。
保存先は共通の隔離で一時ディレクトリへ向くため、試験ごとに保存先の解決関数を差し替えたり環境変数を設定し直したりする補助は持たない。
2026年12月に、同じ目的のコピー（セッション入力、利用枠、失敗記録の保存先など）と、保存先を一時ディレクトリへ向け直すだけの差し替えを消した。

設定やキューの読み取りで予約される裏の処理（private-notesの同期、掃引、利用枠の取り直し）は、製品の挙動として残し、共通の隔離が環境変数で止める。
共有設定が古いときに読み取りで裏の取得を予約するのは、`atk wi`を使わないホストへも他ホストの変更を届ける設計であり、試験の隔離の不備を製品の挙動の削除で解く必要はない。
試験ごとに止める方式では、止めていない試験で裏の処理が動き、隔離の追加を繰り返していた。
裏の処理を観測する試験だけが`allow_owned_background_sync`・`allow_automatic_sweep`・`allow_usage_refresh`で起動を許す。

markerのない試験は、実OSのプロセス走査、実インストーラーとSSHの子プロセス、ループバック以外への接続を拒否される。
プロセス走査として拒否するのは、`psutil.process_iter`・`psutil.pids`、`os.listdir`・`os.scandir`による`/proc`そのものの一覧、`ps`・`pgrep`・`pidof`・`tasklist`の子プロセスである。
`Path.iterdir`・`os.walk`・`glob`による`/proc`の一覧も同じ2関数を経由するため拒否される。
psutil自身が子孫を求めるために読む`/proc`の一覧は通す。
拒否した操作は記録し、製品が例外を捕まえて続けても試験の終了時に失敗させる。
試験が起動したプロセスの検出・回収を確かめる試験は、`own_process_tree`で走査をpytest自身とその子孫に限り、無関係なプロセスの属性を読まない。
共用ホストの無関係なプロセス（長い引数のプロセスや照会を拒否するgit）で合否が変わる事象を、試験ごとの差し替えで直してきたためである。
切り離したデーモンを探すなどホスト全体の走査や実インストーラーが契約の試験は`real_host`のmarkerを付け、通常の実行に残す。
取消・時間切れでプロセスグループやJobごと子孫を止める試験も対象である。
起点が先に回収されると孫がpytestの子孫から外れ、`own_process_tree`の走査では見えなくなり、グループが空と誤って判定されるためである。
このため`process_tree_timeout_test.py`は、試験ごとではなくファイル単位で`real_host`を付ける。
拒否は試験のプロセス内の呼び出しへの差し替えで行い、試験が起動した子プロセスの中の操作は止めない。

pytestの外の単発スクリプト（hook入力を再生する受入probeなど）は、`isolated_development_state(root)`の区間で同じ隔離を適用する。
2026年11月18日、managed-tempの状態だけを差し替えた受入probeが`rules_context.main`へSessionStartを渡し、合成会話を実運用の振り返り待ちへ登録した。
保存先を持つモジュールを個別に差し替える方法では差し替えていないモジュールが実運用の状態へ書き込むため、テストと同じ環境変数の隔離を区間の間だけ適用する。
製品側へテスト用セッションIDの除外条件を加える案は、テストの都合を製品の分岐へ持ち込むため採用しない。

pnpm 12以降の導入とバージョン管理は`agent-basics/skills/coding-standards/references/dependencies.md`「pnpm」に従う。
初回導入はnpmまたはstandaloneで行い、バージョン固定と検証にはlockfile先頭のboot文書のintegrityとレジストリ署名、公開待機には`minimumReleaseAge`を使う。
更新には`pnpm self-update <バージョン>`を使い、pnpm自身が検証しない`packageManager`のCorepack用ハッシュへ依存しない。
Node.js TSCの[投票](https://github.com/nodejs/TSC/pull/1697)は25系以降のCorepack同梱終了を決めたもので、非推奨化の決定ではない。
Corepackを別途導入して残す案は、pnpm 12自身でバージョン固定・検証・公開待機を満たせるため採らない。
pnpm 10以前のCorepack手順と、Corepackを実行し得るテストの環境変数・キャッシュの隔離は維持する。

実際のuv、pnpm、corepackを使い、取得物の冷えた状態自体はチェックしないテストは、`share_package_caches`を明示して取得物だけを再利用する。
公開された起動コマンド、起動形式、導入テストが個別にキャッシュを解決すると、隔離後の空の保存先を選ぶテストが残るため、解決を共通fixtureへ集約する。
空キャッシュからの導入自体を確かめるテストには共有を強制せず、初回取得と取得済みキャッシュ・新規仮想環境の双方で公開結果を確かめる。
uvのキャッシュと導入済みPythonの保存先は隔離前の環境から`uv cache dir`と`uv python dir`で解決し、`UV_CACHE_DIR`と`UV_PYTHON_INSTALL_DIR`で子プロセスへ渡す。
解決は利用時にプロセスで1回だけ行う。
HOME、設定、一時出力、private-notes、managed-tempの状態と仮想環境は試験ごとに隔離し、複数worktreeの仮想環境を共有しない。

`log_level = "DEBUG"`の取り込みからは、依存ライブラリのロガーを外す。
定義は`agent-toolkit/agent_toolkit/_testing/dependency_logging.py`が持ち、2つのconftestが隔離と同じ形で適用する。
`log_level`は本リポジトリのコードのDEBUGログを失敗報告へ残すために置いているが、pytestは全ロガーへ一律に閾値を下げるため、markdown-it-pyのDEBUGレコード（1200行の計画の確認1件で約40万件）の記録にテストの所要の大半を使っていた。
インストール済みの配布物が提供する上位パッケージ名のロガーの閾値をINFOへ上げ、配布物として登録されない本リポジトリのコードはDEBUGの取り込みを残す。
`log_level`を下げる案は本リポジトリのDEBUGログを失い、姉妹プロジェクトとそろえた設定の目的に反するため採らない。
ライブラリを名指しで外す案は、今後加わる依存へ働かないため採らない。

`asyncio.create_subprocess_exec`全体を遮断するファイル単位の仕組みを全範囲へ広げる案は、正当に子プロセスを起動する他のテストまで止めるため採らない。
CIと同じ条件の環境で追加実行する案は、テスト自身が開発機でも失敗する本方式が成立するため採らない。
