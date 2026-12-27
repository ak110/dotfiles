# 監査記録: 依存管理

[監査記録の索引](audit-records.md)に収録対象と記録の書式を示す。

## agent-basics/skills/coding-standards/references/dependencies.md：pnpm：2026年11月6日

- 観測日: 2026年11月6日。
- 観測したバージョン: pnpm 12.16.1、切替先12.15.0・12.18.0、Node.js 24.22.2、Linux x64。
  HOME・XDG設定とキャッシュ・npm prefix・PNPM_HOMEを隔離し、Corepackを経由せずnpmで初回導入した。
- 再検証手段: [導入](https://pnpm.io/installation)、[lockfile](https://pnpm.io/lockfile)、[self-update](https://pnpm.io/cli/self-update)の公式仕様を対象バージョンと見比べる。
  隔離環境で`npm install -g pnpm@12.16.1`を実行し、`packageManager`を固定したプロジェクトでインストールと`pnpm self-update <バージョン>`によるpin・boot文書の同時更新を確認する。
  取得済みの切替先キャッシュを除き、boot文書の対象pnpmパッケージの`integrity`を改ざんして`pnpm install --frozen-lockfile`を実行すると、`ERR_PNPM_PNPM_ENGINE_IDENTITY_MISMATCH`で終了コード1になる。
  通常の`pnpm --version`は検証できないバージョンを実行せず導入済みのバージョンへ戻るため、改ざんの拒否はfrozen installで確認する。
  正しいロックファイルを戻して同じ初期状態で成功する対照も確認する。
  公開から4000分未満のバージョンに`pnpm --config.minimum-release-age=4000 self-update <バージョン>`を非対話で実行すると、`ERR_PNPM_NO_MATURE_MATCHING_VERSION`で終了コード1になる。
  再検証時は待機条件内の公開済みのバージョンを選ぶ。
  `packageManager`の`+sha512.<hash>`を除去する挙動は[pnpm 12.18.0のパーサー](https://github.com/pnpm/pnpm/blob/v12.18.0/pnpm/crates/cli/src/cli_args/package_manager.rs)と[pin処理](https://github.com/pnpm/pnpm/blob/v12.18.0/pnpm/crates/cli/src/engine_pm/pin.rs)を見比べて確かめる。
  pnpmのバージョン管理・署名検証・公開待機の仕様が変わったときに再検証する。

## agent-basics/skills/coding-standards/references/dependencies.md：対応するPythonバージョンの追加：2026年10月10日

2026年10月10日の入力WIが保持する観測では、[pytilpackのCI run 38024857168・ジョブ114133431911](https://github.com/ak110/pytilpack/actions/runs/38024857168/job/114133431911)が依存同期の終了1を記録した。
停止した条件はコミット `1de178d2e7fb7e7cbf12135db690ae4a4c31b797`、CPython 3.15.0rc3、pydantic-core 2.46.5のsdistビルドとリンカー`cc`不在である。
使用イメージは`ghcr.io/ak110/pyfltr`のダイジェスト `sha256:224003f281050887c053eb24f14137970df5225b1b2c99af61b960fab43d8103`である。
PyYAML 6.0.3のビルドは成功しており、ビルド発生だけを失敗と判定できない。
同入力の更新コミット `80d4be7`は2026年10月10日の以下の件名を持つ。

```text
fix: 3.15用wheelのあるpydantic-coreへ依存を更新し、CIの3.15でソースビルドが走らないようにする
```

同コミットではpydantic-core 2.50.0にcp315 wheelがある。

[uvのビルド失敗の公式説明](https://docs.astral.sh/uv/reference/troubleshooting/build-failures/#why-does-uv-build-a-package)では、導入環境に合うwheelがなければsdistをビルドする。
[CIキャッシュの説明](https://docs.astral.sh/uv/concepts/cache/#caching-in-continuous-integration)では、ソースからビルドしたwheelもキャッシュする。
ローカルでの成功は、別のCI環境のビルド用ツールとキャッシュの成立を保証しない。

再検証では該当ジョブの全ログとコミットのロックファイルを取得し、Pythonのバージョン、OS・アーキテクチャ、イメージダイジェスト、ビルド開始と終了状態を対応付ける。
同じイメージとPythonのバージョンの隔離環境で、既存wheelキャッシュを使わずにプロジェクトの同期コマンドを実行し、ビルド要件を確認する。
互換wheelを持つバージョンへの更新とCIで必要なビルド用ツールを用意する案を比較し、純Pythonのビルドと環境マーカーにより導入されない依存を区別する。

## 実行時の動きを任せる仕組みと公式ガイドの比較：2026年12月24日

2026年12月24日に、`agent-toolkit/agent_toolkit/`と`pytools/`が実行時の動きを任せる仕組みを、当日の公式ガイドの推奨と既定の制限に照らした。
バージョンは`uv.lock`の導入結果である。
SQLiteは`uv.lock`になく、プロジェクトのPython 3.15.3に付属するバージョン（`sqlite3.sqlite_version`）である。
Microsoft Graphはサービスなので、呼び出すAPIのバージョンを書く。
害のある違いは見つからなかった。

| 仕組みとバージョン | 主な使用箇所 | 公式ガイド | 推奨・既定の制限と、違いの扱い |
| --- | --- | --- | --- |
| Quart 0.23.1（更新通知のSSE） | `_atk/serve/shell_routes.py`の`event_stream` | [Streaming responses](https://quart.palletsprojects.com/en/latest/how_to_guides/streaming_response/)、[Detecting disconnection](https://quart.palletsprojects.com/en/latest/how_to_guides/disconnections/) | 続く応答は初期設定のままでは時間切れになり、その応答だけ`timeout = None`にするよう勧める。そのとおりにし、切断は生成器の`finally`で片付ける。全体の時限は外さない |
| Hypercorn 0.18.0 | `_atk/serve/cli.py` | [Configuring](https://hypercorn.readthedocs.io/en/latest/how_to_guides/configuring.html) | `graceful_timeout`の既定は3秒。更新通知は自分では終わらないので、停止の合図で通知を閉じ、残りは1秒で打ち切る。`keep_alive_timeout`の既定5秒は、使っていない接続だけに当たる |
| watchdog 7.1.1 | `_common/watch_observer.py` | [Installation](https://python-watchdog.readthedocs.io/en/stable/installation.html) | inotifyの監視数はOSユーザーごとに上限がある。上限を上げる設定は求めず、開始に失敗したらポーリングへ切り替えて警告する |
| SQLite 3.55.0（WAL） | `_common/agents_db.py` | [Write-Ahead Logging](https://www.sqlite.org/wal.html)、[Pythonのsqlite3](https://docs.python.org/3/library/sqlite3.html) | WALはネットワークのファイルシステムで動かず、WALでも`SQLITE_BUSY`は起こる。DBは同じホストの状態の保存先に置き、書き込みの順番を待つ（上限は`WRITE_WAIT_SECONDS`）。WALへの切り替えは、最初の1プロセスが排他して済ませる。接続は`with`では閉じないため、必ず`close`する |
| filelock 4.3.2 | `_atk/git_sync_lock.py`、`_common/session_review.py`など | [filelock](https://py-filelock.readthedocs.io/en/latest/) | 既定は無期限に待つ。待つ秒数を呼び出しごとに決め、超えたら保持者を示して失敗する。同じホストの中だけで使う |
| httpx 0.29.0 | `_atk/glatasks.py`、`pytools/_internal/http_retry.py` | [Timeouts](https://www.python-httpx.org/advanced/timeouts/) | 既定は5秒の無通信で失敗する。GLATasksは応答が遅いことがあるため30秒を明示する |
| Microsoft Graph v1.0（メールの差分の読み取りと送信、2026年12月27日に追加） | `_atk/mail_graph.py` | [Delta query](https://learn.microsoft.com/en-us/graph/api/message-delta)、[証明書での認証](https://learn.microsoft.com/en-us/entra/identity-platform/certificate-credentials) | 差分の`$filter`は`receivedDateTime`の`ge`・`gt`だけを受け付ける。証明書の署名はPS256と`x5t#S256`を勧めるので、そのとおりにする |
| Requests 2.34.2 | `_atk/public_model_prices.py`、`_atk/serve/usage_exchange.py` | [Advanced Usage](https://requests.readthedocs.io/en/latest/user/advanced/#timeouts) | 何も指定しなければ時間切れにならず、外部への要求には時限を付けるよう勧める。接続と読み取りの時限を全ての呼び出しで明示する |
| pywebpush 2.5.0 | `_atk/serve/web_push.py` | [pywebpush](https://pypi.org/project/pywebpush/) | `timeout`の既定は無期限、`ttl`の既定は0（端末が接続していなければ捨てる）。5秒と3600秒を明示する |
| fido2 2.3.0 | `_atk/serve/auth.py` | [WebAuthn Level 3](https://www.w3.org/TR/webauthn-3/) | challengeはサーバーが作り、応答と一致させるよう求める。サーバーの側に期限付きで持ち、1回だけ使わせる |

再検証では、`uv.lock`で上の仕組みのメジャーバージョンが変わった時と、Pythonの更新で`sqlite3.sqlite_version`が変わった時に、同じURLの既定値と推奨を使用箇所と比べる。
新しい仕組みに長い応答、待ち、通知、認証、保存を任せる時は、この表へ行を足す。
