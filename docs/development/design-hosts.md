# ホストへの規範の配送とプラグインの設計記録

[設計記録の索引](design.md)

Codexの起動管理と更新jobは[design-agents-server-engines.md](design-agents-server-engines.md#codexの起動管理とdaemon復旧)にある。

## 品質基準と作業運用のプラグイン分離

agent-basicsとagent-toolkitは同じリポジトリと生成器で作り、別リポジトリと独自の依存解決器は入れない。
品質の定義と起動をbasicsへ集め、工程運用をtoolkitへ分けたのは、品質判断のたびに両方のスキルを起動する重複をなくすためである。
旧スキル名の転送は設けない。
ホスト別の依存はmanifestごとに投影し、ホストが提供していない自動依存を仮定しない。
移設では、提供元名・パス・呼び出しの書き換えと、品質本文の移動を分けて検収する。
basicsだけを使う時は、プロジェクトが採用する認可と作業手順を当てる。
toolkitを併用する時は、toolkitが自身の運用契約を当ててから、各品質スキルの条件付き資料へ進む。
後続のプロジェクトは、agent-basicsへの明示依存と品質スキル名を追従させ、個人のtoolkit運用設定をプロジェクトの規範へ混ぜない。

### 指示の直接化

主体・対象・動作を先に書き、選択や例外の判定に使う理由は指示の近くに残す（`agent-basics/skills/agent-document-standards/SKILL.md`「条件と範囲の記述」）。
採用は[原論文v1](https://arxiv.org/html/2611.04367v1)の調査による。
実験の範囲は単一規則・各文体1文であり、日本語や全モデルでの遵守率の改善は保証しない。
条件や理由の一律削除は、適用範囲や認可境界を変えるため採らない。
文体を機械で拒否するhook、禁止語リスト、モデル別の規範の複製は、正当な条件・禁止まで拒み保守箇所を増やすため採らない。
書き換えで意味を保ったかは、主体・対象・行動・条件・例外・拘束力と、判断材料へたどり着けるかで検収する。

### AI調の語の検出

no-ai-wordsの検出に、変更行だけを見るフィルターは新設しない（保守と検証が増えるため）。
既存の基準との比較、保存済みの判断、文脈のレビューで扱う。

## 規範の集約先と参照方向

WI処理の運用の全体像は[process-loopの設計記録](design-process-loop.md#要求の登録から公開振り返りまで)に置き、人向けの`docs/guide/claude-code-guide.md`は導入と操作の案内に保つ。
段ごとの担当と確認のコマンドは、実装を変える時にだけ使い、各担当の判断には自分のスキルで足りるため、配布物には最初に呼ぶスキルごとの役割だけを置く。

複数の主体が使う契約は1か所の基準文書へ集め、各主体の文書には読む時点と固有の差分だけを残す。
判断から一意に導ける実装順序・分解粒度・コマンド列は、安全性・データ保全・公開契約を守る場合を除き常設しない。
同じ契約を`<役割名>.parent.md`とagent定義へ複製しない。
定義元の指定と本文の複製を併存させる案は同期の抜けを残し、契約ごとに共通文書を新設する案は参照段数を増やすため採らない。
委譲の名前付き入力は、`start`・委譲先の取得結果・`<役割名>.subagent.md`の定めから導けない状態だけを持ち、値の二重所有を避ける。

委譲の継続可否の条件は`agent-toolkit/skills/delegate/references/wait.md`「継続と新規起動」だけに置く。
同じ条件を複数の文書へ複製していた時、暫定修正で1文書だけが旧規定のまま残り、実装担当が矛盾を報告したためである。

役割文書は`agent-toolkit/skills/delegate/roles/`へ置く（`<役割名>.subagent.md`と、委譲元だけが読む決まりがある役割の`<役割名>.parent.md`）。
`<役割名>.subagent.md`を各スキルの`references/`へ置く案は、複数のスキルから起動する役割の所在が一意に決まらず、起動手順が2か所に分かれるため採らない。

`references/`の資料が別の資料へ規範を委ねてよいのは、`SKILL.md`が同じ読み込み条件で併読を定める兄弟資料に限る。
全参照を各資料へ自己完結させる案は、同じ本文を複製して定義の単一性を失うため採らない。

失敗・拒否・上限超過・遮断の時だけ使う回復手順は、異常が起きた時に読み手へ届く手段へ置き、常に全文を読む文書には起動の契機だけを残す。
根拠はarXiv 2610.02994で、失敗の教訓を常時のコンテキストから除くとWebShopとMind2Web Replayの成績が上がった。
評価したモデルはQwen3.5-9BとGPT-OSS-120Bに限られるため、規範側では努力目標として扱う。

## 外部投稿前のレビュー

ユーザーが外部サービスへ提出する申請・申告の文面も、渡す前に`agent-toolkit:review-external-writes`で確かめる。
主体・処理の場所・送り先・保持の記述が実際の運用と違う申請文を、2回訂正してから渡した事例による。
投稿先ごとにレビュー手順を複製する案と、手順の本文を全作業が最初に読むスキルへ置く案は、保守先と読み込み量を増やすため採らない。

## 認証情報とauto modeの検証

認証情報ファイルはホストが読む位置に残し、委譲の作業領域へ移さない。
組み込み`Read`の拒否はBash経由の複製を止めないため、配布設定・手順書・委譲手順の3層で防ぐ。
auto modeの検証は、確認する手段ごとに担当する契約だけを確かめる。
`auto-mode config`は設定の反映を、配布元の対象固有の試験は配布元の契約を確かめ、新規・悪化の指摘を拾えるのは比較できる`critique`だけである。
対象固有の試験をclassifierの判定の試験として扱わない。
比較できない総合出力や、実在しないclassifierの判定テストを必須にする案は、変更の成否を見分けられないため採らない。

## ルールの配置と配送

全エージェントへ常に読み込ませる規範ファイルは持たない。
知識境界として、条文の本文は最初に読むスキルと手順書が持ち、hookは所在だけを示す。
`agents_server`は、役割文書の本文、宣言された資料、`agent-toolkit/skills/delegate/references/subagent.md`から切り出した節を入れるだけで、内容を判定しない。

委譲先の判定で`AGENT_TOOLKIT_DELEGATED_SESSION`に加えて`AGENT_TOOLKIT_OWNER_SESSION`も見るのは、Codex backendがstatuslineの判定のために子のApp Serverから前者を除くためである。
子のApp Serverへ前者を渡す案は、Claudeの委譲先の中で起動したCodexの委譲先がstatuslineでClaudeの委譲先と誤判定されるため採らない。

Claude Codeの`additionalContext`は10,000文字が上限で、最大構成でもこの内に収まることを`agent-toolkit/agent_toolkit/_hooks/rules_context_startup_test.py`で確かめる。
ファイル保存と2,000文字のプレビューは別の出力契約として扱い、観測条件と保証範囲は監査記録に残す。

### Codexへの配送の対応

Claude Codeが自動で読む規範は、Codexでは次のどれかの手段で届けるか、対象外の理由を記録する。
Codexへの配送手段を足す・変える担当は、この対応で届かない規範がないかを確かめる。

| Claude Codeの自動読込対象 | Codexでの届け方 |
| --- | --- |
| `~/.claude/rules/myprojects-common.md` | `~/.codex/AGENTS.md`への埋め込み（`scripts/sync_codex_agents.py`の`PERSONAL_SOURCE`） |
| `~/.claude/rules/myprojects.md` | Codexのメインと組み込み委譲先には本文を届けない。ホスト別のプロジェクト一覧と同期方針で、要る作業では`myprojects-common.md`の冒頭が示す所在から読めるためである（`agents_server`の委譲先には起動の指示で届く） |
| `~/.claude/rules/`直下の`*.local.md`と`~/.claude/CLAUDE.md` | `agent-toolkit:host-codex`の読み込み指示 |
| プロジェクト直下の`.claude/rules/` | `agent-toolkit:host-codex`の読み込み指示 |
| 作業ディレクトリからルートまでの各ディレクトリの`CLAUDE.local.md`と、同階層に`AGENTS.md`がない場合の`CLAUDE.md` | `agent-toolkit:host-codex`の読み込み指示 |

ユーザー単位の`*.local.md`と`~/.claude/CLAUDE.md`は実行ホストごとにユーザーが置くか、ホストを限って配るファイルであり、リポジトリから生成する`~/.codex/AGENTS.md`へ埋め込めない。
`ssh-peer-hosts.local.md`の接続元・接続先（`.chezmoidata.toml`の`[ssh_rule]`）を公開後の反映の認可（役割`ssh_peers`）と別に定めるのは、規範を配ったり接続先として案内したりしても反映の認可を広げないためである。
2026年10月6日、`agents_server`で起動したCodexの委譲先が、`*.local.md`が使えないと定めたコマンドを実行して失敗した。
当時の読み込み指示はプロジェクト直下の3種だけを挙げていた。
`*.local.md`にプロジェクト直下の`.claude/rules/`と同じ読み込み指示を選んだのは、読み込み指示が実行時のファイルの有無によらず共通だからである。

採らなかった案は次の2つである。

- `SessionStart`・`SubagentStart`のhookで`*.local.md`の本文を注入する案: 出力量がホストごとに変わり、hookの通知へ規範の本文を差し込まない方針に反する。
  該当しないファイルも毎回コンテキストへ入り、hookの信頼登録を要する条件もCodexのメインに残る。
- `agents_server`の`developerInstructions`へ連結するだけの案: Codexのメインとネイティブのサブエージェントへ届かない。
  `agents_server`の委譲先へ届ける手段としては併用する。

会話圧縮の後は、読み込み指示が対象とする規範を読み直す。
ツールで読んだ本文は会話履歴の一部であり、圧縮で失われるためである。
起動・再開指示に同じファイルの本文が境界付きで含まれる場合は、読み込み指示の側で読み直さない。

### 文字数の目安

SessionStartの出力を整理する時の目安は、最大構成で8,000文字以下とする（エージェントの選定値）。
10,000文字の上限との差は段落の追記を吸収する余裕の見積もりで、固定部分の必須条件を削る根拠にしない。
8,000文字との比較は、超過を是正する時だけ`rules_context_startup_test.py`の組み合わせで行う。
`agents_server`の各ツール説明とserver instructionsは4,096文字を上限とし、超過を是正する時だけ各3,200文字以下を目安にする（エージェントの選定値）。
上限以下の説明を目安だけで削らない。
超過時は`list_tools`の登録済みの説明とinstructionsを取得し、必須引数と最小例を残して目安へ届いたかを確かめる。

## 起動時の配送と読込表

読込表に「起動時」「着手時」など起動のたびに成立する行を置かず、frontmatterの`startup_documents`で宣言する。
無条件に読ませる資料を読込表へ置くと、起動の本文の大きさに表れず、個別の読み込みとして隠れるためである（`agent-toolkit/startup_documents_invariant_test.py`が確かめる）。
読込表は各文書の本文に置き、別ファイルへ分けない（`agent_basics_standalone_invariant_test.py`が検出する）。
読込表のすべての行を機械で確かめる仕組みは置かず、守る必要のある対応だけを試験する。

起動の本文に何を入れるかは次の理由で決めた。

- 品質原則の索引と事実・返却の資料は、委譲先の共通基準が示す制約や返却の基準と重なるため一律には入れない。
- 読込表の読み方は列名から分かるため、`agent-basics:writing-standards/SKILL.md`は一律には入れない。
- 全体作業契約は作業中に変わる記録なので、本文でなく絶対パスとSHA-256だけを載せ、そのファイルを読ませる。
- 委譲先の共通基準・役割文書・役割の起動時資料と、ユーザーの規範は本文を渡す。
  担当が更新する記録ではなく、別に読ませても読み取りの往復が増えるだけであり、ユーザーの規範は常時読込のないホストでも同じに使えるようにするためである。

役割の資料は、役割文書と同じ配布物（作業ツリーのコピーを含む）から解決する。
作業ツリーで役割文書を改訂する担当が、稼働中の配布物にない新設の資料を同じ作業ツリーから受け取れるようにするためである。
全rootを作業ツリーへ切り替える案と、欠けた資料を別のバージョンの配布物から順に探す案は、通常の配布物の選択を壊し、由来の違う資料の混在を隠すため採らない。

## 共有するファイルとCodex固有の上書き

hook・MCP定義などホスト別に分かれた資源を除き、Claude CodeとCodexに共通するルール・スキルは`agent-toolkit/`のファイルで定義し、Codexだけの差分は上書きとして置く。
共有ルールをCodex固有の条件で分岐する案は、Claude Codeへ不要な差分を配って共通契約を曖昧にするため採らない。
共有文書をCodex用に複製する案は、共有文書・生成器・試験の同期対象を増やすため採らない。
Codexの事情を共有ルールへ直接書く案は、Claude Codeへホスト固有の挙動を波及させるため採らない。

Codexのコマンドの回収で、`session_id`がある間に同じ待機コマンドを再発行する案は、先の実行を回収する前に次の待機も始めるため採らない。
契約の定義元は`agent-toolkit/skills/host-codex/SKILL.md`「Codex固有の入出力」である。

## plugin manifestの検証

バージョンを更新できるpluginは`marketplace.json`の`plugins[]`から導き、pluginを足しても更新の手段を別に用意しない。

Codexのmanifestは`hooks`と`./.mcp.codex.json`を持ち、ローカル導入ではこのまま`installed: true`かつ`enabled: true`になる。
`hooks`を除き`mcpServers`を`.mcp.json`へ解決させ、Codexの資料の体裁に合わせる案は、Codexのplugin hookを失い、`agent-toolkit/.mcp.json`との名前の衝突を解く設計も要る一方、得られるのは資料上の保証のない体裁の適合だけなので採らない。

## ローカル導入用marketplaceの公開

Claude Code 2.1.337はdirectory型marketplaceのpluginをcacheへ複製せず、sourceのディレクトリからhookとMCPを起動する。
新しい会話は開始時にsourceを読み直す（`claude plugin update`は「read from its folder」と報告する）。
公開済みのディレクトリをその場で書き換えていた時期は、更新の途中で起動したhookが新旧のモジュールを同時に読み、`ImportError`で結果を返せなかった（AWI 20261128-171645-001）。
marketplaceを作業ツリー直下に登録していた11月28日以前は、fast-forwardが同じ競合を起こした。
そのため公開後の配布物は書き換えず、公開ごとに別のディレクトリを作ってsourceを切り替える。

旧版の配布物を当初は7日残したが、使われない版が1週間で100を超え、12月18日に古い版の`atk`を誤って呼ぶ原因になったため、日数の条件をなくした。
Claude Codeの会話プロセスは起動引数にも開いたファイルにも配布先のパスを持たず（2.1.337で確認）、MCPサーバーが止まった会話は参照先から見分けられないため、初回の判定で記録したClaude Codeのプロセスが残る間は旧版を残す。

### 1つのcommitの内容だけから作る

配布物は、最初に決めた1つのcommitのGitオブジェクトから作り、作業ツリーのGit管理下のファイルを読まない。
例外は、Windowsで`update-dotfiles`が置くGit管理外の`bin/atk.exe`だけで、配布物の`scripts/atk.exe`へ写す。
Gitの操作では書き換わらないので、1つの版の中で新旧のファイルが混在する原因にならない。
`bin/atk.exe`の内容が変われば、同じcommitでも別の版になる。
試験だけに使うファイルは入れない（理由は`operations-update.md`「`update-dotfiles`の所要」）。
gitの`merge`と`pull`は、ファイルを書いてから最後にHEADを動かす。
作業ツリーから作っていた時は、読む間に別の処理の`git merge --ff-only`が始まると、1つの版の中で新旧のファイルが混在した（2026年12月24日に再現）。
書いている間はHEADが古いままなので、読んだ後にHEADが変わっていないか確かめても見つからない。

未commitの変更は配布物に入らないため、件数を更新の結果に示す。
採らなかった案は、読む前後でHEAD・`git status`・`index.lock`を比べて変化があれば読み直す案である。
未commitの変更も配れるが、編集中の作業ツリーでは前後の比較が続けて一致しないことがあり、確認の間のごく短い混在も残る。

### push前の取り込みを配らない

作業ツリーのHEADに追跡先へないcommitがある時は、新しい配布物を公開しない。
process-loopのホストでは取り込みからpushまでの間に`update-dotfiles`が動き、CIを経ていない取り込みが配布物とCodexのplugin cacheへ入ったためである（2026-12-06、AWI 20261207-110253-001）。
未commitの変更は見送りの条件にしない（手元に変更を持つすべてのホストで配布物が更新されなくなるため）。
追跡先がない作業ツリーはpush前かを判定できず、配布物がないと導入できないため公開する。
push済みでCIが未完了か失敗した先端は防がない。
CIの照会を`update-dotfiles`へ持ち込むと、全ホストの更新がネットワークと認証に依存するためである。

### CIが成功したcommitの反映

process-loopのホストはCIの所要（約10分）の間に次の取り込みがHEADへ入るため、HEADが公開OIDに一致する時がほとんどなく、見送りが続いて配布物が古いまま残った（2026-12-07、AWI 20261207-224636-001）。
そこで`update-dotfiles --published-head`で、CIが成功したcommitから配布物を作る。

追跡先との一致を求めると、先端のCIが1回失敗するだけで、その前に成功したOIDも反映できなかった（2026-12-08、AWI 20261208-192840-001）。
そのため追跡先は公開OIDを含めばよいとし、Gitの更新は公開OIDまでに留める。
追跡先との一致が防いでいたのは、残った環境変数や古い候補での再実行で今より古い版を作ることだった。
この害は、配布物の元commitを`.local-plugin-marketplace/published-source.json`へ記録し、公開OIDがその真の祖先なら作り直さないことで防ぐ。
記録のない配布物は新旧を比べられないため、追跡先が公開OIDと一致する時だけ作り直す。
古い版へ戻す害を、反映が1回遅れる害より重く見るためである。
版の第4成分（commit数）を比べる案は、commit数の大小が祖先関係を表さないため採らない。

このときchezmoiの設定とrulesは作業ツリーのHEAD、pluginは公開OIDの版になる（素の実行の見送りと同じずれ）。
`atk serve`も公開中の配布物で動くため、版の確認はHEADではなく配布物の元commitと比べる。

採らなかった案は次の3つである。

- 先行時に作業ツリーを公開OIDへ戻す案: push前の取り込みを失うか退避が要る。
- 配布物を一時的なworktreeから作る案: 全ファイルのcheckoutとworktreeの登録が要る。
- `git archive`のtarが持つmodeをそのまま使う案: modeが`tar.umask`に依存し、同じ内容でも`release_id`がずれうる。

## Codexのlocal plugin導入

Codex 0.173.0の`plugin/list`は、作業場所から同名の配布元も見つけ、別のバージョンのキャッシュに入れ替えることがある。
そのため作業ツリーの開発用のmarketplaceのIDを分け、旧投影に正規IDのcacheを更新させない。
Codex 0.173.0のmarketplaceの更新は無効なpluginのcacheも入れ替える。

新版の追加では、別の空の`CODEX_HOME`で公式CLIに`plugin add`をさせ、版のディレクトリを稼働中のキャッシュへ名前の変更で置く。
旧版を移動すると、更新中にそのパスを使う会話から起動ファイルを開けなくなり、旧版を複製して残しても、同じ場所でCLIを実行すると旧版が消されるためである。

### 退避と復元

Windowsでは使用中のファイルとそれを含むディレクトリを削除できないため、CLIの削除は元のパスにそれらを残して途中で止まる。
2026年11月19日のsthenoでは、agent-toolkit 2.272.0がファイル0件のディレクトリとして元のパスに残っていた。
ディレクトリの更新時刻が2.272.2の導入と同じ07:13であり、補完のない復元が残したキャッシュと推定する。
このため、使用中で移動できない版の復元は元のパスを置き換えず、ないファイルだけを補う。

Codex 0.163.0では、App Serverの`plugin/list` RPCもlocal marketplaceの新版を自動導入し、更新関数の外で全旧cacheを削除する。
隔離した対照では、新版に対するCLIの`plugin add`も旧cacheを削除し、同じ版のRPC、`plugin list --json`、daemonの照会と`codex exec`は旧cacheを保持した。
この上流のcache寿命の不整合は[openai/codex#31383](https://github.com/openai/codex/issues/31383)で0.142.5から0.162.0までの複数のバージョンとOSから報告され、live hookの再読み込みも[openai/codex#36605](https://github.com/openai/codex/issues/36605)などで未解決である。
そのためdotfiles向けの生成済みhook定義は、バージョン別のキャッシュの外へ先に置く`atk-hook`を使う。
共有配布物のhook定義は、dotfilesとClaude Codeのcacheを前提にできないため`${PLUGIN_ROOT}`から起動する。
cache versionの管理表、キャッシュを配布元のファイルへリンクでつなぐ処理（POSIXとWindowsの両方）、ファイル同期は設けない。

### 通常整理

稼働中のCodexは起動時のバージョンを使い続けるため、最も早いCodexの起動と同時かそれ以降に後継が導入された版は残す。
`codex resume`で再開したプロセスの起動時刻は、元の会話が使っていたバージョンを示さないため、起動時刻だけで判断せず、直近に導入した版と直接の参照も保護する。
保存済みセッションの履歴が指す古いバージョンのskillなどの絶対パスまでは保持を保証しない。

シンボリックリンク方式は採らない。
Codexはroot直下のAgent Plugins用`plugin.json`を優先し、同じ形式のplugin hookを読み込まない。
相対シンボリックリンクを含むwrapperを公式CLIで導入すると、snapshotには`.codex-plugin`だけが残り、リンク先のhook・skill・実行資源が含まれない。
そのため`agent-toolkit-codex/`は全資源を通常ファイルとして生成する。
再検証は`pytools/_internal/codex_plugin_manifests_proxy_test.py`の`test_codex_registers_all_agent_toolkit_hooks_independent_of_project_trust`で行う。
この試験はWindowsのCIが固定版のCodex CLIを導入した後（`scripts/ci_codex_integration.ps1`）に毎回実行する。

## plugin実体の回収と稼働中の参照

稼働中のhook・skill・MCPは起動時に解決したplugin rootの絶対パスを使い続けるため、参照中に古いバージョンを消すと`[Errno 2]`などで失敗する。
保存済みセッションはプロセスがない期間も後から再開できるため、プロセス一覧は参照の終了を表さない。
そのため実体を除く処理は、参照の終了を判定できない間は実体を残して延期し、延期専用の自動再試行は持たない。

Codex 0.172.0はバージョンのディレクトリの名前を文字列の順で比べ、最後に並ぶ版を使う（`2.326.0.9995`は`2.326.0.10035`より後ろに並ぶ）。
そのため目標より後ろに並ぶ版は経過日数によらず回収する。

Claude Code 2.1.303の`claude plugin uninstall`とmarketplaceの削除は、plugin cacheの実体を孤立の標識（`.orphaned_at`）付きで残す。
他のscopeが残らないpluginでは永続データ領域（`plugins/data/<id>/`）を削除する（どちらも隔離した設定ディレクトリでの観測）。
deprecated pluginの除去は実体を消さず、データ領域も`--keep-data`で残すため延期の対象にしない。

Claude Codeは、`.claude/settings.json`で有効にしたpluginを、会話を始めた作業ツリーごとに`installed_plugins.json`へ登録し、作業ツリーを消しても登録を残す。
登録にある版は回収しないため、`update-dotfiles`は、ディレクトリのなくなった`ak110-dotfiles`の登録を先に外す（2026-12-25のcirceでは、`agent-basics`の登録303件のうち299件が該当した）。
作業ツリーを消す側で登録を外す案は、`git worktree remove`を直接使う経路から漏れるため採らない。

旧版は、名前を変えてから消す（Claude CodeとCodexで同じ`plugin_cache_versions.remove_version`を使う）。
その場で中身を1つずつ消していた時は、別のプロセスが同じ版へファイルを書き足すと`Directory not empty`で失敗し、更新の後処理を全部やり直した。

新しいバージョンへhookを付け替える案は、既存バージョンのskill・MCP・遅延importを守れないため採らない。
プロセスの終了まで更新を延期する案は、後から再開できる保存済みセッションを判定できず、Codexを常用する環境で更新が終わらないため採らない。
