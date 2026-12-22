# レーンの統合と検証

守る結果: 実行レビュー済みの候補と合成後の組み合わせを確実に検証し、他レーンの変更との衝突や未検証コードの混入を防ぐ。

## 統合準備での行数検査

マージするレーンの担当は、候補を確定して準備完了を返す前に、候補の作業ツリーで比較先の完全OIDを指定した行数検査の成功記録を用意する（本書「統合準備の起動例」）。
候補HEAD・比較先・引数が一致する成功記録があればその`record_path`を受理する担当へ渡し、入力が変わったときだけ実行し直す。
受理する担当は原本の`git_head`が統合入力HEAD、`git_status`が空配列、`wrapper_exit_code`と`child_exit_code`が0で、`argv_digest`が現在の統合先の完全OIDを入れた引数列と一致することを確かめる。
上限・例外は統合時と同じとし、合成後の検査を準備の検査で代えない。

## 統合の最終検証

統合時とpush前に手元で回す検証は、`agent-toolkit:publish-changes/SKILL.md`「検証とCI」手順3の比較で選ぶ。
本節と`.claude/skills/develop-dotfiles/references/verification-publishing.md`の公開前の手順は、dotfilesでその比較に使う事実と、事実が変わらない間の既定の選択を示す。

- 統合先の前進や周辺変化による不整合を見逃さないため、統合時の検証は統合準備・統合時のいずれも同一HEADの過去成功を再利用せず毎回判定する。
  例外は失敗で終わった実行の直後の再実行だけで、同じHEADでその実行が成功させた検査を省く（本書「失敗後に直した候補の再実行」）。
  試験の選定条件と例外、失敗後に対象を絞る条件と全体へ戻る条件、所要の観測は本書「統合時の検証の実装と観測」に従う。
- 統合の後に`develop`へpushしたcommitのCIが全体を検証し、developを追跡するホストはCI成功の後に`update-dotfiles`で反映する。
  失敗した版を他のレーンへ取り込まず、`.claude/skills/develop-dotfiles/references/verification-publishing.md`「公開した変更でCIが失敗したとき」に従う。

1. 統合する担当は、統合先の最新内容へ追随した候補をcommitし、process-wiの統合条件を満たして`atk lane integrate`を実行する。
   レーン固有の検証は、統合時の検証も候補のCIも覆わない検証（受入の操作、候補のCIを通さない変更での画面試験など）とし、なければ変更ファイルに当てる最も軽い検査（文書だけの変更なら文書のlint）とする。
   `atk lane handoff`で公開担当へ渡すレーンは、手順2の`scripts/ci_candidate.py`と、統合時の検証（`--integration`）を実行しない。
   CI全体は`atk lane handoff`が一時ブランチで通すため、`verification`にはレーン固有の検証だけを含める。
   ほかのレーンは、実行レビューが収束した後に、候補のCI全体を手順2で通す。
   変更モジュールを使う試験はこのCIが実行するため、統合準備では手元で実行しない。
   その結果を`verification`へ含める（統合時の検証`--integration`は候補HEADの成功記録が無いと不合格にする。ただし変更ファイルが重ならず手編集もない統合先取り込みマージでは第一親の成功記録を引き継ぐ）。
   担当は統合の種類によらず、レーン固有の検証を統合準備の報告の前に実行し、成功を`integration_ready`の`verification`へ含める（`agent-toolkit:process-wi/references/lane.md`「レーンの相の報告」）。
   統合の種類で変わるのは、その後のCLIの実行だけである。
   既定の統合ではmanifestの`verification`に入れず、CLIは実行しない。
   `--run-verification`を付ける統合では、同じargvをmanifestの`verification`へ入れ、CLIが統合のときに再実行する。
   このときだけ、同じ候補HEADで済んだ成功をmanifestの`verification_records`へ渡すと、CLIは再実行せずに再利用する。
   次の4行は、どちらの場合もレーン固有の検証のargvに当てる。
   画面試験（`browser`マーカーの試験）は`pyproject.toml`の`addopts`が既定で除くため、ファイル名を並べただけでは0件の選択で終了5になる。
   操作例5（`.claude/skills/develop-dotfiles/references/verification-execution.md`）の引数で渡し、manifestの配列では引用符を除いて`-o`、`addopts=`と書く。
   同じargvに`--collect-only`を付けて1件以上選ばれることを先に確かめ、成功記録は同じargvの`verify-command`で作る（収集は成功記録にしない）。
   マーカーなしの補助試験は通常のpytestとして別に渡す。
   CLIはmanifestの`verification`の空の配列も受け付けるが、`--run-verification`で統合先のmergeが要るときは空だと止まる。
   統合へ進む前に、実行レビュー済みのHEADを`--reviewed-head`に渡した`atk lane integrate --check-only`を常に実行する。
   出力の`project_verification_checks`は、統合時の検証が今の差分で選ぶ検査の名前（まだ実行していない）である。
   名前は`scripts/pyfltr_precommit.py --integration <統合先の完全OID> --list-checks`が、実行時と同じ選択処理から出す。
   `target_contained`が`false`（実行レビュー済みのHEADが統合先の今のHEADを含まない）の時は、`project_verification`が空でも統合時の検証が不要とは限らないため、`next_action`に従って統合先を取り込んだ候補で再検査する。
   `target_contained`が`true`で`project_verification`が空なら、実行する統合時の検証はない。
   空でなければ、そのargvを実行レビュー済みのHEADの作業ツリーで実行し、成功を`integration_ready`の報告へ含める（`agent-toolkit:process-wi/references/lane.md`「レーンの相の報告」）。
   統合時の検証も、`--run-verification`を付けたときだけCLIが統合時に再実行する。
   実行レビューの後に候補が変わる（統合先が進んで統合のときにmergeが入る）と、CLIは新HEADの検証を求めて止まる。
   `--run-verification`を付けると、CLIが統合のときに統合先と合成した候補でmanifestの`verification`と`project_verification`を再実行する。
   付けなければ、CLIの`next_action`に従う。
   `--run-verification`の所要（本書「統合時の検証の実装と観測」の計測と手順2の例外を含む試験範囲）とCPUを2回払う費用を、合成した候補で初めて失敗しうる検査（`verification-sync`など。`--review-static`は合成前の候補で照合する）の失敗を統合のときに直す再レビューと比べる。
   生成物、設定、合成で初めて失敗しうる検査の対象を変えた候補では付け、変更範囲の検証が対象を覆った候補では付けず、選んだ理由を引き継ぎ記録へ残す。
   レーンの差分（`git diff --name-only <統合先の完全OID>...HEAD`）が`.claude/skills/*/SKILL.md`のfrontmatterの`verifies`に当たるときは、比較に依らず`integration_ready`の前に次を済ませる。
   そのスキルの網羅検査を再実行し、`uv run --frozen pyfltr verification-sync --update <スキルのパス>`で`verified-digest`を更新してcommitする。
   その後`uv run --frozen python scripts/pyfltr_precommit.py --review-static <統合先の完全OID>`で照合を通す。
   `atk run-script lane-run`のレーンでは、手順2と、その前の`--review-static`を`scripts/lane_candidate.py --integration`がまとめて実行する。
2. 実行レビューが収束したら、`integration_ready`の報告の前に、レーンの作業ツリーで`uv run --frozen python scripts/ci_candidate.py`を実行する。
   このコマンドは、変更にCI全体が要るかを判定し、要るレーンを統合先ごとに1本ずつ通す。
   - CI全体が要るのは、統合先からの変更に、Pythonファイル、役割文書（`agent-toolkit/skills/delegate/roles/*.subagent.md`）、`.github/`、性能検査の基盤、Windowsだけで動く経路、更新経路のいずれかがある時か、変更が200件以上の時である。
     当たらなければ、順番に並ばず終了0で返る。
   - 終了2は、順番かCIの判定がまだ来ていないことを示す。
     出力の`次の操作`に従い、同じ引数で再実行する。
     順番が来た時に統合先が進んでいれば、取り込んで「合成直後の短い検査」と`--review-static`を通してから再実行する。
   - 成功したら、順番を持ったまま、手順1の`--check-only`、報告、`atk lane integrate`まで続けて進める。
     その間に、CI全体が要らない変更で統合先が進むことがある。
     取り込んでから同じコマンドを再実行すると、変更ファイルが重ならない取り込みでは成功を引き継ぐ。
   - 順番は、統合先へ入った時、CIが失敗した時、候補を直すcommitを足した時、`blocked`を報告した時、担当が終わった時に、次のレーンへ移る。
     競合を手で解いた取り込みも、候補を直すcommitに数える。
     手編集のない取り込みと、`.claude/skills/*/SKILL.md`だけの変更（`verified-digest`の更新など）では移らない。
     直した時は、commitして実行レビューを受けてから、同じコマンドで並び直す。
   更新経路は`update_dotfiles`系、`bin/update-dotfiles`、`scripts/check_update_dotfiles_upgrade.py`、`.chezmoiroot`、`.chezmoi-source/`直下の`.chezmoi*`と`run_*`を指す。
   手元の実環境汚染を防ぐため更新経路の修正は手元で`scripts/check_update_dotfiles_upgrade.py`を実行せず、候補CIの`test-linux (upgrade)`と`update-dotfiles-upgrade (windows)`で確かめる。
   並んだ時刻、順番が来た時刻、離れた時刻と理由は、Git共通ディレクトリの`dotfiles-verification-records/integration-turns.json`に残る。
   根拠は`docs/development/design-release.md`「公開前の検証」にある。

### 合成直後の短い検査

レーン担当が統合先をレーンへ手動で取り込んだ直後（mergeの後か、競合を解いた後）、統合時の検証の前に次を実行する。
失敗したら統合時の検証を始めずに直す。
`atk lane integrate`が統合のときに自分で統合先をmergeする場合はこの検査を挟めない。
`--run-verification`を付けた時は同じ呼び出しで検証へ進み、付けない時は`merge_verification_required`で止まるので`next_action`に従う。
合成で初めて失敗しうる検査は手順1の`--run-verification`の選択で扱う。

```sh
uv run --frozen python scripts/check_file_lines.py --integration-base <統合先の完全OID>
uv run --frozen python -E scripts/sync_generated_files.py && git diff --exit-code
uv run --frozen python scripts/removed_paths_check.py <統合先の完全OID>
uv run --frozen python scripts/removed_names_check.py <統合先の完全OID>
uv run --frozen pytest -q -n 4 skill_reference_form_invariant_test.py agent_toolkit_reference_invariant_test.py agent_toolkit_reference_headings_invariant_test.py agent-toolkit/agent_toolkit/_hooks
```

合成後はcommitのhookを通らないため、生成物の同期は生成し直して差分が出ないことで確かめる。
一方のレーンが消した・改名したファイルや定義を他方のレーンの変更が参照する不整合は各レーンの検証では確認できないため、残った参照を2つの検査で探す（所要は合わせて数秒）。
見出し参照の試験は移った節への参照の失効を、`_hooks`の試験は通知と期待値の参照文字列のずれを検出する（高負荷時で約2分）。

## 統合準備の起動例

```sh
uv run --frozen python -m agent_toolkit._atk.run_command -- uv run --frozen python scripts/check_file_lines.py --integration-base <統合先の完全OID>
```

## 統合時の検証の実装と観測

統合時の検証は`pyproject.toml`の`[tool.agent-toolkit.lane-integration]`が指す`scripts/pyfltr_precommit.py --integration`で、末尾に統合先の完全OIDを付けて実行する。
実行の時機と候補は本書「統合の最終検証」に従う。
共有実行枠を1回取り、次の順に`pyfltr ci`を起動し、どれかが失敗したら後を起動しない。

1. lint: 統合先から候補HEADまでに変わったファイルに、下の規則で選んだ試験ファイルを加えて渡す。
   `agent-toolkit/hooks/*.d.ts`が変わったときは`claude-plugin-validate`が親の`plugin.json`を検証する。
2. pytest: 統合先から候補HEADまでに変わった（追加・変更の）`*_test.py`と常時対象だけを、既定の`-m`（`browser`・`perf_controls`・`live_agents`の印の試験を除く）で実行する。
   常時対象は`pyproject.toml`の`pytest-always-targets`で指定する。
   `*_invariant_test.py`のほか、`agent-toolkit/agent_toolkit/`の次の3本を実行する。
   `atk_help_test.py`は全リーフと結果区分の対応、`hook_budget_test.py`はhookの読込予算、`_hooks/output_budget_test.py`は出力上限を確かめる。
   下の規則で選んだだけの変わっていない試験は、常時対象でなければ実行せず（lintには渡す）、`develop`へのpush後のCI全体が実行する。
   `agent-toolkit/agent_toolkit/_atk/serve/static/`配下が変わったときは、模擬DOMで画面のスクリプトを動かすNodeの画面試験（`_run_node_ui`を使う試験）も変わった試験と同じく実行する。
   画面のスクリプトと模擬DOMの食い違いはimportで選べず、push後のCIで初めて見つかったためである（2026年12月8日、develop `e2aed6acd`の25件。15ファイルで約65秒、負荷平均10）。
3. 印付きの試験: 2の変わった試験のうち`browser`か`perf_controls`の印を持つものを、印を含めて実行する。
   `agent-toolkit/agent_toolkit/_atk/serve/static/`配下の変更では対応する`browser_*_test.py`（画面固有は対応グループ、共通資産は全件）も対象に加える。
   `live_agents`の印の試験は実行せず、印の式は収集と実行の両方に使う。
   印付きの試験の収集が失敗（時間切れ・異常終了）したら、該当なしとせず統合時の検証を失敗にする。

2と3の範囲は暫定である（2026年12月8日）。
下の規則で選ぶ試験までpytestへ渡すと、5レーン程度の集約でpytestが全体に近い数百ファイルになり（763秒〜約13分）、失敗のたびに全体をやり直して全レーンの統合を止めていた。
選定時は、push後に判明した不具合を修正する間も他のレーンを統合できる前提で、統合にかかる時間の短い側を選んだ。
現在は復旧まで通常の統合を待つため、待ち時間には復旧版の公開CIが成功するまでを含める。
反映後のdevelopへのpushで起きたCIの失敗を、変更前の選定なら統合時に検出できた種類かで分類し、そのCI修正で止まったレーン×時間が、短縮した統合時の検証の時間×統合を待ったレーン数を超えたら、pytestの対象を変わったモジュールを直接importする試験まで戻す。

lintへ加える試験は、試験と、試験がimportする補助モジュール（`_testing/`配下、`*_support.py`、`*_test.py`、`conftest.py`）の1段から選び、本体から本体へはたどらない。
各ファイルの参照は、import、子プロセスへ渡す文字列のコード片のimport、`-m`へ渡す点付きのモジュール名、ファイル名で起動する同じディレクトリのスクリプトである。
保守不能な個別例外の増殖を防ぐため、選ぶ規則はimport構造から導くこの単一規則に保ち、事象ごとの手書き規則は足さない。
次の3段落は、この規則でpytestの対象も選んでいた2026年12月8日の暫定化より前の観測である。
2026年12月8日、直接importだけの選定はpush後のCIで初めて落ちた5系統（補助経由、文字列のコード片、画面試験の印、ファイル名で起動するスクリプトと`perf_controls`の印）を選ばなかった。
今の規則は失敗を起こした4つの変更で5系統をすべて選び（試験ファイル48→103、94→188、50→88、42→68件）、Pythonファイルを変えた直近40件のcommit（マージを除く、`4b5b9febf`まで）で879→1566件だった。
所要の増分はPythonファイルを変えたcommit1件あたり平均約1分と見込み、Pythonファイルを変えないcommitには当てはめない。
この見込みは今の版での部分計測からの推定である（euryale、負荷平均17〜28で94件196秒、画面試験2件96秒、`perf_regression_controls_test.py` 291秒）。
本体を含む推移的な閉包は全1350ファイルの大半（約950件）を選ぶため採らない。
全体の所要の観測は、直接importする試験が107件以下の範囲で約36〜114秒（2026年12月5日）、マージ用AWI 27件の候補（pytestへ538ファイル）でeuryaleの負荷平均13〜15なら約919秒、20〜34なら約1626秒（2026年12月7日）だった。
いずれもlintとpytestを並行させていた版の観測である（lintを先に実行する今の版の所要は未計測）。
既定のpyfltrの検証は自身の上限（pytest 1500秒、他900秒）と試験ごとの60秒がハングを打ち切る。
manifestの`verification_timeout`はレーン固有と既定の検証の両方に掛かるため、実行側に上限のない検証を含むときだけ両方の所要を覆う値で渡す。
渡した場合も、子孫（pyfltr）が共有実行枠を待つ区間は上限に数えず、実行記録の`slot_waits`へ`kind: descendant`で残る。

### 失敗後に直した候補の再実行

`atk lane integrate --run-verification`の再実行（`--restart-review`の有無を問わない）は、同じ段（`verification-project-<n>`）の前回の実行が次をすべて満たすときだけ、前回の`record.json`を渡す。
渡す経路は環境変数`AGENT_TOOLKIT_PREVIOUS_VERIFICATION_RECORD`で、渡した記録は結果の`narrowed_from`に残る。

- argv（末尾の統合先の完全OIDを含む）が同じで、非0で終わり、時間切れ・シグナル・記録の保存の失敗がない。
- 前回のHEAD（H1）が今のHEAD（H2）と同じか、その祖先である。
  同じ修正を別の親の上へ合成し直した候補は祖先にならず、初回と同じ範囲で実行する。
- 実行条件（Pythonと環境変数）が、受け渡しの環境変数を除いて同じである。

`scripts/pyfltr_precommit.py`は受けた記録の標準出力（pyfltrのJSONL）とGitの差分から次を確かめる。

- lintの実行が成功したか、「前回のlintを使う」の行でlintを省いた（絞った回も次の前回にできる）。
- 最後のpytestの実行が`completion: completed`で、試験の失敗（`rc: 1`）だけで終わり、失敗したファイルを取り出せる。
- 失敗の件数がaddoptsの`--maxfail`（dotfilesは5）に達していない（達していれば打ち切りで実行されなかった試験がある）。
- H1からH2までに試験の前提ファイルが変わっていない。
  対象は`pyproject.toml`・`uv.lock`・`conftest.py`・`.python-version`と、`agent-toolkit/agent_toolkit/_testing/`の`pytest_plugin.py`・`browser_evidence.py`である。
- 前回の出力の「統合の検証: 入力の同定値」の行（pyfltrの全体設定の所在と内容、pyfltrとPythonのバージョンのハッシュ）が今と一致する。

1つでも欠ければ理由を出力し、初回と同じ範囲で実行する。
すべて満たす時に実行する範囲は次のとおりで、参照した記録、pyfltrのrun_id、ファイル数を出力する。

落ちた段は、前回の出力に「印付きの試験の段へ進む」の行があれば印付きの試験の段、なければpytestの段（変わった試験と常時対象を実行する段）とみなす。

| 前回が落ちた段 | H1とH2が同じ | H2が進んだ |
| --- | --- | --- |
| pytestの段 | 前回の失敗ファイルと、印付きの試験の全件 | lintの全体、前回の失敗ファイル・H1から変わった`*_test.py`（画面のスクリプトが変わればNodeの画面試験を含む）・常時対象、印付きの試験の全件 |
| 印付きの試験の段 | 印付きの試験のうち前回の失敗ファイルだけ | 同上 |

絞った実行が失敗すれば統合先を進めず、次の再開ではその実行を前回として同じ規則を当てる。
必須検査が成功した記録では、CLIは起動を省かない（HEADの外の入力が変わったかを判断できるのは検証コマンドだけである）。
失敗の文言には、同じHEADの前の回と失敗した試験が違えば不安定な試験の疑いと試験IDを、時間切れなら止めた時に実行中だった試験を出す。
試験を特定できなければ、残っていたプロセスの名前とCPU時間を出す。
統合時の検証を`atk lane integrate`の前に`verify-command`で自分で実行するときは、前回の失敗した実行の`record_path`を同じ環境変数で渡すと、スクリプトの側の上の条件で同じように絞る。

所要の比較（2026年12月8日、euryale、`-n 2`）の代表入力は、統合先`cbff920195`から226ファイルが変わった合成候補で、H1`5e3349804`が試験1ファイルの失敗、H2`27be03474`がその修正である。
H2で変更前の選定はpytestへ655ファイル（常時対象を除く）を渡す。
初回の規則は変わった試験70と常時対象82の計151ファイルで157秒（負荷平均9〜16）、絞った再実行は前回の失敗とH1から変わった試験7と常時対象の計88ファイルで76秒（負荷平均15〜16）だった。
この2つの所要は、各規則の対象を`git diff`で列挙して`pytest -n 2`へ直接渡した再現の値で、`scripts/pyfltr_precommit.py --integration`の経路（lintとpyfltrを含む）では測っていない。
変更前の全選定は並行レーンの負荷を避けて同じ時点では測らず、同日の統合記録ではH2の全選定が717ファイル554秒（負荷平均19〜20）だった。
H2で実際に落ちた2ファイルはimportで選ばれる変わっていない試験で、新しい規則ではpush後のCIが検出する。
H2から次の修正`755f22305`は合成し直した候補で祖先にならず、全体へ戻る。
