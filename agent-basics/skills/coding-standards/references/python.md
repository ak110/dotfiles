# Python

Pythonのコード・テスト・CLIと静的解析抑制において、言語・OS・仮想環境固有の誤りを防ぎ保守しやすい成果物を保つ基準を示す（ruff・pylint・型チェックの診断と併用する）。

## 言語スタイル

### import・型・docstring

- docstringは冗長化を防ぐため原則省き、配布ライブラリの公開API説明（`agent-basics:coding-standards/SKILL.md`「コメントの記述粒度」）と`__doc__`・`inspect.getdoc()`等が実行時参照する最小箇所に限定する。
- `import`は可能な限り`import xxx`の形でファイル最上部に置き、`as`別名は名前汚染を防ぐため定着した略称（`np`など）・名前衝突回避・互換API差し替えに限定する。
- `@typing.final`が守る契約が必要なら維持し、実装差の吸収は抽象メソッド委譲と契約整理を比べる。

### 標準ライブラリとログ

- 表形式処理は既存採用（新規はデータ量と連携型からpandas・polars比較）に合わせ、`Literal`分岐は`assert_never`で網羅を確かめる。
- `subprocess`のテキスト入出力ではUTF-8（別指定がある相手はその文字コード）を明示し、Windowsで`\n`が`\r\n`へ変換されると入力が破損する子プロセス（`git update-ref --stdin`など）へはバイト列で渡す。
- `isinstance(x, int)`と`isinstance(value, type(reference))`は`bool`も真になるため、整数に限定する場面では`not isinstance(x, bool)`を加える。

### 入力検証とセキュリティ

- API境界と外部入力は既存の型・検証関数や`pydantic`等で契約条件を検証し、外部入力はコードと分けてデータとして扱う（SQLプレースホルダー、`tempfile`安全API、`secrets`等のCSPRNG、PEP 750 `t"..."`の安全レンダラー併用）。
- 任意コード実行・注入・予測可能パスの脆弱性を防ぐため、次の構文はチェックの有無によらず使わず安全な代替APIを使う。
  - 動的コード評価: `eval`（`S307`）、`exec`（`S102`）
  - 安全でない復元: `pickle`（`S301`）、`yaml.load`（`S506`、`safe_load`を使う）
  - 推測可能パスの一時ファイル: `tempfile.mktemp`（`S306`）
  - シェル経由の実行・文字列結合SQL・非暗号乱数: `shell=True`（`S602`・`S604`）、`os.system`（`S605`）、文字列結合SQL（`S608`）、セキュリティ用途の`random`（`S311`）

### 資源の寿命

- 資源は取得直後に`with`・`async with`（関数やfixtureをまたぐ寿命は`ExitStack`や`yield`）で管理し、ネイティブ対応がない資源は`contextlib.closing`・`aclosing`や`try/finally`で解放を保証する。
  `sqlite3`接続はトランザクション用の内側に外側`closing`を重ね、解放結果の確認処理や例外・`KeyboardInterrupt`・`CancelledError`発生時の後段解放を保つ。
- 借りた資源は呼び出し元の寿命を壊さないよう閉じず、既存のトランザクション・停止契約も保ち、既に取得と解放が対応している自作クラスへ余分なインターフェースを足さない。
- `consider-using-with`と`SIM115`の行単位抑制は、資源リーク見逃しを防ぐため常駐プロセスの長寿命資源か`__exit__`仕様不適合の場面に限定し、理由をコメントに書く。

### 実行環境

- Windowsでも実行・解析されるコードでは、OS固有モジュール（`fcntl`・`pwd`・`pty`・`msvcrt`・`winreg`）、venv `python.exe`ランチャーによる親子PID差、拡張子・`.cmd`起動を事前に考慮する。
  `platformdirs`では二重ディレクトリを防ぐため`appauthor=False`を指定する。
- uvとPEP 723スクリプトでは、独立スクリプトは`uv run --no-project --script <path>`（`.python-version`優先回避には`--python <ver>`、キャッシュウォームアップには実行時の絶対パス）を使う。
- プロジェクトの`uv run`には`--frozen`か`--locked`を付け、`uv run --script`ではlockfile不在エラーを防ぐため`uv lock --script <絶対パス>`作成済みのスクリプトだけに`--frozen`を付ける。
  uv 0.14以降は環境変数の`UV_FROZEN`・`UV_LOCKED`でも同じエラーになる。
  それらを継承しうる場所からlockfileのない単独スクリプトを起動する時は、`--no-frozen --no-locked`を両方付けるか両方の変数を外す（`--no-frozen`は`UV_LOCKED`を打ち消さない）。

### argparseとCLIエントリポイント

- オプション追加前に同一名前空間の重複を検索し、`action="append"`は`default=None`にして`parse_args()`後の`None`判定で環境変数を補完する（初期リスト混入防止）。
- CLI不正値の早期検出のため`type=int`等の変換を残して未指定時解決を別関数へ分け、`main`で終了コードを明示してテストから全分岐を直接呼び、`[project.scripts]`変更時は登録コマンド名で実行確認する。

## Python新構文と導入バージョン

対象コードの対応Pythonバージョンと`peps.python.org`の`Python-Version`（例: Python 3.14のPEP 758は`as`なし`except`の括弧省略可）を比べて採否を決める。

## テストコード（pytest）

- 配置はプロジェクト方針（なければ隣の`<name>_test.py`か`tests/`）に合わせ、外側から`parametrize`・`asyncio`・`usefixtures`の順に重ね、空コレクションは`assert not x`で検証する。
- pyfltrの`command-timeout`延長は遅延原因を確認して正常実行にも上限超えが必要と計測できた場面で行う（仕様は<https://ak110.github.io/pyfltr/llms.txt>）。
  fixture関数は`_`始まりで`name`公開とし、複数戻り値はdataclassか型エイリアスにする。
- `pytest-asyncio`は`strict`モードで`@pytest.mark.asyncio`と`@pytest_asyncio.fixture`を使い、monkeypatch代用は`def`で書いて透過転送の`*args`・`**kwargs`に`typing.Any`を付ける。
- Windows venvでは`Popen.pid`と子の`os.getpid()`が異なるため、子自身のPID比較では子から出力させ、ツリー停止確認では`Popen.pid`を使う。
- 設定・環境変数を読むCLIテストでは隔離不足を防ぐためPOSIX（`HOME`・`XDG_*`）とWindows（`LOCALAPPDATA`・`APPDATA`・`USERPROFILE`・`PROGRAMDATA`）の両方を`tmp_path`へ向ける共通fixtureを置く。
  `propagate=False`のロガー検証では対象ロガーへ収集用`logging.Handler`を直接登録して後始末で外す。

## 静的解析の誤検出と抑制

- 重複指摘を減らすため抑制コメントより`assert`（`Popen.stdout is not None`等）や`del`の構文解決を優先する（`subprocess.run(..., capture_output=True, text=True)`は`str`推論のため不要）。
- `sys.path.insert()`直後は`# pylint: disable=wrong-import-position,import-error`を付ける。
  意図的な関数内importは`# noqa: PLC0415  # pylint: disable=import-outside-toplevel`、ty・mypy併用時は`# type: ignore[<code>]  # ty: ignore[<rule>]`を同一行に併記する。
- OS固有モジュールのimportは他OSでの解析失敗を防ぐため分岐の両側とOS専用ファイル内に理由付き`# pylint: disable=import-error`を書く。
