# CIの実処理所有権の設計記録

[設計記録の索引](design.md)

## CIの実処理所有権

共通CIは`push`と`master`向け`pull_request`の全イベントでjobを開始し、job表示名とmatrixを評価する（次の集約jobを除く）。
step-level条件で共通jobの所有を切り替え、所有・非所有の両方でjob表示名を評価する。
結果集約と領域選択のjobには、先行jobの失敗・出力欠落を検出できる条件を指定する。

分けたjobの結果をまとめるだけの集約job 6件は、`pull_request`とrelease branchへの`push`だけで動かす。
対象は`test-linux`、`test-windows`、`python-lint (3.15)`、`pytest (3.15)`、`pytest-toolkit (3.15)`、`browser-e2e`である。
この6件の名前を必須checkに使うのは`master`のrulesetだけで、release pull requestのheadにはrelease branchの`push` runのcheckも付く。
他の`push`の合否は、分けた各jobの成否で決まるrunの結論で判定する。
集約jobの処理は数秒でも、先行jobが終わってから同時に動く20ジョブの枠の列に並び直す。
2026年12月19日の記録では、その待ちが1回のCIで中央値2.2分、混んだ時間帯（22時〜0時20分）で4.2分あった。
集約jobを1つに減らす案は、並び直す待ちが残り、必須checkの名前も変わるため採らない。

Linuxでは、旧版からの更新（`test-linux (upgrade)`）と新規導入・主要ファイルの確認（`test-linux (install)`）を別のrunnerで実行する。
一方の遅延や失敗で他方の実行時間を奪わない。
両jobは同じ候補をcheckoutし、実処理が成功した後にattempt番号を出力する。
集約job `test-linux` は、動かすイベントでは `always()` で依存jobの状態を確認し、成功した両jobのattemptが集約jobと一致したときだけ成功する。
以前のattemptの出力を引き継ぐ部分再実行では、失敗から回復したjobだけの成功を根拠にしない。
集約jobをスキップした候補のrunを`develop`が再利用するときは、両jobの開始時刻をそのattemptの開始時刻と比べ、以前のattemptの結果が混じるrunを除く（`scripts/ci_owner.py`）。
release pull requestのrunが表示する `test-linux (non-owner)` は、所有runの必須checkの成功を代替しない。

固定コミットからの更新検証（`test-linux (upgrade)` と `update-dotfiles-upgrade (windows)`）で旧版の初期適用が失敗した場合は、同じ検証homeで旧版を1回だけ再適用する。
更新元によっては後処理で並行起動の競合により不定期に失敗し、再実行で回復することがある。
再適用では最初に選んだ旧版を変えない。
Linuxの更新元は、候補のcommit時刻の72時間前までにmasterで公開した最新のcommitとする。
`origin/master`の第一親だけをたどり、実際には配布されなかった統合前のcommitを除く。
Windowsの作業ブランチへのpushでは、分岐後の公開を取り込んでいなくても変更を検証できるよう、同じ公開履歴から候補の祖先にある最新の版を選ぶ。
`develop`・`master`・`release/*`・`ci-candidate/*`へのpushと`pull_request`では、候補のcommit時刻までの最新の公開版を選び、取り込み漏れを祖先の検査で検出する。
どちらも候補自身を選んだ場合は第一親へ戻す。
Linuxの検証で`origin/master`を取得できないcloneでは、取得方法を示して止める。
別候補の通常CIでは旧版の選定結果も変わりうる。
候補を変えても同じ旧版で比べるときは `--old-ref` で指定する。
再適用でも失敗した場合は、更新前の状態がないと更新経路を検証できないため、更新を実行せずに失敗とする。
実行中のOSアカウントのHOMEと外部remoteは変更対象にしない。

| イベント | head repository | head branch | base branch | 共通8 jobの実処理所有者 | 表示名 |
| --- | --- | --- | --- | --- | --- |
| `push` | base repository | `release/`で始まる | 該当なし | この`push` run | 8件のrequired check名 |
| `push` | base repository | `master`、同一treeのrelease branchのCIを再利用可能 | 該当なし | release branchの`push` run | 集約以外の2件の`(non-owner)`名 |
| `push` | base repository | `master`、その他 | 該当なし | `master`の`push` run | 集約以外の2件のrequired check名 |
| `push` | base repository | `develop`、同一commitの`ci-candidate/*`のCIが成功済み | 該当なし | `ci-candidate/*`の`push` run | 集約以外の2件の`(non-owner)`名 |
| `push` | base repository | その他 | 該当なし | この`push` run | 集約以外の2件のrequired check名 |
| `pull_request` | base repository | `release/`で始まる | `master` | release branchの`push` run | 8件の`(non-owner)`名 |
| `pull_request` | base repository | `release/`以外 | `master` | `pull_request` run | 8件のrequired check名 |
| `pull_request` | base repository以外 | 任意 | `master` | `pull_request` run | 8件のrequired check名 |

共通8 jobは、集約job 6件と`rust-lint`・`update-dotfiles-upgrade (windows)`である。
先行job`common-ci-owner`が所有判定を1回だけ行い、全共通jobの表示名、非所有marker、後続stepの条件へ同じ出力を渡す。
masterのpushでは2親のmergeで、第一親が第二親の祖先、mergeと第二親のtreeが同一の場合だけ、第二親のrelease branchへのpushを照会する。
再利用には、同じリポジトリの正規CIが成功し、同じattemptで必須jobが成功している必要がある。
Linuxの更新と新規導入、Rust、ブラウザー、直下pytestの各分割は、実処理のstepが成功していることも確かめる。
master固有の `plugin-version` は、完了・スキップの場合に限り共通検証の成功に数えない。
配布専用の `statusline-build` は、release branchでstatuslineに差分があるときだけ実行されるため、成功・スキップのどちらでも再利用を許し、失敗なら再利用しない。
`statusline-build` は、GitHubがmatrix展開前の名前を返した場合も同じように扱う。
廃止した横断Pylintのjobが実行記録にある場合は成功を要求するが、現行の必須jobには数えない。
`develop`へのpushでは、同じcommitの`ci-candidate/*`へのpushのrunを照会し、スキップした集約job 6件を除いて同じ条件で再利用する。
欠落や結果の不一致、APIから取得できないときはそのpushのrunで実行する。
atk-launcherとstatusLineの配布物は、release branchへのpushのCIでビルドして来歴を証明・保存し、その成功を契機にマージより前にReleaseへ公開する。
`master`へのpushでは配布物をビルドせず、`release-atk-launcher.yaml`は対応するReleaseが公開済みかを確かめるだけで、未公開なら作り直さずに失敗する。
concurrencyはeventとrefを分け、master runとrelease branchのrunを相互取消しの対象にしない。
`ci-candidate/*`のブランチ名は作業ツリーごとに1つ（ホスト名とパスのハッシュ。リポジトリが公開されているため生の名前を出さない）とし、新しい候補が前の候補を置き換えると、このconcurrencyが前の候補のrunを取り消す。
commitごとに別の名前だった間は取り消せず、2026年12月19日には、新しい版が出た後も動き続けた古いrunが14回、延べ475分あった。
候補のrunの比較元は、前の候補を指すpush前のcommitでなく`develop`とのmerge-baseにし、`develop`へのpushが同じ比較元で再利用できるようにする（`scripts/ci_scope.py`）。
専用の取消し処理を足す案は、名前を固定すれば要らないため採らない。
実行中のmaster runが後に失敗した場合は、その失敗結果が残る。
非所有側の別名checkはrequired checkの成功を代替しない。

job-level条件を使うと条件が偽のjobがmatrix展開前にskipされ、job名式が評価されないため、非所有時の8件の表示名を保証できない。
集約jobをスキップするイベントでは、表示名が`name`の式のまま残って必須check名と一致しないことを、2026年12月20日に実際のrunで確かめた（`gh run view 50510688979`）。
共通jobを開始して非所有markerを成功させる構成により、required check名と異なる表示名を生成し、同名のskip-successで所有runを代替しない。
pull requestの`GITHUB_SHA`はrunnerがcheckoutするtest merge commitを示すが、check runの`head_sha`はstatusを関連付けるpull request head commitを示すため、両者を同一視しない。
release branchが`master`を祖先に含み、release merge commitのtreeがrelease branchの先端のtreeと同一になるrelease invariantを、共通CIの実処理をrelease branchの`push` runへ帰属させる根拠とする。
release branchと`ci-candidate/*`へのpushは`develop`と同じく変更領域を選ばず全体を実行し、再利用に必要な全ジョブを揃える。

実ブラウザーE2Eは、共通`python-lint`とは別に、試験所要に基づく3分割を並行実行する。
必須checkの`browser-e2e`は全ての分割の結果を集約し、1つでも失敗・取消なら成功としない。
release pull requestのrunは`browser-e2e (non-owner)`を表示し、所有runの必須checkを代替しない。
`develop`・`master`への`push`の非所有runではこの集約jobをスキップするため、`(non-owner)`の名前は出ない。

Windowsの旧コミットからの更新検証は`update-dotfiles-upgrade (windows)`が所有する。
Windows固有pytestは`test-windows (tests)`、Codex統合と公開ランチャーは`test-windows (codex)`、通常profileへの初回導入（chezmoi適用とpost-apply）の確認は`test-windows (install)`が所有する。
4つのjobの間に依存関係を置かず、各jobが自身のrunnerで準備し、更新検証の通常profile監視に必要なMozilla予約タスク停止は更新検証jobが実行する。
境界テストと初回導入は互いの実行順序や同じユーザープロファイルへの書き込みを必要としないため、別jobにして待ち時間を加算しない。
必須checkの`test-windows`は`test-windows (tests)`、`test-windows (codex)`、`test-windows (install)`を待ち、全ての成功だけを成功として集約する。

GitHub Actionsのpost工程もworkspace上のローカルaction定義を読み直すため、元のcheckoutはjob終了まで保持する。

直下pytestは影響選択の有無にかかわらず2分割で実行する。
両jobは同じ実行条件で収集した試験を分担するが、影響選択の有無が異なるrunの収集結果は一致するとは限らない。

作業ブランチへのpushでは、互換性のある履歴が取得できた分割で影響する試験を選ぶ。
履歴が使えないか影響範囲を限定できなければ、その分割の全試験を実行する。
全件実行と重要経路の一覧に載る試験の確認が成功し、必要な記録がそろった分割だけが履歴を保存する。
履歴の保存キーと復元キーに分割番号と分割数を含め、別の分割や単一jobで作った履歴は復元しない。
影響選択を使わない全件候補のrunは、分割ごとの履歴を復元も保存もしない。

所有runの必須check `pytest (3.15)` が成功するには、両分割が成功している必要がある。
release pull requestのrunが表示する `pytest (3.15) (non-owner)` は、この必須checkの代わりにならない。

toolkitの検証matrixは`fail-fast: false`で全分割の結果を取得する。
toolkitの各分割jobは同じ集合を収集し、`agent_toolkit._testing.pytest_plugin`の`--test-shard`が所要降順・同値node ID昇順で、合計所要が最小の分割へ各テストをちょうど1回割り当てる。
新しい外部plugin、CI中の前run取得は採らない。
1runnerのtoolkit pytestが約16分を要したため3分割し、その後Runnerの速度の揺れでも600秒に収まるよう8分割へ増やした（`design-release-authorization.md`）。
通常pytestは最低Git 2.34.1、4worker、workstealと環境隔離を維持する。

`python-lint-result`はtyを含むlintジョブの結果を待つ。
agent_toolkitの起動時の循環importは、pytestの`agent-toolkit/import_cycle_invariant_test.py`で調べる。

集約jobは`pytest-toolkit-result`と`python-lint-result`を分け、必須checkの`pytest-toolkit (3.15)`と`python-lint (3.15)`を所有する。
必要な依存jobがすべて成功した場合だけ成功とし、失敗・取消・skip・所有出力欠落を失敗として残す。
同じrunの結果集約はAPIを照会せず、依存関係を集約対象の定義元とする。

statuslineのCargo versionとbase・head versionおよびtagの確認は、共通`rust-lint`から分離した`statusline-version` jobが所有する。
`statusline-version`は`pull_request`かつbaseが`master`の全pull requestと、`develop`とrelease branchへのpushで実行し、head repository、head branchおよびrelease条件を追加の限定に使わない。
比較基点はpull request起点では`github.event.pull_request.base.sha`、push起点では`git fetch --no-tags origin master`の後の`git merge-base`が返す`master`との共通祖先とする。
push起点を加えるのは、バージョン更新の抜けをrelease pull requestの必須check一式が実行される前に検出するためである。
statuslineを変更したレーンは同じ変更でバージョンを上げ、統合後の`develop`のpushでこのjobが確かめる。
pyfltr側は`pyproject.toml`で無効にしておき、手元で確かめるときだけ明示的に有効化する。
比較先は作業ツリーとしてcommit前の変更も判定し、push前にバージョンの更新忘れを見つける。
pre-commitの`pyfltr fast`でバージョン更新前の途中commitを遮断しないよう非fastとし、浅いcheckoutの`python-lint` jobでは無効化する。
同一repositoryのreleaseおよびnon-release pull requestとfork pull requestが同じ検証対象となり、`rust-lint`というrequired名の重複を生成しない。

agent-toolkitとagent-basicsのバージョン据置きは`plugin-version` jobが検出し、判定は`scripts/check_plugin_version.py`へ集約してpyfltrのcustom-command`plugin-version`からも呼ぶ。
CIの比較基点は、`master`向けPRではPRのbase、`master`へのpushでは直前の公開済みcommitとする。
比較先はPRのマージ候補またはpush後のcommitとする。
通常の`develop`へのpushでは公開するバージョンを据え置き、`update-dotfiles`で生成する開発バージョンの配布物として導入する。
バージョンは[リリースの手順](../../.claude/skills/release-dotfiles/SKILL.md#手順)のrelease branchでのみ上げる。
`*_test.py`だけの差分を除き、コメント・文書を含むプラグインroot配下の差分をバージョン更新の対象とする。
差分の意味（挙動の変化の有無）で対象を絞る案は、文書だけの変更も配布物として稼働環境へ届ける必要があり、機械判定で区別できないため採らない。
全0のOID、解決できないOID、比較対象のmasterの不在は成功扱いにせず終了2とする。
2026年10月31日にhookの不具合修正がバージョンを据え置いたまま公開され、稼働中のCodexへ届かなかったため加えた。
pyfltr側は`statusline-version`と同じく通常の実行とfastの対象から外し、浅いcheckoutの`python-lint` jobでは無効にする。
master向けのPRでは必須チェックの`statusline-version`が先に`plugin-version`の合格を確かめる。
masterへのpushでも`plugin-version`が結果を記録する。
