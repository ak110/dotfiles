# 運用機能: process-loopの検証

[運用機能の詳細](operations.md)

process-loopを変えた時に、個別の試験に加えて行う確認の手順である。
設計の理由は[process-loopの設計記録](design-process-loop.md)にある。

## 実キューでの試走

試走は`atk wi process-loop run`をtmuxで起動し、ユーザーが画面で見る。

1. process-loop画面にオーケストレーターの発話が時系列で出続け、ワークアイテム画面が既定のまま開く。
2. 担当のturn終了からオーケストレーターの次の発話までが2分以内で、取りこぼしが0件（待機記録の行数とオーケストレーターへ送った伝言の数を突き合わせる）。
3. 12月6日に状態機械が止まった3場面（担当がWIを採用済み、統合時の追随merge、試験の生成物）で、オーケストレーターが`atk lane`の出力から判断して先へ進む。
4. 交代を1回以上起こし（上限を一時的に下げる）、後任が前任の作業を登録とGit、未完了の公開記録から読み直して続ける。
   登録回収済みの公開も含め、`process-loop/publications/*/pending.md`から監視・反映を再開し、送信を繰り返さないことを確認する。
   同じ担当へ同じ指示を二重に送らない。
5. `/intervene`から`tell`した伝言にオーケストレーターが応じ、その応答が画面に出る。
6. 配布物を更新してスーパーバイザーが起動し直し、オーケストレーターが区切りで交代する。
   公開を担当しない環境でも、定期の仕事が`update-dotfiles`で反映し、後任のオーケストレーターが反映後のバージョンで動く。

## 隔離した代表経路の通し確認

process-loop（スーパーバイザー・オーケストレーターのスキル・`atk lane`・agents_server）を変えたときは、個別の試験に加えて代表の1経路を隔離環境で通す。
通常の配送と交代の試験は`supervisor_test.py`と`process_loop_paths_test.py`にある。
応答喪失と再起動、別項目の配送、前任の書き込み解放と交代は`supervisor_delivery_test.py`で隔離して確かめる。
CLIの応答の区別は`runner_test.py`、外部の失敗と点検順の組合せは`supervisor_interleaving_test.py`で確かめる。
これらの試験は偽の外部操作や隔離した記録を使い、稼働中のオーケストレーターには送らない。
上の試走は実キューで人が画面を見るもので、同じ条件で再実行できない。
実プロセスの試験（`live_agents`）にしない理由は、オーケストレーターと担当がLLMで1回の実行に数十分と利用枠を使う見込みであることと、隔離の準備（キュー、対象リポジトリ、設定）をpytestへ固定すると試走で見つかる手順の変化に追随する保守が増えることである。
合否はLLMの発話でなく下の事実で決めるので、手で実行しても判定の確かさは変わらない。

準備と起動は次のとおりにする。
検証する作業ツリーのルートで、`R`に新しい一時領域の絶対パスを入れ、1つのシェルで順に実行する。

1. 保存先を隔離する。
   `AGENT_TOOLKIT_STORAGE_ROOT`で保存先をまとめて付け替え、キューの場所を`AGENT_TOOLKIT_PRIVATE_NOTES`で示す。
   `XDG_STATE_HOME`などを個別に変えると、一部だけの付け替えとして`atk`が拒否し、miseの信頼の記録も参照できなくなる。
   `HOME`と各エンジンの設定ディレクトリは、認証のため隔離しない。
   エージェントの会話から実行する時は、その会話の印も外す。

   ```bash
   unset AGENT_TOOLKIT_DELEGATED_SESSION AGENT_TOOLKIT_OWNER_SESSION AGENT_TOOLKIT_DELEGATED_LAUNCH_KIND \
     AGENT_TOOLKIT_DELEGATED_PLUGIN_ROOT AGENT_TOOLKIT_AGENTS_SERVICE_SCOPE AGENT_TOOLKIT_RUNTIME_DATA
   export AGENT_TOOLKIT_STORAGE_ROOT="$R/state" AGENT_TOOLKIT_PRIVATE_NOTES="$R/notes"
   ATK="$PWD/agent-toolkit/scripts/atk"
   mkdir -p "$R/bares/team" "$R/state"
   git init -q "$R/notes"
   ```

   以降の`atk`は、この環境のまま`"$ATK"`で実行する。
   下の合格条件にある状態領域は`$R/state/state/agent-toolkit`である。

2. 対象リポジトリと、そのpush先のbareリポジトリを作る。
   `atk`はURLの形のoriginだけを受け付けるため、実在しないホストのoriginを付け、対象リポジトリの`core.sshCommand`で通信をbareへ向ける。
   実案件のリポジトリ、公開、常時の駆動（systemdのunitなど）を使わない。

   ```bash
   cat > "$R/ssh-to-bare" <<'EOF'
   #!/bin/sh
   # Gitが最後の引数で渡すコマンドを、手元のbareリポジトリの置き場所で実行する
   for command; do :; done
   cd "$(dirname "$0")/bares" && exec sh -c "$command"
   EOF
   chmod +x "$R/ssh-to-bare"
   git init -q --bare -b main "$R/bares/team/alpha.git"
   git init -q -b main "$R/alpha"
   git -C "$R/alpha" config core.sshCommand "$R/ssh-to-bare"
   git -C "$R/alpha" remote add origin git@sandbox.invalid:team/alpha.git
   printf '# alpha\n' > "$R/alpha/README.md"
   git -C "$R/alpha" add README.md
   git -C "$R/alpha" commit -q -m "chore: 初期化"
   git -C "$R/alpha" push -q -u origin main
   "$ATK" config repos add "$R/alpha" --edit allow --process-loop --path "$R/alpha" --platforms linux
   ```

   登録の出力に`sandbox.invalid/team/alpha`が出ることを確かめる。

3. 互いに独立した小さなAWIの原稿を2件作り、まず1件目だけをキューへ置く（2件目は手順5で1件目のレーン担当の起動を観測した後に投入する）。

   ```bash
   for name in one two; do
     printf '%s\n' '---' 'kind: feature' '---' "# $name.txtを加える" '' '## 反映内容と反映先' '' \
       "- リポジトリの直下に、内容が\`$name\`の1行だけの\`$name.txt\`を加える。" '' '## 完成条件' '' \
       "- \`$name.txt\`の内容が\`$name\`の1行である。" > "$R/$name.md"
   done
   "$ATK" wi add --body-file="$R/one.md" --target-repo="$R/alpha" --source=agent
   "$ATK" wi list --state=processable --selection-candidates --configured-repos
   ```

   1件目が`$R/notes`にあり、`git -C "$R/alpha" ls-remote origin`がmainを返すことを確かめる。
4. 定期の仕事のうち、実環境の`~/dotfiles`を更新する`dotfiles-update`を止める。
   `HOME`を隔離しないため、止めないと、起動の約30分後に新しい公開候補を実環境へ反映する。
   実施時刻を1日先として記録し、試走の間に期日が来ないようにする。

   ```bash
   mkdir -p "$R/state/state/agent-toolkit/process-loop/supervisor"
   printf '{"dotfiles-update": {"at": %s}}\n' "$(($(date +%s) + 86400))" \
     > "$R/state/state/agent-toolkit/process-loop/supervisor/periodic.json"
   ```

   `"$ATK" wi process-loop status`の`記録:`の行が、このディレクトリを示すことを確かめる。

5. `"$ATK" wi process-loop run --launched-code`を前景で起動する。
   agents_serverと担当も作業ツリーの配布物で動く。
   `--launched-code`がないと、スーパーバイザーは作業ツリーの隣の`.local-plugin-marketplace`の公開中の配布物へ移る。
   起動直後に手順1の環境を設定した別のシェルから`"$ATK" wi process-loop tell`で、レーンは同時に1本までとし1本のレーンに1件だけ割り当てると伝える。
   1件目のレーン担当の起動を観測したら、同じ別のシェルから`"$ATK" wi add --body-file="$R/two.md" --target-repo="$R/alpha" --source=agent`で2件目を投入する。
   レーンが生きている間（担当の起動から`integrated`の報告まで）に`"$ATK" lane delete --list --session-id <スーパーバイザーの会話ID>`も記録する。
6. 2件目の選定を観測するか60分たったら、同じ別のシェルから`"$ATK" wi process-loop stop`で止める。
   管理サービスは、一時領域を消す前に`.claude/skills/verify/SKILL.md`「後始末」の隔離した保存先の手順で止める。
   その手順の`<R>`には、この節の`$R`ではなく`$AGENT_TOOLKIT_STORAGE_ROOT`の値（`$R/state`）を入れる。

次のすべてを1回の実行の記録で対応付けられれば合格とする。

1. スーパーバイザーの状態（状態領域の`process-loop/supervisor/state.json`）の`orchestrator`にオーケストレーターの会話IDがあり、オーケストレーターがスーパーバイザーの起動で動いた。
2. レーンが生きている間に記録した`atk lane delete --list --session-id <スーパーバイザーの会話ID>`に1件目のWIのレーンがある。
   `$R/notes`（private-notes）のcommit履歴で、そのWIの所有がレーン作成直後はスーパーバイザーの会話ID、担当の着手後は担当の会話ID（`kind: delegate`）である。
3. 担当の登録（状態領域の`agents-server/sessions/<担当の会話ID>.json`）の`launcher_session_id`が、起動の経路と合う。
   `atk agents start`ならスーパーバイザーの会話ID、MCPならその時のオーケストレーターの会話IDである。
   どちらの担当へもオーケストレーターが追送できる。
4. 担当のturn終了が待機記録に連番Nの行（`recipient`がスーパーバイザーの会話ID）として出て、オーケストレーターの発話記録（`atk agents logs <オーケストレーター> --verbose`）のスーパーバイザーの伝言に`[end-N]`が1回だけある。
   同じ`[end-N]`が再び届いたときにオーケストレーターが処理を重ねていない。
5. その伝言の後のオーケストレーターのturnで2件目が選定され、1件目と同じWIのレーンが2本目に作られていない（二重選定0件）。
6. レーンのブランチ先端と担当の報告（`atk lane report`）が一致する。

スーパーバイザー・オーケストレーター・担当の起動か回収を手で代行した実行（偽の操作、手で発行した`atk agents wait`、手で送った伝言）は合格に数えない。
記録には、起動したCLIのバージョンと作業ツリーのHEAD、各会話ID、WIとレーン、待機記録の連番、各項目の観測値、所要を残す。
不合格と未回収は`agent-basics:bugfix`で原因を診断し、修正をAWIとして登録する。

## 並列度の比較

並列度は同時に動いた担当の数でなく、検収を通った成果で比べる。
並行数はオーケストレーターが選ぶ（`agent-toolkit:process-wi/references/selection.md`「レーン分けと配分」）ので、比較では`tell`かオーケストレーターの作業契約で上限を固定し、単一レーン（1本）と複数レーン（例: 3本）を同じ条件で実行する。

- 条件: 同じ基点のリポジトリ複製と同じAWIの集合（互いに独立な組と同じファイルに触れる組を混ぜる）、同じ観測窓（例: 3時間）、同じモデル構成（`atk config show`の工程別の候補）、同じ検収条件（実行レビューの合格と統合）。
- 記録: 観測窓の内に独立検収を通った件数、完了WI当たり費用（`atk run-script cost-metrics`を隔離したprivate-notesと観測窓に当てて集計）、レーンの待ち（担当の起動からturn終了までと、統合待ち）、統合の衝突の件数、二重選定と書き込みの競合の件数、未回収と失敗。
- 基準は試行の前に記録する。
  基準は、複数レーンが単一レーンより多く通した件数の下限と、完了WI当たり費用の上限の2つとし、二重選定と書き込みの競合が0件であることを合格の前提にする。
- 判定:
  - 複数レーンが基準を満たせば、スキル「選定」の並行数の基準を保つ。
  - 満たさず単一レーンが同等以上なら、並行数の基準の見直しをAWIとして登録する。
  - 両方とも満たさなければ、待ちと競合の記録から律速を`agent-basics:bugfix`で診断し、対処をAWIとして登録する。
- 完了が0件の条件と代表経路が通らない条件は比較の結論に使わず、単価も算出しない。
  未回収と失敗は原因を診断し、修正をAWIとして登録する。

## 代表経路・並列度・更新の確認の結果（2026年12月21〜22日）

本書の手順と、各項目に書いた方法で確かめた結果を示す（WI `20261207-013218-001.md`）。
会話IDなどの細かい記録は、同じWIにある。

- **隔離した代表経路**: 3回目の実行（euryale、12月22日）で合格条件の6項目がそろった。
  1回目は準備の手順、2回目は合格条件2と5が今の動作と合わず、手順を直した。
- **並列度**: 複数レーンが基準を満たしたため、並行数の基準を保つ。
  circeで同じ小さいAWI 40件（対象commit `52d45e1488`、1本のレーンに2件ずつ）を45分を上限に流し、検収を通った件数は1本が26件、3本が34.9分で全40件、完了WI当たりのコストは1本が0.949ドル、3本が0.833ドルだった。
  二重選定と書き込みの競合は、どちらも0件だった。
  試行の前に決めた基準は、3件以上多く通すことと、コストが1.25倍以下であることである。
  3人の担当が同時に動いたのは約9分である。
  小さいAWIでの1回だけの実行なので、大きい変更や、重い検証が律速の作業には当てはめない。
- **更新と後任のバージョン（Linux）**: 公開を担当しないcirceで、12月21日02:39から22日14:55までに定期の仕事が73回動いた。
  更新の成功が29回、差分なしが42回、失敗が2回で、差分なしの回は`update-dotfiles`を起動していない。
  理由が「配布物の更新」の後任は、直前に反映した公開commitのバージョンを読んでいた（例: 08:22に`d9aa3d1bbe`を反映し、08:35に起動した第20世代が2.389.0.16570を読んだ）。
  失敗の2回とも巡回は続き、オーケストレーターが原因を調べて、次の実行の成功まで確かめた。
  12月21日は、オーケストレーターが自分のturnの中で`update-dotfiles`をやり直し、turnは最後まで続いた。
- **更新と後任のバージョン（Windows）**: sthenoの通常ユーザー権限で、一時複製と隔離した保存先を使って確かめた。
  配布物を2.390.0.16591から2.390.0.16603へ替えると、スーパーバイザーが起動し直し、「配布物の更新」で起動した後任が16603を読んだ。
  交代を待つ時間（`DISTRIBUTION_MIN_AGE_SECONDS`と`DISTRIBUTION_QUIET_SECONDS`）だけは、試すために短くした。
  sthenoのprocess-loopは常駐していないため、定期の仕事がsthenoの`~/dotfiles`を実際に更新するところは確かめていない。
- **照会の失敗と時間切れ**: 両OSで、偽の更新コマンドと届かないoriginを使い、どちらも失敗としてオーケストレーターへ渡ることを確かめた。

隔離した環境で配布物の更新を試す時は、配布物を公開した後に、管理サービスも公開する。
それには、`pytools/_internal/warmup_agents_server.py`の`_check_startup`へ、試す配布物の`agents_server_mcp.py`の起動コマンドを渡す。
同じファイルの`run()`は、登録済みの主checkoutと導入済みの配布物を対象に選び、実環境の配布物を公開しうるので使わない。
管理サービスを公開しないまま始めると、管理領域が最初の配布物専用に固定され、後任が前の配布物を読む。

## 利用枠の配分の実例（2026年12月8日）

並行数と枠の配分の判断の本体は`agent-toolkit/skills/delegate/roles/allocation-review.subagent.md`「配分の基準」にある。
process-loopの「選定」はそれを参照するだけにする（process-loopの`SKILL.md`は文書量の上限に近いため）。
機械的な仕組み（レーン数の自動調整など）だけで決める案は、仕様がエンジンやアカウントごとに違い変わりやすいため、ユーザーの求めで採らなかった。
第51世代のオーケストレーターの判断（`contract.md`のdir-27、2026-12-08 22:17）を、判断の型の実例として残す。

- 観測: 22:13のClaude週次枠は残量49%、週の経過40.6%で、上限到達の見込みは12/11 15:41だった。
- 判断: 消費を0.75%/hから、持続できる0.49%/hへ約2/3に減らす。
  保護は越えない（越えると12/11〜13に全停止する見込みだった）。
  律速のレビューへ枠を優先し、レーンは3本のまま、起動できたら溜まった組を1回のレビューにまとめて新しいWIの実装より先にする。
  判定のためだけの重い探索と、待つだけのturnの往復を減らす。
  定期の仕事ごとに`atk config usage`を読み、使用率が経過の+5%以内で見込みが閾値以下なら4本目を検討する。
