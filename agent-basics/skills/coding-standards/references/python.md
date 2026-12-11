# Pythonの仕様と例

## Python新構文と導入バージョン

例: PEP 758（Python 3.14）は`except`と`except*`の例外型の括弧を省ける。
`as`で束縛するときは括弧が要る。

## 仮想環境とテストの仕様

Windowsのvenvの`python.exe`は本体を子として起動するので、`Popen.pid`は子自身の`os.getpid()`と一致しない。
`uv run --script`のキャッシュはスクリプトのパスで分かれる場合があり、公式のキャッシュキー規定はない。
スクリプト用lockfileなしで`--frozen`を指定すると終了コード2（`Unable to find lockfile for Python script`）になる。
