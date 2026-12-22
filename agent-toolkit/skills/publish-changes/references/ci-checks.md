# 公開候補のCI定義判定と待機

公開候補と同一ref・完全SHAのCIを確実に監視・検収する手順を示す（コマンド例は`agent-toolkit:publish-changes/references/ci.md`、失敗への対処は`agent-toolkit:publish-changes/SKILL.md`「CI失敗の証拠と対処」）。

## 公開先に対応するCI定義の判定とCIの待機

- GitHubは`.github/workflows`直下の`.yml`/`.yaml`、GitLabは有効なCI設定とAuto DevOpsの有無でCI定義を判定する。
- push前に更新refごとの`--write-baseline`を作成し、push後は`atk run-script wait-ci -- --baseline <パス> --sha <完全SHA>`をバックグラウンドで起動して完了を待つ（監視中に重複pushや不要な手動再実行はしない）。

### 待機の終了値から選ぶ操作

- `0`: 全監視対象が成功完了したことを確認してCI通過とする。
- `1` / `6`: 失敗ジョブのログを取得して原因と変更帰属を特定する（`6`は実行中ジョブが残る途中失敗通知のため、委譲先は即時通知を送りつつ同じ引数で監視も継続する）。
- `2`: タイムアウトのため同じSHAと記録を保って監視を再開する。
- `3`: forge CLI失敗（私設GitLabはAPIトークンとCA証明書付きcurlでジョブ一覧を照会し、それ以外は続行不能として報告する）。
- `4` / `5` / `8` / `130`: 順に`run未登録`（未通過扱い）・`CI定義なし`（ローカル検証成功と組で受理）・`CI実行対象外`（同左）・`中断`として扱う。
- `7`: 引数誤りを修正して再実行する。
