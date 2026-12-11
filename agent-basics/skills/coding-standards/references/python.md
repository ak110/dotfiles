# Python

本書に従ってPythonを書く・直す・レビューする担当は、Pythonの言語と検査ツールの性質に合った書き方を選び、OSや実行環境が変わっても同じ結果になり、検査の診断が実際の誤りを示すコードとテストを保つ。

導入済みのruff・pylint・型検査の診断を使い、入力検証と安全な構文は検査がなくても守る。

## 言語スタイル

### import・型・docstring

- docstringは原則として省く。
  パッケージとして配布するライブラリの公開APIは、`agent-basics:coding-standards/SKILL.md`「コメントの記述粒度」のライブラリユーザー向け説明の例外に従う。
  `__doc__`、`inspect.getdoc()`、引数を省いた `@mcp.tool()` などが参照する場合は、明示の引数へ移すか必要な部分だけを残す。
- `import`は可能な限り`import xxx`の形で最上部に書き、`as`の別名は定着した略称（`np`など）、名前の衝突の回避、互換APIへの差し替えに限る。
- `@typing.final`が守る契約が必要なら制約を保つ。
  実装差のために抽象メソッドへ委譲する案と、契約を整理する案を比べる。

### 標準ライブラリとログ

- 表形式の処理に使うライブラリは、データ量と連携先の型からpandas・polarsなどを比べる。
  既存プロジェクトでは採用済みのものに合わせる。
- `Literal`で分岐するときは、`assert_never`などですべての場合を網羅したことを確かめる。
- `subprocess`をテキストモード（`text=True`か`encoding`の指定）で起動すると、Windowsでは入力の`\n`が`\r\n`へ変わる。
  改行を厳密に保つ子プロセス（`git update-ref --stdin`など）へは、バイト列へ符号化して渡す。
- `subprocess`のテキストの入出力ではUTF-8を明示し、呼び出し先が別の文字コードを定めるときはそれを指定する。
- `isinstance(x, int)`と`isinstance(value, type(reference))`は`bool`の値にも真を返すため、数値だけに限るときは`bool`を除く条件を足す。

### 入力検証とセキュリティ

- APIの境界と外部からの入力は、契約に必要な条件を検証する。
  既存の型・検証関数を使い、構造化データに必要なら`pydantic`などを比べる。
- 外部入力はコードと分けてデータとして渡す。
  SQLはプレースホルダーを使い、一時ファイルは`tempfile`の安全なAPIで作り、セキュリティ用途の乱数はCSPRNG（`secrets`など）で作る。
- PEP 750のテンプレート文字列（`t"..."`、Python 3.14以降）の安全性は後段のレンダラーで決まるため、SQLやHTMLの生成では安全対策を持つレンダラーと組み合わせる。

次の構文を避ける（括弧内はruffの規則名。配布先で有効とは限らないため、検査がなくても守る）。

- 動的なコードの評価: `eval`（`S307`）、`exec`（`S102`）
- 安全でない復元: `pickle`（`S301`）、`yaml.load`（`S506`）
- 推測できるパスの一時ファイル: `tempfile.mktemp`（`S306`）
- シェルを介したコマンドの実行: `shell=True`（`S602`、`S604`）、`os.system`など（`S605`）
- 文字列の結合や整形で組み立てたSQL（`S608`）
- セキュリティ用途の`random`（`S311`）

### 資源の寿命

- 資源は取得の直後に`with`か`async with`で囲み、寿命が関数やfixtureにまたがるときは`ExitStack`やfixtureの`yield`などで解放の責任を渡す。
- 必要な解放まで行うネイティブの`with`・`async with`を優先する。
  標準の仕組みがないか、あっても必要な解放をしないときに、所有する資源の解放が`close()`か`await aclose()`で完結するなら、`contextlib.closing`・`contextlib.aclosing`を使う。
  トランザクションの確定・取り消しなど既存の終了処理も要るなら、それを残したうえで外側で解放する（`sqlite3`の接続のコンテキストマネージャーはトランザクションを終えるが接続を閉じないため、外側を`closing`で囲む）。
  停止の手順や待機など別の後始末が要るなら、それを行うコンテキストマネージャーか`try/finally`で保証する。
  `closing`・`aclosing`は終了メソッドの戻り値を捨て、例外は伝える。
  戻り値で回収の失敗や残存を判定する資源は、同期でも非同期でも`closing`・`aclosing`に替えず、戻り値を確かめる処理を残す。
  例外で失敗を伝える資源は、既存の例外処理を保ったまま`closing`・`aclosing`を使ってよい。
- 借りた資源は閉じず、既存のトランザクションや停止の契約も変えない。
- 呼び出し側が資源を持つ自作クラスの寿命を`with`で管理する場合は、対応するコンテキストマネージャーの契約を実装する。
  既存の寿命管理で取得と解放が対応していれば、別のインターフェースを追加しない。
- 後始末を順に行うときは、前段で例外、`KeyboardInterrupt`、`CancelledError`が起きても後段の解放が実行される構造にする。
- pylintの`consider-using-with`とruffの`SIM115`を行単位で抑えるのは、常駐するプロセスが資源をプロセスの寿命を超えて持つ場合か、`__exit__`の仕様が要件に合わない場合に限り、理由をコメントに書く。

### 実行環境

Windowsでも実行・静的解析されるコードとテストは、次の差を事前に確かめる（Linuxでの検証はOSの差を検出できない）。

- 他のOSにない標準モジュール（`fcntl`、`pwd`、`pty`、`msvcrt`、`winreg`など）がある。
- venvの`python.exe`が中継するため親と子でPIDが違い、テストでの扱いは本書「テストコード（pytest）」に書く。
- 実行ファイルは拡張子付きの名前や`.cmd`で起動する。
- `platformdirs`の`user_config_dir`などに`appauthor=False`を渡さないと、Windowsで`%LOCALAPPDATA%\<appname>\<appname>\...`と名前が重なる。

uvとPEP 723のスクリプト（`# /// script`のメタデータ）には次の固有の挙動がある。

- `pyproject.toml`がある階層の下で`uv run`すると、そのプロジェクトがインストールされる。
  独立したスクリプトは`uv run --no-project --script <path>`で実行する。
- `.python-version`はスクリプトの`requires-python`より優先され、そのバージョンがないと`error: No interpreter found for Python <ver>`で失敗する。
  `--no-project`では避けられないため、`uv run --python <ver> --script <path>`でバージョンを指定する。
- `uv run --script`の仮想環境のキャッシュはスクリプトのパスごとに分かれる場合がある（キャッシュキーの規則は公式に定めがない）。
  時間制限のある実行の前に温めるときは、実行時に使う絶対パスで温める。
- プロジェクトのlockfileを使う`uv run`には`--frozen`か`--locked`を付ける（prekなどは親の`UV_FROZEN`を引き継がない）。
- `uv run --script`では、スクリプト用のlockfileがあるときだけ`--frozen`を付ける。
  lockfileがないと`Unable to find lockfile for Python script`（終了コード2）で失敗するため、固定したいときは先に`uv lock --script <スクリプトの絶対パス>`で作る。

### argparseとCLIエントリポイント

- 既存のパーサーへオプションを足す前に、同じ名前空間で同じオプション文字列が使われていないかを検索する（重複は実行時の衝突エラーになる）。
- `action="append"`の引数は`default=None`にし、環境変数での補完は`parse_args()`の後で値が`None`のときだけ行う（空リストなどは型検査の誤りや初期要素の混入を招く）。
- 環境変数や設定ファイルでの値の解決を足しても`type=int`などの変換は残し、未指定時の解決は別の関数に分ける（CLIの不正値を早く型エラーにするため）。
- エントリポイントは`main`として公開し、終了コードを`sys.exit(exit_code)`か`sys.exit(main())`で明示し、対象ごとのエラーを捕捉して続ける処理は失敗が1件でもあれば0以外で終える。
  テストは`main`を直接呼び、失敗終了を含むすべての分岐の終了コードを確かめる。
- `[project.scripts]`の`module:main`を追加・変更したら、登録されたコマンド名で実行して確かめる（`python -m`は登録を経由しない）。

## Python新構文と導入バージョン

新しい構文を使えるかは、対象コードが対応するPythonのバージョンと、`peps.python.org`のメタデータの`Python-Version`で判断する。

## テストコード（pytest）

- テストファイルの配置はプロジェクトの方針に従い、なければ同居（隣に`<name>_test.py`を置き配布物から除く）か集約（`tests/<module>_test.py`）を選ぶ。
- 入力だけが違うテストは`@pytest.mark.parametrize`、戻り値を使わないfixtureは`@pytest.mark.usefixtures`で書き、外側から`parametrize`、`asyncio`、`usefixtures`の順に重ねる。
- 空のコレクションの検証は`assert not x`と書く（pylintの`use-implicit-booleaness-not-comparison`）。
- pyfltrの`command-timeout`は、遅延の原因を確かめ、正常な実行にも現行の上限を超える所要が必要と計測できた場合に延ばす。
  使用中のバージョンの値と挙動は<https://ak110.github.io/pyfltr/llms.txt>で確かめる。
- fixture関数の名前は`_`で始めてテストから参照する名前を`name`引数で公開し、複数の値を返すfixtureは型エイリアスかdataclassで各値の意味を示す。
- `pytest-asyncio`は`asyncio_mode = "strict"`で使い、テストに`@pytest.mark.asyncio`、fixtureに`@pytest_asyncio.fixture`を付ける（strictでは`@pytest.fixture`と`async def`の組み合わせは働かない）。
- monkeypatchで副作用を持つ代用は`def`で定義する。
  呼び出しの契約を検証する代用には引数を明示し、`**kwargs`は透過的に引き継ぐ代用など、追加引数を受ける意図がある場合に使う。
  引数をそのまま別の関数へ渡す代用の関数では、`*args`と`**kwargs`の型を`typing.Any`にする（`object`ではpyright、ty、mypyが渡し先で型の不一致を報告する）。

Windowsのvenvの`python.exe`は、Python本体を子プロセスとして起動するランチャーである。
そのため`subprocess.Popen([sys.executable, ...]).pid`は、子プロセスの中の`os.getpid()`と一致しない。
子プロセス自身のPIDと比べるテストでは、子プロセスに標準出力かファイルで自分のPIDを報告させる。
プロセスツリーの根として停止や生存を確かめる目的なら、`Popen.pid`をそのまま使える。

### 環境変数・設定ディレクトリのテスト隔離

- 設定ディレクトリや環境変数を読むCLIのテストは、CLIが設定を読みうる場所をOSを問わず洗い出し、`monkeypatch`ですべてを`tmp_path`の下へ向ける共通のfixtureを置く。
- 対象には独自の環境変数に加え、POSIXの`HOME`、`XDG_CONFIG_HOME`、`XDG_CACHE_HOME`、`XDG_DATA_HOME`と、Windowsの`LOCALAPPDATA`、`APPDATA`、`USERPROFILE`、`PROGRAMDATA`を含める。
  特定のOS向けのCLIでも、テストを実行するOSと参照する変数が違うと隔離が漏れる。

### ロギング出力の検証

- `caplog`はルートロガーへ伝播したレコードだけを捕捉するため、`propagate=False`のロガーの出力を捕まえない。
  `capsys`が差し替えた`sys.stdout`と、fixtureで足した`StreamHandler(sys.stdout)`のストリームも一致しない場合がある。
  対象のロガーへ収集用の`logging.Handler`を直接登録し、fixtureの後始末で外すと、これらに左右されずに検証できる。

## 静的解析の誤検出と抑制

- Pythonでは複数の検査が同じ箇所を重ねて指摘しやすいため、`assert`や`del`などの構文で解決できるときは抑制のコメントより構文を選ぶ。
- `subprocess.run(..., capture_output=True, text=True)`の`stdout`・`stderr`は、mypyとpyrightで`str`と推論されるため、型の限定は要らない。
  `subprocess.Popen`の`stdout`・`stderr`は`None`を含む型になるため、ストリームとして使う前に`assert proc.stdout is not None`などで限定する。
- `sys.path.insert()`の直後の`import`にpylintが`wrong-import-position`と`import-error`を誤って出すときは、`# pylint: disable=wrong-import-position,import-error`を併記する。
- 意図して関数の中で`import`するときは、`# noqa: PLC0415  # pylint: disable=import-outside-toplevel`を併記する。
- tyとmypyが両方有効な環境で型の警告を抑えるときは、`# type: ignore[<mypy-code>]  # ty: ignore[<ty-rule>]`を同じ行に併記する。
- 実行中のOSにない標準モジュールのimportには、OS判定の分岐の両側と、特定のOS専用のモジュールやテストの中でも、`# pylint: disable=import-error`と理由を書く。
  pylintは`sys.platform`や`os.name`の分岐を無視の条件として扱わないため、片方だけ抑えると別のOSで初めてエラーになる。

## 仕様と例

### Python新構文の例

例: PEP 758（Python 3.14）は`except`と`except*`の例外型の括弧を省ける。
`as`で束縛するときは括弧が要る。

### 仮想環境とテストの仕様

Windowsのvenvの`python.exe`は本体を子として起動するので、`Popen.pid`は子自身の`os.getpid()`と一致しない。
`uv run --script`のキャッシュはスクリプトのパスで分かれる場合があり、公式のキャッシュキー規定はない。
スクリプト用lockfileなしで`--frozen`を指定すると終了コード2（`Unable to find lockfile for Python script`）になる。
