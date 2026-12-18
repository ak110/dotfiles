# 処理対象WI一覧の保存と参照

処理対象WI一覧と付属記録の命名規則・作業先・private-notes保存先の対応を示す。

## 名前の形と保存先

stemは次の形である（`dd`は作成日、`HHmm`は実行環境ローカル時刻の作成時刻）。

| `起動経路` | stem |
| --- | --- |
| 作業`process-wi`のレーン | `dd-HHmm_process-wi_レーンNN` |
| メインによる起動 | `dd-HHmm_<日本語の簡潔な名詞>` |

作成先は`$CLAUDE_CONFIG_DIR/plans/<stem>.md`（既定基点は`~/.claude`）であり、メインの`--name`は完全なstemまたは接頭辞なし名称を受け付ける。
同名時は`-<小文字16進数4桁>`が付き、保存時は`dd-<名称>-<小文字16進数4桁>.md`で同名の根の年月階層へ格納される。

一覧と付属記録は同stemで対応して同じcommitに保存される。
同stemの既知一時ファイル（`.lock`・`.bak`・`.tmp`）は作業環境回収対象であり、それ以外の同stemファイルは誤削除・誤取り込みを防ぐため保存も削除もされない。

現在のCLI読取先は`plans/`と`wi-processing-lists/`、新規作成・保存の根は`plans/`、private-notes所在は`atk config get private_notes`出力であり、CI対応レビュー指摘管理表は各根の`ci/`に置かれる別種別である。
