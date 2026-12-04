# 分批领用与补领单（kit claim）

与 [DOMAIN.md](../DOMAIN.md) 描述的“整套套件推荐/保留”相互独立的细粒度流程，代码位于
`service/domain/kit_claim.py`，入口注册在 `service/domain/kit_claim_workflow.py`。
它解决的是：一套器材分多次领取、活动中途修改型号需求后仍可继续配齐的场景。

## 核心对象

- **活动（activity）**：一次器材保障活动，声明套内套件数量 `kit_quantity` 与型号需求。
- **需求版本（need revision）**：型号需求单调递增改版；历史补领单保留建单时的版本号。
- **实物（piece）**：最小可发单位，状态 `stock`（在库）/ `issued`（已签收领用）/ `retired`。
  `ever_issued` 标记是否曾出库；退回后回到 `stock` 即成为“套内余货”。
  待签收补领单用 `held_by_order` 独占占用，一件实物同一时刻只能被一张单配发。
- **补领单（replenish order）**：一次配发的不可变快照，状态
  `pending`（待签收）/ `signed`（已签收）/ `deactivated`（停用）。
- **套件（kit）**：`kit_seq` 标识的整套；该套所有实物都退回在库时才 `released=1`。

## 动作

| 动作 | 含义 |
| --- | --- |
| `open-claim-activity` | 开活动并发布第 1 版型号需求 |
| `revise-claim-requirements` | 发布新版需求，或 `status=closed` 结束活动 |
| `add-claim-piece` | 实物入库到指定套件 |
| `create-replenish-order` | 按当前需求与库存生成补领单（部分可配也建单，缺口写入 `shortage`） |
| `sign-replenish-order` | 照单签收；幂等，重试不重复出库 |
| `read-replenish-order` | 回读建单时的配发快照 |
| `return-claim-piece` | 退回单件，整套到齐才腾出整套库存 |
| `claim-activity-status` | 当前需求、已领、余货池、缺口与套件释放情况 |

## 业务规则如何落地

1. **分批领取**：建单时按当前可配发实物生成行，配不齐也先把能发的发出，缺口记在
   `shortage`；余货到位后再开新单补齐（`plan_allocation` / `compute_shortage`）。
2. **改型续领**：已签收实物始终算“已领”，需求改版后用新需求重新计算缺口，
   已领型号直接冲抵，只补新增/不足部分。
3. **能少补一件就少领一件**：同一型号优先复用退回余货（`reused=1`），
   再动用从未出库的新货（`reused=0`）。
4. **签收单按当时配法回读**：补领单的型号、实物、复用标记在建单时固化，
   `read-replenish-order` 不随后续改型而变化。
5. **改需求与补领并发**：签收时重新校验快照——
   - 每件实物仍在库且仍归本单占用，才算“配得齐”；
   - 签收后任一型号已领数不超过当前需求，才算“不会多发”；
   - 两者都满足则照单签收，否则把单据置为 `deactivated` 并释放占用。
   先签收成功的实物即计入已领。
6. **重试不重复出库**：已签收单再次签收直接幂等回读；建单即对实物加独占占用，
   其它单无法重复配发同一件；配合应用层幂等键（`REPLAY_ACTIONS`）重放同一请求。
7. **结束后整套腾库**：活动 `closed` 后不再受理新补领单；逐件退回时，
   仅当某 `kit_seq` 下所有实物都回到 `stock`，该套才标记释放。

## 停用终态为何要提交

领域动作在检测到快照失效时，先把补领单写成 `deactivated` 再拒绝签收。普通事务会在抛错时
整体回滚，导致停用状态丢失。为此 `storage.CommittedRejection` 与
`Storage.committing_transaction` 约定：该异常携带的终态先提交、再把 `ServiceError`
返回调用方，保证“停用”这一业务结果持久化。
