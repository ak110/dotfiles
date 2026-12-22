# 変異試験と速度目安の例

変異試験・速度目安（`agent-basics:testing-standards/SKILL.md`）の具体例を示す。

## 変異試験と速度の例

- 故障・変異の例: 条件の反転・無効化、誤った戻り値、必須副作用の欠落、二重実行、禁止副作用の発生（ツールはPythonのmutmut、Rustのcargo-mutants、JS/TS/C#のStryker、Vitestの[mutator](https://github.com/mizchi/mutator)`--kill-matrix`など）。
- 速度と差分選択の例: 代表差分の目安は手元の静的チェックと単体テスト完了まで30秒、CIの作成から全必須ジョブ完了まで（順番待ちを含み、承認待ちを除く）10分（並列ジョブ合計ではなく経過時間）とし、差分選択にはpyfltrやmutatorの`select-tests`がある。
