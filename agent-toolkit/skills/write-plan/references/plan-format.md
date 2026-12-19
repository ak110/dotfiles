# 処理対象WI一覧の形式

複数WIやレーン作業で作成する処理対象WI一覧（`<計画名>.md`）と、複数ラウンド指摘追跡用の指摘管理表（`<計画名>.exec-review.tsv`）の構成を示す。

## 処理対象WI一覧の構成

WI本文との二重管理を防ぐため、一覧は`launch_route`・`target_repo`・`related_wis`のfrontmatterとH1主題だけで構成する。

## 初回起草の雛形

```md
---
launch_route: <skillまたは起動経路>
target_repo: /absolute/repository/path
related_wis:
  - 20260831-000000-001.md
---

# <計画主題>
```
