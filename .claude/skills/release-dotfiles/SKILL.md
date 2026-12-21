---
name: release-dotfiles
user-invocable: false
description: >
  dotfilesリポジトリでリリースbranchを作り、`master`へのリリースPRを作成・マージするとき、
  定時の便と緊急便の判定と実施を`agent-toolkit:atk-mode`の作業`process-wi`または公開まで認可された協調モードで行うとき、
  リリース後に常時稼働する`atk serve`へ反映するとき、
  `rust/claude-statusline/`の変更に伴う`Cargo.toml`のバージョン更新を判定するときに起動する。
---

# dotfilesのリリース運用

守る結果: 必須CIと退行確認を通った変更だけを定時または緊急便でユーザー環境へ届け、不具合配布や認可外公開を防ぐ。
リリースは`develop`の統合を止めずに進める。
CIが成功した`develop`のcommitを起点に`release/<名前>`を作り、採番のcommitはそのbranchだけに積み、PRは`release/<名前>`から`master`へ出す。
公開範囲はユーザーの明示の指示に従う。
対象は`agent-toolkit:atk-mode`の作業`process-wi`と、`operate-ak110-projects`「リリース運用」の恒常的な認可か明示の指定で公開まで担当する協調モードである。
オーケストレーターはprocess-wiを進めるメインを指し、公開を委譲するときは公開担当に本書の工程1から8を割り当てる。
process-loop（`atk wi process-loop run`）では、緊急便はオーケストレーターが公開担当を起動する。
公開担当に統合先へのリリースの取り込みとそのpushを途中の許可制にせず、許可の条件を起動時の入力で渡す。
条件は、取り込んでよい上流（`merge-pr`工程5で照合する`origin/develop`）と、同じpushへ含めてよい未pushの統合があればそれを載せた統合先HEADの完全OID（`atk lane merge-release`の`--accepted-head`）である。
常駐が起動する定時便ではOIDを起動時に固定せず、`.claude/skills/release-dotfiles/scheduled.md`「developへの取り込みの許可」の照合を通ったOIDを使う。
公開担当はこの条件の範囲なら往復せずに取り込んでpushし、外れたら（統合先が指定外のcommitを持つ、上流が進んだなど）止めて返す。
先端の競合は`merge-pr`のpush直前の再取得と強制しないpushが防ぐため、途中の許可は要らない。
branchの設計と便の時刻の根拠は`docs/development/design-release-branches.md`にある。

## 便

| 便 | 締切 | 載せる候補 |
| --- | --- | --- |
| 8:00 | 7:00 | 締切までにpush CIが成功した`develop`の最新のcommit |
| 12:00 | 11:00 | 同上 |
| 17:00 | 16:00 | 同上 |
| 22:00 | 21:00 | 同上 |
| 3:00 | 2:00 | 同上 |
| 緊急便 | 判定した時刻 | 進行に支障が出る不具合の修正を含み、push CIが成功した`develop`の最新のcommit |

時刻はホストのローカル時刻とする。
常駐の定時便は公開担当の場所で締切後にスーパーバイザーが公開担当を起動する。
締切と記録先が渡されたときだけ、記録方法は`.claude/skills/release-dotfiles/scheduled.md`に従う。
進行に支障が出る不具合を直すWIが`master`へ未反映のときは、便を待たず緊急便を始める。
緊急便は、そのWI本文で進行に支障が出る不具合の修正だと確かめたときだけ進める。
進行中の緊急便があれば重ねない。
オーケストレーターの居ない協調モードでは、公開担当が締切の時刻か緊急便の要否を確かめたときに工程1から始める。

## 各ホストへの反映までの状態の見方

リリースから各ホストへの反映までの段と、今の状態の見方を示す（登録から公開までは`agent-toolkit:atk-mode/references/workflow-overview.md`「要求の登録から公開・振り返りまでの定義元」）。

表の定時便と緊急便の起動は常駐の場合を示す。
オーケストレーターのいない協調モードでは「便」に従い、公開担当が自分で工程1から始める。

| 段 | 決める人 | 何を見て決めるか | 結果を書く先 | 今の状態の見方 |
| --- | --- | --- | --- | --- |
| 定時便の`master`へのリリース | 公開担当の場所のスーパーバイザーが締切後に起動する公開担当 | 便の締切、`develop`のpush CIの成功 | リリースPR、`scheduled-releases.json` | `atk wi process-loop status --local`の「記録:」のディレクトリにある`scheduled-releases.json`、`gh pr list --base master --state all` |
| 緊急便の`master`へのリリース | オーケストレーターが起動する公開担当 | 進行に支障が出る不具合の修正、`develop`のpush CIの成功 | リリースPR | `gh pr list --base master --state all` |
| `develop`を追跡するホストへの反映 | 公開担当と、常駐する場所ではprocess-loopの定期の仕事`dotfiles-update` | `develop`の公開OIDとそのCIの成功、各ホストの前回の更新のログ | 配布物と稼働中のサービス | ホストごとに`atk serve versions --published <公開OID> --published-branch develop`と`update-dotfiles logs` |
| `master`を追跡するホストへの反映 | 公開担当（手順の工程7） | マージ後の`master`の公開OID | 配布物と稼働中のサービス | ホストごとに`atk serve versions --published <公開OID> --published-branch master` |

接続元以外で`develop`を追跡するホストへの反映は、`docs/development/operations-services.md`「公開単位ごとの反映と稼働中のバージョンの確認」の手順3に従う。
前回の更新に成功して開始から3時間未満なら見送り、前回の失敗、ログで確認できない場合、ユーザーが即時反映を求めた場合は3時間を待たずに反映する。

## 前提: statuslineのバージョン

`rust/claude-statusline/`配下に差分（テストとテスト入力だけ、`Cargo.lock`だけの変更を含む）があれば、`develop`へpushする前に`rust/claude-statusline/Cargo.toml`の`version`を上げる。
`release-statusline.yaml`は公開済みの`master`と差分のあるrelease branchごとに、マージより前に`statusline-v<version>`タグを作るため、据え置くと既存のタグと衝突する。
レーン担当は更新の根拠を計画か引き継ぎ記録へ残す。
配下に差分がある時は統合時検証で版を確かめ、`statusline-version`のCIジョブでも`develop`へのpushとリリースPRで検証する。
このCIジョブだけでは、masterとのmerge-baseを基点にするため、リリースの候補より後に入った変更の版の据え置きは、リリースでタグが付くまで見つからない。
依存更新のPRに版上げを必須とする案は、同じ周期で版を上げた後の正しい変更を止めるため採らず、手順の工程2と`merge-pr`の取り込みの直前に候補と`develop`の先端を照合する。

## 手順

各工程は完了条件を満たしてから次へ進む。
失敗した工程は自動で再試行もロールバックもせず、工程8に従う。

1. 候補を選ぶ。
   本書と同じ世代のcheckout（以下、ツールのcheckout。統合先など）を使う。
   そのルートで`uv run --frozen python scripts/release_dotfiles.py candidate --cutoff <締切の時差付きISO 8601>`を実行する（引数は`--help`で確かめる）。
   `candidate`と`prepare`は公開担当の判定を通った時だけ進む。
   originに`release/*`が1本でもあれば新しい便を始めず、表示されたbranchとopen PRを照合して工程8から再開する。
   緊急便では判定した時刻を締切に渡し、項目が示すWIごとに`--require-wi <WI名>`を付けて、その修正を含む候補だけを選ぶ。
   修正のCIが未完了なら`candidate`は`null`になり、CIの完了後に判定し直す。
   - 完了条件: 出力の`candidate`が完全OIDで、`ci_run`がそのOIDの成功したpush CIを指し、下の既知の退行の確認で該当がない。
   - `candidate`が`null`（終了1）なら、理由を記録してこの便を終える。
     未反映の変更が締切の後に入っただけなら次の便で扱う。
   - 常駐環境の利用停止を防ぐため、定時便・緊急便とも既知の退行を含む状態は`master`へ入れず手前commitの選定・取消・修正待機から選ぶ。
     対象は、候補に含まれるcommitが混入させ、`master`を追跡する常駐環境の通常の利用（`scripts/golden_paths.json`の重要経路を含む）を止めるか誤った結果にする、報告済みの不具合である。
     WIの状態（inbox・processing）ではなく、その退行を直すcommitが候補に含まれないことで未修正と判定し、処理中のAWIやレーンで完了して未統合の修正も対象に含める。
     報告済みの退行は、dotfilesの未終了のAWI（`atk wi list --summary-only --type awi --target-repo github.com/ak110/dotfiles`。inbox・processing・hold）から探す。
     候補より後に`origin/develop`へ入った修正（`git log --format='%h %s' <候補>..origin/develop`の`fix`）も読む。
     退行を述べる項目は本文を読み、原因のcommitが候補に含まれ、修正のcommitが含まれないかを`git merge-base --is-ancestor`で確かめる。
     該当したら、退行を含まない手前のpush CI成功commitを候補にする、`develop`で退行のcommitを取り消して候補を作り直す、修正を含む候補を待つ、から選ぶ（急ぎの修正を届けるときは待つ以外の案を先に比べる）。
     報告されていない不具合はpush CIと重要経路の試験が見つける前提とし、この確認は報告済みの退行を見落とさないことに限る。
     候補を確定した後に起票された退行を見落とさないよう、`merge-pr`の工程4がマージの直前にこの確認をやり直す。
2. 採番の種別を決める。
   採番が要るプラグインは工程1の出力の`plugins_to_bump`が示す。
   それぞれの種別は`.claude/skills/agent-toolkit-edit/references/distribution.md`「配布時の採番」で決める。
   `statusline_changed`が真なら、statuslineのReleaseの公開を工程4で確かめ、マージ後の検収は工程6で`merge-pr`の手順6が行う。
   続けて、候補より後に`develop`へ入ったstatuslineの変更の版を照合する（1回目。2回目は`merge-pr`の工程5の取り込みの直前）。
   `git fetch origin develop`の後の`origin/develop`の完全OIDを比較先にし、ツールのcheckoutのルートで`BASE_SHA=<候補の完全OID> CURRENT_SHA=<比較先の完全OID> uv run --frozen python scripts/check_statusline_version.py`を実行する。
   検査は比較先の版と`Cargo.lock`の整合をそのcommitから読むため、作業ツリーがどのcommitを指していても同じ判定になる。
   - 終了1は標準エラーの診断で原因を分ける。
     「バージョン更新が必要」なら候補より後のstatuslineの変更が候補の版のまま残り、「既存タグがある」なら比較先の版が公開済みのタグと重なる。
     どちらもリリースの後の`develop`のCIで`statusline-version`が必ず失敗するため、比較先の版を未公開の版へ上げる。
     比較先のOID、候補と比較先の版、診断、差分のファイル（`git diff --name-only <候補> <比較先> -- rust/claude-statusline`）を添えて、`develop`の版上げを委譲元へ返す（委譲元がいない協調モードでは自分で手配する）。
     この照合はCI jobではないため、`agent-toolkit:process-wi/SKILL.md`「CI修正」のうち担当の手配と通常の統合の経路だけを使い、存在しないrun・jobを待たずにこの診断を入力にする。
     リリースは止めずに続け（候補は検査を通った版で、後の変更は次のリリースで出る）、統合先への取り込みは`merge-pr`の2回目の照合が通るまで待たせる。
   - 終了2（前提の操作の失敗）なら工程8に従う。
   - 完了条件: 挙がった全プラグインに種別と根拠（差分の要約）がある。
3. release branchを作る。
   ツールのcheckoutのルートで`atk trial-worktree create <managed-temp内の絶対パス> --base <候補のOID>`（run-commandsの「試行用worktree」）を実行して作業ツリーを作る。
   作った作業ツリーでは、`.claude/skills/develop-dotfiles/SKILL.md`「作業ツリーの準備」に従ってmiseの信頼登録と`make sync`をする。
   続けて、ツールのcheckoutのルートで`uv run --frozen python scripts/release_dotfiles.py prepare`を実行する。
   引数は`--worktree <作業ツリーの絶対パス> --candidate <OID> --branch release/<YYYY-MM-DD>-<HH> --bump <プラグイン>=<種別> ...`とする。
   候補が本スクリプトを持たない世代でも、採番と生成物の同期は候補自身の`scripts/`で行われる。
   緊急便のbranchは`release/<YYYY-MM-DD>-urgent-<HHMM>`とする。
   このコマンドは公開済み`master`を取り込み、採番と生成物の同期をcommitしてから`plugin-version`を検査する。
   続けて候補の作業ツリーで、`.claude/skills/develop-dotfiles/SKILL.md`「push前のチェックとCIだけが実行するチェック」に従い、`function-hooks-types`と`claude-plugin-validate`を確かめてからpushする。
   検査ごとに同じtree・検査環境の確定成功だけを再利用する。
   stderrに検査名・tree・pyfltrのrun IDと、保存した照合記録の所在が出る。
   壊れたプラグインマニフェストや型不整合の公開を防ぐため、未実行や暫定成功のままではpushせず原因を直して新しい作業ツリーでやり直す。
   取得できた診断とrun IDを記録し、原因を直してから採番前の候補を使い、新しい作業ツリーでやり直す。
   pushは、作ったcommitの完全OIDを送信元、`refs/heads/release/<名前>`を宛先とし、originに`release/*`がないときだけ新しく作る。
   このpushには`agent-toolkit:publish-changes/SKILL.md`「push前」のdry-runと「CIの待機」のbaseline作成を適用しない。
   送信元と宛先はコードが固定するためdry-runで確かめる不確かさがなく、新しいbranchにはpush前のCIのrunがないため、baselineで除くrunがない。
   - 完了条件: 出力の`head`が`origin/release/<名前>`の先端と一致する。
   - 一致を確かめた後、`atk trial-worktree finish <ID> --expected-path <作業ツリーの絶対パス> --discard`で回収する（`prepare`がHEADを進めるため、`--discard`がないと保持される）。
     一致しない時と`prepare`が失敗したときは回収せず、工程8に従う。
4. release branchのCIを待つ。
   `head`のpush CIを`agent-toolkit:publish-changes/SKILL.md`「CIの待機」で待つ。
   工程3のpushにはbaselineがないため、`head`を`--wait-sha`へ渡す。
   `--ref`には`refs/heads/release/<名前>`を、`--source-ref`には工程3の出力の`head`（完全OID）を渡す。
   release branchのpushは全ジョブを実行し、その成功がマージ後の`master`のCIで再利用される。
   手元で広域の検証を重ねない（候補のOIDで成功したCIと、このrunが根拠である）。
   CIの成功を受けて、`release-atk-launcher.yaml`と（statuslineに差分があれば）`release-statusline.yaml`が`head`に対応するリリースをマージ前に公開する。
   `master`を追跡するホストはマージ直後から取り込んだソースに対応するリリースを名指しで取得し、なければ`update-dotfiles`の失敗にするため、公開を確かめてからPRへ進む。
   - 完了条件: `head`のpush CIが成功し、ツールのcheckoutのルートで`uv run --frozen python scripts/release_dotfiles.py release-assets --head <head>`が終了0である。
     終了0は、対象のリリースが下書きでもプレリリースでもなく、2つの配布物を持つことを示す。
   - `release-assets`が非0なら、出力が示すリリースのワークフローのrunを確かめる。
     `workflow_run`で起動したrunは`headBranch`と`headSha`が`master`の先端を示し、release branchやheadで限定できないため、release branchのCIのrunの完了時刻（`updatedAt`）以降に作られたrunから選ぶ。
     `gh run list --workflow <ワークフローのファイル名> --event workflow_run --created ">=<完了時刻>" --limit 100 --json databaseId,displayTitle,createdAt,status,conclusion`で照会する。
     `release-atk-launcher.yaml`は表題が`(release/<名前>, push)`で終わるrunを、`release-statusline.yaml`はCI完了後に最初に作られたrunを選ぶ。
     候補がなければ、数分後に同じ照会をやり直し、それでもなければrelease branchのCIのrunが`push`で起動して成功したかを確かめ、成功しているのになければ工程8に従う。
     対象のrunが実行中なら完了を待って再実行し、失敗していれば工程8に従う。
   - 失敗したら`agent-toolkit:process-wi/SKILL.md`「CI修正」で修正を`develop`へ統合し、次の便か緊急便で新しい候補から作り直す。
     未検収差分の混入を防ぐためrelease branchへは直接修正を積まず、`develop`経由で新しい候補から作り直す。
5. リリースPRを作る。
   同じheadとbaseを持つopenなPRを確かめ、1件なら再利用し、複数なら番号とURLを報告して止まる。
   0件なら`agent-basics:writing-standards/SKILL.md`「人が読む部分」の変更説明の基準でタイトルと本文を一時領域へ書く。
   - 本文はユーザーへの影響と必要な操作を先に短く示し、詳しい証拠は記録（計画、WI、CIのrun）の所在で示す。
   - エンドユーザーに影響する変更を先頭の章に置き、変更の種類ごとに章を分け、1件ずつエンドユーザーが読んで分かる粒度で書く。
   - バージョンは末尾の章にまとめる（手本は#209）。

   作成の直前に`agent-toolkit:review-external-writes/SKILL.md`を読み（タイトルも文面ファイルへ含める）、headを`release/<名前>`、baseを`master`としてPRを作る。
   - 完了条件: PRのURLがあり、PRの`headRefOid`が工程3の`head`と一致する。
6. PRの完全なURLと工程1の候補の完全OID、冒頭の取り込みの許可の条件（受けたとき）を渡して`merge-pr`を起動する。
   `merge-pr`がマージ、統合先へのリリースの取り込みとその `origin/develop` への公開、release branchの削除、`master`のCIとstatuslineのReleaseの検収まで行う。
   - 完了条件: `merge-pr`がマージコミットの完全OIDと、統合先への取り込み（`atk lane merge-release`の結果）、`develop`の公開OIDとCI結果、または未完了の工程と担当・再開条件を返している。
7. 利用環境へ反映する。
   `master`を追跡するホストでは`update-dotfiles`から稼働中のバージョンの確認まで行う。
   `develop`を追跡するホストでは、工程6で公開した取り込み込みの`develop`のCIが成功した後、稼働中のバージョンを確かめる。
   手順は`docs/development/operations-services.md`「公開単位ごとの反映と稼働中のバージョンの確認」に従い、ホストごとの追跡系統に対応する公開OID・配布物のバージョンを渡す。
   反映に失敗したら`agent-toolkit:publish-changes/SKILL.md`「公開工程の続行不能からの再開」に従う。
   - 完了条件: 各対象ホスト（同節の手順3で見送ったホストを除く）で、追跡系統に対応する公開OIDを渡した同節の手順4の`atk serve versions`が、すべての対象サービスで一致を返す。
     同節の手順4で対象外と判定したサービス（`serve_installed=false`の`atk serve`、受付が未起動の`agents_server`など）は理由を記録する。
     旧世代残留の見逃しを防ぐため、`update-dotfiles`の終了0だけでは反映成功と扱わず`atk serve versions`の一致まで確認する。
8. 結果を分けて報告する。
   - 従来の操作で直る不具合は、公開した配布物の機能を確かめた証拠と工程7の範囲を報告する。
     証拠が足りなければ、公開した配布物を対象にした試験、CI、認可済みで到達できる環境で先に確かめる。
   - 実際に使い方が変わる場合だけ、`agent-toolkit:draft-wi/references/draft-uwi.md`「構成」に従って回答不要の通知UWI（`--question-type=report`）を登録する。
     自動で更新される環境に`update-dotfiles`の実行を頼まない。
   - ユーザーにしかできない作業が必須なら、試験・CI・認可済みの環境で代替できない理由と残る操作だけを、`agent-toolkit:draft-wi/references/draft-uwi.md`「ユーザーへ操作を依頼する場合」で依頼する。
   - 途中で止まった場合は、止まった工程、外部の状態（branch、PR、run）と再開に必要な情報を記録する。
     マージ前に止まって候補を作り直す場合（工程4の失敗など）は、古いrelease branchを片付けてから次の便か緊急便で工程1から判定し直す。
     open PRがなく、取得した先端のうち`origin/develop`にないcommitが採番と`master`の取り込みだけかを履歴と差分で確かめる。
     両条件を満たす場合に限り、確認した先端を期待値に`git push --force-with-lease=refs/heads/<branch>:<完全OID> origin :refs/heads/<branch>`で消す。
     確かめられない場合は消さず、既存の便の未完了の工程に戻る。
     マージ後の工程は、`agent-toolkit:publish-changes/SKILL.md`「公開工程の続行不能からの再開」のとおり未完了の工程だけを再開する。
     ユーザーの権限や操作が要る原因のときだけUWIにする。
   - 完了条件: 下の報告の項目がすべて埋まっている。

返す報告に含める項目: 便と締切、候補のOIDとCIのrun、release branchと採番の結果、PRのURL、マージコミットの完全OID、`master`のCIとReleaseのrunの結果、統合先への取り込みの結果。
環境別の公開OIDと両サービスの確認結果、登録した案内UWIとユーザーにしかできない残作業も含める。
