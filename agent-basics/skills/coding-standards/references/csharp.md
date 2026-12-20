# C#の実装

C#のコードとテストでカルチャ依存・非同期例外・注入脆弱性などの誤りを防ぎ、保守しやすい成果物を保つ基準を示す（有効な`CA`アナライザー診断に従う）。

## C#の実装の言語スタイル

- 識別子やプロトコル語など機械向けの文字列はカルチャ差による比較不一致を防ぐため`StringComparison.Ordinal`・`OrdinalIgnoreCase`と`ToUpperInvariant()`・`ToLowerInvariant()`で扱う。
  カルチャ依存のオーバーロードは人間が読む文の表示に限定し、CA1304・CA1309・CA1310・CA1311を警告以上で有効化する。
- 新規ランタイムはサポート中の.NET LTSを基本とし（既存修正は互換範囲を維持）、`Nullable`と`TreatWarningsAsErrors`を有効にする。

## 非同期処理と例外

- `async void`は未捕捉例外でプロセスを異常終了させる害があるためWindows FormsとWPFのイベントハンドラーに限定して内部で例外を捕捉し、それ以外は`Task`・`ValueTask`を返す。
- `ConfigureAwait(false)`はUI非依存のライブラリ層で付け、`SynchronizationContext`を要するアプリ層（Windows Forms・WPF・Blazorなど）ではスレッド復帰を壊さないよう省く。
- 広い例外の捕捉は欠陥隠蔽を防ぐためフック・`WndProc`・ワーカースレッド最上位などに限定し（`when`フィルターか箇所限定の`#pragma warning disable CA1031`と理由を添え）、再送出はスタックトレースを保つため`throw;`で書く（`CA2200`）。

## 信頼境界

- SQLはパラメーター化し（`CA2100`）、外部プロセスは引数注入を防ぐため`ProcessStartInfo.ArgumentList`で起動する。
- 信頼できないXMLは`XmlResolver = null`で読み（`CA3075`）、`BinaryFormatter`は任意コード実行を防ぐため使わず`System.Text.Json`かMessagePackを使う（`CA2300`）。
- セキュリティ用途の乱数は`RandomNumberGenerator`で作る（`CA5394`）。

## テストコード（xUnit）

- 既存フレームワークに合わせ（新規は`dotnet test`で並列・データ駆動対応のxUnitなど）、テストプロジェクト名は`<対象>.Tests`にする。
- 待機や経過を進める試験では`TimeProvider`（.NET 8以降）などで時計を差し替え、時刻値のみの判定には値を直接渡す。

## 仕様と例

検出アナライザー規則の例: カルチャはCA1304・CA1309・CA1310・CA1311、広い例外捕捉はCA1031、再送出はCA2200、SQL・XML・復元・乱数はCA2100・CA3075・CA2300・CA5394。
