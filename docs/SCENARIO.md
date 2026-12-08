# 公共纪念铭牌翻译校样批注的操作演示

在工程根目录对新库运行 `python3 -m service --db state/demo.sqlite3 demo`。输出逐步列出结构化响应。使用 `python3 -m service actions` 获取其余操作，`reconcile-parallel-proof` 是一个可单独调用的业务入口。按下表准备前置状态后，再执行该动作。

| 步骤 | 动作 | 核对字段或状态 |
| --- | --- | --- |
| 1 | `open-evidence-shelf` | `clock` |
| 2 | `register-audience` | `epoch` |
| 3 | `stage-plaque-proof-sheets` | `accepted`、`rejected` |
| 4 | `stage-plaque-proof-sheets` | `replayed` |
| 5 | `publish-plaque-proof-sheets` | `generation` |
| 6 | `reconcile-parallel-proof` | `decision`、`edition` |
| 7 | `open-plaque-proof-file` | `turn`、`decision` |
| 8 | `prepare-evidence-copy` | `status` |
| 9 | `issue-evidence-copy` | `status` |
| 10 | `stage-plaque-proof-sheets` | `accepted` |
| 11 | `reconcile-parallel-proof` | `decision`、`generation` |
| 12 | `publish-plaque-proof-sheets` | `generation` |
| 13 | `read-current-evidence` | `changed`、`decision` |
| 14 | `issue-evidence-copy` | HTTP 410 |
| 15 | `refine-evidence-question` | `turn` |
| 16 | `revoke-audience` | `epoch` |
| 17 | `read-current-evidence` | HTTP 403 |

撤权处置的 23 步端到端脚本（刻度 10→60 签发刻字回执→80 收到“法文自 50 起失效”的晚到撤权记录，处置单裁定停用重签、重试不新增处置单、新查询排除撤回法文、随后发布更正法文并签发新回执）见 [`fixtures/revocation.json`](../fixtures/revocation.json) 与 [撤权处置说明](REVOCATION.md)：

```sh
python3 -m service --db state/revocation-demo.sqlite3 demo --scenario fixtures/revocation.json
```
