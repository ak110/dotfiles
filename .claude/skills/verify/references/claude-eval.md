# 実認証で発話分類を確かめる

発話分類など規範の効果を実認証のClaude Codeで観測する担当が、評価の起動を通常の状態や振り返り待ちから隔離し、評価側と通常側の結果を区別して残すための手順である。

Linuxで `claude -p` を直接起動すると、非対話でも通常の振り返り待ちに登録される。
評価では `agent-basics:writing-standards/references/investigation.md`「エージェントCLIを検証で起動する時の隔離」に従い、検証記録は残して状態だけを分ける。

1. 各評価入力は`atk run-script claude-eval-launch`から起動し、`env -i`やシェルスクリプトから`claude`を直接起動しない。
   評価領域はログインホームを含まない絶対パスのディレクトリとし、作業ディレクトリと検証するプラグインの複製をその中に置く。
   `--area <評価領域> --cwd <評価領域>/work -- claude -p ...`の形で渡すと、起動口は起動ごとに評価領域へ新しい専用ホーム`home-*`を作り、Claude設定・XDGの各保存先をその配下へ置いて照合する。
   起動元のホームや既存のホームは使わない。
   Claude Codeの設定の`env`で保存先の環境変数（`HOME`、`CLAUDE_CONFIG_DIR`、XDGの各変数）を上書きする起動は、照会先がずれるため拒否される。
   照合の対象は、子の環境から解決した`HOME`、`~/.claude.json`、`CLAUDE_CONFIG_DIR`と配下の`projects`、XDGの各保存先、`agent-toolkit/session-review/pending`、作業ディレクトリ、`--plugin-dir`の実体パスである。
   評価領域の外を指すか確かめられない保存先があれば起動せず終了コード3で終わり、照合の結果は`<評価領域>/launch-evidence.jsonl`に残る。
   空の作業ディレクトリやplan権限だけでは隔離にならない。
   合成のSessionStartを再生する場合も同じ状態ルートの境界で確認する。
2. 同じ配布版のClaude Code・プラグイン・規範・hookと、資格情報を複製せずに使える同じ認証経路をそろえる。
   隔離したホームには通常の資格情報が無いため、起動元の環境から渡せる認証経路がある場合だけ評価入力を送る。
   起動口が拒否した時と認証できない時は、通常環境に切り替えない。
   欠けた実認証の観測と合成で確認した範囲を分けて残す。
3. 入力、応答、起動ログを評価の証拠として保存する。
   通常側の対照は、評価ではない非対話の起動を別の評価領域から同じ起動口で起動し、通常の実ホームと実状態を使わない。
   子が終了したら、評価側と通常側に見立てた各領域の`launch-evidence.jsonl`の`decision: launched`の行から照会の環境を再構成する。
   その行の`checks`から、次の`name`の`resolved`を各環境変数へ渡す。

   | 環境変数 | `checks[].name` | 渡す値 |
   | --- | --- | --- |
   | `HOME` | `HOME` | `resolved` |
   | `CLAUDE_CONFIG_DIR` | `CLAUDE_CONFIG_DIR` | `resolved` |
   | `XDG_CONFIG_HOME`・`XDG_DATA_HOME`・`XDG_CACHE_HOME` | 環境変数と同名 | `resolved` |
   | `XDG_STATE_HOME` | `agent-toolkit state` | `resolved`の親ディレクトリ |

   再構成したそれぞれの環境から `atk run-script session-review-state -- show` を実行する。
   次回候補を取得する前に、その待ちの出力を各試行領域へ保存する。
   次回候補を選ぶ処理は、対応する記録ファイルがない対象を待ちから削除することがある。
   評価側と通常側の一時状態の外へ書き込まないことを確かめてから、それぞれの環境で選定を実行する。
   依存の準備は各試行領域の環境で行う。
   `UV_PROJECT_ENVIRONMENT` に試行内の仮想環境の絶対パスを指定して `uv sync --frozen --project "<対象worktree>"` を実行し、対象worktreeのロックから依存を用意する。
   選定ではその環境のPythonを直接使う。
   実際の仮想環境（Pythonの `sys.prefix`）が試行内にあると確認できなければ選定を実行しない。

   ```bash
   PYTHONPATH="<対象worktree>/agent-toolkit" "<試行内の仮想環境>/bin/python" -B -c \
     'import json; from agent_toolkit._atk.run_skill_batch import _targets; print(json.dumps(_targets(manual=True, attempted=set())))'
   ```

   選定時の同期は行わず、`-B` で対象worktreeへのバイトコードの書き込みを止める。
   候補の出力と診断も試行領域内に保存し、選定前の待ちの `targets[].session_id` と候補の `[].session_id` を起動ログのIDと比べる。
   待ちにあって候補から外れたIDは、診断と選定後の待ちを照会して、未登録と区別する。
   評価IDは評価側の両方にあり、通常側にはないことを確かめる。
   評価ではない非対話の対照のIDは、その対照側の待ちと候補に残ることを確かめる。
