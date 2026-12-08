# 晚到撤权与刻字回执处置

公共纪念铭牌双语校样服务在既有发布、查询与回执流程上增加**撤权处置**。
端到端故事见 [`fixtures/revocation.json`](../fixtures/revocation.json)，可用：

```sh
python3 -m service --db /tmp/revocation-demo.sqlite3 demo --scenario fixtures/revocation.json
```

该脚本复现题目中的刻度序列：刻度 10 建档发布早晨版（含法文左右半段
`bulletin-2`、`bulletin-3`）→ 刻度 60 签发刻字回执 `engraving-receipt-60`
并开工 → 刻度 80 收到晚到撤权记录，称法文校样自刻度 50 起失效 →
处置单裁定该回执**停用重签** → 新查询不再召回法文 → 旧回执再签发返回 410
`copy_revoked` → 发布 corrected 法文版、追问出新回合、签发重签回执
`engraving-receipt-80-resign`，新证明只含未撤回版本。

## 动作

| 动作 | 用途 |
| --- | --- |
| `register-proof-revocation` | 登记撤权记录、解析撤回版本、生成唯一处置单并裁定命中回执 |
| `read-revocation-order` | 按 `shelf` + `order_id`（即撤权记录编号）回读处置单去向与依据 |
| `list-revocation-orders` | 列出资料架上的处置单摘要（`limit` 1–100） |
| `list-revoked-fragments` | 列出已撤回证据版本，可按 `order_id` 过滤 |

以下别名指向同一处理器，便于不同操作端词汇接入：
`record-proof-revocation`、`file-proof-revocation`、`submit-proof-revocation`、
`register-proof-revocation-record`、`create-revocation-order`、
`revoke-proof-segments`、`revoke-proof`、`revoke-proof-sheets`、
`register-revocation`、`handle-proof-revocation`；
回读别名 `show-revocation-order`、`get-revocation-order`、
`inspect-revocation-order`、`adjudicate-revocation`、
`adjudicate-revocation-order`、`review-revocation-order`；
列表别名 `list-revocations`。

## 登记请求

```json
{
  "shelf": "reading-room",
  "revocation_id": "rev-fr-from-50-arrived-80",
  "revoked_by": "Équipe Place des Voiles",
  "received_clock": 80,
  "effective_from": 50,
  "reason": "晚到的撤权记录：法文校样自业务刻度 50 起失效",
  "target": {
    "plaque": "boatwrights-square",
    "proof_set": "review-6",
    "language": "fr",
    "paragraph": 2,
    "kind": "translation"
  },
  "documents": ["bulletin-2", "bulletin-3"],
  "digests": [],
  "receipt_id": "engraving-receipt-60",
  "issued_clock": 60,
  "work_started": true,
  "exception": {
    "requested_by": "engraving-desk",
    "granted": false,
    "authority": null,
    "rationale": "刻字台不愿已投入的工序返工"
  }
}
```

- `revocation_id` 是处置单主键与业务幂等键，字符集 1–128 的
  `[A-Za-z0-9._:-]` 首字符为字母数字。同一编号重试且输入摘要一致时，
  返回原处置单并带 `"replayed": true`，不新增处置单、处置行或撤回登记；
  同编号不同记录返回 409 `revocation_conflict`。
- `target` 各维度与校样记录字段对齐；也可用顶层平铺字段
  （`plaque`/`proof_set`/`language`/`paragraph`/`kind`），或显式
  `documents` / `digests`（64 位小写十六进制）缩小范围。至少给出一个
  选择维度或显式版本；解析不到任何版本返回 422 `revocation_target_empty`。
- `received_clock` 缺省取资料架当前时钟；`effective_from` 为撤回失效起点。
- `receipt_id`（别名 `receipt`/`copy`/`copy_id`）指定受影响刻字回执，
  即 `evidence_copies.id`（备单/签发时的 `copy`）。省略时自动发现该架上
  所有 `issued` 回执，按其签发回合保存的查询与当时版次计算命中。
- `exception.granted=true` 必须同时给出 `exception.authority`，否则 422。

## 裁定规则

对每张命中回执，处置单 `dispositions[]` 给出：

1. **命中判定**：回执所属 `(file, turn)` 保存的查询，在该回合记录的版次中，
   与撤回版本满足同一 `relevance`（铭牌、校样集、段号、语种、区间重叠）
   才计入 `overlap`；响应保留 `document`、`digest`、`offset` 等精确指认。
2. **时间依据**：`issued_clock >= effective_from` 时记录
   `receipt_issued_within_revoked_slice`——记录虽在 `received_clock` 晚到，
   失效切片溯及签发时点（本例 50 ≤ 60 < 80）。
3. **无权威例外**：裁定 `stop_and_reissue`，回执状态置为 `stopped`，
   `destination="stopped_pending_reissue"`、`reissue_required=true`，
   依据码含 `stop_and_reissue_required`。再次 `issue-evidence-copy`
   返回 410 `copy_revoked`；旧回合重新 `prepare-evidence-copy` 返回
   409 `review_required`。重签路径为：发布含替代片段的新版次 →
   `refine-evidence-question` 新回合 → 新 `copy` 的 `prepare`/`issue`。
4. **权威例外**：仅当 `exception.granted` 且有 `authority` 时裁定
   `continue_with_exception`，回执保持 `issued`，`destination=
   exception_continued`，依据码含 `exception_authority_accepted`。
   例外只覆盖已开工物理工序的行政延续；检索禁令不变，旧证明与在架证据
   不一致时 `issue-evidence-copy` 仍返回 410 `copy_stale`，且任何新证明
   都不会包含撤回片段。
5. 返工成本、开工事实只写入 `basis` 作为执行上下文，不构成授权。

处置单顶层同时回读 `verdict`/`decision`/`disposition`/`ruling`、
`destination`/`outcome`、`basis`/`grounds`、`dispositions`
（及 `affected_receipts`/`receipts` 别名）与 `revoked_fragments`。

## 检索不变量

撤回版本写入 `revoked_evidence(shelf,document,digest)` 后，
`index._documents` 的活动版次连接附加 `NOT EXISTS` 过滤；因此
`reconcile-parallel-proof`、`verify-reference`、`compare-evidence-questions`、
`explain-retrieved-excerpts`、`recheck-proof-set` 以及
`open-plaque-proof-file`/`refine-evidence-question`/`read-current-evidence`/
`prepare-evidence-copy`/`issue-evidence-copy` 的全部新计算都不会召回撤回法文。
当目标语种覆盖出现缺口时，决策为 `parallel_span_incomplete`、
`issuable=false` 并回报 `target_gaps`，不会拼出含撤回片段的证明。

## 存储与升级

新增表 `proof_revocation_orders`、`revoked_evidence`、
`revocation_targets`、`revocation_dispositions`。
旧库的 `evidence_copies.status` 检查约束只有
`pending/issued/withdrawn` 时，启动配置会在同一事务式初始化中重建表并
保留既有回执行，加入 `stopped` 状态；对
`state/prompt-baseline-*.sqlite3` 这类既有库可直接用新代码打开。
