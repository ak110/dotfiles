# 共有枠と検証操作の例

| 起動 | 共有枠の扱い |
| --- | --- |
| `make test`、`uv run --frozen pyfltr run` | 使う。`develop-dotfiles`の「短い検証を共有枠の外で進める」の`--short-static`の静的検査だけは使わない |
| `git commit`内の`pyfltr run --commands=fast`（形式検証の記録は照合しない。照合は別のhookの`verification-records`） | 少数ファイルの短い静的チェックを除き使う |
| 通常のpytest | ルートの`pyproject.toml`の`addopts`が共通pytestプラグインを読むため使う。同じ節の少数の試験の実行は少数の試験専用の枠を使う |
| `make test-browser` | `-p agent_toolkit._testing.pytest_plugin`を指定するため使う |
| `-o addopts=''`のpytest | 同じプラグインを明示しない場合は使わない |
| `--collect-only`のpytest | 使わない |
| `atk run-script verify-command` | 検証を実行するときは使う（子のpytestと`pyfltr run --short-static`は上の各行と同じ）。成功記録の再利用時は取らない。待ち始めに保持者を標準エラーへ出す。`--slot-wait-timeout <秒>`の上限（省略時はなし）に達すると、検証を起動せず終了コード75と`slot_wait_timed_out: true`で終える。これは未実行の初回であり、同じ対象を起動し直してよい |
| `git diff --check`（ラッパー・統合で引数がHEADか完全OIDだけの形） | 使わない |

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
