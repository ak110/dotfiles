# 検証の実行と記録

守る結果: 対象規模に応じた実行枠で待機渋滞を避けて検証し、後続工程が再実行なしで検収・再開できる証拠を残す。

## 検証コマンドの実行

段階の選び方と超過時の検討は`agent-basics:testing-standards/SKILL.md`「速度・網羅範囲の継続管理・private関数・簡潔さ」に従い、所要時間の比べ方は`agent-basics:check-execution/SKILL.md`「読む出力」に従う。
共有枠の対象と具体コマンドは本書「共有枠の対応表」を使う。

読み取り専用のサンドボックスでは、pytestと枠を使う検証は試験の前に終わる（`No usable temporary directory`、`Read-only file system`）。
起動オプションを変えて再試行せず、対象のコミットと一致する成功記録を`pyfltr list-runs`で探し、なければ同じコマンドをホストの承認手段でサンドボックスの外で実行する（承認されなければ理由を添えて未検証とする）。

### 短い検証を共有枠の外で進める

短い検証は次の2つの方法で共有枠の外を使う。
条件を満たさない実行は自動で通常の枠を使う。

- 少数の試験を指定したpytest: 試験ファイルかnode IDだけを5件以下指定し、所要の記録（`agent-toolkit/agent_toolkit/_testing/test_durations.json`）の合計が30秒以下で、既定のマーカー選択のまま分割しない実行が対象である。
  少数の試験専用の枠（ホスト全体で1つ）で、xdistを使わず動く。
- 少数ファイルの静的チェック: `pyfltr run --no-fix --no-always-targets --commands=<ツール> --short-static=<ツール> <ファイル>`で、作業ディレクトリ内の通常ファイル8件以下を対象にする。
  9件以上は`xargs -0 -r -n 8`などで8件ずつ渡す。
  - ツールは`ruff-format`、`ruff-check`、`ty`、`file-lines`、`claude-plugin-validate`（変更した`plugin.json`か`marketplace.json`を渡す）を使え、`--commands`のすべてを`--short-static`へも並べる。
  - `--short-static`は`=`で値を付ける。
    `--short-static sample.py`では`sample.py`がツール名と扱われ、対象のファイルは0件と読まれて全体をチェックする。
  - `ruff-format`は`--no-fix`でも整形を書き込む。
  - 文書のチェック（`textlint`・`markdownlint`）と、全体の設定（`pyproject.toml`・`.gitattributes`・`scripts/check_file_lines.py`）を変えた時の`file-lines`は、通常の枠で実行する。
  - 成功記録を他の工程へ渡すときは、本書「操作例1」のように作業ツリーの環境のpyfltrを`verify-command`に渡す（`uv run`で包むとpyfltrの実行と判定しない）。

変更していない利用先まで含む型の崩れは、次節の初回の`--review-static`が全体の型チェックで確かめる（直しの後は`.claude/skills/develop-dotfiles/SKILL.md`「検証で守ること」のコマンドで確かめる）。

### 実行の記録と検証範囲

シェルからの起動は`agent-toolkit:exec-review/SKILL.md`「証拠を残す」に従う。
Codexで共有枠を取るpyfltr検証は、本書「操作例2」の形で実行専用のprefixに出力と終了コードを残す（起動応答を失っても再起動せず、`.exit`がなければ終了未確定、0以外は成功としない）。

方式や性能を比べる全量計測は、記録の再利用と代表対象での比較で足りない時だけ、自分の必須検証と重ならない時間帯に直列に置く。

実行する順は次のとおりで、対象は`.claude/skills/develop-dotfiles/references/verification.md`「変更範囲の検証の値」で決める。

1. 整形: 変更したファイルと整形ツールを明示して実行し、生成物も更新して内容を確定する（全体への適用が要る時だけ`make format`）。
2. 静的チェック: 変更したPythonファイルのコメントは`uv run --frozen python scripts/pyfltr_precommit.py --comment-check -- <ファイル...>`で確かめる。
   説明は消し、コードで表せないものだけを失敗の文が示す種類付きの印で残す。
   JavaScript・CSS・Rust・シェルなどのソースのコメントは、コミット時の`dotfiles-comments`が同じ基準で確かめる。
   同じ書き方を広げる前に代表の1件がチェックの対象に入るかを確かめ、全件が除外された成功はチェック済みとみなさない。
3. 試験: `.claude/skills/develop-dotfiles/SKILL.md`「検証で守ること」の範囲で実行する。
4. コミット: 本書「操作例3」で先に静的検証した記録の絶対パスを`DOTFILES_PRECOMMIT_STATIC_RECORD`へ渡すと、インデックスと実効設定が一致する限りその静的チェックを省く。
5. `レビュー前チェック`: `.claude/skills/develop-dotfiles/SKILL.md`「検証で守ること」のとおり、`--review-static`を実行する。
   変わった試験（`*_test.py`）もここで動く。
   成功記録のないHEADを`scripts/ci_candidate.py`へ渡すと、プッシュの前に同じチェックが動き、落ちればプッシュされない。

`レビュー前チェック`と`実行レビュー`の後、`atk lane submit`が`scripts/merge_queue_verify.py`で候補を確かめる。
手順は`.claude/skills/develop-dotfiles/references/verification-integration.md`「統合時の検証」にある。
`scripts/ci_candidate.py`の`required_reasons`か`platform_reasons`に当たる候補は、CIにも通す。

候補のCI全体（引数なしの`scripts/ci_candidate.py`）は、`実行レビュー`（`再レビュー`を含む）の結果を待つ間は始めない。
指摘を直すとCIを出し直すことになり、捨てた分がほかの変更のCIを待たせるためである。
レビューが収束した先端のCIは、`atk lane submit`が動かす。
レーンでは自分で空きを待たずに実行する。
`scripts/ci_candidate.py`が、マージキューかリリースの候補のCIに未開始のジョブがある時と、マージキューの候補の終了から5分未満で手元のAWIから次の候補を作れる時に、合わせて最長20分待つ。
レビューの前か途中に始めてよいのは、次の2つに限る。

- 画面の試験が6件以上になるファイル指定など、手元で動かさないと決めた検証のうち、CIだけで起きる失敗を直していて、結果を見ないと次の直し方を決められないもの。
  結果を見てからレビューへ渡し、レビューと並べて始めない。
- 手元で確かめられない変更。
  次の`--required-only`を使う。

手元で確かめられない変更（`.github/`か`scripts/ci_*.py`、性能回帰のチェックの基盤、Windowsだけで動く処理、update-dotfilesによる更新の処理）がありうる時は、レビューへ渡す前にもCIに通す。
`uv run --frozen python scripts/ci_candidate.py --required-only <統合先の完全OID>`を実行すると、当たる変更がなければプッシュせずに終了0で返る。

誤りやすい点:

- `.venv`を作り直しうるチェック（`uv run --python`や依存の更新など）は、同じ仮想環境のパスでは直列に実行する。
- `--no-fix`だけでは`ruff-format`などのフォーマッターの書き換えは止まらない。
  対象と設定だけを調べるなら`--plan`を使う。
- 分岐の効果を確かめる差分は`git diff --no-ext-diff --src-prefix=a/ --dst-prefix=b/`で保存する（`diff.noprefix=true`でも`git apply`で戻せる形）。
- 失敗した試験だけの再実行は`--only-failed --from-run <初回のrun_id>`とする。
  `--from-run`を省くとホスト全体の直近の実行を参照し、自分の失敗が残っていても終了0になる。
- 直接pytestで確かめる時は収集件数を見る。
  修正前の失敗の件数を数える時は`--maxfail=0`を付ける（既定は5件で止まる）。
  `-o addopts=''`では`-p no:cacheprovider`も付け、並列化だけを止めるのは`-n 0`とする。
  `-o`・`-p`を`pyfltr run`へ渡すと終了2になる。
- リポジトリの外（managed-tempなど）に置いた一時の試験は、ルートをcwdにして`uv run --frozen pytest -n 0 -c pyproject.toml --rootdir . <一時の試験の絶対パス>`で起動する（ブラウザー試験は`-m browser`を加える）。
- `レビュー前チェック`の`removed_names_check.py`は、実行時に組み立てる参照（文字列の連結で作る属性名や対象パス）を検出できないので自分で確かめ、候補として表示された同名の一致は読んで判断する。
- post-applyの工程表の試験（`pytools/post_apply_steps_test.py`）は`レビュー前チェック`の対象に含まれない。
- miseツールを使う検証は`uv run --frozen python scripts/prepare_verification_tools.py --tool <miseの設定名> <実行名> -- <検証コマンド>`で起動する。
- レーンの検証でstatuslineかClaude Code同梱の型の生成物が要る時は、`uv run --frozen python scripts/capture_lane_generated.py <statusline|claude-types>`で作る（対象ディレクトリがない状態で使う）。
  別の方法で作ると、`atk lane delete --suspend`で中断する時に作業ツリーが残るため、中断の前にその生成物を消す。
  取り込みを終えたレーンの回収は作り方に依らない。

### 総当たり試験の変異と記録

`-interleavings`で終わる全スキルに共通の手順である。
以下の「試験」は、`scripts/interleaving_checks.py`の`CHECKS`に載る、順序などを列挙する試験を指す。
対象に固有の追従は各スキルに、変異の定義は試験のファイルの`MUTANTS`だけに置く。
性質は、守ることと破れた時の害を、判定する処理のすぐ上に`Property`（`agent-toolkit/agent_toolkit/_testing/interleaving_properties.py`）で定義し、名前で呼ぶ。
並行するレーンの間で番号や表の行を取り合わないよう、番号を付けず、スキルの文書にも写さない。
試験の一般的な作り方と追従は`agent-basics:formal-verification/SKILL.md`「生成するスキル」「追従の手順」に従う。

- 毎日のAudit（`.github/workflows/audit.yaml`の`interleaving-mutants`）が、`scripts/run_interleaving_mutants.py`で各スキルの変異を1つずつ適用し、試験が失敗することを確かめる。
  未検出と判定不能（時間切れなど）を分け、試験のファイル名と変異の名前をエラーの注釈とログに出してジョブを失敗させる。
- 対象の順序・ロック・保存の仕方か、試験を変えたら、`uv run --frozen python scripts/run_interleaving_mutants.py <変異名>`で変異が今も検出されることを確かめる。
  性質と害、変異の名前・ねらい・破れる性質は`--list`で出す（`--file`で試験のファイルを絞る）。
- 性質やシナリオを足したときは、それを破る変異を、同じ試験のファイルの`MUTANTS`へ足す。
  差し替え先か試験を改名・削除して`MUTANTS`を直し忘れると、変異を当てない普通の実行でも`MissingTarget`で失敗する。
- 各試験の「止まらない」「いつか届く」の性質は、宣言した範囲と手順数の内側での判定であり、その外は未確認として扱う。
- 反例が出たら、各手順が実際のコードで起こりうるかを確かめる。
  起こらない手順があれば、試験の枠組みの誤りとして直す。
  すべて起こりうる時の扱いと、性質を変えてよい条件は、`agent-basics:formal-verification/SKILL.md`「作成の手順」4と「追従の手順」4に従う。
- 試験ごとの対象ファイルと、CIが動かす範囲は、`scripts/interleaving_checks.py`の`CHECKS`にある。
  共有記録を変える処理やその順序を決める処理を別ファイルへ置いたときは、そのファイルを`targets`へ加える。
- 対象の順序・ロック・保存の仕方を変えたら、`実行レビュー`の前に、該当するスキルの短い範囲（`uv run --frozen python scripts/interleaving_checks.py run <試験の名前>`）か、変えた処理に当たる少数の場面を手元で動かす。
  当たる試験の名前とスキルの場所は`レビュー前チェック`の出力の最後に出る（名前だけなら`python3 scripts/interleaving_checks.py select <統合先のコミット>`でも出る）。
  試験の側の追従は、`agent-basics:formal-verification/SKILL.md`「追従の手順」に従う。
  文面や型だけの変更と、統合先を取り込んだだけの時は、試験も変異も手元で動かさなくてよい。
- 手元の短い範囲か少数の場面と`実行レビュー`を終えたら、`atk lane submit`で提出する。
  対象を変えた候補では、`atk lane submit`の中で動く候補のCIの`interleaving`（短い範囲）で合否が決まり、全範囲（`--full`）の終わりは待たない。
- 全範囲（`CHECKS`の`audit`）を動かす場所の既定はGitHubのAuditとする（毎日のAuditの`interleaving-full`が`develop`のコードで動かす）。
  Gitの同期のようにデータを失いうる変更など、取り込む前に全範囲の結果を早く確かめたい時は、手元で`--full`を動かさず、提出と並行して一時ブランチでAuditの`interleaving-full`だけを動かす（提出は全範囲の終わりを待たずに進める）。
  手順は次のとおりとする。
  1. `--review-static`に合格した先端を`audit/<識別名>`（例: `audit/git-sync-<短縮OID>`）へプッシュする（`ci.yaml`は`audit/**`を除外するため通常のCIは始まらない）。
  2. `gh workflow run audit.yaml --ref audit/<識別名> -f interleaving_full_only=true`で`interleaving-full`だけを起動する。
  3. `gh run list --workflow audit.yaml --branch audit/<識別名> --limit 1 --json databaseId,status,conclusion`でrun IDと状態を確かめる。
     結果は`gh run view <run ID> --json jobs`と`gh run view <run ID> --log-failed`で読む。
  4. 確認を終えたら`git push origin --delete audit/<識別名>`で一時ブランチを消す。
- 試験をCIかAuditが動かすため、`verifies`・`verified-digest`も、本文の最終同期コミットなどの同期の記録も、どこにも書かない。
  全部のレーンが書き換える行は、並行するレーンの取り込みを競合で止めるためである。
  この扱いは`agent-basics:formal-verification/SKILL.md`が定める記録の手順に優先し、追従の基点には、試験のファイルを最後に変えたコミットを使う。
- `uv run --frozen python scripts/interleaving_checks.py run --full <試験の名前>`はAuditが使う全範囲の実行コマンドであり、長い試験を10分ほどの区切り（`CHECKS`の`heavy_per_section`）で起動し直す。
- 環境変数で動かす重いシナリオは、試験ファイルの指定（`agent-toolkit/agent_toolkit/_testing/exhaustive_marks.py`）が試験全体の打ち切りを外し、CPU上限を列挙の量に合わせる。
  どの起動の形でも打ち切りで落ちず、ハングは手順ごとの上限（`step_timeout`、60秒か30秒）で検出する。
  変数がなければ`skip`になる。
  次の試験は、変数なしで単独に起動すると、収集0件の終了5になる。
  何も確かめていないので、スキルのコマンドで起動し直す。
  - `git_sync_interleaving_test.py`と`message_box_interleaving_test.py`（変数`AGENT_TOOLKIT_GIT_SYNC_INTERLEAVINGS`）: `.claude/skills/git-sync-interleavings/SKILL.md`
  - `runner_interleaving_test.py`（変数`AGENT_TOOLKIT_RUNNER_AGENT_INTERLEAVINGS`）: `.claude/skills/runner-agent-interleavings/SKILL.md`

## テストとCIの所要基準

テストの種類別の改善判断値は本書「所要時間の基準値」にある。

- pytestは試験が所有するCPU（子プロセスと待機は除く）と実時間を別に判定する。
  net CPUが0.5秒以上（暗号化した通信で動かす画面の試験は1秒以上）なら警告だけで、マージまで進めてよい。
  どちらの上限にも、1件の中で`_at_viewport`により確かめた画面の大きさの数を掛ける。
  個別の警告ラインは`pytest.mark.cpu_limit(seconds, reason=...)`（試験本体だけなら`call_limit`）で指定し、gross CPUが`max(10秒, secondsの10倍)`以上なら失敗する。
- ハングはpytest-timeoutで打ち切る（既定10秒、CIは90秒、`統合時の検証`・`-m browser`・エージェントの会話の中の起動は60秒）。
  共通プラグインが値を選ぶので、担当は`PYTEST_TIMEOUT`や`--timeout`を指定しない。
  既定を超える試験は先に短縮を検討し、実境界の検証に時間が要る時だけ、手元の所要から`pytest.mark.timeout`で指定する（CIの遅さだけを理由に足したり上げたりしない）。

CIワークフローの全体の改善判断値は、CIの作成から終了までの実時間（順番待ちを含み、承認待ちを除く）で12分とする（値の根拠は`docs/development/design-release.md`「CIの所要の改善判断値」）。

- 検収したCIが12分を超えたら、公開とPRの検収の担当がその場で、候補のCIのうち直近に成功した20件の中央値を測る。
  中央値も超えていれば、順番待ちと、律速ジョブ（最後に終わったジョブ）の準備・本体・終了処理のどれが延びたかを分けて原因を調べる。
- ジョブを分ける・足す変更をする担当は、同じ中央値を、変更を`develop`へ公開する前と後に測って比べる。
  後の値は、`--created '>=<公開した日時>'`（例: `2026-12-20T03:00:00+09:00`）を足し、件数が20になってから使う。

中央値は次のコマンドで測る。

```sh
gh run list --workflow ci.yaml --status success --limit 100 --json headBranch,createdAt,updatedAt --jq '[.[]|select(.headBranch|startswith("ci-candidate/"))][:20]|map(((.updatedAt|fromdate)-(.createdAt|fromdate))/60)|sort|length as $n|{"件数":$n,"中央値(分)":(if $n==0 then null else (.[($n-1)/2|floor]+.[$n/2|floor])*5|round/10 end)}'
```

順番待ちは、律速ジョブと、そこから`needs`をたどった先行ジョブ（複数あれば最後に終わったもの）の、`created_at`から`started_at`までの合計とする。
次のコマンドが、終わった順に、ジョブごとの順番待ちと実行の分を出す。

```sh
gh api --paginate "repos/{owner}/{repo}/actions/runs/<run ID>/jobs?per_page=100" --jq '.jobs[]|select(.conclusion!="skipped")|[.completed_at,.name,(((.started_at|fromdate)-(.created_at|fromdate))/6|round/10),(((.completed_at|fromdate)-(.started_at|fromdate))/6|round/10)]|@tsv' | sort
```

`.github/workflows/`の各ジョブの`timeout-minutes`は、同じジョブの直近60 runの正常完了（実処理のステップを実行した成功）の最大所要時間に、その50%と60秒の大きい方を加えて分単位に切り上げる。
正常完了が少ないジョブは前の同じ定義の実績で補い、範囲を変更記録に残す。
ジョブを足した時と、所要が上限に近づいたか超えた時に、そのジョブだけを算出し直す。
CIの所要を調べるか縮める作業は、始めに`.claude/skills/develop-dotfiles/references/verification.md`「pytest分割の所要記録更新」で記録を更新する。

## 共有枠の対応表

| 起動 | 共有枠の扱い |
| --- | --- |
| `make test`、`uv run --frozen pyfltr run` | 使う。本書「短い検証を共有枠の外で進める」の`--short-static`の静的チェックだけは使わない |
| `git commit`内の`pyfltr run --commands=fast` | 少数ファイルの短い静的チェックを除き使う |
| 通常のpytest | ルートの`pyproject.toml`の`addopts`が共通pytestプラグインを読むため使う。本書「短い検証を共有枠の外で進める」の少数の試験の実行は少数の試験専用の枠を使う |
| `make test-browser` | `-p agent_toolkit._testing.pytest_plugin`を指定するため使う |
| `-o addopts=''`のpytest | 同じプラグインを明示しない場合は使わず、専用の1つの枠を自動で取る（ほかの総当たり試験などが動いていれば、終わるまで待つ） |
| 総当たり試験の環境変数（`AGENT_TOOLKIT_*_INTERLEAVINGS`）付きのpytest、`scripts/run_interleaving_mutants.py` | 使わず、上の行と同じ専用の枠を自動で取る |
| `scripts/interleaving_checks.py run --full` | 使わず、専用の枠を10分ほどの区切りごとに取り直す（合間に、待っている別の総当たり試験が先に動く）。`verify-command`で包んでも外側は枠を取らない |
| `--collect-only`のpytest | 使わない |
| `atk run-script verify-command` | 検証を実行するときは使う（子のpytestと`pyfltr run --short-static`は上の各行と同じ）。成功記録の再利用時は取らない。待ち始めに保持者を標準エラーへ出す。`--slot-wait-timeout <秒>`の上限（省略時はなし）に達すると、検証を起動せず終了コード75と`slot_wait_timed_out: true`で終える。これは未実行の初回であり、同じ対象を起動し直してよい |
| `git diff --check`（ラッパー・取り込みで引数がHEADか完全OIDだけの形） | 使わない |
| `scripts/pyfltr_precommit.py --review-static` | 使う（全体の型チェック、変わった試験、横断テストを含む。同じブランチで成功した後は、その後に変えたファイルのlintと試験だけ）。変更ファイルの整形とlint（文書のチェックを除く）を先に枠外で済ませ、自分の`統合時の検証`と重ねずに実行する。実行する時機は`.claude/skills/develop-dotfiles/SKILL.md`「検証で守ること」が定める |

枠はホスト全体で2つ（pyfltr 3.30.0以降）。
pytestと`統合時の検証`は開始からワーカー・子孫の回収まで枠を持ち、入れ子の実行は祖先の所有を継ぐ。

## 検証の操作例

### 操作例1

```bash
atk run-script verify-command -- -- .venv/bin/pyfltr run --no-fix --no-always-targets \
  --commands=file-lines --short-static=file-lines --output-format=jsonl docs/development/index.md
```

### 操作例2

```bash
prefix=/absolute/managed-temp/unique-verification
rc=0
atk run-script verification -- run --output-format=jsonl "$@" > "$prefix.out" 2> "$prefix.err" || rc=$?
printf '%s\n' "$rc" > "$prefix.exit.pending"
mv -- "$prefix.exit.pending" "$prefix.exit"
exit "$rc"
```

### 操作例3

```text
UV_PROJECT_ENVIRONMENT=.venv uv run --frozen python scripts/pyfltr_precommit.py --static-record <managed-tempの記録先> <ステージ済みの対象...>
```

### 操作例4

```text
uv run --frozen python scripts/pyfltr_precommit.py --review-static <着手時の基点>
```

### 操作例5

```text
env --unset=UV_PYTHON UV_NO_SYNC=true PYTHONDEVMODE=1 uv run --frozen pytest -v -o addopts='' -p no:cacheprovider -p agent_toolkit._testing.pytest_plugin -m browser <node ID...>
```

## 所要時間の基準値

| 必要な仕事 | テスト本体の改善判断値 |
| --- | --- |
| 同一プロセス内の通常処理 | 0.1秒 |
| 契約上不可避の実時間待機を含む処理 | 0.5秒 |
| 実プロセス・実Gitなどの境界を使う処理 | 2秒 |
| 外部接続・ブラウザー・大規模結合など | 固有の検出契約、最小構成、起動・待機回数に基づく個別の所要時間見込み |
