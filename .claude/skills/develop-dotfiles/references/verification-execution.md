# 検証の実行と所要の基準

検証対象と統合対象のリビジョンの食い違いや結果の読み違いで、壊れた変更を通さないようにする。
実装を検証する担当が、選定したリビジョンで、結果を使える状態にする。
変更対象から実行するテストを決める時は`.claude/skills/develop-dotfiles/references/verification.md`を使う。

## 検証コマンドの実行

| 起動 | 共有枠の扱い |
| --- | --- |
| `make test`、`uv run --frozen pyfltr run` | 使う |
| `git commit`内の`pyfltr fast` | 少数ファイルの短い静的チェックを除き使う |
| 通常のpytest | ルートの`pyproject.toml`の`addopts`が共通pytestプラグインを読むため使う |
| `make test-browser` | `-p agent_toolkit._testing.pytest_plugin`を指定するため使う |
| `-o addopts=''`のpytest | 同じプラグインを明示しない場合は使わない |
| `--collect-only`のpytest | 使わない |
| `atk run-script verify-command` | 検証を実行する時は使う。成功記録の再利用時は取らない |
| `git diff --check`（ラッパー・統合で引数がHEADか完全OIDだけの形） | 使わない |

枠はホスト全体で2つ（pyfltr 3.30.0以降）。
pytestと統合の検証は開始からworker・子孫の回収まで枠を持ち、入れ子の実行は祖先の所有を継ぐ。

### 開発環境で短い検証を先に進める

総枠2の同じ受付を使い、開始済みの検証は止めない。
短い検証枠に対応するpyfltrを使う時は、同じ枠へ参加する検証を同じpyfltrのバージョンと `PYFLTR_RESERVE_SHORT_SLOT=1` にそろえる。
通常の検証は同時に1件までとなり、もう一方の枠で短い検証を進める。
短い結果を先に得られる代わりに、通常の検証が続く時は全件の完走が延びることがある。
短い枠の予約に未対応のpyfltrや、予約を無効にした検証が同じ枠に加わると、空き枠は保証されない。

- 短時間と実測した少数ファイルの静的検査は、実効設定が全体を読まないことを確かめて `pyfltr run --slot-short` を使う。
  成功記録を他の工程へ渡す時は、専用環境の `bin/pyfltr` の絶対パスと下の引数を `verify-command` に渡す。
  子コマンドを `uv run` で包むと通常扱いになる。
  記録付きで短い枠を使えるのは、ファイルに閉じる実効設定の `file-lines`、`ruff-check`、`textlint` だけ。
  全体走査になる設定や対象、別名で実行する検査が変わる指定は通常扱いのまま実行する。
- 短時間と実測したpytestのnode IDは、通常マーカーの選択を保った `uv run --frozen pytest -n 0 --slot-short <node ID>` で1つだけ指定する。
  ファイル全体、並列、ブラウザー、ライブ、未分類は通常の枠を使う。
- 統合の横断検証は今までどおり通常の検証として扱う。
  子が枠を管理する場合は統合側で先に取得しない。
  既存の再利用条件、収集だけのpytest、少数ファイルのcommit前静的検査は変えない。

配布済みのpyfltrが短い枠の予約に未対応の間だけ、検収済みpyfltrのwheelを専用の開発環境に入れて試せる。
先に作業ツリーごとの専用パスを `UV_PROJECT_ENVIRONMENT` に指定し、`uv sync --frozen` で現行の環境を作る。
そこへ `uv pip install --python "$UV_PROJECT_ENVIRONMENT/bin/python" --no-deps <wheel>` でpyfltrだけを入れる。
対象の開発セッションで `UV_NO_SYNC=true` と予約の設定を継承させ、`uv run --frozen pyfltr --version` でpyfltrのバージョンを照合する。
統合のCLIも同じ開発環境の `uv run --frozen python -m agent_toolkit.atk lane integrate` から起動する。
配布CLIや常駐プロセスを差し替えず、対象のセッションを閉じれば通常の環境に戻る。
共有キャッシュを分けて実行上限を増やさない。

```bash
uv run --frozen python -m agent_toolkit.atk run-script verify-command -- -- \
  "$UV_PROJECT_ENVIRONMENT/bin/pyfltr" run --slot-short --no-fix --no-always-targets \
  --commands=file-lines --output-format=jsonl docs/development/index.md
```

### 実行の記録と検証範囲

シェルからの起動は`agent-toolkit:verify-changes/SKILL.md`「統合実行ツール経由の起動」に従う。
Codexで共有枠を取るpyfltr検証には、枠待ちの結果を回収できるように次の起動形を使う。
呼出元のmanaged-tempに実行専用のprefixを決め、標準出力・標準エラー・終了コードを別々に残す。
次は同じ実行の起動応答を失っても結果を読み直せるBashの例である。

```bash
prefix=/absolute/managed-temp/unique-verification
rc=0
atk run-script verification -- run --output-format=jsonl "$@" > "$prefix.out" 2> "$prefix.err" || rc=$?
printf '%s\n' "$rc" > "$prefix.exit.pending"
mv -- "$prefix.exit.pending" "$prefix.exit"
exit "$rc"
```

実行の引数は検証対象に合わせて渡す。
起動応答を失っても再起動せず、そのprefixの`.exit`、`.err`、`.out`を観測する。
`.exit`が無ければ終了未確定であり、0以外は成功としない。
`.out`の`header`にある`run_id`で必要に応じて同じ実行のアーカイブを照会する。

方式や性能を比べるための全量計測は、変更の受入に必要な検証と分けて扱う。
まず既存の実行記録の再利用と代表対象での比較を選び、全量でしか判断できない比較だけを、自分が担当するWI処理の必須検証と重ならない時間帯に置き、比較を繰り返す場合はその時間帯で直列に実行する。
受入に必要な検証は直列化せず、枠の数・検査対象・成否条件は変えない。

1. 対象を`.claude/skills/develop-dotfiles/references/verification.md`「変更範囲の検証の値」で確定する。
   `.venv`を作り直しうるチェック（`uv run --python`や依存の更新など）は同じ仮想環境のパスでは直列に実行し、並行する場合は別の仮想環境のパスを指定する。
2. 修正の条件を選ぶ。
   自動修正は`make format`（`uv run --frozen pyfltr fast`）、調査と計測は`--no-fix`を使う。
   統合の準備と最終の検証の前に、通常の実行で整形と生成物の更新を済ませて内容を確定し、以後の読み取りの実行は`--no-fix`に加えて、通常の段でも書き換えるフォーマッターを`--commands`の対象から外す。
   現在の書き換えの段は`ruff-format`、`uv-sort`、`shfmt`、`prek`、`sync-generated-files`である。
   対象のバージョンでの実行のheaderにある有効な全コマンドと`pyfltr command-info <コマンド名> --output-format=json`の実効情報を確かめ、書き換えの段を除いた必要な全チェックを`--commands=<カンマ区切りのコマンド名>`へ指定する。
   設定やバージョンが変わったら一覧を取り直し、選んだ一覧と除外の理由を統合する担当へ渡す。
   分岐の効果を確かめる差分は`git diff --no-ext-diff --src-prefix=a/ --dst-prefix=b/`で保存し、`git apply`・`git apply -R`で適用・復元する。
   `diff.noprefix=true`では通常の`git apply`が接頭辞なしのパスを解決できないため、この形を使う。
3. ソースの初回編集でコメント検査を有効にしている場合は、代表ファイル1件だけに既存の `comment-check` を実行する。
   検査が対象へ到達したかと診断の有無を別々に確かめ、違反を直してから同じ書き方を他へ展開する。
   `uv run --frozen python -m pyfltr.comment_check <代表ファイルの絶対パス>`。
   対象の限定に失敗しても全体へ広げず、未実行と診断なしを区別する。
   変更したPythonファイルのコメントは重い検証やcommitの前に `uv run --frozen python -m pyfltr.comment_check <変更したPythonファイル...>` で確かめる。
   commitのhookではコメントと生成物の同期を先に確認し、失敗時は全検証を起動しない。
   静的チェックで修正が見込まれる時は該当チェックを先に実行する。
   最終検証と同じ条件で再利用できる結果まで実行するなら、後続へ引き継ぐargvと成功記録を使う。
4. commitする内容を確定してから、変更範囲の型・lintとpytestを実行する。
   静的チェックを分けた場合、pytestは同じ対象に `--commands=pytest` で実行する。
   失敗を確定したら直して同じ形で実行し直す。
   `develop`・`master`・`main`以外のブランチ（レーンと内部群の作業ブランチ）では`--no-always-targets`を付け、変更ファイルと、変更した契約を使うテストを実行する（pyfltr 3.31.0以降）。
   全量は統合後のdevelop CIで実行する。
   `uv run --frozen python scripts/pyfltr_precommit.py --consumer-tests <変更ファイル...>`で、文書を読む横断試験やhookの入口を経由する試験を含む、根拠付きの候補のJSONを取得する。
   `--against <完全OID>`を使う場合は、そのOIDとの変更集合から候補を選び、実行引数へパスを追加しても候補の意味判定を変えない。
   比較元を渡さない場合は、明示した対象パスで候補を選ぶため、パスの追加で意味判定の対象が変わり得る。
   `required=true`の直接importのテストと、`reference_contracts`、`cross_contracts`のテストを引数へ加える。
   残る候補は実際の利用関係から採否を決める。
   `cross_contracts`は変更した実ファイルを直接読むテスト、共有の走査範囲、スクリプトの利用関係、役割文書の入出力などから必要なテストを選ぶ。
   CI定義・所有判定・共有fixtureを実際に使うテストは、候補照会と統合前の必須検証で同じ利用関係から選ぶ。
   共有の振る舞いは、`scripts/verification_targets.py`の`_SHARED_BEHAVIORS`が結ぶ実装を差分が変え、その入口をテストが使う場合に選ぶ。
   対応の定義がない実行経路や名前・文字列が一致するだけの候補は、実際の利用関係から採否を決める。
   基底クラスのメソッド署名が変わった時は、静的にたどれる派生実装を`type_checks`に返す。
   `type_checks`のパスを対象に加え、`ty`を実行する。
   `cross_contracts`と`type_checks`は、個別検証ではHEADからの差分と明示した未追跡ファイル、`--against`指定時はその基点からの差分で決まる。
   `reference_contracts`は比較元の有無にかかわらず、実行対象に明示した参照検査も別に含める。
   commit済みの変更を確かめるには、比較元のOIDを`--against`へ渡す。
   差分には削除・改名の旧パスを含め、検証の引数へ足しただけの試験は含めない。
   元のJSONを保持し、曖昧な候補ごとに`source`・`test`・`include`（真偽値）・`reason`（空でない文字列）を持つ`decisions`配列を足して検証の証拠へ保存する（`.claude/skills/develop-dotfiles/references/verification-publishing.md`「統合の最終検証」の`--consumer-review`へ渡す判定JSON）。
   候補に出ない不変条件試験、動的な呼び出し、設定の移行、通知の旧期待値、CLI全体の一覧は、`.claude/skills/develop-dotfiles/references/verification.md`「変更範囲の検証の値」の探索で補う。
5. 失敗の確かめ直しには次の形を使う。
   - 失敗したテストだけは`--only-failed --from-run <初回のrun_id>`で実行する。
     `--from-run`を省いた`--only-failed`は他の作業ツリーを含むホスト全体の直近の実行を参照し、それに失敗が無ければ何も実行せずに終了0となり、自分の失敗が残っていても成功として報告される。
   - 単一のテストは、対象ファイルと必要なら`-k`を渡した直接pytestで確かめ、収集件数が想定と合うかを見る。
   - 直接pytestは、デバッガー、最小再現、環境の切り分けに使える。
     `-o`・`-p`はpytest固有で、`pyfltr run`へ渡すと終了2になる。
     `-o addopts=''`で設定全体を外す場合は`-p no:cacheprovider`も付ける。
     並列化だけを止める場合は`-n 0`を使い、`-p no:xdist`は既存の`-n 4 --dist=worksteal`が認識されずに収集前に終了4となる。
   - 回収予定のレーンで出力を残す場合は、対象ディレクトリが無い状態で `uv run --frozen python scripts/capture_lane_generated.py <hypothesis|statusline|claude-types>` を使う。
     順にpytest、固定のCargo試験、Claude Codeの同梱型の複製を隔離領域で行い、生成した内容を確かめられる記録を作業ツリーへ一緒に置く。
     `hypothesis` は後続の引数をpytestへ渡す。
     既存の出力へ記録を後付けせず、直接起動の出力や生成後に編集したものは保持する。
6. commitする。
   ステージ済みの変更を先にhookと同じ条件で静的検証する時は、次の操作で結果を保持する。

   ```text
   UV_PROJECT_ENVIRONMENT=.venv uv run --frozen python scripts/pyfltr_precommit.py --static-record <managed-tempの記録先> <ステージ済みの対象...>
   ```

   commitの環境変数 `DOTFILES_PRECOMMIT_STATIC_RECORD` に保存された絶対パスを渡す。
   indexの内容・パス・実効設定が一致する場合は、記録したpyfltrの検査だけを省く。
   prekの独立したフックは実行する。
   commitのフックはステージ済みファイルの軽量な静的検査だけを行う。
   ブランチやdetached HEADの別にかかわらずpytestは実行せず、手順4の変更範囲の検証とCIが担う。
   commit後、初回の実行レビューへ結果を渡す前に、commitと内容・検査対象が一致する型・lintの成功記録を確かめる。
   その記録があれば渡す。
   `pyfltr fast`やpytestだけの成功では代用できない。
   必要な記録がなければ、追跡ファイルに未commitの差分がない状態で次を実行し、成功記録を渡す。

   ```text
   uv run --frozen python scripts/pyfltr_precommit.py --review-static <着手時の基点>
   ```

   この記録を、初回の実行レビューへ渡す。

7. 統合の最終検証と、CIが無い場合の全体pytestは`.claude/skills/develop-dotfiles/references/verification-publishing.md`「統合の最終検証」に従う。

### レーンのブラウザー受入

レーンの実ブラウザー受入は、変更した操作・共通部品の利用側に関わるファイルかpytestのnode IDを指定する。
ブラウザーを準備済みのworktreeで、全量の`make test-browser`と同じ開発モード、マーカー、検証プラグインを使う。

```text
env --unset=UV_PYTHON UV_NO_SYNC=true PYTHONDEVMODE=1 uv run --frozen pytest -v -o addopts='' -p no:cacheprovider -p agent_toolkit._testing.pytest_plugin -m browser <ファイルかnode ID...>
```

初回は同じ引数に`--collect-only`を加え、必要な受入シナリオが対象に入ったことを確認する。
レーンは選んだ試験を実ブラウザーで実行し、全量はCIに任せる。

統合で必須となるノードは、候補のworktreeで
`uv run --frozen python scripts/pyfltr_precommit.py --consumer-tests --against <統合先の完全OID>`
を実行し、`browser_tests`で取得する。
Node検証など通常pytestの対象は`cross_contracts`に出るので、通常のpyfltr runへ加える。
新しい画面資産の利用側は、`scripts/verification_browser.py`の既存の対応へ実際に通る操作を結び付ける。
名称の言及だけでは結び付けない。

レーンを統合する時は、候補をcommitし、作業ツリー外の未作成の索引の絶対パスを `DOTFILES_INTEGRATION_EVIDENCE` に指定する。
`UV_PYTHON` は設定せず、次の2コマンドを同じ起動部分・環境から実行する。

```text
atk lane verify-project --record <所有登録> --target-worktree <統合先の絶対パス> --base <統合先の完全OID> --candidate-head <候補の完全OID> --mode prepare
atk lane verify-project --record <所有登録> --target-worktree <統合先の絶対パス> --base <統合先の完全OID> --candidate-head <候補の完全OID> --mode check
```

前者は必須Chromium試験を実行して全合格の証拠索引を作り、後者は同じ子uvで索引の受理可否を返す。
どちらも統合・最終化を行わない。
実統合にも同じ起動条件と索引パスを渡す。
依存・基点・候補が変わったら、追随後に新しい索引パスで取り直す。
レーンを使わない検証で個別の記録が必要な時は、同じclean worktree・実行環境で次の入口を使う。

```text
uv run --frozen --no-sync python -m agent_toolkit._atk.run_command -- uv run --frozen --no-sync python -X dev scripts/verification_browser.py <統合先の完全OID> -- <node ID...>
```

出力の`record_path`を`--verify-run`か`--integration-cross-contracts`の`--integration-evidence`へ絶対パスで渡す。
この入口は通常pytestから独立し、開発モード、`browser`マーカー、ブラウザー検証プラグインを指定する。
個別記録では必須ノードの一覧を省略せず、分割する時は各実行に含めるノードを指定する。
合格した記録でも入力を同定できなかった場合は、依存の差し替えがないことを確認し、診断が示す小さいグループに分けて再実行する。
通常pytestの成功、収集だけの結果、skip、別候補のChromium結果は不足を補わない。

## テストとCIの所要基準

段階の選び方と超過時の検討は`agent-basics:testing-standards/references/testing.md`「速度」に従い、本節はdotfilesの値を持つ。
所要時間の比べ方は`agent-basics:check-execution/references/diagnostics.md`「読む出力」に従う。

| 必要な仕事 | テスト本体の改善判断値 |
| --- | --- |
| 同一プロセス内の通常処理 | 0.1秒 |
| 契約上不可避の実時間待機を含む処理 | 0.5秒 |
| 実プロセス・実Gitなどの境界を使う処理 | 2秒 |
| 外部接続・ブラウザー・大規模結合など | 固有の検出契約、最小構成、起動・待機回数に基づく個別の所要時間見込み |

通常処理と実境界の値は2026年10月31日の選択標本88ケースで本体87ケースが0.1秒以下、実プロセス1ケースが0.73秒だった実績を出発点とする。
待機の基準値には余裕を持たせる（必要な待機量0.08秒の共有ロックテストは本体0.11秒）。
いずれも選択標本に基づく改善判断値であり、全テストの分布から推定する上限と分ける。

通常の試験はローカルの実時間で1秒未満を目安にする。
pytestは試験が所有するCPUと、待機も含む実時間を別に判定する。

- 計上するのは、setup・call・teardownのテスト実行thread、そのテストが起動したThreadの処理、およびThreadPoolExecutorへ投入した処理（既存poolへの投入を含む）のCPUである。
  他のテストやセッション基盤のthread、子プロセスのCPU、待機の実時間は数えない。
- 初回importと共有heapの旧世代の自動GCを控除したnet CPUが0.5秒以上なら、試験を失敗させず終了時サマリーに警告を出す。
  `pytest.mark.cpu_limit(seconds, reason=...)`で個別の警告ラインを、`call_limit`で試験本体だけの警告ラインを指定できる。
- 手元とCIで同じ判定を使う。
  Windowsでもnetの超過だけで失敗にせず、サマリーとJUnitに結果を残す。
  警告は合否に含めず、その場で直さずにマージまで進めてよい。
  改善が要る試験はAWIを登録し、並行して対応を進める。
- 控除前のgross CPUが`max(10秒, secondsの10倍)`以上なら失敗する。
  `seconds`の既定は0.5秒で、`call_limit`はgrossの判定に使わない。
- ハングはpytest-timeoutで10秒を既定に打ち切る（CIは共有ランナーの遅さを見込み、環境変数`PYTEST_TIMEOUT`で90秒にする）。
  並行するレーンで使う値は [並行統合の検証コード](../../../../scripts/pyfltr_precommit_verification.py) の `_INTEGRATION_PYTEST_TIMEOUT` で定める。
  直接検証では、その値を `PYTEST_TIMEOUT` に指定し、既定値と下限をそろえる。
  統合の必須横断検査では指定は不要で、明示した値がある場合だけそちらを使う。
  並行負荷による誤った打ち切りを抑えつつ、既定を使う試験のハングを約1分で検出するためである。
  並行検証の既定値より長い個別指定は維持する。
  正常時にも既定を超える試験は、先に短縮を検討し、実境界の検証に時間が必要なら`pytest.mark.timeout`で個別に指定する。
  個別の値は手元の所要から決める。
  `PYTEST_TIMEOUT`か`--timeout`の指定がある環境では、試験の共通プラグインがそれより短い個別の値をその値まで引き上げるため、CIの遅さに合わせて個別の値を足したり上げたりしない。

CI workflowの全体の改善判断値は、対象HEADの実行開始から必須ジョブの終了までの実時間10分とする。
以前の同workflowの成功実績8〜9分へ約1〜2分の余裕を持たせた値であり、キュー待ちと人間の承認待ちは分ける。
公開の担当とPRの検収の担当は成功時も比べ、律速ジョブの準備・本体・終了処理の内訳を検証記録へ残し、10分を超えたら原因を調べる。

`ci.yaml`・`audit.yaml`・`release-statusline.yaml`の各ジョブの`timeout-minutes`は遅延を失敗として検出する上限であり、10分の改善判断値と別に扱う。
同じジョブ（OS・行列・所有の有無）の直近60 runの正常完了（スキップ・取消・失敗を除き、実処理のstepを実行したもの）の最大所要時間に、その50%と60秒の大きい方を加えて分単位に切り上げる。
結果を集約するジョブは自身の開始から終了までだけを数え、先行ジョブの待ちを含めない。
60 runに正常完了が無いか少ないジョブは、それより前の同じ定義の正常完了で補い、補った範囲を変更記録に残す。
ジョブの構成を変えた場合と律速の処理を短縮した場合は、変更後の正常完了の実績から算出し直す。

pytestの分割間で所要に偏りがあれば`.claude/skills/develop-dotfiles/references/verification.md`「pytest分割の所要記録更新」。
