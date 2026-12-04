# 統合と公開の検証

統合の検証と公開の担当が、変更範囲だけでは分からない不具合を公開前に見つける。
変更範囲だけを検証する担当は`.claude/skills/develop-dotfiles/references/verification-execution.md`「検証コマンドの実行」を使う。

## 統合準備での行数検査

マージするレーンの担当は、候補を確定して準備完了を返す前に、候補の作業ツリーで次の検査を実行する。
`uv run --frozen python -m agent_toolkit._atk.run_command -- uv run --frozen python scripts/check_file_lines.py --integration-base <統合先の完全OID>`。
受理する担当は `record_path` の原本で `git_head` が統合入力HEAD、`git_status` が空配列、`wrapper_exit_code` と `child_exit_code` が0であることを確かめる。
比較先は、現在の統合先の完全OIDを入れた `--` の後の引数列を `argv_digest` と照合して確かめる。
上限・例外は統合時と同じとし、合成後の検査を準備の検査で代えない。

## 統合の最終検証

1. 統合の準備には、`.claude/skills/develop-dotfiles/references/verification-execution.md`「検証コマンドの実行」の手順4の変更範囲の検証と手順6の初回レビューへの引き渡しを使う。
   全量の成功を得るためだけの再実行は不要である（準備の受理は統合の許可であり、最終の検証の成功と分ける）。
   複数レーンの候補は`agent-toolkit:process-wi/references/lane-receipt.md`「統合キュー」でまとめ、`agent-toolkit:delegate/roles/lane-integration.subagent.md`「複数レーンの集約」で検証する。
   統合する担当は、許可の後に統合先の最新内容へ追随して最終の統合入力を確定し、専用worktreeで`make sync`を実行してから、最終の内容で1回の実行を成功させる。
   定義元の`agent-basics:check-execution/references/verification-scope.md`「実行条件と再実行」は、条件の一致する成功の集合を合わせることを認める。
   dotfilesの統合前の最終確認はこれより厳しい追加の条件とし、最終の内容での単一の実行に限る（例外は手順2の分割実行だけである）。
   - 形は`uv run --frozen pyfltr run --no-fix --no-always-targets --commands=<検証コマンドの実行の手順2で選んだ全コマンド> <対象ファイルの絶対パス>`とする。
     このrunからは`file-lines`を外し、下記の基点指定の検査で全追跡ファイルを調べる。
     検証対象は`agent-basics:check-execution/references/verification-scope.md`「直接影響範囲の類型」「ローカルとCIの分担」に従い、競合解消に関わるテストとdevelop CIが実行しないチェックを含める。
   - 起動の前に`uv run --frozen python scripts/pyfltr_precommit.py --check-argv '<予定argvのJSON配列>' --consumer-review <判定JSONの絶対パス>`で引数と必須の範囲を確かめる。
     argvは`["run", "--no-fix", "--no-always-targets", "--commands=...", "<対象パス>"]`の形とし、曖昧な候補が無ければ`--consumer-review`を省く。
   - 並行するレーンの直接検証と統合の必須横断検査でのpytestの時間上限は、`.claude/skills/develop-dotfiles/references/verification-execution.md`「テストとCIの所要基準」の規定に従う。
   - pytestの一時領域を分ける時は、現在のセッションのmanaged-temp直下に`mktemp -d "$session_temp/pytest-verification-XXXXXXXX"`で空の親を作る。
     その親の直下の`fixtures`を`--pytest-args "--basetemp '$area/fixtures'"`で予定argvと実行の両方へ渡す（`area`は作成した親の絶対パス）。
     起動時の`PYTEST_ADDOPTS`は空にする。
     実行ごとに新しい親を使い、`--verify-run`が成功するまで親とその中身を残す。
     `--verify-run`は予定と実行記録が同じ専用領域を指し、その実行で使われたことも確かめる。
   - 複数レーンを合わせた直後は、範囲pytestと必須の横断pytestより前に行数と参照を確かめる。
     先に `uv run --frozen python scripts/check_file_lines.py --integration-base "$integration_base"` を実行する。
     参照はBashで `uv run --frozen pytest skill_reference_form_invariant_test.py agent_toolkit_reference_{invariant,headings_invariant}_test.py` を実行する。
     失敗したら後段を始めず、是正した候補でやり直す。
   - 合成候補の検証では、最新の統合先をmergeした後、同じ統合先の完全OIDを候補列挙、`--check-argv`、`--verify-run`の`--against`へ渡す。
     同じ比較先と候補で実行引数に変更ファイルや必須試験を追加しても、意味判定は取り直さない。
     追加対象に由来する参照契約も含め、必要な試験と型検査の対象を実行引数へ渡す。
     合成後のファイルに対して、`cross_contracts`の必須試験と`type_checks`の派生実装に対する`ty`を実行する。
     統合先が進んだ場合は新しい組で対象を確かめ、入力が変わった証拠だけを取り直す。
     `atk lane integrate`は`pyproject.toml`の`[tool.agent-toolkit.lane-integration]`から必須の横断検証を呼ぶ。
     合成に伴う層違反を見つけるため、`check-script-imports`はCIと同じ登録コマンドにファイルを渡さず、euryaleの共有枠で1回実行する。
     変更Pythonと直接参照や責務を共有する比較相手をaridの位置引数に渡し、変更ファイルに触れる重複を判定する。
     移動・削除したimport名を参照するPythonはtyと既存の利用側試験に加え、起動時の循環は既存の専用試験で調べる。
     変更したPythonモジュールを直接importする試験と、変更したStopの通知判定・配送を使う試験は、候補照会と統合で同じ必須選定を使う。
     自動検証は網羅検査の更新記録と、差分がある時はリポジトリ直下および`agent-toolkit/`直下の横断の不変条件を確かめる。
     統合時の`file-lines`は全追跡ファイルを検査し、統合先の完全OIDから変わっていない既知の上限超過だけを記録して続行する。
     候補で変更したファイルの超過、検査の設定や属性を変更した時の超過、比較不能は失敗とする。
     各レーンでは上限以下でも、合成すると上限を超えるファイルはここで直す。
     通常CIの`file-lines`では既知の超過を除外しない。
     `atk lane integrate`を経由せず実行する時は、同じ候補で`uv run --frozen python scripts/check_file_lines.py --integration-base "$integration_base"`を単独で実行する。
     textlintは追加・変更・型変更されたファイルだけを検査する。
     textlintはerrorがあれば終了1、warningだけなら終了0で、終了の内訳は`pyfltr show-run <run_id>`で確かめる。
     合成候補で必要な試験と`ty`の成功を再利用できなければ該当の検証を実行し、失敗ならfast-forwardしない。
     同じ候補でコマンドを分けて検証した場合は、`uv run --frozen python -m agent_toolkit._atk.run_command -- pyfltr run --no-fix --output-format=jsonl <検証の引数>`の成功記録を引き継ぐ。
     候補全体を直接検証する場合は、同じ実行記録の入口の `--` の後に `uv run --frozen python scripts/pyfltr_precommit.py --verification-manages-slot --integration-cross-contracts <統合先の完全OID>` を渡す。
     この記録で横断検証の実行自体を省く場合は、基点と候補HEAD、作業ツリーの絶対パス、コマンド、実行条件、検証入力が同じ時だけ全体の成功を再利用する。
     現在の必須試験がすべて成功対象として記録されていなければ再利用しない。
     個別のpyfltr実行も`--integration-evidence`か`DOTFILES_INTEGRATION_EVIDENCE`へ渡す。
     横断検証は個別記録の`pyfltr_run`で実行形式の適合と実行ファイルの一致を確かめる。
     コマンドの`argv_digest`、設定、試験範囲を確かめ、適合しない検証は実行し直す。
     引数全文を持つ旧形式の記録は再利用しない。
     検証手順を直接実行する場合は、その`record_path`を`--integration-evidence`へ渡す。
     `atk lane integrate`から同じ記録を使う場合は、検証の開始前に作業ツリー外の固定の参照パスを決め、両方に`DOTFILES_INTEGRATION_EVIDENCE`を渡す（記録が複数ならOSのパス区切りを使う）。
     必須Chromiumの証拠は、同じ環境で `atk lane verify-project --mode prepare` と `--mode check` を使う。
     作成・照合は `.claude/skills/develop-dotfiles/references/verification-execution.md`「レーンのブラウザー受入」に従う。
     `PYFLTR_GLOBAL_CONFIG`は両方で同じ絶対パスの設定ファイルを指定し、実行後に変更しない。
     記録を渡さない場合は横断検証を実行し、過去のrunを自動で採らない。
     追随前後で異なるのが `docs/` 配下の通常のMarkdownファイルの本文だけなら、実際の対象がそろった組み込みの `ty` の成功を再利用できる。
     追随後のpytestや、入力の一致を立証できない他の検証は実行する。
     この自動検証はmanifestの変更範囲検証と最終runの受理を置き換えない。
     担当数にかかわらず、同じ公開候補に複数の群を合わせた場合は合成候補として扱う。
     初めの群を取り込む前の統合先の完全OIDを`--against`へ渡し、最終候補の完全HEAD OIDと組にする。
     実行の前後に`git status --porcelain`で作業ツリーとindexがcleanであることを確かめ、HEADと基点の組が同じことを照合する。
     同じ組を成功したrun ID、`--verify-run`の結果、公開記録に対応付ける。
   - fast-forwardの直前に`uv run --frozen python scripts/pyfltr_precommit.py --verify-run <run_id> --against <統合先の完全OID> --consumer-review <判定JSON>`の終了0を確かめる。
     `--check-argv`の終了0は実際の実行の成功、実行環境のバージョン、cwd、HEADとindex、実行後の不変を確かめないため、verify-runは省かない。
   - 統合後・公開前に足した是正（統合時の検証失敗、CI失敗、案内文や構成の追随など）では、変えた文言・ジョブ名・設定キーの旧値を固定文字列で探し、それを期待するテスト（`ci_workflow*_test.py`、`<hook名>_test.py`など）を是正後のHEADで実行してから公開する。
   - 最終の検証が失敗したらfast-forwardせず、是正、必要な再レビュー、統合の再開へ戻る。
   - 検証がプロジェクトのmiseツールを使う場合は、追随後のレーンworktreeで `uv run --frozen python scripts/prepare_verification_tools.py --tool <miseの設定名> <実行名> -- pyfltr run ...` を実行する。
     選択済みの検証が使うツールだけを、1つのツールにつき1つの `--tool` で渡す。
     `mise which` と導入状況を調べ、不足した設定名に限って `MISE_LOCKED=1 MISE_LOCKED_SCOPES=project mise install <不足した設定名...>` で用意する。
     導入済みなら再導入せず、候補の選んだ実行ファイルを同じPATHから `--version` で起動してから検証する。
     用意や起動に失敗した場合はcwd・ツール・診断を返し、検証や記録の受理へ進まない。
     `make sync` はPython環境の同期だけを行い、仮想環境の `prek` を使う試験にmiseの `prek` を追加しない。
   - manifestへ渡す場合は、追随後の候補で先に `make sync` とツールの準備を済ませる。
     実効のargvと統合先の完全OIDを固定し、実行・run_idの取得・verify-runを失敗が伝わる1操作にまとめる。
     スクリプトは自分のmanaged-tempへ保存し、manifestには次の形で渡す。

     ```json
     {
       "verification": [["bash", "<スクリプト>", "<ログprefix>", "<判定JSON>", "<統合先の完全OID>", "--no-fix", "--no-always-targets", "--commands=<全チェック>", "<対象パス>"]],
       "verification_input_files": ["<スクリプト>", "<判定JSON>", "<候補外の設定ファイル>", "<検証内で呼ぶjqの実体>"]
     }
     ```

     山括弧は実在の絶対パスと値へ置き換え、複数の対象パスは別々の要素にする。
     判定JSONが不要な場合は、その入力と`--consumer-review`を省いたスクリプトを使う。
     miseのツールが必要なら、統合の起動側で `uv run --frozen python scripts/prepare_verification_tools.py --tool <設定名> <実行名> -- atk lane integrate ...` を使う。
     外側のBashは `verification` のargvの先頭で照合される。
     `verification_input_files` には、スクリプト、判定JSON、`PYFLTR_GLOBAL_CONFIG` が指す外部設定と、内側で呼ぶ候補外の実行ファイルを絶対パスで列挙する。
     例えば `jq` は、統合の起動に使うPATH上で `command -v jq` が解決する実体を指定する。
     miseを使う場合は準備後のPATHで確かめる。
     出力は列挙せず、対象一覧から展開した実引数を最初からargvへ渡す。
     統合先や候補が変わったら実引数・準備・受理を取り直す。
     合成候補のmanifestでは、例の行数検査の直後に上記の参照試験を入れる（CLIが統合先へ追随する再開時も同じ）。

     ```bash
     #!/usr/bin/env bash
     set -euo pipefail
     log_prefix=$1
     consumer_review=$2
     integration_base=$3
     shift 3
     uv run --frozen python scripts/check_file_lines.py --integration-base "$integration_base"
     uv run --frozen pytest skill_reference_form_invariant_test.py agent_toolkit_reference_{invariant,headings_invariant}_test.py
     uv run --frozen pyfltr run --output-format=jsonl "$@" > "$log_prefix.out" 2> "$log_prefix.err" || {
         code=$?
         cat "$log_prefix.err" >&2
         exit "$code"
     }
     run_id=$(jq -er 'select(.kind == "header") | .run_id' "$log_prefix.out")
     uv run --frozen python scripts/pyfltr_precommit.py --verify-run "$run_id" --consumer-review "$consumer_review" --against "$integration_base"
     ```

     verificationを空にする場合は、受理まで終えた同じ入力の両出力と終了状態を既存の記録へ対応付ける。
2. CIが無いか公開先でCIが実行されず、ローカルの全体pytestが必要な場合は、全量が1回の時間の上限内に終わらない。
   pytestは`.claude/skills/develop-dotfiles/references/verification.md`「ローカル全量のpytestの分割実行」で実行する。
   pytest以外は手順1の形のrunへ`--disable=pytest`を加えて1回で実行し、`--pytest-args`は渡さない。
   手順1の単一の実行の規定は、この場合に限り、同じ最終入力でのこのrunと分割実行の組で満たす。
   受理は`uv run --frozen python scripts/pyfltr_precommit.py --verify-run <run_id> --against <統合先の完全OID> --pytest-shards <分割実行の保存先>`の終了0で確かめる。
   判定JSONと合成候補の基点は、手順1と同じ`--consumer-review`と`--against`で渡す。
   この受理は、保存先の判定（`--no-run`と同じ）の成功と、分割実行の記録のHEAD・未commitの差分・未追跡ファイル・追加引数・`PYTEST_ADDOPTS`が受理する時点の入力とrunに一致することを確かめる。
   分割実行と受理は同じ`PYTEST_ADDOPTS`で起動し、HEADが変わったら分割実行を同じ保存先で再実行してから受理を取り直す。
   打ち切りの件数は`--maxfail=10`とし、計画からmanifestまで同じ値を保つ（分割実行の既定の追加引数が同じ値である）。
   分割実行では`--pytest-args`、分割実行の外で全体pytestを実行する時は直接pytestで`--maxfail=10`、pyfltr経由で`--pytest-args='--maxfail=10'`とし、他のpytestの追加引数は同じ値へ併記する。
   少数の独立した失敗を1回で集めつつ、共通の準備の不具合で全テストが失敗した時の出力を有限に抑えるためである（失敗が10件に達すると打ち切られ、未実行のテストが残ることがある。xdistの実行中のテストにより最終の失敗数は10件を超えうる）。
   対象の選定は`agent-basics:check-execution/references/verification-scope.md`「ローカルとCIの分担」に従う。
   `addopts`の値5、限定の検証と失敗箇所の再確認、`make test`の通常の起動、CIの`--maxfail=0`、時間の上限はそのまま使う。

## 公開前の検証

`make setup` はバージョン検査のGit pre-pushフックを導入する。
既存の公開用checkoutでは、反映後の最初のpushより先に `make install-plugin-version-hook` で導入する。
フックは作業ツリーではなく、送信先が `refs/heads/master` の非削除行の新旧OIDを検査する。
既存の別のpre-pushフックは上書きしない。
送信先の `master` に比較基点が無いときは検査を失敗にする。

1. `rust/claude-statusline/`に変更があれば、`.claude/skills/release-dotfiles/SKILL.md`「developとmasterのリリース運用」の手順1に従ってpushの前に採番する。
   最終の検証のpyfltrへ`--enable=statusline-version`を指定する。
   同チェックは通常は無効のまま保ち、他の全体検証の成功と同チェックの成功を分けて扱う。
2. 必要な生成物の更新を終えてpushするHEADを確定してから、そのHEADで実行する検証を`agent-toolkit:publish-changes/SKILL.md`「検証とCI」で選び直す。
   以降の手順の成功だけを受理の根拠とし、HEADが変わったら影響を受けた検証を選び直す。
   複数群を合わせた候補は、単一レーンでも本書「統合の最終検証」の合成候補の手順を使う。
   単一の変更でも、公開する候補と比較元の差分から直接読む試験と`ty`の対象となる派生実装を選ぶ。
   候補push前に、記録にあるHEADと基点の完全OIDが送る候補の組と一致し、必須の試験と`ty`が成功したことを検収する。
   予定argvだけ、旧HEAD（内容が同じ場合を含む）、異なる基点、必要な試験の一部だけの結果は受理しない。
   一致する`atk lane integrate`の証拠は再利用する。
   全体の`check-script-imports`には、統合時の横断検証の記録（`verification-project-0`）の`stdout_path`にある「合成候補のcheck-script-imports（全体）」の記録を使う。
   「横断検証を再利用する」と出力された時や記録に`reused_from`がある時は、参照元の記録の`stdout_path`をたどり、同チェックを実行した記録を得る。
   レーン担当は、検査を実行したホストの`hostname`の観測と、実行元の個別記録の絶対パスを、公開への既存の引き継ぎに残す。
   公開担当は、引き継ぎがその記録に対応し、実行ホストがeuryaleであることを確かめる。
   個別記録では、`git_head`が送る完全OID、`git_status`が空の配列、`execution_conditions`がnullでないことを確かめる。
   `execution_conditions`は実行前後のHEADが同じで作業ツリーが両方ともcleanだった場合だけ記録される。
   CIの登録と同じ引数列から`agent_toolkit._atk.run_command.argv_digest`で求めた値が記録の`argv_digest`と一致することを確かめる。
   `child_exit_code`と`wrapper_exit_code`がともに0で、時間切れ・シグナル・失敗が無ければ、同チェックを繰り返さない。
   ホスト・実行前後の状態・成功のいずれかを立証できなければ、euryaleで公開する候補のcleanな作業ツリーに切り替え、次を実行する。
   `uv run --frozen python -m agent_toolkit._atk.run_command -- uv run --no-project --script scripts/check_script_imports.py`
   証拠が無いか一致しなければ候補を送らず、同じ組で検証し、失敗は是正後の候補で確かめ直す。
3. 本書「push前のチェックとCIだけが実行するチェック」の手順を実行する。
4. ローカルの全体検証が必要と判定した場合は、`make sync`の後にpytest以外を`uv run --frozen pyfltr run --no-fix --disable=pytest`で実行する。
   pytestは全量が1回の時間の上限内に終わらないため、`.claude/skills/develop-dotfiles/references/verification.md`「ローカル全量のpytestの分割実行」で実行する。
   打ち切りの件数は本書「統合の最終検証」の手順2に従う（分割の既定の追加引数が同じ値である）。

## push前のチェックとCIだけが実行するチェック

push前の検証は`agent-toolkit:publish-changes/SKILL.md`「検証とCI」に従う。

1. `make sync`で仮想環境を`uv.lock`と`.python-version`へ合わせる。
2. 生成型を前提とする`function-hooks-types`を単独で先に実行する（`uv run --frozen pyfltr run --commands=function-hooks-types`）。
   型が未展開で終了2になったら、本書「変更範囲の検証の値」のFunction hooksモジュールの項のとおり型を用意して`FUNCTION_HOOKS_TYPES`で渡し、同じコマンドを再実行する。
3. CIのpyfltrで無効にしている残りのチェックを実行する。
   `develop`へのpushでは次のコマンドを使う。

   ```bash
   uv run --frozen pyfltr run --commands=claude-plugin-validate,statusline-version --enable=statusline-version
   ```

   `master`への反映時は公開済み`master`を`base`、反映する候補を`candidate`に置き、プラグインのバージョンを確かめる。
   固定OIDで検証する時は、検証用worktreeのHEADが候補に一致し、変更が残っていないことを確認する。

   ```bash
   BASE_SHA="$base" CURRENT_SHA="$candidate" uv run --frozen pyfltr run --commands=plugin-version --enable=plugin-version
   ```

   検証結果を確かめてから公開へ進む。
4. Windowsの分岐の実装、公開ランチャー、テストの入力・配置・共有fixtureを変え、同じ結果を手元で観測できない場合は、認可済みの候補branchの既存CIで、公開branchへ反映する前にWindows側を確かめる。
   Linuxで模した判定値と実Windowsの保証の分け方は`agent-basics:testing-standards/references/testing.md`「プラットフォーム分岐の検証」に従い、Linuxで完全に観測できる変更はローカルの検証と通常のCIで終える。

CIの`python-lint (3.15)`は、tyを含むlintジョブの失敗を集約する。
そのlintは`pyfltr ci --disable=pytest,claude-plugin-validate,statusline-version,plugin-version,function-hooks-types`で実行する。
agent_toolkitの起動時の循環importは`agent-toolkit/import_cycle_invariant_test.py`で調べる。
Python 3.15のpytestは`pytest (3.15)`（直下）と、toolkitを`--test-shard`で3分割した`pytest-toolkit (3.15, 1/3)`〜`(3.15, 3/3)`が担う。
必須checkの`pytest-toolkit (3.15)`が全分割の成功を集約する。
これらは最低Git 2.34.1で、skills配下と横断不変条件も含めて各テストを1回実行する。
これらと次のジョブはローカルの`make test`の実行の外にある。

- `test-windows (tests)`: Windows実機でのWindows固有のテスト、Codex統合、公開ランチャーの動作確認。
  Windows固有のテストは`windows` markerで選ばれるため、Windows実機で確かめるテストはCI定義でなくテスト側へmarkerを付ける。
- `test-windows (install)`: Windows実機での`install.ps1`による初回導入、既存設定のバックアップ、主要ファイルの確認。
  必須checkの`test-windows`がこの2つのjobの成功を集約する。
- `update-dotfiles-upgrade (windows)`: Windowsでの以前のバージョンからのupdate-dotfilesによる更新の検証。
- `test-linux`: `install.sh`とchezmoiの実際の適用の確認。
- `rust-lint`: `rust/claude-statusline/`のcargoによる検証。
- `plugin-version`: `master`向けPRと`master`へのpushで、配布物が変わったプラグインのバージョンが上がっていることを確かめる。
- `browser-e2e`: 実ブラウザーE2Eの2分割の結果を集約する必須check（ローカルでは`make test-browser`）。

通常branchのpushは`develop`、PRはbaseとの共通祖先からの変更領域で、`common-ci-owner`が選ぶ。
Rustとfixtureの変更は`rust-lint`、Pythonとserveの変更は`browser-e2e`を実行し、文書だけの変更では両方を省く。
共有設定、未知の変更、比較不能、初回push、`master`・`develop`へのpushは両方を実行する。
選ばずに成功とした結果と判定の失敗・出力の欠落を分け、必須check名と失敗の伝播を保つ。
Pythonのpytest・lint、完全導入と更新の検証には領域の選択を当てない。

## CI試験の初回結果を確認する

対策を含む最初のOIDと反映日時を記録し、GitHub Actionsの`CI`を`develop`へのpushとPRに分けて取得する。
各run IDに`gh api --paginate "repos/$repo/actions/runs/$run_id/attempts/1/jobs?per_page=100"`を使い、`run_attempt`が増えても初回のjobとstepを使う。
対象の実行は、共通CIを所有し、直下とtoolkitの各pytest stepが実際に実行されたrunとする。
集約jobの結果だけでは、試験の実行を確認しない。
`develop`は対策後の対象実行の新しい方から20件、PRは対策後かつ直近30日の対象実行を全件集計する。
PRが3件未満なら件数不足とし、pushと合算しない。

製品の失敗、製品と無関係な試験失敗、原因不明、jobの時間切れ、非所有、取消、試験未実行、証拠の欠落を分けて数える。
jobの時間切れはjobログの上限診断で通常の取消と分け、試験のCPU超過とは数え方を分ける。
jobとstepの時刻から準備・試験・保存にかかった時間を記録し、時間切れ時に未実行のstepを成功に数えない。
run ID、完全OID、初回job・step、失敗の分類根拠を残し、不足や原因不明がある時は無関係な失敗0件を確認済みとしない。
この観測の不足だけでは候補の公開を止めない。

## Windowsの更新を最後まで試す

修正を含む一時複製で `update-dotfiles` を最後まで試す場合は、修正のcommitを認可済みの候補branchへ反映し、そのcommitのCI `update-dotfiles-upgrade (windows)` を使う。
使い捨てのGitHub-hosted Windows runnerで対象checkoutのHEADへ更新し、ジョブが省略されず成功したことを確認する。
特定の起動条件が必要なら、同種の使い捨てrunnerで更新を起動する前にその条件の成立を確認する。
使い捨てrunnerか必要な起動条件を確認できない場合は、起動を見送る。
成否を問わずrunnerの破棄で終え、普段の環境への再適用は後始末に使わない。

普段のWindowsで、一時複製や別HOMEだけを用意して全工程を起動しない。
chezmoiの設定・適用先だけでなく、WinGetなどのユーザー単位の状態も共有し得る。
LinuxでDockerを使った結果は、Windowsの非昇格更新の証拠にしない。
