# 公開候補のCI定義判定・待機・失敗対処

守る結果: 公開候補と同一SHA・refのCIを漏れなく監視・検収し、揺れる失敗や共有履歴破壊を起こさずに失敗原因を処置する。

接続・起動例・終了コード表は`agent-toolkit:publish-changes/references/ci.md`にある。

## 公開先に対応するCI定義の判定

承認済みのforge・ホスト付きリポジトリ・更新ref・対象commitごとにツリーと有効設定から判定し、公開先・commit・参照設定・コマンド・終了コード・診断を記録する。

- GitHubは`git ls-tree -r <対象commit> -- .github/workflows`終了0で直下の`.yml`/`.yaml` blobが0件なら不在とする。
  GitLabは権限欠落なしに標準・独自`ci_config_path`（外部を含む）が無効かつ継承込みAuto DevOpsも無効と確定したときだけ不在とする。
- `CI定義なし`: baselineと監視を省き、不在証拠＋ローカル検証成功で確定する。
- `CI実行対象外`（終了コード8）: 出力のproject・commit・ref・errorsを保存し、ローカル検証成功（未実施なら実行後）と組で受理する。
- `run未登録`（終了コード4）と`未判定`（取得失敗・権限不足・切り詰め等）: 成功や不在と誤認せず「公開工程の続行不能の受渡し」へ回す。

## CIの待機

`atk run-script wait-ci`（`-- --help`確認、曖昧時はホスト付き`--repo`と`--forge`明示、GitLabの`GITLAB_API_HOST`は上書きしない）を使う。

### baselineの作成

pushのたびにmanaged-tempの新ディレクトリへ更新refごとの`--write-baseline <JSONパス>`を作る。
`--repo`（owner/repoかホスト付きURL）・`--forge`・`--ref`・`--source-ref`（refspec左辺のみ、別worktree起動時は`--sha`も）を明示する。

### 待機の起動と回収

- push後は`atk run-script wait-ci -- --baseline <絶対パス> --sha <pushしたSHA>`を実行する。
  baselineなしや他主体push待ちは`--wait-sha`と`--failure-record`、GitLab明示起動済みは同一リポジトリ・ref・完全SHA検証のもと`--pipeline-id`を渡す。
- 背景で起動して重複起動を避け、ホスト停止時はジョブを再実行せず同じSHAと記録で監視だけを再開する。
- `--timeout`は同一ジョブ構成の過去成功run所要時間（`updatedAt - startedAt`）＋猶予とし、ホスト背景上限を`--timeout`より長く保つ（7,200,000ms超は分割待機して終了コード2で継続、Codexは二層待機か軽量委譲を選択）。
  監視中は手動`gh workflow run`や`cancel-in-progress: true`下の重複pushを避け、別プロジェクト下流パイプラインが必要なら別途観測する。

### CI通過の判定

- 全監視対象が終了0で完了表示があるときだけ「CI通過」とし、固定した公開先refと完全SHA（別refの成否は代用不可）で判定する。
- 揺れる失敗が同SHA再実行だけで通った場合は通過扱いせず「CI失敗の証拠と対処」手順7へ進み、成功時も所要時間基準との比較を記録する（時間超過だけで公開停止はしない）。

### 待機の終了値から選ぶ操作

- `0`: CI通過条件で検収する。
- `1`: 失敗証拠を補い全件の帰属と修正範囲を決める。
- `2`: 同じSHAと記録を保ち`--timeout`を見直して再開する。
- `3`: 私設GitLabは次節で回復し、それ以外は「forge CLI失敗」とする。
- `4`・`5`・`130`: 順に「run未登録」「CI定義なし」「中断」とする。
- `6`: 委譲先公開中は直ちに即時通知（SHA・run・失敗job・診断・取得済み試験名とログ保存先）を送り、失敗対処と並行して同一引数全体（`publish-candidate`なら同コマンド）で監視を再開する。
- `7`: 引数を直して再起動する。
- `8`: 「CI実行対象外」として扱う。

## 私設GitLabのCLI失敗からの回復

終了コード3の私設GitLabに限りAPIトークンと必要な`--cacert "$GITLAB_CA_CERT"`（未入手時は影響開示と認可後に限り`-k`報告）でcurl照会する。
指定実行IDと同一プロジェクトの子・全ジョブ（一覧は100件未満ページまで全取得）を確認し、未確認が残れば未判定とする。

## CI失敗の証拠と対処

1. `wait-ci`保存ログを優先読取し、未取得のGitHub失敗jobは64KiB欠落があり得る`--log-failed`を避けてjob単位API（`--allow-escape-sequences`）とartifactをmanaged-tempへ保存する。
   2回目未解消や初回境界では`agent-basics:bugfix/SKILL.md`を適用する。
2. `agent-basics:bugfix/references/ci-failures.md`と`agent-basics:bugfix/references/prevention-and-ci.md`に従い、全失敗ジョブの原因箇所と変更帰属を分類する。
   Python同期再現は試行worktreeの専用環境を使う。
3. 今回変更帰属または公開阻害欠陥は同一公開系列でまとめて直し、無関係な別件は既存active AWI照合または新規AWI登録（揺れる失敗は妨げ解消優先として報告）へ回す。
   未確定は無関係扱いせず切り分けを続ける。
4. 再pushごとに新baselineで前回失敗ジョブの監視包含を確かめ、手動再実行時も同引数全体で`wait-ci`を再監視する。
   揺れる失敗や一時障害も境界再試行・代役または別件AWI化で処置し、未解消なら「CI未通過」として原本と帰属を報告する。

### 原因commitへ取り込む区分

共有履歴の上書き事故を防ぐため、原因commitへの取り込み（amend・fixup＋autosquash）は次の3条件を直前にすべて満たすときだけに限定し、1つでも欠けるかブランチ保護拒否時は通常commitを追加する。

- push先がリモートHEAD指し先（`git ls-remote --symref <remote> HEAD`）と異なる。
- push先がリポジトリ規範で直接push・force push禁止のブランチと異なる。
- `git fetch --all --prune`後の`git for-each-ref --contains=<最古書換commit> refs/heads/ refs/remotes/`がpush先ローカルブランチとその追跡ブランチだけである。

更新時は`git push --force-with-lease=<destination ref>:<観測済みremote OID>`と明示dry-runで保護し、新旧OID・`git range-diff`・原因対応をCI記録へ残す。
