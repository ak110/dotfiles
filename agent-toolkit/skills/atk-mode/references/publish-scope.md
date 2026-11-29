# 協調モードの公開範囲

協調モードでリポジトリを変更する担当は、着手前に、ユーザーが認めた公開範囲を確かめる。
調査だけの依頼、成果物がWIに限られる `add-awi-by-user`、自律モードは本書の確認の対象外とする。

## 公開範囲の確認

依頼文に公開範囲の指定があれば使う。
過去の回答、恒常的な承認、現行の公開仕様では、同じ操作、対象、影響範囲、成立条件を覆うユーザーの判断か確かめてから使う。
不足する承認と未確定の選好だけを、`agent-toolkit:atk-mode/playbooks/confirmation.md`「確認要否の判定」に従い、他の確認と同じ質問ラウンドで尋ねる。

各案には`agent-toolkit:atk-mode/playbooks/publish.md`「公開範囲」の表の実施工程を示す。
依頼された到達点と公開の影響に見合う推奨案を最初に置く。

1. 既存の判断基準どおり
2. push・CIまで
3. commitまで
4. commitしない

計画を作る作業では、確認の結果を引き継ぎ記録へ記録する。

### 終了工程の証拠への記録

Claude Codeの協調モードのメインは、公開範囲が指示、回答、既存の承認のどれかで確定した時点で、元の入力と判断を記録する。

1. `atk run-script termination-evidence -- --context`を実行し、元の入力の`session_id`と`input_id`を取得してそのまま使う。
   `input_id`が`null`の場合は元の入力を取得できていないため、生成した入力で代替せず、記録を見送る。
2. JSONファイルへ`session_id`、`action: "publish-scope"`、`scope`、`origin`、`input_id`、判断の理由を示す`reason`を書く。
   `scope`は上の4つの値のどれかで、`commitしない`も確定した範囲として渡す。
   `origin`は、依頼文の指定なら`instruction`、ユーザーの回答なら`answer`、既存の恒常的な承認なら`standing-authorization`とする。
   恒常的な承認では、`policy_file`へエージェント向け文書の絶対パスも渡す。
   既存の作業があれば`work_id`を含め、独立した新しい作業は`start`の判断で区切ってから渡す。
3. `atk run-script termination-evidence -- --decision-file <JSONの絶対パス>`で記録し、返された`work_id`を後続の工程へ渡す。
