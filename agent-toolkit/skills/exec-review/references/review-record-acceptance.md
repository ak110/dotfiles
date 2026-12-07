# 統合時の照合コマンド

## 原文照合

```sh
atk run-script check-exec-review-origin -- <返却原本> <WI原本>... --review-contract <検収した条件表> --review-head <受理するレビューHEAD>
```

## 固定対象を含む原文照合

```sh
atk run-script check-exec-review-origin -- <返却原本> <WI原本>... --review-contract <検収した条件表> --review-head <受理するレビューHEAD> --scope <WI名> <元の一覧>
```
