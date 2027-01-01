---
name: release-dotfiles
user-invocable: false
description: >
  dotfilesリポジトリでリリースブランチを作り、`master`へのリリースPRを作成・マージするとき、
  定時の便と緊急便の判定と実施を`agent-toolkit:atk-mode`の作業`process-wi`または公開まで認可された協調モードで行うとき、
  リリース後に常時稼働する`atk serve`へ反映するときに起動する。
---

# dotfilesのリリース運用

守る結果: 必須CIと退行確認を通った変更だけを定時または緊急便でユーザー環境へ届け、不具合配布や認可外公開を防ぐ。
リリースは`develop`の取り込みを止めずに進める。
CIが成功した`develop`のコミットを起点に`release/<名前>`を作り、採番のコミットはそのブランチだけに積み、PRは`release/<名前>`から`master`へ出す。
公開範囲はユーザーの明示の指示に従う。
対象は`agent-toolkit:atk-mode`の作業`process-wi`と、`operate-ak110-projects`「リリース運用」の恒常的な認可か明示の指定で公開まで担当する協調モードである。
オーケストレーターはprocess-wiを進めるメインを指し、公開を委譲するときは公開担当に本書の工程1から8を割り当てる。
process-loop（`atk wi process-loop run`）では、緊急便はオーケストレーターが公開担当を起動する。
統合先へのリリースの取り込みとそのプッシュは途中の許可制にせず、`merge-pr`手順5の2が今の値と比べる許可の条件を公開担当の起動時の入力で渡す（定時便は`.claude/skills/release-dotfiles/scheduled.md`「developへの取り込みの許可」）。
ブランチの設計と便の締切の根拠は`docs/development/design-release.md`にある。

## 便

| 便 | 締切 | 載せる候補 |
| --- | --- | --- |
| 8:00 | 7:00 | 締切までにプッシュ時のCIが成功した`develop`の最新のコミット |
| 12:00 | 11:00 | 同上 |
| 17:00 | 16:00 | 同上 |
| 22:00 | 21:00 | 同上 |
| 3:00 | 2:00 | 同上 |
| 緊急便 | 判定した時刻 | 進行に支障が出る不具合の修正を含み、プッシュ時のCIが成功した`develop`の最新のコミット |

時刻はホストのローカル時刻とする。
常駐の定時便は公開担当の場所で締切後にスーパーバイザーが公開担当を起動する。
起動の時刻・締切・手順書は`pyproject.toml`の`[tool.agent-toolkit.scheduled-release]`が決めるので、変える時は上の表と一緒に直す。
締切と記録先が渡されたときだけ、記録方法は`.claude/skills/release-dotfiles/scheduled.md`に従う。
進行に支障が出る不具合を直すWIが`master`へ未反映のときは、便を待たず緊急便を始める。
緊急便は、そのWI本文で進行に支障が出る不具合の修正だと確かめたときだけ進める。
進行中の緊急便があれば重ねない。
オーケストレーターの居ない協調モードでは、公開担当が締切の時刻か緊急便の要否を確かめたときに工程1から始める。

## 各ホストへの反映までの状態の見方

リリースから各ホストへの反映までの段と、今の状態の見方を示す（登録から公開までは`docs/development/design-process-loop.md`「要求の登録から公開・振り返りまで」）。

| 段 | 決める人 | 何を見て決めるか | 結果を書く先 | 今の状態の見方 |
| --- | --- | --- | --- | --- |
| 定時便の`master`へのリリース | 公開担当の場所のスーパーバイザーが締切後に起動する公開担当 | 便の締切、`develop`のプッシュ時のCIの成功 | リリースPR、`scheduled-releases.json` | `atk wi process-loop status --local`の「記録:」のディレクトリにある`scheduled-releases.json`、`gh pr list --base master --state all` |
| 緊急便の`master`へのリリース | オーケストレーターが起動する公開担当 | 進行に支障が出る不具合の修正、`develop`のプッシュ時のCIの成功 | リリースPR | `gh pr list --base master --state all` |
| `develop`を追跡するホストへの反映 | 公開担当と、常駐する場所ではprocess-loopの定期の仕事`dotfiles-update` | `develop`の公開OIDとそのCIの成功、各ホストの前回の更新のログ | 配布物と稼働中のサービス | ホストごとに`atk serve versions --published <公開OID> --published-branch develop`と`update-dotfiles logs` |
| `master`を追跡するホストへの反映 | 公開担当（手順の工程7） | マージ後の`master`の公開OID | 配布物と稼働中のサービス | ホストごとに`atk serve versions --published <公開OID> --published-branch master` |

接続元以外で`develop`を追跡するホストへの反映は、`docs/development/operations-services.md`「公開単位ごとの反映と稼働中のバージョンの確認」の手順3に従う。

## 手順

工程5の起草と投稿前レビューの試行結果は`docs/development/audit-records-norm-trials.md`「.claude/skills/release-dotfiles/SKILL.md：手順：2026年12月30日」にある。

各工程は完成条件を満たしてから次へ進む。
失敗した工程は自動で再試行もロールバックもせず、工程8に従う（工程6でマージした後の失敗は、`merge-pr/SKILL.md`「失敗時の対応」に従って直して続ける）。

1. 候補を選ぶ。
   本書と同じ世代のチェックアウト（以下、ツールのチェックアウト。統合先など）を使う。
   そのルートで`uv run --frozen python scripts/release_dotfiles.py candidate --cutoff <締切の時差付きISO 8601>`を実行する。
   `candidate`と`prepare`は公開担当の判定を通った時だけ進む。
   originに`release/*`が1本でもあれば新しい便を始めず、表示されたブランチとopen PRの対応を確かめて工程8から再開する。
   緊急便では判定した時刻を締切に渡し、項目が示すWIごとに`--require-wi <WI名>`を付けて、その修正を含む候補だけを選ぶ。
   修正のCIが未完了なら`candidate`は`null`になり、CIの完了後に判定し直す。
   - 完成条件: 出力の`candidate`が完全OIDで、`ci_run`がそのOIDの成功したプッシュ時のCIを指し、下の既知の退行の確認で該当がない。
   - `candidate`が`null`（終了1）なら、理由を記録してこの便を終える。
     未反映の変更が締切の後に入っただけなら次の便で扱う。
   - 常駐環境の利用停止を防ぐため、定時便・緊急便とも既知の退行を含む状態は`master`へ入れず手前コミットの選定・取消・修正待機から選ぶ。
     対象は、候補に含まれるコミットが混入させ、`master`を追跡する常駐環境の通常の利用（`scripts/golden_paths.json`の主要な流れを含む）を止めるか誤った結果にする、報告済みの不具合である。
     WIの状態（inbox・processing）ではなく、その退行を直すコミットが候補に含まれないことで未修正と判定し、処理中のAWIやレーンで完了して未取り込みの修正も対象に含める。
     報告済みの退行は、dotfilesの未終了のAWI（`atk wi list --summary-only --type awi --target-repo github.com/ak110/dotfiles`。inbox・processing・hold）から探す。
     CIで成否が揺れた試験の未終了のAWIは、候補に含まれる変更が原因の製品の不具合と分かったか、その疑いが証拠に出ているものだけを退行に含める。
     原因の調査が終わっていないことだけでは便を止めず、調査は並行して進める。
     候補より後に`origin/develop`へ入った修正（工程1の出力の`fixes_after_candidate`）も読む。
     再開した便（前回の出力が返る）と、`merge-pr`手順4でやり直す時は、`git fetch origin develop`の後に`git log --format='%h %s' <候補>..origin/develop`の`fix`を読む。
     退行を述べる項目は本文を読み、原因のコミットが候補に含まれ、修正のコミットが含まれないかを`git merge-base --is-ancestor`で確かめる。
     該当したら、退行を含まない手前のプッシュ時のCI成功コミットを候補にする、`develop`で退行のコミットを取り消して候補を作り直す、修正を含む候補を待つ、から選ぶ（急ぎの修正を届けるときは待つ以外の案を先に比べる）。
     報告されていない不具合はプッシュ時のCIと主要な流れの試験が見つける前提とし、この確認で探すのは報告済みの退行だけとする。
2. 採番の種別を決める。
   採番が要るプラグインは工程1の出力の`plugins_to_bump`が示す。
   判定の材料は`plugin_changes`にプラグインごとにある（差分の量、追加・削除・改名したファイル、Markdownの見出しの増減、`description`を変えたファイル、コミット）。
   それぞれの種別は`.claude/skills/agent-toolkit-edit/references/distribution.md`「配布時の採番」で決める。
   - 完成条件: 挙がった全プラグインに種別と根拠（差分の要約）がある。
3. リリースブランチを作る。
   先に、ツールのチェックアウトのルートで`uv run --frozen python scripts/check_function_hooks_types.py --find`を実行し、`prepare`が使う型の有無だけを確かめる。
   終了2なら、出力の(1)で型を用意してから、終了0を確かめて進む。
   用意できなければ`prepare`へ進まず、理由を記録して工程8に従う。
   ツールのチェックアウトのルートで`atk trial-worktree create <managed-temp内の絶対パス> --base <候補のOID>`（run-commandsの「試行用worktree」）を実行して作業ツリーを作る。
   作った作業ツリーでは、`.claude/skills/develop-dotfiles/SKILL.md`「作業ツリーの準備」に従ってmiseの信頼登録と`make sync`をする。
   続けて、ツールのチェックアウトのルートで`uv run --frozen python scripts/release_dotfiles.py prepare`を実行する。
   引数は`--worktree <作業ツリーの絶対パス> --candidate <OID> --branch release/<YYYY-MM-DD>-<HH> --bump <プラグイン>=<種別> ...`とする。
   緊急便のブランチは`release/<YYYY-MM-DD>-urgent-<HHMM>`とする。
   このコマンドは公開済み`master`を取り込み、採番と生成物の同期をコミットしてから`plugin-version`のチェックを実行する。
   続けて候補の作業ツリーで、`function-hooks-types`と`claude-plugin-validate`を確かめてからプッシュする。
   この2つはコマンドの中で動くため、先に手で実行しない。
   止まった時だけ`.claude/skills/develop-dotfiles/references/verification-publishing.md`「公開前チェックとCIだけが実行するチェック」を読む。
   チェックごとに、同じツリーと同じ実行環境での確定成功だけを再利用する。
   未実行や暫定成功のままではプッシュせず、診断とrun IDを記録して原因を直し、採番前の候補から新しい作業ツリーでやり直す。
   このプッシュには`agent-toolkit:publish-changes/SKILL.md`「プッシュ前」のドライランと「CIの待機」のbaseline作成を適用しない。
   - 完成条件: 出力の`head`が`origin/release/<名前>`の先端と一致する。
   - 一致を確かめた後、`atk trial-worktree finish <ID> --expected-path <作業ツリーの絶対パス> --discard`で回収する（`prepare`がHEADを進めるため、`--discard`がないと保持される）。
     一致しない時と`prepare`が失敗したときは回収せず、工程8に従う。
4. リリースブランチのCIを待つ。
   `head`のプッシュ時のCIを`agent-toolkit:publish-changes/SKILL.md`「CIの待機」で待つ。
   工程3のプッシュにはbaselineがないため、`head`を`--wait-sha`へ渡す。
   `--ref`には`refs/heads/release/<名前>`を渡す。
   リリースブランチのプッシュは全ジョブを実行し、その成功がマージ後の`master`のCIで再利用される。
   手元で`全体検証`を重ねない（候補のOIDで成功したCIと、このrunが根拠である）。
   CIの成功を受けて、`release-rust-binaries.yaml`が、`head`のソースに対応するatk-launcherとstatusLineのリリースをマージ前に公開する（同じソースのリリースがあれば作らない）。
   `master`を追跡するホストはマージ直後から取り込んだソースに対応するリリースを名指しで取得し、なければ`update-dotfiles`の失敗にするため、公開を確かめてからPRへ進む。
   - 完成条件: `head`のプッシュ時のCIが成功し、ツールのチェックアウトのルートで`uv run --frozen python scripts/release_dotfiles.py release-assets --head <head>`が終了0である。
   - `release-assets`が非0なら、`release-rust-binaries.yaml`の`workflow_run`のrunを確かめる。
     runの`headBranch`と`headSha`は`master`の先端を示すので、リリースブランチのCIのrunの完了時刻以降に作られたrunから選ぶ。
     表題は`(release/<名前>, push)`で終わる。

     ```sh
     gh run list --workflow release-rust-binaries.yaml --event workflow_run --created ">=<完了時刻>" --json databaseId,displayTitle,createdAt,status,conclusion
     ```

     実行中なら完了を待って再実行し、数分待ってもrunがないか失敗していれば工程8に従う。
   - 失敗したら`agent-toolkit:publish-changes/SKILL.md`「CI修正」で修正を`develop`へ取り込み、次の便か緊急便で新しい候補から作り直す。
     未検収の差分を混ぜないため、リリースブランチへは直接修正を積まない。
5. リリースPRを作る。
   同じheadとbaseを持つopenなPRを確かめ、1件なら再利用し、複数なら番号とURLを報告して止まる。
   0件なら、タイトルは変更の内容が分かる表現にし（バージョンや便の時刻を入れない）、本文は`agent-toolkit:delegate/SKILL.md`「日本語の起草と書き直し」に従って`write`の担当へ起草を任せ、一時領域へ保存する（`write`の担当を起動できない時は理由を報告に残す）。
   起草依頼には、工程1の出力の`release_notices`（変更を作った担当が頼んだ案内）と、次の条件をそのまま渡す。
   - `release_notices`があれば、最初の章の前に、全部をそのままの文で載せる。
     事実と違うと確かめた案内だけは、正しい文に直し（操作が要らなくなっていれば外し）、理由を報告に書く。
   - 読み手は`atk`の用語と普段の`update-dotfiles`による更新を知っているユーザーとし、変更説明の基準は`agent-basics:writing-standards/SKILL.md`「人が読む部分」に従う。
   - 本文は普段の更新と違う操作が要る時だけ冒頭へ短く示す（通常の`update-dotfiles`だけで済む時は書かず、冒頭のコミットIDやバージョンの一覧も書かない）。
   - 変更の種類ごとに章を分け、エンドユーザーに影響する変更を先頭の章に置く。
   - 読み手の判断に関わる変更を選び、末尾まで1項目に1件ずつ、何がどう変わったかを具体的に書く。
     文書や試験も、どの手順や試験をどう変えたかを伝える必要があるものだけを個別に書き、残りの総括は省く。

   作成の直前に`agent-toolkit:review-external-writes/SKILL.md`を読み（タイトルも文面ファイルへ含め、`投稿先と目的`へ上記の読み手を渡す）、headを`release/<名前>`、baseを`master`としてPRを作る。
   - 完成条件: PRのURLがあり、PRの`headRefOid`が工程3の`head`と一致する。
6. PRの完全なURLと工程1の候補の完全OID、冒頭の取り込みの許可の条件（受けたとき）を渡して`merge-pr`を起動する。
   `merge-pr`がマージ、統合先へのリリースの取り込みとその `origin/develop` への公開、リリースブランチの削除、`master`のCIと配布物のReleaseの検収まで行う。
   - 完成条件: `merge-pr`がマージコミットの完全OIDと、統合先への取り込み（`atk run-script merge-release`の結果）、`develop`の公開OIDとCI結果、または未完了の工程と担当・再開条件を返している。
7. `.claude/skills/develop-dotfiles/references/verification-publishing.md`「一時ブランチの片付け」を行い、利用環境へ反映する。
   `master`を追跡するホストでは`update-dotfiles`から稼働中のバージョンの確認まで行う。
   `develop`を追跡するホストでは、工程6で公開した取り込み込みの`develop`のCIが成功した後、稼働中のバージョンを確かめる。
   手順は`docs/development/operations-services.md`「公開単位ごとの反映と稼働中のバージョンの確認」に従い、ホストごとの追跡ブランチに対応する公開OID・配布物のバージョンを渡す。
   反映に失敗したら`agent-toolkit:publish-changes/SKILL.md`「公開工程の続行不能からの再開」に従う。
   - 完成条件: 各対象ホスト（同節の手順3で見送ったホストを除く）で、追跡ブランチに対応する公開OIDを渡した同節の手順4の`atk serve versions`が、すべての対象サービス（ない時は作業ツリー）で一致を返す。
     同節の手順4で対象外と判定したサービス（常駐させない端末の`atk serve`など）は理由を記録する。
8. 結果を分けて報告する。
   - 従来の操作で直る不具合は、公開した配布物の機能を確かめた証拠と工程7の範囲を報告する。
     証拠が足りなければ、公開した配布物を対象にした試験、CI、認可済みで到達できる環境で先に確かめる。
   - 使い方と見た目の変更は、`develop`への公開で知らせてあるので、便では通知しない（`agent-toolkit:publish-changes/SKILL.md`「使い方が変わる変更」）。
     放っておくと使えなくなる機能かなくなるデータがある時だけ知らせる。
     知らせ先は、対話と単回実行では起動元の会話の完了報告か報告用UWI、process-loopでは通知UWIとする（`agent-toolkit:draft-wi/references/draft-uwi.md`「通知UWIの届け方」）。
     自動で更新される環境に`update-dotfiles`の実行を頼まない。
   - ユーザーの操作は、通知UWIと報告用UWIに入れない。
     ユーザーにしかできない作業が必須なら、試験・CI・認可済みの環境で代替できない理由と残る操作だけを、`agent-toolkit:draft-wi/references/draft-uwi.md`「ユーザーへ操作を依頼する場合」で依頼する。
   - 途中で止まった場合は、止まった工程、外部の状態（ブランチ、PR、run）と再開に必要な情報を記録する。
     マージ前に止まって候補を作り直す場合（工程4の失敗など）は、古いリリースブランチを片付けてから次の便か緊急便で工程1から判定し直す。
     open PRがなく、取得した先端のうち`origin/develop`にないコミットが採番と`master`の取り込みだけかを履歴と差分で確かめる。
     両条件を満たす場合に限り、確認した先端を期待値に`git push --force-with-lease=refs/heads/<branch>:<完全OID> origin :refs/heads/<branch>`で消す。
     確かめられない場合は消さず、既存の便の未完了の工程に戻る。
     マージ後の工程は、`agent-toolkit:publish-changes/SKILL.md`「公開工程の続行不能からの再開」のとおり未完了の工程だけを再開する。
     ユーザーの権限や操作が要る原因のときだけUWIにする。
   - 完成条件: 下の報告の項目がすべて埋まっている。

返す報告に含める項目: 便と締切、候補のOIDとCIのrun、リリースブランチと採番の結果、PRのURL、マージコミットの完全OID、`master`のCIとReleaseのrunの結果、統合先への取り込みの結果。
環境別の公開OIDと`atk serve versions`の確認結果、知らせた内容と届け先、ユーザーにしかできない残作業も含める。
