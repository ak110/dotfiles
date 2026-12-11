# C#の実装

本書は、C#のコードとテストを書く・直す時に、非同期処理と例外、信頼境界での入力検証、xUnitのテストを誤らないための基準と、その仕様と例を持つ。

.NETのコード分析（`CA`の規則）が有効なら、その診断に従う。

## C#の実装の言語スタイル

- 識別子やプロトコル語など機械向けの文字列は、`StringComparison.Ordinal`または`OrdinalIgnoreCase`で比較し、変換には`ToUpperInvariant()`・`ToLowerInvariant()`を使う。
  引数なしの`ToUpper()`・`ToLower()`、カルチャを取らない`char.ToUpper`・`char.ToLower`、検索値に`string`を渡し比較方式を省略する`StartsWith`・`EndsWith`・`IndexOf`や`Compare`など、現在のカルチャに依存する形は人が読む文に限る。
- カルチャ指定と序数比較の漏れを検出するため、CA1304・CA1309・CA1310・CA1311を警告以上で有効にする。
- 新規の対象ランタイムにはサポート中の.NET LTSを基本とし、既存の修正では約束した互換範囲を守る。
- `Nullable`と`TreatWarningsAsErrors`を有効にする。

## 非同期処理と例外

- `async void`はWindows FormsとWPFのイベントハンドラーに限り、ハンドラーの中で例外を捕捉する。
- `ConfigureAwait(false)`はUIに依存しないライブラリ層で付け、`SynchronizationContext`に依存するアプリケーション層（Windows Forms、WPF、Blazorなど）では付けない。
- 広い例外の捕捉は、フックのコールバック、`WndProc`、ワーカースレッドの最上位などに限る。
  `when`フィルターか、箇所を限った`#pragma warning disable CA1031`と理由のコメントで書く。
- 再送出は`throw;`で書く（`CA2200`）。

## 信頼境界

- SQLはパラメーター化し（`CA2100`）、外部プロセスは`ProcessStartInfo.ArgumentList`で起動する。
- 信頼できないXMLは`XmlResolver = null`で読み（`CA3075`）、`BinaryFormatter`の代わりに`System.Text.Json`かMessagePackを使う（`CA2300`）。
- セキュリティ用途の乱数は`RandomNumberGenerator`で作る（`CA5394`）。

## テストコード（xUnit）

- フレームワークは対象プロジェクトの採用に合わせる。
  新しく選ぶときは、`dotnet test`で動き、並列実行とデータ駆動のテストを標準で持つもの（xUnitなど）にする。
- 経過や待機を試験で進める必要があるときは、`TimeProvider`（.NET 8以降）などで時計を置き換える。
  現在時刻の値だけを使う判定には、その値を渡す。
- テストプロジェクトの名前は`<対象>.Tests`にする。

## 仕様と例

検出に使われるアナライザー規則の例は、カルチャがCA1304・CA1309・CA1310・CA1311、広い例外捕捉がCA1031、再送出がCA2200。
SQL、XML、復元、乱数はそれぞれCA2100、CA3075、CA2300、CA5394。
