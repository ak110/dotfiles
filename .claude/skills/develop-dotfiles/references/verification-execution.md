# 検証の実行と記録

守る結果: 対象規模に応じた実行枠で待機渋滞を避けて検証し、後続工程が再実行なしで検収・再開できる証拠を残す。

## 検証コマンドの実行

段階の選び方と超過時の検討は`agent-basics:testing-standards/references/testing.md`「変異試験と速度の例」に従い、所要時間の比べ方は`agent-basics:check-execution/SKILL.md`「読む出力」に従う。
共有枠の対象と具体コマンドは本書「共有枠の対応表」を使う。

読み取り専用のサンドボックスでは、pytestと枠を使う検証は一時領域と`execution.queue.lock`へ書けず、試験の前に終わる（`No usable temporary directory`、`Read-only file system`）。
無駄な失敗反復を防ぐため、この診断を受けたら起動オプションを変えた再試行は行わず下記の既存記録確認またはサンドボックス外承認へ進む。
対象のcommitと一致する既存の成功記録を`pyfltr list-runs`で探し、なければ同じコマンドをホストの承認手段でサンドボックスの外で実行し、承認されなければ理由を添えて未実行とする。

### 短い検証を共有枠の外で進める

短い検証は次の2つの経路で共有枠の外を使い、統合時検証などの長い検証が枠を2つとも持つ間も待たない。
条件を満たさない実行は自動で通常の枠を使う。

- 少数の試験を指定したpytest: 試験ファイルかnode IDだけを5件以下指定し、所要の記録（`agent-toolkit/agent_toolkit/_testing/test_durations.json`）の合計が30秒以下で、既定のマーカー選択のまま分割しない実行が対象である。
  xdistを使わず少数の試験専用の枠（ホスト全体で1つ）で動く。
- 少数ファイルの静的検査: `pyfltr run --no-fix --no-always-targets --commands=<ツール> --short-static=<ツール> <ファイル>`で、作業ディレクトリ内の通常ファイル8件以下を対象にする。
  `--commands`のすべてを`--short-static`へも並べる。
  `--short-static sample.py`では先頭のファイルが検査名として消費され、対象が0件なら全体を検査する。
  たとえば`--short-static=ruff-check sample.py`なら、検査名は`ruff-check`、対象は`sample.py`になる。
  dotfilesで指定するツールは`ruff-format`、`ruff-check`、`ty`、`file-lines`、`claude-plugin-validate`とする。
  `ruff-format`は`--no-fix`でも整形を書き込むため、変更したPythonファイルの整形もこの形で行う。
  `claude-plugin-validate`は変更した`plugin.json`か`marketplace.json`を渡す。
  `textlint`と`markdownlint`は枠外で動かないため、文書の検査は通常の枠を使う。
  リポジトリ全体設定の影響を見落とさないため、`file-lines`の少数指定は全体設定を変える`pyproject.toml`・`.gitattributes`・`scripts/check_file_lines.py`には使わず通常枠で回す。
  成功記録を他の工程へ渡すときは、作業ツリーの環境のpyfltr（`.venv/bin/pyfltr`など）と同じ引数を`verify-command`に渡す（`uv run`で包むとpyfltrの実行と判定しない）。
  少数ファイルでの起動例は本書「操作例1」にある。

変更したPythonファイルが9件以上なら、Linuxでは次の例で8件ずつ静的検査へ渡す。
リポジトリ直下で`BASE`に検証前の比較基点を設定する。

```bash
set -o pipefail
{ git diff --name-only --diff-filter=ACMRT -z "$BASE" -- '*.py' &&
  git ls-files -z --others --exclude-standard -- '*.py'; } |
  python3 -c '
import os, pathlib, sys
root = pathlib.Path.cwd()
names = list(dict.fromkeys(filter(None, sys.stdin.buffer.read().split(b"\0"))))
for name in names:
    path = root / os.fsdecode(name)
    if not path.is_relative_to(root) or path.resolve() != path or not path.is_file():
        sys.exit(f"作業ツリー内のリンクでない通常ファイルを指定してください: {name!r}")
sys.stdout.buffer.writelines(name + b"\0" for name in names)
' | xargs -0 -r -n 8 pyfltr run --no-fix --no-always-targets --commands=ruff-check,ty --short-static=ruff-check,ty --
```

NUL区切りにより、空白を含むファイル名も分割しない。
リンクや通常ファイルでない入力があれば、通常の枠へ切り替わる前に一覧全体を拒否する。
ここで変更ファイルの型を調べ、変更していない利用先まで含む型の崩れは`--review-static`の全体の型検査で確かめる。

統合の検証（`scripts/pyfltr_precommit.py --integration`）は通常の枠を使う。
本節の短い検証に加えて、次節「実行の記録と検証範囲」の手順4の試験と手順6の`--review-static`を通してから、実行レビューへ渡す。
依頼文が全体検証をpush後のCIに任せていても、手順6の`--review-static`と、統合の時の候補のCI（手順7）は省けない（全体検証は`make test`などの全件の検査を指す）。

### 実行の記録と検証範囲

シェルからの起動は`agent-toolkit:verify-changes/SKILL.md`「統合実行ツール経由の起動」に従う。
Codexで共有枠を取るpyfltr検証は、本書「操作例2」の形で実行専用のprefixに出力と終了コードを残す。
起動応答を失っても再起動せず、`.exit`がなければ終了未確定、0以外は成功としない。

方式や性能の比較の全量計測は受入の検証と分け、記録の再利用と代表対象での比較を先に選び、全量でしか判断できない比較だけを自分の必須検証と重ならない時間帯に直列に置く（受入の検証は直列化しない）。

1. 対象を`.claude/skills/develop-dotfiles/references/verification.md`「変更範囲の検証の値」で確定する。
   `.venv`を作り直しうるチェック（`uv run --python`や依存の更新など）は、同じ仮想環境のパスでは直列に、並行するなら別のパスで実行する。
2. レーンや統合前の自動修正は、変更したファイルと、そのファイルに必要な整形ツールを明示して実行する。
   例: Pythonファイルの整形は本書「短い検証を共有枠の外で進める」の形で`--commands=ruff-format --short-static=ruff-format`を指定する。
   意図しない全体書き換えを防ぐため、変更ファイル名が得られなければ自動修正は実行せず対象を先に特定する。
   整形設定を変更した場合など、全体への適用が必要なときだけ`make format`を使う。
   対象と設定だけを調べるなら`--plan`を使う。
   調査・計測では対象ファイルを変更しない検査を選び、`--no-fix`で自動修正を抑える。
   `--no-fix`だけでは`ruff-format`などのformatterの書き換えは止まらない。
   commitの前に整形と生成物の更新を済ませて内容を確定する。
   分岐の効果を確かめる差分は`git diff --no-ext-diff --src-prefix=a/ --dst-prefix=b/`で保存し、`git apply`・`git apply -R`で適用・復元する（`diff.noprefix=true`でも解決できる形）。
3. 変更したPythonファイルのコメントは、重い検証やcommitの前に`uv run --frozen python scripts/pyfltr_precommit.py --comment-check -- <変更したPythonファイル...>`で確かめる。
   全件が除外された場合の成功は検査済みに数えない。
   ソースの初回編集では除外設定に当たらない代表ファイル1件で検査が対象へ到達したかと診断の有無を別々に確かめ、違反を直してから同じ書き方を他のファイルへ展開する（対象の限定に失敗しても全体へ広げず、未実行と診断なしを区別する）。
4. commitする内容を確定してから、変更範囲の型・lintとpytestを実行し、失敗を直したら同じ形で実行し直す。
   `develop`・`master`・`main`以外のブランチ（レーンと内部群の作業ブランチ）では`--no-always-targets`を付け、変更ファイルと、変更が壊しうると分かっている試験を実行する。
   実行レビューの前は手元の検査だけで確かめ、CI全体は、レビューが収束して統合の順番が来た後に1回通す（手順7）。
   CIの同時実行の枠は全レーンで分け合い、統合先が進むたびに出し直すと、全レーンの待ちが延びるためである。
   手元で確かめられない変更（`.github/`か`scripts/ci_*.py`、性能検査の基盤、Windowsだけで動く経路、更新経路）がある時だけ、レビューへ渡す前に候補をCI全体に通す。
   手順6のcommitと`--review-static`が成功した後に、`uv run --frozen python scripts/ci_candidate.py --required-only <統合先の完全OID>`を実行する。
   このコマンドはcommit済みの変更だけで条件を判定し、当たらなければpushせずに終了0で返る。
   広い範囲の試験を手元で実行しない（`make test`や、変更が壊しうると分かっている試験を超えるpytest）。
   並んだレーンの試験がホストのCPUを使い切ると、全レーンの検証が時間切れになり、やり直しがさらに負荷を上げるためである。
   同じ作業ツリーから新しい候補を出すと、前の候補のCIは取り消され、前の候補を待っていた側は、失敗ではなく新しい候補への置き換わりとして終わる。
   成功記録は同じリポジトリの全作業ツリーで共有するGit共通ディレクトリ（`--git-common-dir`）へ保存され、統合時の検証（`--integration`）が候補HEADと照合する。
   引き継ぎの条件は`.claude/skills/develop-dotfiles/references/verification-integration.md`「統合の最終検証」にある。
   更新経路（パスは同じ節にある）の修正は、候補のCIの`test-linux (upgrade)`と`update-dotfiles-upgrade (windows)`で確かめ、手元で`check_update_dotfiles_upgrade.py`を実行しない。
   miseツールを使う検証は`uv run --frozen python scripts/prepare_verification_tools.py --tool <miseの設定名> <実行名> -- <検証コマンド>`で不足だけを導入してから起動する。
5. 失敗の確かめ直しには次の形を使う。
   - 失敗した試験だけは`--only-failed --from-run <初回のrun_id>`で実行する。
     `--from-run`を省くとホスト全体の直近の実行を参照し、自分の失敗が残っていても終了0になる。
   - 単一の試験や切り分けは直接pytestで確かめ、収集件数を見る。
     修正前の失敗の件数を数える時は`--maxfail=0`を付ける（既定の`--maxfail=5`では5件で止まり件数を誤る）。
     `-o`・`-p`はpytest固有で、`pyfltr run`へ渡すと終了2になる。
     `-o addopts=''`では`-p no:cacheprovider`も付け、並列化だけを止めるのは`-n 0`とする（`-p no:xdist`は収集前に終了4）。
   - リポジトリの外（managed-tempなど）に置いた一時の試験は設定と隔離が読まれない。
     ルートをcwdにして`uv run --frozen pytest -n 0 -c pyproject.toml --rootdir . -p conftest <一時の試験の絶対パス>`で起動する（ブラウザー試験は`-m browser`を加える）。
   - 回収予定のレーンでstatuslineかClaude Code同梱の型の生成物を残す場合は、対象ディレクトリがない状態で`uv run --frozen python scripts/capture_lane_generated.py <statusline|claude-types>`を使う。
     `.hypothesis` は通常のpytestで構わない。
     署名や構成が生成物の条件に合わない場合、早期回収はそのレーンを保持する。
6. commitする（操作例3で先に静的検証した記録の絶対パスを`DOTFILES_PRECOMMIT_STATIC_RECORD`へ渡すと、indexと実効設定が一致する限りその検査を省く）。
   commit後、初回の実行レビューへ結果を渡す前に、追跡ファイルに未commitの差分がない状態で操作例4の`--review-static`を実行し、成功記録を渡す（レーンとimplementのどちらも通る）。
   関所は変更ファイルのlint（textlintと行数上限を含む）、リポジトリ全体の型検査（ty）、常時対象の横断テストを順に実行し、検証抜けを防ぐため代用は同じHEADの`--review-static`成功記録だけに限定する。
   その前に`scripts/removed_names_check.py`が、`.py`で撤去・改名したPythonの定義名への残った参照（`mock.patch`の対象パスなどの文字列を含む）を探す。
   元の定義を指すと静的に解決できた参照（定数で書いた属性・import・対象パス）があれば、試験が実行しない関数本体の中でも止まるので、統合準備の前に直す。
   同名の一致は調査候補として表示するだけで続行するため、別の定義を指すかを読んで確かめる（Python以外の定義は対象外）。
   実行時に名前を組み立てる参照（文字列の連結で作る属性名や対象パスなど）は解決できず候補にも出ないことがあるため、そうした箇所は自分で確かめる。
   post-applyの工程表の試験（`pytools/post_apply_steps_test.py`）は関所の対象に含まれないため、post-applyの工程を変えたら変更範囲の検証で選ぶ。
   レビュー指摘の修正をcommitしたら、統合準備の報告の前に統合入力のHEADで同じ関所を再実行する。
7. 統合の最終検証は`.claude/skills/develop-dotfiles/references/verification-integration.md`「統合の最終検証」に従う。

### 網羅検査の変異と記録

`-interleavings`で終わる全スキルに共通の手順である。
変異の一覧、反例の読み方、対象に固有の追従は各スキルに置く。

- 毎日のAudit（`.github/workflows/audit.yaml`の`interleaving-mutants`）が、`scripts/run_interleaving_mutants.py`で各スキルの変異を1つずつ適用し、検査が失敗することを確かめる。
  未検出と判定不能（時間切れなど）を分け、検査のファイル名と変異の名前をerrorの注釈とログに出してジョブを失敗させる。
- 対象の順序・ロック・保存の仕方か、検査を変えたら、`uv run --frozen python scripts/run_interleaving_mutants.py <変異名>`で変異が今も検出されることを確かめる。
  差し替え先を改名・削除すると変異の適用が`MissingTarget`で失敗するため、変異の差し替え先とスキルの一覧を合わせて直す。
  性質やシナリオを足したときは、それを破る変異を検査へ加え、同スクリプトの`MUTANTS`へ登録する。
- 反例が出たら、各手順が実際のコードで起こりうるかを確かめる。
  起こらない手順があれば、検査の枠組みの誤りとして直す。
  すべて起こりうる時の扱いと、性質を変えてよい条件は、`agent-basics:formal-verification/SKILL.md`「作成の手順」4と「追従の手順」4に従う。
- 検査ごとの対象ファイルと、CIが動かす範囲は、`scripts/interleaving_checks.py`の`CHECKS`にある。
  共有記録を変える処理やその順序を決める処理を別ファイルへ置いたときは、そのファイルを`targets`へ加える。
- 対象の順序・ロック・保存の仕方を変えたら、実行レビューの前に、該当するスキルの検査を手元で動かす。
  当たる検査の名前は`python3 scripts/interleaving_checks.py select <統合先のcommit>`が、commit済みの変更から出す。
  検査の側の追従は、`agent-basics:formal-verification/SKILL.md`「追従の手順」に従う。
  文面や型だけの変更と、統合先を取り込んだだけの時は、検査も変異も手元で動かさなくてよい。
- 対象を変えた候補では、CIの`interleaving`が当たる検査を必ず動かす。
  候補のCIに収まらない全範囲（`CHECKS`の`audit`）は、毎日のAuditの`interleaving-full`が`develop`のコードで動かす。
- 検査をCIかAuditが動かすため、`verifies`・`verified-digest`も、本文の最終同期commitなどの同期の記録も、どこにも書かない。
  全部のレーンが書き換える行は、並行するレーンの取り込みを競合で止めるためである。
  この扱いは`agent-basics:formal-verification/SKILL.md`が定める記録の手順に優先し、追従の基点には、検査のファイルを最後に変えたcommitを使う。

## テストとCIの所要基準

テストの種類別の改善判断値は本書「所要時間の基準値と観測」にあり、通常の試験はローカルの実時間で1秒未満を目安にする。

- pytestは試験が所有するCPU（テストのthreadと、そのテストが起動したThread・ThreadPoolExecutorの処理。子プロセスと待機は除く）と実時間を別に判定する。
  初回importと旧世代の自動GCを控除したnet CPUが0.5秒以上なら警告だけで、マージまで進めてよい。
  個別の警告ラインは`pytest.mark.cpu_limit(seconds, reason=...)`（試験本体だけなら`call_limit`）で指定する。
  控除前のgross CPUが`max(10秒, secondsの10倍)`以上なら失敗する（`seconds`の既定は0.5秒で、`call_limit`は使わない）。
- ハングはpytest-timeoutで10秒を既定に打ち切り、CIは環境変数`PYTEST_TIMEOUT`で90秒にする。
  統合時検証（`scripts/pyfltr_precommit.py --integration`）、`-m browser`、エージェントの会話の中の起動（委譲先を含む）では、`PYTEST_TIMEOUT`と`--timeout`がなければ共通プラグインが`LANE_PYTEST_TIMEOUT`（60秒）を使う。
  このため担当は値を指定しない。
  正常時にも既定を超える試験は先に短縮を検討し、実境界の検証に時間が要るなら手元の所要から`pytest.mark.timeout`で個別に指定する。
  ハング検出の鈍化を防ぐため、共通プラグインが`PYTEST_TIMEOUT`や`--timeout`まで自動引き上げする前提に任せ、CIの遅さだけを理由に個別マーカー値を足したり上げたりしない。

CI workflowの全体の改善判断値は、CIの作成から終了までの実時間（順番待ちを含み、承認待ちを除く）で12分とする。
変更を出した担当が待つのは順番待ちを含む時間で、実行時間だけを見ると、ジョブを増やすほど順番待ちが延びることに気付けないためである。
12分は、12月19日のCIの記録を使った試算から決めた。
候補のCIのジョブを同時に動く20ジョブの枠の待ち行列で動かし直すと、中央値は変更前の構成で19.5分、集約ジョブを省き、置き換わった候補のCIを取り消す構成で11.9分だった。

- 公開とPRの検収の担当は、検収するCIごとに、順番待ちと、律速ジョブの準備・本体・終了処理の内訳を記録する。
- 検収したCIが12分を超えたら、同じ担当がその場で、候補のCIのうち直近に成功した20件の中央値を測る。
  中央値も12分を超えていれば、順番待ちと実行のどちらが延びたかを分けて原因を調べる。
  候補のCIだけを数えるのは、結果の再利用や影響する試験の選択がなく、いつも全部の検査を動かすためである。
- ジョブを分ける・足す変更をする担当は、同じ中央値を、変更を`develop`へ公開する前と後に測って比べる。
  後の値は、`--created '>=<公開した日時>'`（例: `2026-12-20T03:00:00+09:00`）を足して公開の後に始まったCIだけを数え、件数が20になってから使う。

中央値は次のコマンドで測る。

```sh
gh run list --workflow ci.yaml --status success --limit 100 --json headBranch,createdAt,updatedAt --jq '[.[]|select(.headBranch|startswith("ci-candidate/"))][:20]|map(((.updatedAt|fromdate)-(.createdAt|fromdate))/60)|sort|length as $n|{"件数":$n,"中央値(分)":(if $n==0 then null else (.[($n-1)/2|floor]+.[$n/2|floor])*5|round/10 end)}'
```

律速ジョブは、最後に終わったジョブである。
順番待ちは、律速ジョブと、そこから`needs`をたどった先行ジョブ（複数あれば最後に終わったもの）の、`created_at`（先行ジョブが終わって列に並んだ時刻）から`started_at`までの合計とする。
次のコマンドが、終わった順に、ジョブごとの順番待ちと実行の分を出す。

```sh
gh api --paginate "repos/{owner}/{repo}/actions/runs/<run ID>/jobs?per_page=100" --jq '.jobs[]|select(.conclusion!="skipped")|[.completed_at,.name,(((.started_at|fromdate)-(.created_at|fromdate))/6|round/10),(((.completed_at|fromdate)-(.started_at|fromdate))/6|round/10)]|@tsv' | sort
```

`ci.yaml`・`audit.yaml`・`release-statusline.yaml`の各ジョブの`timeout-minutes`は遅延を失敗として検出する上限である。
値は同じジョブ（OS・行列・所有の有無）の直近60 runの正常完了（実処理のstepを実行した成功）の最大所要時間に、その50%と60秒の大きい方を加えて分単位に切り上げる。
集約するジョブは自身の開始から終了までを数え、正常完了が少ないジョブは前の同じ定義の実績で補って範囲を変更記録に残し、構成や律速の処理を変えたら変更後の実績から算出し直す。
pytestの分割間で所要に偏りがあれば`.claude/skills/develop-dotfiles/references/verification.md`「pytest分割の所要記録更新」で記録を更新する。

## 共有枠の対応表

| 起動 | 共有枠の扱い |
| --- | --- |
| `make test`、`uv run --frozen pyfltr run` | 使う。本書「短い検証を共有枠の外で進める」の`--short-static`の静的検査だけは使わない |
| `git commit`内の`pyfltr run --commands=fast` | 少数ファイルの短い静的チェックを除き使う |
| 通常のpytest | ルートの`pyproject.toml`の`addopts`が共通pytestプラグインを読むため使う。本書「短い検証を共有枠の外で進める」の少数の試験の実行は少数の試験専用の枠を使う |
| `make test-browser` | `-p agent_toolkit._testing.pytest_plugin`を指定するため使う |
| `-o addopts=''`のpytest | 同じプラグインを明示しない場合は使わない |
| `--collect-only`のpytest | 使わない |
| `atk run-script verify-command` | 検証を実行するときは使う（子のpytestと`pyfltr run --short-static`は上の各行と同じ）。成功記録の再利用時は取らない。待ち始めに保持者を標準エラーへ出す。`--slot-wait-timeout <秒>`の上限（省略時はなし）に達すると、検証を起動せず終了コード75と`slot_wait_timed_out: true`で終える。これは未実行の初回であり、同じ対象を起動し直してよい |
| `git diff --check`（ラッパー・統合で引数がHEADか完全OIDだけの形） | 使わない |
| `scripts/pyfltr_precommit.py --review-static` | 使う（全体の型検査と横断テストを含む）。変更ファイルの整形とlint（文書の検査を除く）を先に枠外で済ませ、commitの後に1回だけ、自分の統合時検証と重ねずに実行する |

枠はホスト全体で2つ（pyfltr 3.30.0以降）。
pytestと統合の検証は開始からworker・子孫の回収まで枠を持ち、入れ子の実行は祖先の所有を継ぐ。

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
env --unset=UV_PYTHON UV_NO_SYNC=true PYTHONDEVMODE=1 uv run --frozen pytest -v -o addopts='' -p no:cacheprovider -p agent_toolkit._testing.pytest_plugin -m browser <ファイルかnode ID...>
```

## 所要時間の基準値と観測

| 必要な仕事 | テスト本体の改善判断値 |
| --- | --- |
| 同一プロセス内の通常処理 | 0.1秒 |
| 契約上不可避の実時間待機を含む処理 | 0.5秒 |
| 実プロセス・実Gitなどの境界を使う処理 | 2秒 |
| 外部接続・ブラウザー・大規模結合など | 固有の検出契約、最小構成、起動・待機回数に基づく個別の所要時間見込み |

通常処理と実境界の値は2026年10月31日の選択標本88ケースの実績（本体87ケースが0.1秒以下、実プロセス1ケースが0.73秒）を出発点とする改善判断値であり、全テストの分布から推定する上限と分ける。
上の表の実時間待機を含む処理の値0.5秒は、必要な待機量に余裕を持たせた値である（必要な待機量0.08秒の共有ロックテストは本体0.11秒）。
